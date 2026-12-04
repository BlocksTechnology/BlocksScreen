import asyncio
import importlib
import json
import os
import subprocess
import time
from contextlib import ExitStack, nullcontext
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

import updater.service as updater_service
from updater.executor import APT_NOT_RUN, APT_REFUSED
from updater.models import CLOCK_UNSYNCED, DISK_FULL, ComponentConfig, ComponentStatus
from updater.service import LoggingCallback, UpdateService


@pytest.fixture(autouse=True)
def units_installed():
    """Report every systemd unit as installed so restart-failure tests don't
    depend on which units exist on the machine running them."""
    with patch(
        "updater.service.service_unit_missing", AsyncMock(return_value=False)
    ) as mock:
        yield mock


def _isolate_inflight(tmp_path_factory, monkeypatch):
    """Keep the in-flight marker, state and history out of the real cache."""
    marker = tmp_path_factory.mktemp("inflight") / "updater_inflight.json"
    monkeypatch.setattr(updater_service, "_INFLIGHT_PATH", marker)
    monkeypatch.setattr(updater_service, "_STATE_PATH", marker.with_name("state.json"))
    monkeypatch.setattr(updater_service, "_HISTORY_PATH", marker.with_name("h.jsonl"))


class TestLoggingCallback:
    def test_all_methods_do_not_raise(self):
        cb = LoggingCallback()
        cb.on_step("klipper", 1, 5)
        cb.on_component_done("klipper", True)
        cb.on_error("klipper", "network")
        cb.on_rollback("klipper", False)
        cb.on_recover("klipper", True)


class TestNeedsUpdate:
    @pytest.mark.parametrize(
        "fields",
        [
            {"commits_behind": 1},
            {"packages_upgradable": 2},
            {"has_local_changes": True},
            {"needs_install": True},
            {"branch_mismatch": True},
            {"kind": "git", "error": "fetch failed"},
        ],
    )
    def test_dirty(self, fields):
        assert ComponentStatus(name="c", **fields).needs_update

    @pytest.mark.parametrize(
        "fields", [{}, {"kind": "apt", "error": "locked"}, {"packages_upgradable": -1}]
    )
    def test_clean(self, fields):
        assert not ComponentStatus(name="c", **fields).needs_update


class TestBackoff:
    def test_permanent_trips_long_fixed_cooldown(self):
        b = updater_service._Backoff(base=30, cap=1800, permanent=3600)
        assert not b.cooling_down()
        b.trip(permanent=True)
        assert b.cooling_down()
        assert b._until - time.monotonic() > 3000

    def test_transient_grows_then_resets(self):
        b = updater_service._Backoff(base=30, cap=1800)
        b.trip()
        first = b._delay
        assert first >= 30 and b.cooling_down()
        b.trip()
        assert b._delay > first  # exponential growth
        b.reset()
        assert not b.cooling_down() and b._delay == 0

    def test_delay_capped(self):
        b = updater_service._Backoff(base=30, cap=100)
        for _ in range(10):
            b.trip()
        assert b._delay <= 100

    def test_service_wires_apt_and_fetch_breakers(self):
        svc = UpdateService()
        assert isinstance(svc._apt_backoff, updater_service._Backoff)
        assert svc._fetch_backoff == {}

    @pytest.mark.parametrize(
        ("err", "cooling"),
        [
            ("E: Could not get lock /var/lib/apt/lists/lock. It is held by 42", False),
            ("E: Failed to fetch http://deb.debian.org Temporary failure", True),
        ],
    )
    def test_apt_lock_contention_does_not_open_breaker(self, err, cooling):
        svc = UpdateService()
        svc._apt_failed(err)
        assert svc._apt_backoff.cooling_down() is cooling

    def test_fetch_retry_in_waits_for_the_soonest_wave(self):
        """None when healthy, else the end of the soonest jittered wave, never a later one."""
        svc = UpdateService()
        assert svc.fetch_retry_in() is None
        for name, until in (
            ("Spoolman", 28.0),
            ("moonraker", 31.0),
            ("klipper", 120.0),
        ):
            breaker = updater_service._Backoff(base=30, cap=900)
            breaker._until = time.monotonic() + until
            svc._fetch_backoff[name] = breaker
        assert 30.0 < svc.fetch_retry_in() <= 31.0
        svc._fetch_backoff.clear()
        assert svc.fetch_retry_in() is None


class TestYamlBrokenFlag:
    """The daemon's PyYAML probe flag is the state at load, never a later re-check."""

    @pytest.mark.parametrize(("module", "broken"), [(None, True), (object(), False)])
    def test_flag_taken_before_load(self, module, broken):
        # A heal that lands between the check and the load must still leave the probe on.
        with (
            patch("updater.service.import_yaml", return_value=module),
            patch("updater.service.load_components", return_value=([], 3600.0)),
        ):
            assert UpdateService().yaml_broken is broken


class TestHistoryLog:
    def test_history_appends_jsonl_entry(self, tmp_path: Path):
        """OBS-1: _history appends one JSON line per event with the given fields."""

        svc = UpdateService()
        svc._history_path = tmp_path / "update_history.jsonl"
        svc._history("update_success", "klipper", new_hash="abc123")
        svc._history("rollback", "moonraker", reason="deps", ok=False)

        lines = svc._history_path.read_text().splitlines()
        assert len(lines) == 2
        first = json.loads(lines[0])
        assert first["event"] == "update_success"
        assert first["component"] == "klipper"
        assert first["new_hash"] == "abc123"
        assert "ts" in first
        second = json.loads(lines[1])
        assert second["event"] == "rollback" and second["ok"] is False

    def test_history_write_failure_is_non_fatal(self, tmp_path: Path):
        """A write error must never break an update — _history swallows OSError."""
        svc = UpdateService()
        # Point at a path whose parent can't be created (a file, not a dir).
        blocker = tmp_path / "blocker"
        blocker.write_text("")
        svc._history_path = blocker / "sub" / "history.jsonl"
        svc._history("update_start", "klipper")  # must not raise

    @pytest.mark.parametrize(
        "tail",
        [b"\0" * 4096, b'{"event": "upd', b'{"event": "upd' + b"\0" * 512],
        ids=["nul-run", "partial-line", "partial-then-nul"],
    )
    def test_history_heals_cut_tail(self, tmp_path: Path, tail: bytes):
        """BUG-7: a power-cut tail is dropped so the next append is a clean line."""
        hist = tmp_path / "history.jsonl"
        hist.write_bytes(b'{"event": "update_start"}\n' + tail)
        svc = UpdateService()
        svc._history_path = hist
        svc._history("update_success", "klipper")
        events = [json.loads(line)["event"] for line in hist.read_text().splitlines()]
        assert events == ["update_start", "update_success"]

    def test_history_is_bounded(self, tmp_path: Path):
        """Oversized history is trimmed to the last KEEP lines (SD-fill guard)."""
        from updater.service import _HISTORY_KEEP_LINES, _HISTORY_MAX_BYTES

        hist = tmp_path / "history.jsonl"
        hist.write_text(('{"x":"' + "y" * 80 + '"}\n') * 15000)
        assert hist.stat().st_size > _HISTORY_MAX_BYTES
        svc = UpdateService()
        svc._history_path = hist
        svc._trim_history()
        assert sum(1 for _ in hist.open()) == _HISTORY_KEEP_LINES
        assert hist.stat().st_size < _HISTORY_MAX_BYTES

    def test_trim_drops_torn_lines(self, tmp_path: Path):
        """OBS-14: NUL runs and torn lines mid-file do not survive a trim."""
        hist = tmp_path / "history.jsonl"
        good = '{"x":"' + "y" * 80 + '"}\n'
        hist.write_bytes(
            (good * 14000).encode() + b"\0" * 4096 + b'\n{"ev\n' + good.encode()
        )
        svc = UpdateService()
        svc._history_path = hist
        svc._trim_history()
        lines = hist.read_text().splitlines()
        assert lines and all(json.loads(ln) == json.loads(good) for ln in lines)


class TestCheckStatus:
    @pytest.mark.asyncio
    async def test_returns_all_components(self):
        fake = ComponentStatus(name="klipper", commits_behind=0)
        fake_apt = ComponentStatus(name="system", commits_behind=2)
        with (
            patch("updater.service.check_git_status", return_value=fake),
            patch("updater.service.check_apt_status", return_value=fake_apt),
            patch("pathlib.Path.exists", return_value=True),
        ):
            svc = UpdateService()
            result = await svc.check_status()
        assert "klipper" in result
        assert "system" in result

    @pytest.mark.asyncio
    async def test_force_bypasses_ttl(self, tmp_path: Path):
        """force=True must always fetch even when called within the TTL window."""
        fake_path = tmp_path / "klipper"
        fake_path.mkdir()
        component = ComponentConfig(name="klipper", kind="git", path=fake_path)
        fake = ComponentStatus(name="klipper", commits_behind=0)
        with (
            patch(
                "updater.service.load_components", return_value=([component], 3600.0)
            ),
            patch("updater.service.check_git_status", return_value=fake) as mock_check,
        ):
            svc = UpdateService()
            svc._fetch_times["klipper"] = time.monotonic()
            await svc.check_status(force=True)
        *_, skip_fetch = mock_check.call_args.args
        assert skip_fetch is False, "force=True must not skip the fetch"

    @pytest.mark.asyncio
    async def test_status_poll_repair_is_recorded(self, tmp_path: Path):
        """A HEAD rewritten by the status poll leaves a repair history entry."""
        fake_path = tmp_path / "klipper"
        fake_path.mkdir()
        component = ComponentConfig(name="klipper", kind="git", path=fake_path)
        fake = ComponentStatus(name="klipper", commits_behind=0)
        with (
            patch(
                "updater.service.load_components", return_value=([component], 3600.0)
            ),
            patch("updater.service.repair_git_files", return_value=["HEAD"]),
            patch("updater.service.check_git_status", return_value=fake),
        ):
            svc = UpdateService()
            svc._history_path = tmp_path / "history.jsonl"
            await svc.check_status()
        entry = json.loads(svc._history_path.read_text().splitlines()[-1])
        assert entry["event"] == "repair" and entry["component"] == "klipper"
        assert entry["detail"] == "HEAD"

    @pytest.mark.asyncio
    async def test_printing_skips_fetch_even_when_forced(
        self, tmp_path: Path, printing
    ):
        fake_path = tmp_path / "klipper"
        fake_path.mkdir()
        component = ComponentConfig(name="klipper", kind="git", path=fake_path)
        fake = ComponentStatus(name="klipper", commits_behind=0)
        with (
            patch(
                "updater.service.load_components", return_value=([component], 3600.0)
            ),
            patch("updater.service.check_git_status", return_value=fake) as mock_check,
        ):
            svc = UpdateService()
            printing.return_value = True
            await svc.check_status(force=True)
        *_, skip_fetch = mock_check.call_args.args
        assert skip_fetch is True

    @pytest.mark.asyncio
    async def test_breaker_cooldown_keeps_last_fetch_error(self, tmp_path: Path):
        """A press during the fetch cooldown must still see the repo as dirty."""
        fake_path = tmp_path / "mainsail-config"
        fake_path.mkdir()
        component = ComponentConfig(name="mainsail-config", kind="git", path=fake_path)
        failed = ComponentStatus(name="mainsail-config", error="fatal: --atomic")
        clean = ComponentStatus(name="mainsail-config")
        with (
            patch(
                "updater.service.load_components", return_value=([component], 3600.0)
            ),
            patch(
                "updater.service.check_git_status", side_effect=[failed, clean, clean]
            ) as mock_check,
        ):
            svc = UpdateService()
            await svc.check_status()
            cooled = await svc.check_status()
            assert mock_check.call_args.args[-1] is True
            assert cooled["mainsail-config"].error == "fatal: --atomic"
            assert cooled["mainsail-config"].needs_update
            healed = await svc.check_status(force=True)
        assert healed["mainsail-config"].error is None
        assert svc.fetch_retry_in() is None and not svc._fetch_errors

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("error", "cooled"),
        [
            ("fatal: unable to access 'x': Could not resolve host: github.com", {}),
            ("fatal: --atomic", {"commits_behind": 2}),
        ],
    )
    async def test_breaker_cooldown_carry_skips(
        self, tmp_path: Path, error: str, cooled: dict
    ):
        """Offline errors are never carried, and a carry never hides a real update."""
        fake_path = tmp_path / "klipper"
        fake_path.mkdir()
        component = ComponentConfig(name="klipper", kind="git", path=fake_path)
        side = [
            ComponentStatus(name="klipper", error=error),
            ComponentStatus(name="klipper", **cooled),
        ]
        with (
            patch(
                "updater.service.load_components", return_value=([component], 3600.0)
            ),
            patch("updater.service.check_git_status", side_effect=side),
        ):
            svc = UpdateService()
            await svc.check_status()
            status = (await svc.check_status())["klipper"]
        assert status.error is None
        assert status.commits_behind == cooled.get("commits_behind", 0)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("clock_ok", "kept"), [(False, True), (True, False)])
    async def test_breaker_cooldown_carries_clock_error_until_fixed(
        self, tmp_path: Path, clock_ok: bool, kept: bool
    ):
        """A clock error stays up through the cooldown; a fixed clock fetches at once."""
        components = []
        for name in ("klipper", "moonraker"):
            (tmp_path / name).mkdir()
            components.append(
                ComponentConfig(name=name, kind="git", path=tmp_path / name)
            )
        error = (
            f"{CLOCK_UNSYNCED}: fatal: unable to access 'x': "
            "server certificate verification failed"
        )
        failed = ComponentStatus(name="klipper", error=error)
        git = AsyncMock(
            side_effect=[failed, failed] + [ComponentStatus(name="klipper")] * 2
        )
        ntp = AsyncMock(return_value=False)
        with (
            patch("updater.service.load_components", return_value=(components, 3600.0)),
            patch("updater.service.check_git_status", git),
            patch("updater.executor.clock_verified", return_value=clock_ok),
            patch("updater.executor.ntp_synchronized", ntp),
        ):
            svc = UpdateService()
            await svc.check_status()
            ntp.reset_mock()
            status = (await svc.check_status())["klipper"]
        assert (status.error == error) is kept
        assert status.needs_update is kept
        # Fixed clock: the breaker is cleared and the second refresh fetches.
        assert git.await_args_list[2].args[4] is kept
        assert ntp.await_count == (0 if clock_ok else 1)

    @pytest.mark.asyncio
    async def test_printing_skips_apt_list_refresh(self):
        with patch("updater.service.apt_update", AsyncMock()) as mock_update:
            await UpdateService()._refresh_apt_lists(force=True, printing=True)
        mock_update.assert_not_called()

    @pytest.mark.asyncio
    async def test_ttl_suppresses_fetch_without_force(self, tmp_path: Path):
        """Without force, a second call within the TTL window must skip the fetch."""
        fake_path = tmp_path / "klipper"
        fake_path.mkdir()
        component = ComponentConfig(name="klipper", kind="git", path=fake_path)
        fake = ComponentStatus(name="klipper", commits_behind=0)
        with (
            patch(
                "updater.service.load_components", return_value=([component], 3600.0)
            ),
            patch("updater.service.check_git_status", return_value=fake) as mock_check,
        ):
            svc = UpdateService()
            svc._fetch_times["klipper"] = time.monotonic()
            await svc.check_status()
        *_, skip_fetch = mock_check.call_args.args
        assert skip_fetch is True

    @pytest.mark.asyncio
    async def test_refresh_runs_apt_update(self):
        """The upgradable count reads local lists, so a refresh must refresh them first."""
        component = ComponentConfig(name="system", kind="apt")
        with (
            patch(
                "updater.service.load_components", return_value=([component], 3600.0)
            ),
            patch(
                "updater.service.check_apt_status",
                return_value=ComponentStatus(name="system"),
            ),
            patch("updater.service.apt_update", return_value=(True, "")) as mock_update,
        ):
            svc = UpdateService()
            await svc.check_status(force=True)
            mock_update.assert_awaited_once()
            await svc.check_status(force=True)
        assert mock_update.await_count == 1, "a repeated refresh must be rate-limited"

    @pytest.mark.asyncio
    async def test_refresh_skips_apt_update_when_cooling_down(self):
        component = ComponentConfig(name="system", kind="apt")
        with (
            patch(
                "updater.service.load_components", return_value=([component], 3600.0)
            ),
            patch(
                "updater.service.check_apt_status",
                return_value=ComponentStatus(name="system"),
            ),
            patch("updater.service.apt_update", return_value=(True, "")) as mock_update,
        ):
            svc = UpdateService()
            svc._apt_backoff.trip()
            await svc.check_status(force=True)
        mock_update.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_refresh_skips_apt_update_on_full_disk(self, disk):
        disk.free.return_value = 16.0
        svc = UpdateService()
        with patch("updater.service.apt_update", AsyncMock()) as mock_update:
            await svc._refresh_apt_lists(force=True, printing=False)
        mock_update.assert_not_awaited()
        assert svc._apt_list_time == float("-inf"), "a skip must not stamp"

    @pytest.mark.asyncio
    async def test_fresh_outside_apt_refresh_skips_apt_update(self, apt_lists_partial):
        """The previous daemon refreshed seconds ago: the restarted one must not redo it."""
        apt_lists_partial.mkdir()
        with patch("updater.service.apt_update", AsyncMock()) as mock_update:
            await UpdateService()._refresh_apt_lists(force=True, printing=False)
        mock_update.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_old_outside_apt_refresh_still_runs_apt_update(self):
        """Outside evidence only counts for minutes; a failed old refresh cannot mute 24 h."""
        old = time.monotonic() - updater_service._APT_LIST_FORCE_TTL_S - 1
        with (
            patch("updater.service._apt_lists_refreshed_at", return_value=old),
            patch(
                "updater.service.apt_update", AsyncMock(return_value=(True, ""))
            ) as mock_update,
        ):
            await UpdateService()._refresh_apt_lists(force=False, printing=False)
        mock_update.assert_awaited_once()

    @pytest.mark.parametrize("offset", [-10 * 365 * 86_400.0, 3600.0])
    def test_apt_refresh_stamp_outside_this_boot_is_ignored(
        self, apt_lists_partial, offset
    ):
        """An mtime from an earlier boot or the future (clock stepped) proves nothing."""
        apt_lists_partial.mkdir()
        stamp = time.time() + offset
        os.utime(apt_lists_partial, (stamp, stamp))
        assert updater_service._apt_lists_refreshed_at() == float("-inf")


class TestStateFile:
    @pytest.mark.asyncio
    async def test_written_on_update_start(self, tmp_path):
        state_path = tmp_path / "updater_state.json"
        with (
            patch("updater.service.git_get_hash", return_value="abc123"),
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch("updater.service.git_pull", return_value=(True, "")),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
            patch("updater.service._STATE_PATH", state_path),
            patch("pathlib.Path.exists", return_value=True),
            patch(
                "updater.service._assert_https_remote",
                return_value=(True, "https://github.com/test/repo"),
            ),
        ):
            svc = UpdateService()
            svc._state_path = state_path
            await svc.update_component("klipper")
        data = svc._read_state()
        assert "klipper" in data
        assert data["klipper"]["prev_hash"] == "abc123"


class TestGitUpdate:
    @pytest.fixture(autouse=True)
    def mock_https_remote(self):
        with patch(
            "updater.service._assert_https_remote",
            return_value=(True, "https://github.com/test/repo"),
        ):
            yield

    @pytest.fixture(autouse=True)
    def mock_git_current_branch(self):
        with patch("updater.service.git_get_current_branch", return_value="master"):
            yield

    @pytest.fixture(autouse=True)
    def mock_wait_active(self):
        with patch("updater.service.wait_for_service_active", return_value=True):
            yield

    @pytest.fixture(autouse=True)
    def mock_git_ref_hash(self):
        """Keep the branch-alive probe off real git; tests that need a dead branch re-patch."""
        with patch("updater.service.git_ref_hash", return_value="a" * 40):
            yield

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("prefix", "reason"), [("", "network"), (f"{CLOCK_UNSYNCED}: ", CLOCK_UNSYNCED)]
    )
    async def test_fetch_failure_reports_network_without_rollback(self, prefix, reason):
        # Nothing is checked out before the fetch: no revert, no service restart.
        cb = MagicMock()
        with (
            patch("pathlib.Path.exists", return_value=True),
            patch(
                "updater.service.explain_fetch_error", side_effect=lambda e: prefix + e
            ),
            patch("updater.service.git_get_hash", return_value="abc123"),
            patch("updater.service.git_fetch", return_value=(False, "timeout")),
            patch("updater.service.git_has_corruption", return_value=False),
            patch(
                "updater.service.git_reset_to_hash", return_value=(True, "")
            ) as mock_reset,
            patch("updater.service.restart_service", return_value=(True, "")),
        ):
            svc = UpdateService(callback=cb)
            result = await svc.update_component("klipper")
        assert result is False
        mock_reset.assert_not_called()
        cb.on_rollback.assert_not_called()
        cb.on_error.assert_called_once_with("klipper", reason)
        cb.on_component_done.assert_called_once_with("klipper", False)

    @pytest.mark.asyncio
    async def test_rollback_on_pull_failure(self):
        # Soft mode is the only path that pulls (hard mode advances via reset).
        cb = MagicMock()
        component = ComponentConfig(
            name="test",
            kind="git",
            path=Path("/fake/path"),
            service="test.service",
            reset_mode="soft",
        )
        with (
            patch("pathlib.Path.exists", return_value=True),
            patch("updater.service.git_get_hash", return_value="abc123"),
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch("updater.service.git_pull", return_value=(False, "merge conflict")),
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
            patch(
                "updater.service.git_reset_to_hash", return_value=(True, "")
            ) as mock_reset,
        ):
            svc = UpdateService(callback=cb)
            result = await svc._run_git_update(component)
        assert result is False
        mock_reset.assert_called_once()  # rollback only (soft mode has no pre-reset)
        cb.on_rollback.assert_called_once_with("test", True)
        cb.on_component_done.assert_called_once_with("test", False)

    @pytest.mark.asyncio
    async def test_emits_step_progress_in_order(self, tmp_path):
        state_path = tmp_path / "updater_state.json"
        cb = MagicMock()
        with (
            patch("pathlib.Path.exists", return_value=True),
            patch("updater.service.git_get_hash", return_value="abc123"),
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch("updater.service.git_checkout", return_value=(True, "")),
            patch("updater.service.git_reset_to_hash", return_value=(True, "")),
            patch("updater.service.git_pull", return_value=(True, "")),
            patch("updater.service.git_ref_hash", return_value="a" * 40),
            patch(
                "updater.service._assert_https_remote",
                return_value=(True, "https://github.com/test/repo"),
            ),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
            patch("updater.service._STATE_PATH", state_path),
        ):
            svc = UpdateService(callback=cb)
            svc._state_path = state_path
            await svc.update_component("klipper")
        assert cb.on_step.call_args_list == [
            call("klipper", 1, 4),
            call("klipper", 2, 4),
            call("klipper", 3, 4),
            call("klipper", 4, 4),
            call("BlocksScreen", 4, 4),
        ]

    @pytest.mark.asyncio
    async def test_rollback_on_deps_failure(self):
        cb = MagicMock()
        with (
            patch("pathlib.Path.exists", return_value=True),
            patch("updater.service.git_get_hash", return_value="abc123"),
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch("updater.service.git_checkout", return_value=(True, "")),
            patch("updater.service.git_pull", return_value=(True, "")),
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(False, "missing packages"),
            ),
            patch(
                "updater.service.git_reset_to_hash", return_value=(True, "")
            ) as mock_reset,
        ):
            svc = UpdateService(callback=cb)
            result = await svc.update_component("klipper")
        assert result is False
        mock_reset.assert_called()  # staging hard reset + rollback
        cb.on_rollback.assert_called_once_with("klipper", True)
        cb.on_component_done.assert_called_once_with("klipper", False)

    @pytest.mark.asyncio
    async def test_rollback_on_service_restart_failure(self):
        cb = MagicMock()
        with (
            patch("pathlib.Path.exists", return_value=True),
            patch("updater.service.git_get_hash", return_value="abc123"),
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch("updater.service.git_checkout", return_value=(True, "")),
            patch("updater.service.git_reset_to_hash", return_value=(True, "")),
            patch("updater.service.git_pull", return_value=(True, "")),
            patch("updater.service.git_ref_hash", return_value="a" * 40),
            patch(
                "updater.service._assert_https_remote",
                return_value=(True, "https://github.com/test/repo"),
            ),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.restart_service", return_value=(False, "timeout")),
        ):
            svc = UpdateService(callback=cb)
            result = await svc.update_component("klipper")
        assert result is False
        # rollback restart also fails (same mock) → ok=False
        cb.on_rollback.assert_called_once_with("klipper", False)
        cb.on_error.assert_called_once_with("klipper", "restart")
        cb.on_component_done.assert_called_once_with("klipper", False)

    @pytest.mark.asyncio
    async def test_fetch_skipped_when_snapshot_fresh(self):
        cb = MagicMock()
        with (
            patch("pathlib.Path.exists", return_value=True),
            patch("updater.service.git_get_hash", return_value="abc123"),
            patch("updater.service.git_fetch", return_value=(True, "")) as mock_fetch,
            patch("updater.service.git_checkout", return_value=(True, "")),
            patch("updater.service.git_reset_to_hash", return_value=(True, "")),
            patch("updater.service.git_pull", return_value=(True, "")),
            patch("updater.service.git_ref_hash", return_value="a" * 40),
            patch(
                "updater.service._assert_https_remote",
                return_value=(True, "https://github.com/test/repo"),
            ),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
        ):
            svc = UpdateService(callback=cb)
            svc._fetch_times["klipper"] = time.monotonic()
            result = await svc.update_component("klipper")
        assert result is True
        mock_fetch.assert_not_called()

    @pytest.mark.asyncio
    async def test_empty_prev_hash_returns_false(self):
        component = ComponentConfig(
            name="test",
            kind="git",
            path=Path("/fake/path"),
            service="test.service",
        )
        with (
            patch("pathlib.Path.exists", return_value=True),
            patch("updater.service.git_get_hash", return_value=""),
            patch("updater.service.git_fetch") as mock_fetch,
        ):
            svc = UpdateService()
            result = await svc._run_git_update(component)
        assert result is False
        mock_fetch.assert_not_called()

    @pytest.mark.asyncio
    async def test_version_pin_uses_reset_not_pull(self):
        component = ComponentConfig(
            name="test",
            kind="git",
            path=Path("/fake/path"),
            service="test.service",
            version="abc1234",
        )
        with (
            patch("pathlib.Path.exists", return_value=True),
            patch("updater.service.git_get_hash", return_value="oldhash"),
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch("updater.service.git_get_current_branch", return_value="main"),
            patch(
                "updater.service.git_reset_to_hash", return_value=(True, "")
            ) as mock_reset,
            patch("updater.service.git_pull") as mock_pull,
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
        ):
            svc = UpdateService()
            result = await svc._run_git_update(component)
            assert result is True
            assert mock_reset.call_count == 2  # hard reset (resolved tip) + version pin
            mock_reset.assert_any_call(Path("/fake/path"), "a" * 40)
            mock_reset.assert_any_call(Path("/fake/path"), "abc1234")
            mock_pull.assert_not_called()

    @pytest.mark.asyncio
    async def test_branch_hard_checks_out_then_resets_target(self):
        # Branch switch: checkout FIRST, then hard-reset target (no ff-only pull).
        component = ComponentConfig(
            name="test",
            kind="git",
            path=Path("/fake/path"),
            service="test.service",
            branch="testing_branch",
        )
        call_order: list[str] = []
        with (
            patch("pathlib.Path.exists", return_value=True),
            patch("updater.service.git_get_hash", return_value="oldhash"),
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch("updater.service.git_ref_hash", return_value="a" * 40) as m_ref,
            patch(
                "updater.service.git_checkout",
                side_effect=lambda *a, **k: call_order.append("checkout") or (True, ""),
            ) as mock_checkout,
            patch(
                "updater.service.git_reset_to_hash",
                side_effect=lambda *a, **k: call_order.append("reset") or (True, ""),
            ) as mock_reset,
            patch("updater.service.git_pull", return_value=(True, "")) as mock_pull,
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
        ):
            svc = UpdateService()
            result = await svc._run_git_update(component)
            assert result is True
            mock_checkout.assert_called_once_with(
                Path("/fake/path"), "testing_branch", force=True
            )
            # Resolved once and reset by SHA: a concurrent fetch cannot swap the target.
            m_ref.assert_called_once_with(Path("/fake/path"), "origin/testing_branch")
            mock_reset.assert_called_once_with(Path("/fake/path"), "a" * 40)
            mock_pull.assert_not_called()  # hard mode advances via reset, not pull
            assert call_order == ["checkout", "reset"]  # checkout first, then reset

    @pytest.mark.asyncio
    async def test_rollback_on_version_failure(self):
        cb = MagicMock()
        component = ComponentConfig(
            name="test",
            kind="git",
            path=Path("/fake/path"),
            service="test.service",
            version="abc1234",
        )
        with (
            patch("pathlib.Path.exists", return_value=True),
            patch("updater.service.git_get_hash", return_value="oldhash"),
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch("updater.service.git_get_current_branch", return_value="main"),
            patch(
                "updater.service.git_reset_to_hash",
                side_effect=[(True, ""), (False, "bad hash"), (True, "")],
            ) as mock_reset,
            patch("updater.service.restart_service", return_value=(True, "")),
        ):
            svc = UpdateService(callback=cb)
            result = await svc._run_git_update(component)
        assert result is False
        assert (
            mock_reset.call_count == 3
        )  # hard reset (origin/main) + version pin fail + rollback
        cb.on_rollback.assert_called_once_with("test", True)
        cb.on_component_done.assert_called_once_with("test", False)

    @pytest.mark.asyncio
    async def test_rollback_on_checkout_failure(self):
        cb = MagicMock()
        component = ComponentConfig(
            name="test",
            kind="git",
            path=Path("/fake/path"),
            service="test.service",
            branch="develop",
        )
        with (
            patch("pathlib.Path.exists", return_value=True),
            patch("updater.service.git_get_hash", return_value="oldhash"),
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch(
                "updater.service.git_checkout", return_value=(False, "branch not found")
            ),
            patch(
                "updater.service.git_reset_to_hash", return_value=(True, "")
            ) as mock_reset,
            patch("updater.service.restart_service", return_value=(True, "")),
        ):
            svc = UpdateService(callback=cb)
            result = await svc._run_git_update(component)
        assert result is False
        mock_reset.assert_called()  # hard reset (HEAD) + rollback
        cb.on_rollback.assert_called_once_with("test", True)
        cb.on_component_done.assert_called_once_with("test", False)

    @pytest.mark.asyncio
    async def test_cancelled_mid_update_triggers_rollback(self):
        cb = MagicMock()
        component = ComponentConfig(
            name="test",
            kind="git",
            path=Path("/fake/path"),
            service="test.service",
        )
        with (
            patch("pathlib.Path.exists", return_value=True),
            patch("updater.service.git_get_hash", return_value="oldhash"),
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch("updater.service.git_get_current_branch", return_value="main"),
            # Cancel during staging's hard reset; rollback's reset (2nd call) succeeds.
            patch(
                "updater.service.git_reset_to_hash",
                side_effect=[asyncio.CancelledError(), (True, "")],
            ),
            patch("updater.service.git_pull", return_value=(True, "")),
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
        ):
            svc = UpdateService(callback=cb)
            with pytest.raises(asyncio.CancelledError):
                await svc._run_git_update(component)
        cb.on_error.assert_called_once_with("test", "cancelled")
        cb.on_rollback.assert_called_once_with("test", True)
        cb.on_component_done.assert_called_once_with("test", False)

    @pytest.mark.asyncio
    async def test_state_lock_prevents_corruption_on_concurrent_writes(self, tmp_path):
        """Verify _state_lock prevents concurrent corruption of state file."""

        state_path = tmp_path / "updater_state.json"
        svc = UpdateService.__new__(UpdateService)
        svc._state_path = state_path
        svc._state_lock = asyncio.Lock()
        svc._log = MagicMock()

        # Simulate concurrent tasks writing state
        async def write_state(name: str, prev_hash: str) -> None:
            async with svc._state_lock:
                # Read existing state
                if state_path.exists():
                    current = json.loads(state_path.read_text())
                else:
                    current = {}
                # Modify and write back
                current[name] = {"prev_hash": prev_hash}
                state_path.write_text(json.dumps(current))

        # Run writes concurrently
        await asyncio.gather(
            write_state("klipper", "hash1"),
            write_state("moonraker", "hash2"),
        )

        # Verify both entries are present (not corrupted by race condition)
        state_data = json.loads(state_path.read_text())
        assert state_data["klipper"]["prev_hash"] == "hash1"
        assert state_data["moonraker"]["prev_hash"] == "hash2"


class TestAptUpdate:
    @pytest.mark.asyncio
    async def test_apt_update_no_rollback_on_failure(self):
        cb = MagicMock()
        with patch("updater.service.apt_update", return_value=(False, "network error")):
            svc = UpdateService(callback=cb)
            result = await svc.update_component("system")
        assert result is False
        cb.on_error.assert_called_once_with("system", "network")
        cb.on_rollback.assert_not_called()

    @pytest.mark.asyncio
    async def test_apt_cancelled_emits_error_and_reraises(self):
        cb = MagicMock()
        with patch("updater.service.apt_update", side_effect=asyncio.CancelledError()):
            svc = UpdateService(callback=cb)
            with pytest.raises(asyncio.CancelledError):
                await svc.update_component("system")
        cb.on_error.assert_called_once_with("system", "cancelled")
        cb.on_component_done.assert_called_once_with("system", False)
        cb.on_rollback.assert_not_called()

    @staticmethod
    def _apt_steps(stack: ExitStack, upgrade: tuple[bool, str]) -> MagicMock:
        """Patch every apt step onto one parent mock so call order is visible."""
        steps = MagicMock()
        for name, ret in (
            ("apt_update", (True, "")),
            ("apt_preflight", (True, "")),
            ("_apt_snapshot_packages", (True, "/tmp/snap")),
            ("apt_upgrade", upgrade),
            ("_apt_get_fix_broken", (True, "")),
            ("_apt_restore_packages", (True, "")),
            ("apt_autoremove", (True, "")),
            ("apt_autoclean", (True, "")),
        ):
            mock = stack.enter_context(
                patch(f"updater.service.{name}", AsyncMock(return_value=ret))
            )
            steps.attach_mock(mock, name)
        return steps

    @pytest.mark.asyncio
    async def test_preflight_before_snapshot_and_cleanup_after(self):
        with ExitStack() as stack:
            steps = self._apt_steps(stack, (True, ""))
            assert await UpdateService().update_component("system") is True
        assert [c[0] for c in steps.mock_calls] == [
            "apt_update",
            "apt_preflight",
            "_apt_snapshot_packages",
            "apt_upgrade",
            "apt_autoremove",
            "apt_autoclean",
        ]

    @pytest.mark.parametrize(
        ("err", "repaired"),
        [
            (f"{APT_REFUSED}upgrade would install excluded linux-image-rpi-v8", False),
            (f"{APT_NOT_RUN}download failed: E: Failed to fetch", False),
            ("E: Could not get lock /var/lib/dpkg/lock-frontend", False),
            ("E: Sub-process /usr/bin/dpkg returned an error code (1)", True),
        ],
    )
    @pytest.mark.asyncio
    async def test_repair_only_after_dpkg_ran(self, err, repaired):
        # Nothing was installed on a refusal or failed download: no repair to run.
        with ExitStack() as stack:
            steps = self._apt_steps(stack, (False, err))
            assert await UpdateService().update_component("system") is False
        assert steps._apt_get_fix_broken.await_count == repaired
        assert steps._apt_restore_packages.await_count == repaired

    @pytest.mark.asyncio
    async def test_failed_preflight_stops_before_snapshot(self):
        cb = MagicMock()
        with ExitStack() as stack:
            steps = self._apt_steps(stack, (True, ""))
            steps.apt_preflight.return_value = (False, f"{APT_REFUSED}non-bookworm")
            assert await UpdateService(callback=cb).update_component("system") is False
        cb.on_error.assert_called_once_with("system", "upgrade")
        cb.on_rollback.assert_not_called()
        assert [c[0] for c in steps.mock_calls] == ["apt_update", "apt_preflight"]


class TestUpdateAll:
    """update_all partitions: apt independent, existing git as one atomic batch."""

    def _git(self, tmp_path: Path, name: str, order: int) -> ComponentConfig:
        path = tmp_path / name
        (path / ".git").mkdir(parents=True)
        return ComponentConfig(name=name, kind="git", path=path, order=order)

    @pytest.mark.asyncio
    async def test_existing_git_go_to_one_atomic_batch_in_order(self, tmp_path):
        comps = [
            ComponentConfig(name="system", kind="apt", order=1),
            self._git(tmp_path, "klipper", 2),
            self._git(tmp_path, "BlocksScreen", 99),
        ]
        seen: list[list[str]] = []
        with (
            patch("updater.service.UpdateService._preflight_fetch", return_value=set()),
            patch("updater.service.UpdateService._run_apt_update") as mock_apt,
            patch(
                "updater.service.UpdateService._run_git_batch",
                side_effect=lambda b: seen.append([c.name for c in b]),
            ),
        ):
            svc = UpdateService()
            svc._components = comps
            await svc.update_all()
        mock_apt.assert_called_once()
        assert seen == [["klipper", "BlocksScreen"]]  # one batch, order preserved

    @pytest.mark.asyncio
    async def test_missing_opted_in_goes_to_provision_not_batch(self, tmp_path):
        present = self._git(tmp_path, "klipper", 2)
        missing = ComponentConfig(
            name="newcomp",
            kind="git",
            path=tmp_path / "absent",
            order=5,
            url="https://github.com/x/y",
            install_if_missing=True,
        )
        with (
            patch("updater.service.UpdateService._preflight_fetch", return_value=set()),
            patch("updater.service.UpdateService._run_git_batch") as mock_batch,
            patch(
                "updater.service.UpdateService._provision_component"
            ) as mock_provision,
        ):
            svc = UpdateService()
            svc._components = [present, missing]
            await svc.update_all()
        assert [c.name for c in mock_batch.call_args[0][0]] == ["klipper"]
        assert mock_provision.call_args[0][0].name == "newcomp"

    @pytest.mark.asyncio
    async def test_provision_runs_before_git_batch(self, tmp_path):
        """The batch ends by restarting the UI, so anything installed after it stays unseen."""
        present = self._git(tmp_path, "BlocksScreen", 99)
        missing = ComponentConfig(
            name="Spoolman",
            kind="git",
            path=tmp_path / "absent",
            order=21,
            url="https://github.com/x/y",
            install_if_missing=True,
        )
        seen: list[str] = []
        with (
            patch("updater.service.UpdateService._preflight_fetch", return_value=set()),
            patch(
                "updater.service.UpdateService._run_git_batch",
                side_effect=lambda _b: seen.append("batch"),
            ),
            patch(
                "updater.service.UpdateService._provision_component",
                side_effect=lambda _c, _p: seen.append("provision"),
            ),
        ):
            svc = UpdateService()
            svc._components = [present, missing]
            await svc.update_all()
        assert seen == ["provision", "batch"]

    def _provision_case(self, tmp_path: Path) -> list[ComponentConfig]:
        moonraker = self._git(tmp_path, "moonraker", 3)
        moonraker.service = "moonraker.service"
        ui = self._git(tmp_path, "BlocksScreen", 99)
        ui.service = "BlocksScreen.service"
        hh = ComponentConfig(
            name="Happy-Hare",
            kind="git",
            path=tmp_path / "absent",
            order=4,
            url="https://github.com/x/y",
            install_if_missing=True,
        )
        return [moonraker, ui, hh]

    @pytest.mark.parametrize(
        ("provision_ok", "moonraker_restarted", "warns"),
        [(True, False, True), (True, True, False), (False, False, False)],
    )
    @pytest.mark.parametrize("batch_ok", [True, False])
    @pytest.mark.asyncio
    async def test_provision_defers_batch_restarts_to_the_batch(
        self, tmp_path, batch_ok, provision_ok, moonraker_restarted, warns, caplog
    ):
        """A failed batch restarts nothing more: the UI restart stays last."""
        svc = UpdateService()

        async def batch(_batch):
            if moonraker_restarted:
                svc._restarted_services.add("moonraker.service")
            return batch_ok

        with (
            patch("updater.service.UpdateService._preflight_fetch", return_value=set()),
            patch.object(svc, "_run_git_batch", side_effect=batch),
            patch(
                "updater.service.UpdateService._provision_component",
                return_value=provision_ok,
            ) as mock_provision,
            patch("updater.service.UpdateService._restart_one") as mock_restart,
        ):
            svc._components = self._provision_case(tmp_path)
            await svc.update_all()
        # The fire-and-forget UI restart is never verified, so it is never pending.
        assert mock_provision.call_args[0][1] == "moonraker.service"
        mock_restart.assert_not_called()
        assert ("provision deferred" in caplog.text) is warns

    @pytest.mark.asyncio
    async def test_empty_batch_skips_git(self, tmp_path):
        with (
            patch("updater.service.UpdateService._preflight_fetch", return_value=set()),
            patch("updater.service.UpdateService._run_git_batch") as mock_batch,
        ):
            svc = UpdateService()
            svc._components = [ComponentConfig(name="system", kind="apt", order=1)]
            with patch("updater.service.UpdateService._run_apt_update"):
                await svc.update_all()
        mock_batch.assert_not_called()

    @pytest.mark.asyncio
    async def test_dead_branch_dropped_not_aborting_batch(self, tmp_path):
        # A deleted-upstream branch must be dropped so BlocksScreen still updates.
        dead = self._git(tmp_path, "klipper", 2)
        dead.branch = "wip/deleted"
        good = self._git(tmp_path, "BlocksScreen", 99)
        good.branch = "dev"
        with (
            patch("updater.service.UpdateService._preflight_fetch", return_value=set()),
            patch("updater.service.UpdateService._run_git_batch") as mock_batch,
            patch(
                "updater.service.git_ref_hash",
                side_effect=lambda path, ref: "" if "deleted" in ref else "a" * 40,
            ),
        ):
            svc = UpdateService()
            svc._components = [dead, good]
            await svc.update_all()
        assert [c.name for c in mock_batch.call_args[0][0]] == ["BlocksScreen"]

    @pytest.mark.asyncio
    async def test_dead_current_branch_dropped_when_unconfigured(self, tmp_path):
        # No configured branch + deleted current branch must also be dropped.
        dead = self._git(tmp_path, "klipper", 2)  # branch=None -> uses current
        good = self._git(tmp_path, "BlocksScreen", 99)
        good.branch = "dev"
        with (
            patch("updater.service.UpdateService._preflight_fetch", return_value=set()),
            patch("updater.service.UpdateService._run_git_batch") as mock_batch,
            patch("updater.service.git_get_current_branch", return_value="wip/gone"),
            patch(
                "updater.service.git_ref_hash",
                side_effect=lambda path, ref: "" if "gone" in ref else "a" * 40,
            ),
        ):
            svc = UpdateService()
            svc._components = [dead, good]
            await svc.update_all()
        assert [c.name for c in mock_batch.call_args[0][0]] == ["BlocksScreen"]


class TestAtomicBatch:
    """_run_git_batch: phased stage/deps/hooks/restart; failures drop per component."""

    @pytest.fixture(autouse=True)
    def _mocks(self):
        with (
            patch("updater.service.git_get_hash", return_value="oldhash"),
            patch(
                "updater.service._assert_https_remote", return_value=(True, "https://x")
            ),
            patch("updater.service.git_get_current_branch", return_value="main"),
            patch("updater.service.git_fetch", return_value=(True, "")),
        ):
            yield

    def _git(
        self, tmp_path: Path, name: str, order: int, service: str
    ) -> ComponentConfig:
        path = tmp_path / name
        path.mkdir()
        return ComponentConfig(
            name=name, kind="git", path=path, order=order, service=service
        )

    def _svc(self, tmp_path, cb, n=2, service="klipper.service"):
        comps = [self._git(tmp_path, f"c{i}", 2 + i, service) for i in range(n)]
        svc = UpdateService(callback=cb)
        svc._components = comps
        svc._state_path = tmp_path / "state.json"
        return svc, comps

    @pytest.mark.asyncio
    async def test_shared_service_restarted_once(self, tmp_path):
        cb = MagicMock()
        svc, comps = self._svc(tmp_path, cb, n=3, service="klipper.service")
        with (
            patch(
                "updater.service.UpdateService._stage_component",
                return_value=(True, ""),
            ),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch(
                "updater.service.restart_service", return_value=(True, "")
            ) as mock_rs,
            patch("updater.service.wait_for_service_active", return_value=True),
        ):
            await svc._run_git_batch(comps)
        assert mock_rs.call_count == 1  # one shared service, one restart
        assert cb.on_component_done.call_count == 3
        assert all(c.args[1] is True for c in cb.on_component_done.call_args_list)

    @pytest.mark.asyncio
    async def test_hooks_get_pending_restarts(self, tmp_path):
        svc, comps = self._svc(tmp_path, MagicMock(), n=2, service="moonraker.service")
        with (
            patch(
                "updater.service.UpdateService._stage_component",
                return_value=(True, ""),
            ),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")) as hook,
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
        ):
            await svc._run_git_batch(comps)
        assert hook.call_count == 2
        for hook_call in hook.call_args_list:
            pending = hook_call.kwargs["extra_env"]["BS_UPDATER_PENDING_RESTARTS"]
            assert pending == "moonraker.service"

    @pytest.mark.asyncio
    async def test_dropped_component_leaves_pending_restarts(self, tmp_path):
        """A Happy-Hare hook after a failed Moonraker hook must restart Moonraker itself."""
        comps = [
            self._git(tmp_path, "klipper", 2, "klipper.service"),
            self._git(tmp_path, "moonraker", 3, "moonraker.service"),
            self._git(tmp_path, "Happy-Hare", 4, "klipper.service"),
        ]
        svc = UpdateService(callback=MagicMock())
        svc._components = comps
        svc._state_path = tmp_path / "state.json"
        with (
            patch(
                "updater.service.UpdateService._stage_component",
                return_value=(True, ""),
            ),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.git_reset_to_hash", return_value=(True, "")),
            patch(
                "updater.service.run_hook",
                side_effect=[(True, ""), (False, "boom"), (True, "")],
            ) as hook,
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
            patch.object(UpdateService, "_apply_deferred_restart", new=AsyncMock()),
        ):
            await svc._run_git_batch(comps)
        pending = [
            c.kwargs["extra_env"]["BS_UPDATER_PENDING_RESTARTS"]
            for c in hook.call_args_list
        ]
        assert pending == [
            "klipper.service moonraker.service",
            "klipper.service moonraker.service",
            "klipper.service",
        ]

    @pytest.mark.asyncio
    async def test_inflight_marker_written_then_cleared_on_success(self, tmp_path):
        cb = MagicMock()
        svc, comps = self._svc(tmp_path, cb, n=1)
        svc._inflight_path = tmp_path / "inflight.json"
        with (
            patch(
                "updater.service.UpdateService._stage_component",
                return_value=(True, ""),
            ),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
            patch.object(UpdateService, "_apply_deferred_restart", new=AsyncMock()),
            patch.object(svc, "_write_inflight", wraps=svc._write_inflight) as spy,
        ):
            await svc._run_git_batch(comps)
        spy.assert_called_once()  # marker written before staging
        assert not svc._inflight_path.exists()  # cleared on commit

    @pytest.mark.asyncio
    async def test_inflight_marker_cleared_on_partial_failure(self, tmp_path):
        # One component fails and reverts cleanly; the survivor commits: no marker left.
        cb = MagicMock()
        svc, comps = self._svc(tmp_path, cb, n=2)
        svc._inflight_path = tmp_path / "inflight.json"
        with (
            patch(
                "updater.service.UpdateService._stage_component",
                side_effect=[(True, ""), (False, "conflict")],
            ),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.git_reset_to_hash", return_value=(True, "")),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
            patch.object(UpdateService, "_apply_deferred_restart", new=AsyncMock()),
        ):
            await svc._run_git_batch(comps)
        assert not svc._inflight_path.exists()  # settled: nothing pending

    @pytest.mark.asyncio
    async def test_inflight_marker_kept_when_abort_revert_fails(self, tmp_path):
        """A failed revert keeps the marker so boot reconcile retries it."""
        cb = MagicMock()
        svc, comps = self._svc(tmp_path, cb, n=2)
        svc._inflight_path = tmp_path / "inflight.json"
        with (
            patch(
                "updater.service.UpdateService._stage_component",
                side_effect=[(True, ""), (False, "conflict")],
            ),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.git_reset_to_hash", return_value=(False, "boom")),
            patch("updater.service.restart_service", return_value=(False, "failed")),
        ):
            await svc._run_git_batch(comps)
        assert svc._inflight_path.exists()
        assert cb.on_component_done.call_count == 2

    @pytest.mark.asyncio
    async def test_abort_completes_when_revert_raises(self, tmp_path):
        """A raising revert must not skip the marker decision or the error reports."""
        cb = MagicMock()
        svc, comps = self._svc(tmp_path, cb, n=2)
        svc._inflight_path = tmp_path / "inflight.json"
        with (
            patch(
                "updater.service.UpdateService._stage_component",
                side_effect=[(True, ""), (False, "conflict")],
            ),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.git_reset_to_hash", side_effect=OSError("disk")),
            patch("updater.service.restart_service", return_value=(False, "failed")),
        ):
            await svc._run_git_batch(comps)
        assert svc._inflight_path.exists()
        assert cb.on_component_done.call_count == 2
        assert all(c.args[1] is False for c in cb.on_component_done.call_args_list)

    @pytest.mark.asyncio
    async def test_restart_ui_component_also_restarts_ui(self, tmp_path):
        """A klipper/RF50-style restart_ui component refreshes BlocksScreen too."""
        cb = MagicMock()
        comp = self._git(tmp_path, "klipper", 2, "klipper.service")
        comp.restart_ui = True
        svc = UpdateService(callback=cb)
        svc._components = [comp]
        svc._state_path = tmp_path / "state.json"
        with (
            patch(
                "updater.service.UpdateService._stage_component",
                return_value=(True, ""),
            ),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
            patch(
                "updater.service.restart_service_noblock", new=AsyncMock()
            ) as mock_nb,
            patch.object(UpdateService, "_apply_deferred_restart", new=AsyncMock()),
        ):
            await svc._run_git_batch([comp])
        mock_nb.assert_awaited_once_with("BlocksScreen.service")

    @pytest.mark.asyncio
    async def test_restart_klipper_component_also_restarts_klipper(self, tmp_path):
        """A non-klipper component with restart_klipper bounces klipper.service."""
        cb = MagicMock()
        comp = self._git(tmp_path, "cfg", 2, "crowsnest.service")
        comp.restart_klipper = True
        svc = UpdateService(callback=cb)
        svc._components = [comp]
        svc._state_path = tmp_path / "state.json"
        with (
            patch(
                "updater.service.UpdateService._stage_component",
                return_value=(True, ""),
            ),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch(
                "updater.service.restart_service", return_value=(True, "")
            ) as mock_rs,
            patch("updater.service.wait_for_service_active", return_value=True),
            patch.object(UpdateService, "_apply_deferred_restart", new=AsyncMock()),
        ):
            await svc._run_git_batch([comp])
        restarted = {c.args[0] for c in mock_rs.call_args_list}
        assert restarted == {"crowsnest.service", "klipper.service"}

    @pytest.mark.asyncio
    async def test_restart_klipper_not_duplicated_when_service_is_klipper(
        self, tmp_path
    ):
        """restart_klipper on a klipper.service component doesn't double-restart."""
        cb = MagicMock()
        comp = self._git(tmp_path, "klipper", 2, "klipper.service")
        comp.restart_klipper = True
        svc = UpdateService(callback=cb)
        svc._components = [comp]
        svc._state_path = tmp_path / "state.json"
        with (
            patch(
                "updater.service.UpdateService._stage_component",
                return_value=(True, ""),
            ),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch(
                "updater.service.restart_service", return_value=(True, "")
            ) as mock_rs,
            patch("updater.service.wait_for_service_active", return_value=True),
            patch.object(UpdateService, "_apply_deferred_restart", new=AsyncMock()),
        ):
            await svc._run_git_batch([comp])
        assert mock_rs.call_count == 1  # klipper restarted once, not twice

    @pytest.mark.asyncio
    async def test_restart_klipper_uses_configured_klipper_service(self, tmp_path):
        """restart_klipper follows the klipper component's service, not a hardcode."""
        cb = MagicMock()
        klip = self._git(tmp_path, "klipper", 2, "klipper-custom.service")
        cfg = self._git(tmp_path, "cfg", 3, "crowsnest.service")
        cfg.restart_klipper = True
        svc = UpdateService(callback=cb)
        svc._components = [klip, cfg]
        svc._state_path = tmp_path / "state.json"
        with (
            patch(
                "updater.service.UpdateService._stage_component",
                return_value=(True, ""),
            ),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch(
                "updater.service.restart_service", return_value=(True, "")
            ) as mock_rs,
            patch("updater.service.wait_for_service_active", return_value=True),
            patch.object(UpdateService, "_apply_deferred_restart", new=AsyncMock()),
        ):
            await svc._run_git_batch(
                [cfg]
            )  # only cfg in batch; klipper just configures
        restarted = {c.args[0] for c in mock_rs.call_args_list}
        assert restarted == {"crowsnest.service", "klipper-custom.service"}

    @pytest.mark.asyncio
    async def test_restart_klipper_batch_abort_rerestarts_bounced(self, tmp_path):
        """A failed klipper restart aborts and re-restarts already-bounced services."""
        cb = MagicMock()
        comp = self._git(tmp_path, "cfg", 2, "crowsnest.service")
        comp.restart_klipper = True
        svc = UpdateService(callback=cb)
        svc._components = [comp]
        svc._state_path = tmp_path / "state.json"

        def _rs(service, *a, **k):
            return (False, "boom") if service == "klipper.service" else (True, "")

        with (
            patch(
                "updater.service.UpdateService._stage_component",
                return_value=(True, ""),
            ),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.restart_service", side_effect=_rs) as mock_rs,
            patch("updater.service.wait_for_service_active", return_value=True),
            patch("updater.service.git_reset_to_hash", return_value=(True, "")),
            patch.object(UpdateService, "_apply_deferred_restart", new=AsyncMock()),
        ):
            await svc._run_git_batch([comp])
        calls = [c.args[0] for c in mock_rs.call_args_list]
        assert calls.count("crowsnest.service") >= 2  # phase + abort re-restart
        assert "klipper.service" in calls
        cb.on_component_done.assert_called_once_with("cfg", False)

    @pytest.mark.asyncio
    async def test_restart_klipper_single_update_path(self, tmp_path):
        """restart_klipper on a single-component update bounces klipper too."""
        cb = MagicMock()
        comp = self._git(tmp_path, "cfg", 2, "crowsnest.service")
        comp.restart_klipper = True
        svc = UpdateService(callback=cb)
        svc._components = [comp]
        svc._state_path = tmp_path / "state.json"
        svc._inflight_path = tmp_path / "inflight.json"
        svc._history_path = tmp_path / "history.jsonl"
        with (
            patch("updater.service.is_git_repo", return_value=True),
            patch("updater.service.git_get_hash", return_value="a" * 40),
            patch(
                "updater.service._assert_https_remote",
                return_value=(True, "https://github.com/x/y"),
            ),
            patch(
                "updater.service.UpdateService._stage_component",
                return_value=(True, ""),
            ),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch(
                "updater.service.restart_service", return_value=(True, "")
            ) as mock_rs,
            patch("updater.service.wait_for_service_active", return_value=True),
            patch.object(UpdateService, "_apply_deferred_restart", new=AsyncMock()),
        ):
            result = await svc._run_git_update(comp)
        assert result is True
        restarted = {c.args[0] for c in mock_rs.call_args_list}
        assert restarted == {"crowsnest.service", "klipper.service"}

    @pytest.mark.asyncio
    async def test_restart_klipper_failure_rerestarts_klipper_after_revert(
        self, tmp_path
    ):
        """_rollback bounces only component.service; klipper must reload the old code too."""
        comp = self._git(tmp_path, "cfg", 2, "crowsnest.service")
        comp.restart_klipper = True
        svc = UpdateService(callback=MagicMock())
        svc._components = [comp]
        svc._state_path = tmp_path / "state.json"
        svc._inflight_path = tmp_path / "inflight.json"
        svc._history_path = tmp_path / "history.jsonl"
        with (
            patch("updater.service.is_git_repo", return_value=True),
            patch("updater.service.git_get_hash", return_value="a" * 40),
            patch(
                "updater.service._assert_https_remote",
                return_value=(True, "https://github.com/x/y"),
            ),
            patch(
                "updater.service.UpdateService._stage_component",
                return_value=(True, ""),
            ),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch.object(
                UpdateService,
                "_restart_one",
                new=AsyncMock(side_effect=lambda s, *_: s != "klipper.service"),
            ),
            patch.object(UpdateService, "_rollback", new=AsyncMock()) as mock_rb,
            patch.object(UpdateService, "_apply_deferred_restart", new=AsyncMock()),
        ):
            result = await svc._run_git_update(comp)
        assert result is False
        mock_rb.assert_awaited_once_with(
            comp, "a" * 40, "restart", ("klipper.service",)
        )

    @pytest.mark.asyncio
    async def test_rollback_reports_failure_when_extra_restart_fails(self, tmp_path):
        """A klipper left down after the revert must not be reported as rolled back."""
        comp = self._git(tmp_path, "cfg", 2, "crowsnest.service")
        cb = MagicMock()
        svc = UpdateService(callback=cb)
        svc._inflight_path = tmp_path / "inflight.json"
        svc._history_path = tmp_path / "history.jsonl"
        with (
            patch.object(UpdateService, "_safe_revert", AsyncMock(return_value=True)),
            patch.object(
                UpdateService,
                "_safe_restart",
                AsyncMock(side_effect=lambda s, *_: s != "klipper.service"),
            ) as mock_safe,
        ):
            await svc._rollback(comp, "a" * 40, "restart", ("klipper.service",))
        assert [c.args[0] for c in mock_safe.await_args_list] == [
            "crowsnest.service",
            "klipper.service",
        ]
        cb.on_rollback.assert_called_once_with("cfg", False)

    @pytest.mark.asyncio
    async def test_cancel_after_commit_does_not_revert(self, tmp_path):
        """A self-restart SIGTERM (CancelledError) post-success must not revert."""
        cb = MagicMock()
        svc, comps = self._svc(tmp_path, cb, n=1)
        with (
            patch(
                "updater.service.UpdateService._stage_component",
                return_value=(True, ""),
            ),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
            patch(
                "updater.service.UpdateService._apply_deferred_restart",
                new=AsyncMock(side_effect=asyncio.CancelledError),
            ),
            patch("updater.service.git_reset_to_hash", return_value=(True, "")) as mr,
        ):
            with pytest.raises(asyncio.CancelledError):
                await svc._run_git_batch(comps)
        mr.assert_not_called()  # committed: no revert
        assert all(c.args[1] is True for c in cb.on_component_done.call_args_list)

    @pytest.mark.asyncio
    async def test_committed_flag_spans_finalize_only(self, tmp_path):
        cb = MagicMock()
        svc, comps = self._svc(tmp_path, cb, n=1)
        seen: list[bool] = []
        with (
            patch(
                "updater.service.UpdateService._stage_component",
                return_value=(True, ""),
            ),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
            patch(
                "updater.service.UpdateService._apply_deferred_restart",
                new=AsyncMock(side_effect=lambda: seen.append(svc.update_committed)),
            ),
        ):
            assert await svc._run_git_batch(comps) is True
        assert seen == [True]
        assert svc.update_committed is False
        assert [c.args for c in cb.on_committed.call_args_list] == [(True,), (False,)]

    @pytest.mark.asyncio
    async def test_stage_failure_drops_only_failed_component(self, tmp_path):
        # c1 fails staging: it is reverted and dropped; c0 continues and commits.
        cb = MagicMock()
        svc, comps = self._svc(tmp_path, cb, n=2)
        with (
            patch(
                "updater.service.UpdateService._stage_component",
                side_effect=[(True, ""), (False, "conflict")],
            ),
            patch(
                "updater.service.git_reset_to_hash", return_value=(True, "")
            ) as mock_reset,
            patch("updater.service.run_hook", return_value=(True, "")),
            patch(
                "updater.service.restart_service", return_value=(True, "")
            ) as mock_rs,
            patch("updater.service.wait_for_service_active", return_value=True),
            patch.object(UpdateService, "_apply_deferred_restart", new=AsyncMock()),
        ):
            result = await svc._run_git_batch(comps)
        assert result is False  # a drop is still a reported failure
        mock_reset.assert_called_once()  # only the failed repo is reverted
        mock_rs.assert_called_once()  # the survivor's service still restarts
        cb.on_rollback.assert_called_once_with("c1", True)
        done = {c.args[0]: c.args[1] for c in cb.on_component_done.call_args_list}
        assert done == {"c0": True, "c1": False}

    @pytest.mark.asyncio
    async def test_failed_revert_keeps_component_in_inflight_marker(self, tmp_path):
        """A failed revert reports rollback False and stays marked for boot retry."""
        cb = MagicMock()
        svc, comps = self._svc(tmp_path, cb, n=2)
        svc._inflight_path = tmp_path / "inflight.json"
        with (
            patch(
                "updater.service.UpdateService._stage_component",
                side_effect=[(True, ""), (False, "conflict")],
            ),
            patch(
                "updater.service.git_reset_to_hash",
                return_value=(False, "disk full"),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
            patch.object(UpdateService, "_apply_deferred_restart", new=AsyncMock()),
        ):
            await svc._run_git_batch(comps)
        cb.on_rollback.assert_called_once_with("c1", False)
        marker = json.loads(svc._inflight_path.read_text())
        assert set(marker) == {"c1"}  # survivor c0 must not be boot-reverted

    @pytest.mark.asyncio
    async def test_deps_failure_drops_only_failed_component(self, tmp_path):
        cb = MagicMock()
        svc, comps = self._svc(tmp_path, cb, n=2)
        with (
            patch(
                "updater.service.UpdateService._stage_component",
                return_value=(True, ""),
            ),
            patch("updater.service.git_reset_to_hash", return_value=(True, "")) as mr,
            patch(
                "updater.service.UpdateService._install_dependencies",
                side_effect=[(True, ""), (False, "pip boom")],
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch(
                "updater.service.restart_service", return_value=(True, "")
            ) as mock_rs,
            patch("updater.service.wait_for_service_active", return_value=True),
            patch.object(UpdateService, "_apply_deferred_restart", new=AsyncMock()),
        ):
            result = await svc._run_git_batch(comps)
        assert result is False
        mr.assert_called_once()  # only c1 reverted
        mock_rs.assert_called_once()  # c0 still restarted
        assert cb.on_error.call_args[0] == ("c1", "deps")
        done = {c.args[0]: c.args[1] for c in cb.on_component_done.call_args_list}
        assert done == {"c0": True, "c1": False}

    @pytest.mark.asyncio
    async def test_restart_failure_drops_service_members_and_recovers_it(
        self, tmp_path
    ):
        # Two distinct services: svc-a restarts OK and commits; svc-b fails, its
        # component reverts and svc-b is re-restarted onto the old code.
        cb = MagicMock()
        c0 = self._git(tmp_path, "c0", 2, "svc-a.service")
        c1 = self._git(tmp_path, "c1", 3, "svc-b.service")
        svc = UpdateService(callback=cb)
        svc._components = [c0, c1]
        svc._state_path = tmp_path / "state.json"
        restart_calls: list[str] = []

        async def fake_restart(name):
            restart_calls.append(name)
            return (name != "svc-b.service", "")

        with (
            patch(
                "updater.service.UpdateService._stage_component",
                return_value=(True, ""),
            ),
            patch("updater.service.git_reset_to_hash", return_value=(True, "")) as mr,
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.restart_service", side_effect=fake_restart),
            patch("updater.service.wait_for_service_active", return_value=True),
            patch.object(UpdateService, "_apply_deferred_restart", new=AsyncMock()),
        ):
            result = await svc._run_git_batch([c0, c1])
        assert result is False
        mr.assert_called_once()  # only c1 reverted; c0's update stands
        # svc-a ok; svc-b fails then is re-restarted once onto the old code.
        assert restart_calls == [
            "svc-a.service",
            "svc-b.service",
            "svc-b.service",
        ]
        assert cb.on_error.call_args[0] == ("c1", "restart")
        done = {c.args[0]: c.args[1] for c in cb.on_component_done.call_args_list}
        assert done == {"c0": True, "c1": False}

    @pytest.mark.asyncio
    async def test_restart_of_uninstalled_unit_does_not_abort(
        self, tmp_path, units_installed
    ):
        # A component cloned before its unit was set up (install-updater still
        # pending) must not revert every other component in the batch.
        cb = MagicMock()
        svc, comps = self._svc(tmp_path, cb, n=2, service="device-discoveryd.service")
        units_installed.return_value = True
        with (
            patch(
                "updater.service.UpdateService._stage_component",
                return_value=(True, ""),
            ),
            patch("updater.service.git_reset_to_hash") as mr,
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.restart_service", return_value=(False, "no unit")),
            patch("updater.service.wait_for_service_active") as mock_wait,
            patch.object(UpdateService, "_apply_deferred_restart", new=AsyncMock()),
        ):
            await svc._run_git_batch(comps)
        mr.assert_not_called()
        mock_wait.assert_not_called()
        assert all(c.args[1] is True for c in cb.on_component_done.call_args_list)
        cb.on_error.assert_not_called()

    @pytest.mark.asyncio
    async def test_cancel_mid_batch_reverts_staged(self, tmp_path):
        cb = MagicMock()
        svc, comps = self._svc(tmp_path, cb, n=2)
        with (
            patch(
                "updater.service.UpdateService._stage_component",
                side_effect=[(True, ""), asyncio.CancelledError()],
            ),
            patch(
                "updater.service.git_reset_to_hash", return_value=(True, "")
            ) as mock_reset,
            pytest.raises(asyncio.CancelledError),
        ):
            await svc._run_git_batch(comps)
        # Both touched repos reverted by the shielded abort before re-raise.
        assert mock_reset.call_count == 2
        assert cb.on_error.call_args[0][1] == "cancelled"

    @pytest.mark.asyncio
    async def test_cancel_reverts_only_touched_repos(self, tmp_path):
        """Revert scope is the staged prefix: an untouched repo must be left alone."""
        cb = MagicMock()
        svc, comps = self._svc(tmp_path, cb, n=3)
        with (
            patch(
                "updater.service.UpdateService._stage_component",
                side_effect=[(True, ""), asyncio.CancelledError()],
            ),
            patch(
                "updater.service.git_reset_to_hash", return_value=(True, "")
            ) as mock_reset,
            pytest.raises(asyncio.CancelledError),
        ):
            await svc._run_git_batch(comps)
        assert [c.args[0] for c in mock_reset.call_args_list] == [
            comps[0].path,
            comps[1].path,
        ]

    @pytest.mark.asyncio
    async def test_abort_skips_already_dropped_repo(self, tmp_path):
        """A repo dropped at stage is reported once, not again by a later abort."""
        cb = MagicMock()
        svc, comps = self._svc(tmp_path, cb, n=2)
        with (
            patch(
                "updater.service.UpdateService._stage_component",
                side_effect=[(False, "conflict"), (True, "")],
            ),
            patch(
                "updater.service.UpdateService._install_dependencies",
                side_effect=RuntimeError("boom"),
            ),
            patch(
                "updater.service.git_reset_to_hash", return_value=(True, "")
            ) as mock_reset,
        ):
            assert await svc._run_git_batch(comps) is False
        done = [c.args for c in cb.on_component_done.call_args_list]
        assert done == [("c0", False), ("c1", False)]
        assert [c.args[0] for c in mock_reset.call_args_list] == [
            comps[0].path,
            comps[1].path,
        ]

    @pytest.mark.asyncio
    async def test_prev_hash_empty_aborts_before_any_change(self, tmp_path):
        cb = MagicMock()
        svc, comps = self._svc(tmp_path, cb, n=2)
        with (
            patch("updater.service.git_get_hash", return_value=""),
            patch("updater.service.git_reset_to_hash") as mock_reset,
        ):
            await svc._run_git_batch(comps)
        mock_reset.assert_not_called()
        assert cb.on_error.call_args[0][1] == "prev_hash empty"

    @pytest.mark.asyncio
    async def test_ui_service_restarted_fire_and_forget(self, tmp_path):
        # BlocksScreen.service (the UI hosting the updater) must be restarted
        # non-blocking and NOT verified, so a self-update cannot abort the batch.
        cb = MagicMock()
        comp = self._git(tmp_path, "BlocksScreen", 99, "BlocksScreen.service")
        svc = UpdateService(callback=cb)
        svc._components = [comp]
        svc._state_path = tmp_path / "state.json"
        with (
            patch(
                "updater.service.UpdateService._stage_component",
                return_value=(True, ""),
            ),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.restart_service") as mock_restart,
            patch("updater.service.wait_for_service_active") as mock_wait,
            patch(
                "updater.service.restart_service_noblock", return_value=(True, "")
            ) as mock_noblock,
        ):
            await svc._run_git_batch([comp])
        mock_restart.assert_not_called()  # no verified restart of the UI
        mock_wait.assert_not_called()  # never waits on the UI
        mock_noblock.assert_called_once_with("BlocksScreen.service")
        # Success recorded before the fire-and-forget restart.
        cb.on_component_done.assert_called_once_with("BlocksScreen", True)


class TestRecover:
    @pytest.mark.asyncio
    async def test_soft_resets_without_restart(self):
        cb = MagicMock()
        state = {"klipper": {"prev_hash": "abc1234", "status": "in_progress"}}
        with (
            patch(
                "updater.service.git_reset_to_hash", return_value=(True, "")
            ) as mock_reset,
            patch("updater.service.restart_service") as mock_restart,
            patch.object(UpdateService, "_read_state", return_value=state),
        ):
            svc = UpdateService(callback=cb)
            result = await svc.recover("klipper", hard=False)
        assert result is True
        mock_reset.assert_called_once()
        mock_restart.assert_not_called()
        cb.on_recover.assert_called_once_with("klipper", True)

    @pytest.mark.asyncio
    async def test_hard_resets_and_restarts_service(self):
        cb = MagicMock()
        state = {"klipper": {"prev_hash": "abc1234", "status": "in_progress"}}
        with (
            patch(
                "updater.service.git_reset_to_hash", return_value=(True, "")
            ) as mock_reset,
            patch(
                "updater.service.restart_service", return_value=(True, "")
            ) as mock_restart,
            patch("updater.service.wait_for_service_active", return_value=True),
            patch.object(UpdateService, "_read_state", return_value=state),
        ):
            svc = UpdateService(callback=cb)
            result = await svc.recover("klipper", hard=True)
        assert result is True
        mock_reset.assert_called_once()
        mock_restart.assert_called_once()
        cb.on_recover.assert_called_once_with("klipper", True)

    @pytest.mark.asyncio
    async def test_hard_recover_fails_if_service_not_active(self):
        # restart_service can report success via its kill-fallback without the
        # unit coming back; recover must confirm it is active and fail otherwise.
        cb = MagicMock()
        state = {"klipper": {"prev_hash": "abc1234"}}
        with (
            patch("updater.service.git_reset_to_hash", return_value=(True, "")),
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=False),
            patch.object(UpdateService, "_read_state", return_value=state),
        ):
            svc = UpdateService(callback=cb)
            result = await svc.recover("klipper", hard=True)
        assert result is False
        cb.on_recover.assert_called_once_with("klipper", False)

    @pytest.mark.asyncio
    async def test_emits_on_recover(self):
        cb = MagicMock()
        state = {}
        with (
            patch(
                "updater.service.git_reset_to_hash", return_value=(True, "")
            ) as mock_reset,
            patch("updater.service.restart_service") as mock_restart,
            patch.object(UpdateService, "_read_state", return_value=state),
        ):
            svc = UpdateService(callback=cb)
            result = await svc.recover("klipper", hard=False)
        assert result is False
        mock_reset.assert_not_called()
        mock_restart.assert_not_called()
        cb.on_recover.assert_called_once_with("klipper", False)

    @pytest.mark.asyncio
    async def test_recover_rejects_invalid_hash_format(self):
        cb = MagicMock()
        state = {"klipper": {"prev_hash": "not_a_valid_hash", "status": "in_progress"}}
        with (
            patch(
                "updater.service.git_reset_to_hash", return_value=(True, "")
            ) as mock_reset,
            patch("updater.service.restart_service") as mock_restart,
            patch.object(UpdateService, "_read_state", return_value=state),
        ):
            svc = UpdateService(callback=cb)
            result = await svc.recover("klipper", hard=False)
        assert result is False
        mock_reset.assert_not_called()
        mock_restart.assert_not_called()
        cb.on_recover.assert_called_once_with("klipper", False)


class TestHasComponent:
    def test_has_component_returns_true_for_known_component(self):
        svc = UpdateService()
        # klipper and system are default components from load_components()
        assert svc.has_component("klipper") is True

    def test_has_component_returns_false_for_unknown_component(self):
        svc = UpdateService()
        assert svc.has_component("unknown_component") is False


class TestInstallDependencies:
    @pytest.mark.asyncio
    async def test_skips_install_when_system_pip_fallback(self, tmp_path):
        """When no component venv exists, skip pip install to avoid PEP-668 failure."""
        comp_path = tmp_path / "klippain_shaketune"
        comp_path.mkdir()
        (comp_path / "requirements.txt").write_text("numpy\n")
        component = ComponentConfig(
            name="Klippain-ShakeTune", kind="git", path=comp_path
        )
        svc = UpdateService()
        with (
            patch(
                "updater.service._resolve_component_pip",
                return_value="/usr/bin/pip3",
            ),
            patch("updater.service._run") as mock_run,
        ):
            ok, msg = await svc._install_dependencies(component)
        assert ok is True
        assert "externally" in msg or "no venv" in msg
        mock_run.assert_not_called()

    @pytest.mark.asyncio
    async def test_runs_pip_when_component_venv_found(self, tmp_path):
        """Component venv pip: best-effort pip self-upgrade, then reqs install."""
        comp_path = tmp_path / "mycomp"
        comp_path.mkdir()
        (comp_path / "requirements.txt").write_text("requests\n")
        component = ComponentConfig(name="mycomp", kind="git", path=comp_path)
        venv_pip = str(tmp_path / "mycomp-env" / "bin" / "pip")
        svc = UpdateService()
        with (
            patch(
                "updater.service._resolve_component_pip",
                return_value=venv_pip,
            ),
            patch("updater.service._run", return_value=(True, "")) as mock_run,
        ):
            ok, _ = await svc._install_dependencies(component)
        assert ok is True
        assert mock_run.call_count == 2
        upgrade_cmd = mock_run.call_args_list[0][0][0]
        assert upgrade_cmd == [venv_pip, "install", "--upgrade", "pip", "--quiet"]
        install_cmd = mock_run.call_args_list[1][0][0]
        assert install_cmd[0] == venv_pip
        assert "-r" in install_cmd

    @pytest.mark.parametrize(
        ("failure", "retried"),
        [("ERROR: THESE PACKAGES DO NOT MATCH THE HASHES", True), ("timed out", False)],
    )
    @pytest.mark.asyncio
    async def test_retries_without_cache_unless_timed_out(
        self, tmp_path, failure, retried
    ):
        # A power cut can leave a truncated wheel in the pip cache.
        (tmp_path / "requirements.txt").write_text("requests\n")
        component = ComponentConfig(name="mycomp", kind="git", path=tmp_path)
        run = AsyncMock(side_effect=[(True, ""), (False, failure), (True, "")])
        with (
            patch(
                "updater.service._resolve_component_pip",
                return_value=str(tmp_path / "env" / "bin" / "pip"),
            ),
            patch("updater.service._run", run),
        ):
            ok, _ = await UpdateService()._install_dependencies(component)
        assert ok is retried
        assert ("--no-cache-dir" in run.call_args.args[0]) is retried


class TestCorruptionDuringUpdate:
    """The single Update button heals a corrupt repo via the fetch-failure path."""

    @staticmethod
    def _patches(corrupt: bool, repair_result, *, extra=None):

        ctx = [
            patch("pathlib.Path.exists", return_value=True),
            patch(
                "updater.service.git_get_hash",
                new_callable=AsyncMock,
                return_value="abc1234",
            ),
            patch(
                "updater.service._assert_https_remote",
                new_callable=AsyncMock,
                return_value=(True, "https://x"),
            ),
            patch(
                "updater.service.git_fetch",
                new_callable=AsyncMock,
                return_value=(False, "fatal: loose object is corrupt"),
            ),
            patch(
                "updater.service.git_has_corruption",
                new_callable=AsyncMock,
                return_value=corrupt,
            ),
            patch(
                "updater.service.git_repair",
                new_callable=AsyncMock,
                return_value=repair_result,
            ),
            # Halt/short-circuit the post-fetch steps so the tests stay focused on
            # the corruption branch; also used by _rollback's reset.
            patch(
                "updater.service.git_reset_to_hash",
                new_callable=AsyncMock,
                return_value=(False, "reset"),
            ),
            patch(
                "updater.service.git_get_current_branch",
                new_callable=AsyncMock,
                return_value="main",
            ),
        ]
        ctx.extend(extra or [])
        return ctx

    @pytest.mark.asyncio
    async def test_repairs_corrupt_repo_then_continues(self):

        cb = MagicMock()
        comp = ComponentConfig(name="RF50-Klipper", kind="git", path=Path("/x"))
        with ExitStack() as stack:
            mocks = [
                stack.enter_context(p) for p in self._patches(True, (True, "repaired"))
            ]
            svc = UpdateService(callback=cb)
            svc._components = [comp]
            await svc._run_git_update(comp)
        repair_mock = mocks[5]
        repair_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_rollback_when_repair_fails(self):

        cb = MagicMock()
        comp = ComponentConfig(name="RF50-Klipper", kind="git", path=Path("/x"))
        with ExitStack() as stack:
            for p in self._patches(True, (False, "still corrupt after fetch")):
                stack.enter_context(p)
            svc = UpdateService(callback=cb)
            svc._components = [comp]
            ok = await svc._run_git_update(comp)
        assert ok is False
        assert cb.on_error.call_args[0][1] == "corrupt"


class TestProvisionMissingComponent:
    """install_if_missing: clone + deps + hook + restart, rm -rf on failure."""

    def _comp(
        self,
        tmp_path: Path,
        *,
        service: str | None = None,
        health_url: str | None = None,
    ) -> ComponentConfig:
        return ComponentConfig(
            name="newcomp",
            kind="git",
            path=tmp_path / "newcomp",
            branch="main",
            service=service,
            url="https://github.com/test/newcomp",
            install_if_missing=True,
            health_url=health_url,
        )

    @pytest.mark.asyncio
    async def test_missing_opted_in_routes_to_provision(self, tmp_path):
        comp = self._comp(tmp_path)
        cb = MagicMock()
        with (
            patch("updater.service.git_clone", return_value=(True, "")) as mock_clone,
            patch("updater.service.git_get_hash", return_value="newhash"),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")) as mock_hook,
        ):
            svc = UpdateService(callback=cb)
            svc._components = [comp]
            ok = await svc.update_component("newcomp")
        assert ok is True
        mock_clone.assert_called_once_with(
            "https://github.com/test/newcomp", comp.path, "main"
        )
        # prev_hash must be the empty-tree SHA, not "", so a diff-based hook
        # installs the service instead of no-op'ing on an empty prev_hash.
        from updater.service import _GIT_EMPTY_TREE

        assert mock_hook.call_args[0][3] == _GIT_EMPTY_TREE
        assert mock_hook.call_args.kwargs["extra_env"] == {
            "BS_UPDATER_PENDING_RESTARTS": ""
        }
        cb.on_component_done.assert_called_once_with("newcomp", True)

    @pytest.mark.asyncio
    async def test_missing_without_opt_in_reports_path_not_found(self, tmp_path):
        comp = self._comp(tmp_path)
        comp.install_if_missing = False
        cb = MagicMock()
        with patch("updater.service.git_clone") as mock_clone:
            svc = UpdateService(callback=cb)
            svc._components = [comp]
            ok = await svc.update_component("newcomp")
        assert ok is False
        mock_clone.assert_not_called()
        assert cb.on_error.call_args[0][1] == "path not found"

    @pytest.mark.asyncio
    async def test_clone_failure_removes_partial_and_reports(self, tmp_path):
        comp = self._comp(tmp_path)
        cb = MagicMock()
        with (
            patch("updater.service.git_clone", return_value=(False, "boom")),
            patch("updater.service.shutil.rmtree") as mock_rmtree,
        ):
            svc = UpdateService(callback=cb)
            svc._components = [comp]
            ok = await svc.update_component("newcomp")
        assert ok is False
        mock_rmtree.assert_called_once()
        assert cb.on_error.call_args[0][1] == "clone"

    @pytest.mark.asyncio
    async def test_deps_failure_removes_clone(self, tmp_path):
        comp = self._comp(tmp_path)
        cb = MagicMock()
        with (
            patch("updater.service.git_clone", return_value=(True, "")),
            patch("updater.service.git_get_hash", return_value="newhash"),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(False, "pip exploded"),
            ),
            patch("updater.service.shutil.rmtree") as mock_rmtree,
        ):
            svc = UpdateService(callback=cb)
            svc._components = [comp]
            ok = await svc.update_component("newcomp")
        assert ok is False
        mock_rmtree.assert_called_once()
        assert cb.on_error.call_args[0][1] == "deps"

    @pytest.mark.asyncio
    async def test_provision_waits_for_service_active(self, tmp_path):
        comp = self._comp(tmp_path, service="newcomp.service")
        cb = MagicMock()
        with (
            patch("updater.service.git_clone", return_value=(True, "")),
            patch("updater.service.git_get_hash", return_value="newhash"),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.is_service_active", return_value=False),
            patch("updater.service.restart_service", return_value=(True, "")),
            patch(
                "updater.service.wait_for_service_active", return_value=False
            ) as mock_wait,
            patch(
                "updater.service.disable_service", return_value=(True, "")
            ) as mock_stop,
            patch("updater.service.shutil.rmtree") as mock_rmtree,
        ):
            svc = UpdateService(callback=cb)
            svc._components = [comp]
            ok = await svc.update_component("newcomp")
        assert ok is False
        mock_wait.assert_called_once()
        mock_stop.assert_called_once_with("newcomp.service")
        mock_rmtree.assert_called_once()
        assert cb.on_error.call_args[0][1] == "restart"

    @pytest.mark.asyncio
    async def test_provision_fails_when_health_check_fails(self, tmp_path):
        comp = self._comp(
            tmp_path,
            service="newcomp.service",
            health_url="http://127.0.0.1:7912/health",
        )
        cb = MagicMock()
        with (
            patch("updater.service.git_clone", return_value=(True, "")),
            patch("updater.service.git_get_hash", return_value="newhash"),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.is_service_active", return_value=False),
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
            patch(
                "updater.service.wait_for_http_ready", return_value=False
            ) as mock_health,
            patch(
                "updater.service.disable_service", return_value=(True, "")
            ) as mock_stop,
            patch("updater.service.shutil.rmtree") as mock_rmtree,
        ):
            svc = UpdateService(callback=cb)
            svc._components = [comp]
            ok = await svc.update_component("newcomp")
        assert ok is False
        mock_health.assert_called_once()
        mock_stop.assert_called_once_with("newcomp.service")
        mock_rmtree.assert_called_once()
        assert cb.on_error.call_args[0][1] == "restart"

    @pytest.mark.asyncio
    async def test_failure_before_hook_leaves_service_alone(self, tmp_path):
        """The hook never ran, so there is no unit of ours to disable."""
        comp = self._comp(tmp_path, service="newcomp.service")
        with (
            patch("updater.service.git_clone", return_value=(False, "boom")),
            patch("updater.service.disable_service") as mock_stop,
            patch("updater.service.shutil.rmtree") as mock_rmtree,
        ):
            svc = UpdateService(callback=MagicMock())
            svc._components = [comp]
            assert await svc.update_component("newcomp") is False
        mock_stop.assert_not_called()
        mock_rmtree.assert_called_once()

    @pytest.mark.asyncio
    async def test_unexpected_error_after_hook_disables_service(self, tmp_path):
        comp = self._comp(tmp_path, service="newcomp.service")
        cb = MagicMock()
        with (
            patch("updater.service.git_clone", return_value=(True, "")),
            patch("updater.service.git_get_hash", return_value="newhash"),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch(
                "updater.service.UpdateService._provision_restart_service",
                side_effect=RuntimeError("boom"),
            ),
            patch(
                "updater.service.disable_service", return_value=(True, "")
            ) as mock_stop,
            patch("updater.service.shutil.rmtree") as mock_rmtree,
        ):
            svc = UpdateService(callback=cb)
            svc._components = [comp]
            assert await svc.update_component("newcomp") is False
        mock_stop.assert_called_once_with("newcomp.service")
        mock_rmtree.assert_called_once()
        assert cb.on_error.call_args[0][1] == "unexpected_error"

    @pytest.mark.asyncio
    async def test_cancel_during_hook_disables_service(self, tmp_path):
        """A daemon stop mid-hook must not leave the unit enabled on a deleted clone."""
        comp = self._comp(tmp_path, service="newcomp.service")
        with (
            patch("updater.service.git_clone", return_value=(True, "")),
            patch("updater.service.git_get_hash", return_value="newhash"),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", side_effect=asyncio.CancelledError),
            patch(
                "updater.service.disable_service", return_value=(True, "")
            ) as mock_stop,
            patch("updater.service.shutil.rmtree") as mock_rmtree,
        ):
            svc = UpdateService(callback=MagicMock())
            svc._components = [comp]
            with pytest.raises(asyncio.CancelledError):
                await svc.update_component("newcomp")
        mock_stop.assert_called_once_with("newcomp.service")
        mock_rmtree.assert_called_once()

    @pytest.mark.asyncio
    async def test_failed_disable_is_logged(self, tmp_path):
        """A missing sudoers rule must not leave an enabled unit on a deleted clone silently."""
        comp = self._comp(tmp_path, service="newcomp.service")
        with (
            patch(
                "updater.service.disable_service", return_value=(False, "sudo denied")
            ),
            patch("updater.service.shutil.rmtree") as mock_rmtree,
        ):
            svc = UpdateService(callback=MagicMock())
            svc._log = MagicMock()
            await svc._undo_provision(comp, hooked=True)
        mock_rmtree.assert_called_once()
        svc._log.error.assert_called_once()

    @pytest.mark.asyncio
    async def test_provision_succeeds_when_health_ready(self, tmp_path):
        comp = self._comp(
            tmp_path,
            service="newcomp.service",
            health_url="http://127.0.0.1:7912/health",
        )
        cb = MagicMock()
        with (
            patch("updater.service.git_clone", return_value=(True, "")),
            patch("updater.service.git_get_hash", return_value="newhash"),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.is_service_active", return_value=False),
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
            patch(
                "updater.service.wait_for_http_ready", return_value=True
            ) as mock_health,
            patch("updater.service.enable_service", return_value=(True, "")),
            patch("updater.service.shutil.rmtree") as mock_rmtree,
        ):
            svc = UpdateService(callback=cb)
            svc._components = [comp]
            ok = await svc.update_component("newcomp")
        assert ok is True
        mock_health.assert_called_once_with(
            "http://127.0.0.1:7912/health", service="newcomp.service"
        )
        mock_rmtree.assert_not_called()
        cb.on_component_done.assert_called_with("newcomp", True)

    @pytest.mark.asyncio
    async def test_provision_skips_restart_when_hook_started_service(self, tmp_path):
        comp = self._comp(
            tmp_path,
            service="newcomp.service",
            health_url="http://127.0.0.1:7912/health",
        )
        cb = MagicMock()
        with (
            patch("updater.service.git_clone", return_value=(True, "")),
            patch("updater.service.git_get_hash", return_value="newhash"),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.is_service_active", return_value=True),
            patch("updater.service.restart_service") as mock_restart,
            patch("updater.service.wait_for_http_ready", return_value=True),
            patch("updater.service.enable_service", return_value=(True, "")),
        ):
            svc = UpdateService(callback=cb)
            svc._components = [comp]
            ok = await svc.update_component("newcomp")
        assert ok is True
        mock_restart.assert_not_called()

    @pytest.mark.asyncio
    async def test_provision_with_uninstalled_unit_defers_setup(
        self, tmp_path, units_installed
    ):
        # First clone: the hook deferred setup to install-updater, so the unit
        # does not exist yet. Provisioning succeeds, keeps the clone, and applies
        # the deferred install (touches the deploy flag).
        comp = self._comp(tmp_path, service="newcomp.service")
        cb = MagicMock()
        units_installed.return_value = True
        deferred = AsyncMock()
        with (
            patch("updater.service.git_clone", return_value=(True, "")),
            patch("updater.service.git_get_hash", return_value="newhash"),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.restart_service", return_value=(False, "no unit")),
            patch("updater.service.wait_for_service_active") as mock_wait,
            patch("updater.service.enable_service") as mock_enable,
            patch("updater.service.shutil.rmtree") as mock_rmtree,
            patch.object(UpdateService, "_apply_deferred_restart", new=deferred),
        ):
            svc = UpdateService(callback=cb)
            svc._components = [comp]
            ok = await svc.update_component("newcomp")
        assert ok is True
        mock_wait.assert_not_called()
        mock_enable.assert_not_called()  # install-updater enables it
        mock_rmtree.assert_not_called()
        deferred.assert_awaited_once()
        cb.on_component_done.assert_called_once_with("newcomp", True)

    @pytest.mark.asyncio
    async def test_check_status_reports_needs_install(self, tmp_path):
        comp = self._comp(tmp_path)
        svc = UpdateService()
        svc._components = [comp]
        result = await svc.check_status()
        assert result["newcomp"].needs_install is True

    @pytest.mark.asyncio
    async def test_provision_hook_uses_long_timeout(self, tmp_path):
        comp = self._comp(tmp_path)
        with (
            patch("updater.service.git_clone", return_value=(True, "")),
            patch("updater.service.git_get_hash", return_value="newhash"),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")) as mock_hook,
        ):
            svc = UpdateService(callback=MagicMock())
            svc._components = [comp]
            await svc.update_component("newcomp")
        assert mock_hook.call_args.kwargs["timeout"] == 600.0

    @pytest.mark.asyncio
    async def test_provision_enables_service_after_successful_start(self, tmp_path):
        comp = self._comp(tmp_path, service="newcomp.service")
        with (
            patch("updater.service.git_clone", return_value=(True, "")),
            patch("updater.service.git_get_hash", return_value="newhash"),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
            patch(
                "updater.service.enable_service", return_value=(True, "")
            ) as mock_enable,
        ):
            svc = UpdateService(callback=MagicMock())
            svc._components = [comp]
            ok = await svc.update_component("newcomp")
        assert ok is True
        mock_enable.assert_called_once_with("newcomp.service")

    @pytest.mark.asyncio
    async def test_provision_enable_failure_is_best_effort(self, tmp_path):
        comp = self._comp(tmp_path, service="newcomp.service")
        cb = MagicMock()
        with (
            patch("updater.service.git_clone", return_value=(True, "")),
            patch("updater.service.git_get_hash", return_value="newhash"),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
            patch("updater.service.enable_service", return_value=(False, "denied")),
        ):
            svc = UpdateService(callback=cb)
            svc._components = [comp]
            ok = await svc.update_component("newcomp")
        assert ok is True
        cb.on_component_done.assert_called_once_with("newcomp", True)


class TestProvisionMissing:
    """provision_missing clones absent opted-in components outside a user Update."""

    @pytest.fixture(autouse=True)
    def reachable(self):
        with patch(
            "updater.service.git_remote_reachable", AsyncMock(return_value=True)
        ) as probe:
            yield probe

    def _comp(self, tmp_path: Path, *, name: str = "Spoolman") -> ComponentConfig:
        return ComponentConfig(
            name=name,
            kind="git",
            path=tmp_path / name,
            branch="master",
            url=f"https://github.com/test/{name}",
            install_if_missing=True,
        )

    @pytest.mark.asyncio
    async def test_printing_defers_without_probing(self, tmp_path, reachable, printing):
        on_busy = MagicMock()
        with patch.object(UpdateService, "_provision_component") as mock_prov:
            svc = UpdateService()
            svc._components = [self._comp(tmp_path)]
            printing.return_value = True
            assert await svc.provision_missing(on_busy) is True
        reachable.assert_not_called()
        mock_prov.assert_not_called()
        on_busy.assert_not_called()

    @pytest.mark.asyncio
    async def test_printing_with_nothing_missing_stops_polling(
        self, tmp_path, printing
    ):
        (tmp_path / "Spoolman").mkdir()
        svc = UpdateService()
        svc._components = [self._comp(tmp_path)]
        printing.return_value = True
        assert await svc.provision_missing() is False
        printing.assert_not_called()

    @pytest.mark.asyncio
    async def test_unreachable_remote_skips_without_busy(self, tmp_path, reachable):
        # Offline devices: no overlay, no clone; re-poll for late Wi-Fi, then stop.
        reachable.return_value = False
        on_busy = MagicMock()
        tries = updater_service._OFFLINE_PROVISION_TRIES
        with (
            patch("updater.service.process_lock", lambda: nullcontext(True)),
            patch.object(UpdateService, "_provision_component") as mock_prov,
        ):
            svc = UpdateService()
            svc._components = [self._comp(tmp_path)]
            retries = [await svc.provision_missing(on_busy) for _ in range(tries)]
        assert retries == [True] * (tries - 1) + [False]
        mock_prov.assert_not_called()
        on_busy.assert_not_called()

    @pytest.mark.asyncio
    async def test_probes_run_concurrently(self, tmp_path, reachable):
        """Every probe is in flight at once; only the reachable component clones."""
        both = asyncio.Event()
        started: list[str] = []

        async def probe(url: str) -> bool:
            started.append(url)
            if len(started) == 2:
                both.set()
            await both.wait()  # a sequential loop deadlocks here
            return url.endswith("/Spoolman")

        reachable.side_effect = probe
        with (
            patch("updater.service.process_lock", lambda: nullcontext(True)),
            patch.object(UpdateService, "_provision_component") as mock_prov,
        ):
            svc = UpdateService()
            spoolman = self._comp(tmp_path)
            svc._components = [spoolman, self._comp(tmp_path, name="Happy-Hare")]
            assert await asyncio.wait_for(svc.provision_missing(), 2.0) is True
        mock_prov.assert_called_once_with(spoolman)

    @pytest.mark.asyncio
    async def test_late_wifi_installs_on_retry(self, tmp_path, reachable):
        reachable.side_effect = [False, True]
        with (
            patch("updater.service.process_lock", lambda: nullcontext(True)),
            patch.object(UpdateService, "_provision_component") as mock_prov,
        ):
            svc = UpdateService()
            svc._components = [self._comp(tmp_path)]
            assert await svc.provision_missing() is True
            assert await svc.provision_missing() is False
        mock_prov.assert_called_once()

    @pytest.mark.asyncio
    async def test_failed_install_never_retried_unattended(self, tmp_path, reachable):
        # A broken install must not re-run under the overlay on every boot.
        on_busy = MagicMock()
        with (
            patch("updater.service.process_lock", lambda: nullcontext(True)),
            patch.object(UpdateService, "_provision_component") as mock_prov,
        ):
            svc = UpdateService()
            svc._components = [self._comp(tmp_path)]
            await svc._set_provision_failed("Spoolman", True)
            assert await svc.provision_missing(on_busy) is False
        mock_prov.assert_not_called()
        on_busy.assert_not_called()
        reachable.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_fail_sets_flag_and_success_clears_it(self, tmp_path):
        comp = self._comp(tmp_path)
        with patch("updater.service.git_clone", return_value=(False, "offline")):
            svc = UpdateService()
            assert await svc._provision_component(comp) is False
        assert svc._read_state()["Spoolman"]["provision_failed"] is True
        with (
            patch("updater.service.git_clone", return_value=(True, "")),
            patch("updater.service.git_get_hash", return_value="a" * 40),
            patch.object(
                UpdateService, "_install_dependencies", return_value=(True, "")
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
        ):
            assert await svc._provision_component(comp) is True
        assert "provision_failed" not in svc._read_state()["Spoolman"]

    @pytest.mark.asyncio
    async def test_provisions_absent_opted_in_component(self, tmp_path):
        comp = self._comp(tmp_path)  # path does not exist
        with (
            patch("updater.service.process_lock", lambda: nullcontext(True)),
            patch.object(
                UpdateService, "_provision_component", return_value=True
            ) as mock_prov,
        ):
            svc = UpdateService()
            svc._components = [comp]
            deferred = await svc.provision_missing()
        assert deferred is False
        mock_prov.assert_awaited_once_with(comp)

    @pytest.mark.asyncio
    async def test_failed_install_is_not_reported_as_deferred(self, tmp_path):
        comp = self._comp(tmp_path)
        with (
            patch("updater.service.process_lock", lambda: nullcontext(True)),
            patch.object(UpdateService, "_provision_component", return_value=False),
        ):
            svc = UpdateService()
            svc._components = [comp]
            assert await svc.provision_missing() is False

    @pytest.mark.asyncio
    async def test_present_component_is_never_provisioned(self, tmp_path):
        comp = self._comp(tmp_path)
        comp.path.mkdir()  # already on disk
        with (
            patch("updater.service.process_lock", lambda: nullcontext(True)),
            patch.object(UpdateService, "_provision_component") as mock_prov,
        ):
            svc = UpdateService()
            svc._components = [comp]
            deferred = await svc.provision_missing()
        assert deferred is False
        mock_prov.assert_not_called()

    @pytest.mark.asyncio
    async def test_not_opted_in_is_skipped(self, tmp_path):
        comp = self._comp(tmp_path)
        comp.install_if_missing = False  # absent but not declared installable
        with (
            patch("updater.service.process_lock", lambda: nullcontext(True)),
            patch.object(UpdateService, "_provision_component") as mock_prov,
        ):
            svc = UpdateService()
            svc._components = [comp]
            deferred = await svc.provision_missing()
        assert deferred is False
        mock_prov.assert_not_called()

    @pytest.mark.asyncio
    async def test_defers_when_process_lock_held(self, tmp_path):
        # A concurrent update owns the lock: provisioning defers, never races it.
        comp = self._comp(tmp_path)
        with (
            patch("updater.service.process_lock", lambda: nullcontext(False)),
            patch.object(UpdateService, "_provision_component") as mock_prov,
        ):
            svc = UpdateService()
            svc._components = [comp]
            deferred = await svc.provision_missing()
        assert deferred is True
        mock_prov.assert_not_called()

    @pytest.mark.asyncio
    async def test_runs_pending_boot_heal_before_cloning(self, tmp_path):
        # Batches overwrite the in-flight marker, so the deferred heal must go first.
        comp = self._comp(tmp_path)
        order: list[str] = []
        with (
            patch("updater.service.process_lock", lambda: nullcontext(True)),
            patch.object(
                UpdateService,
                "_reconcile_locked",
                side_effect=lambda: order.append("heal"),
            ),
            patch.object(
                UpdateService,
                "_provision_component",
                side_effect=lambda c: order.append("clone") or True,
            ),
        ):
            svc = UpdateService()
            svc._components = [comp]
            await svc.provision_missing()
        assert order == ["heal", "clone"]


class TestRunFollowup:
    """run_followup applies manifest entries the pre-update daemon never loaded."""

    BASE = "a" * 40

    @pytest.fixture
    def svc(self, tmp_path):
        s = UpdateService()
        s._followup_path = tmp_path / "updater_followup"
        s._components = [
            ComponentConfig(name="BlocksScreen", kind="git", path=tmp_path),
            ComponentConfig(
                name="Spoolman", kind="git", url="https://x/s", version="b" * 40
            ),
            ComponentConfig(name="klipper", kind="git", url="https://x/k"),
        ]
        return s

    @pytest.fixture(autouse=True)
    def env(self):
        with (
            patch("updater.service.process_lock", lambda: nullcontext(True)),
            patch.object(
                UpdateService, "deploy_running", AsyncMock(return_value=False)
            ),
            patch.object(
                UpdateService, "update_all", AsyncMock(return_value=True)
            ) as ua,
            patch("updater.service.git_remote_reachable", AsyncMock(return_value=True)),
        ):
            yield ua

    def _mark(self, svc, text: str | None = None) -> None:
        svc._followup_path.write_text(f"{text or self.BASE}\n")

    @pytest.mark.asyncio
    async def test_no_marker_is_a_noop(self, svc, env):
        with patch.object(UpdateService, "_followup_targets") as targets:
            assert await svc.run_followup() == (False, False)
        targets.assert_not_called()
        env.assert_not_called()

    @pytest.mark.asyncio
    async def test_malformed_marker_is_dropped(self, svc):
        self._mark(svc, "not-a-sha")
        assert await svc.run_followup() == (False, False)
        assert not svc._followup_path.exists()

    @pytest.mark.parametrize("prev", ["c" * 40, None])
    def test_empty_marker_falls_back_to_state_base(self, svc, tmp_path, prev):
        svc._followup_path.write_text("")
        svc._state_path = tmp_path / "state.json"
        state = {"BlocksScreen": {"prev_hash": prev}} if prev else {}
        svc._state_path.write_text(json.dumps(state))
        assert svc._read_followup() == (prev or "", 0)
        assert svc._followup_path.exists() == bool(prev)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cause", ["printing", "deploy", "lock"])
    async def test_defers_and_keeps_marker(self, svc, env, printing, cause):
        self._mark(svc)
        printing.return_value = cause == "printing"
        with (
            patch.object(
                UpdateService,
                "deploy_running",
                AsyncMock(return_value=cause == "deploy"),
            ),
            patch("updater.service.process_lock", lambda: nullcontext(cause != "lock")),
        ):
            assert await svc.run_followup() == (True, False)
        assert svc._followup_path.exists()
        env.assert_not_called()

    @pytest.mark.asyncio
    async def test_applies_targets_and_clears_marker(self, svc, env):
        self._mark(svc)
        on_busy = MagicMock()
        with patch.object(
            UpdateService, "_followup_targets", AsyncMock(return_value={"Spoolman"})
        ):
            assert await svc.run_followup(on_busy) == (False, True)
        env.assert_awaited_once_with({"Spoolman"})
        assert on_busy.call_args_list == [call(True), call(False)]
        assert not svc._followup_path.exists()

    @pytest.mark.asyncio
    async def test_busy_before_network_checks(self, svc, env):
        # An Update pressed during the remote checks must be refused, not race the lock.
        self._mark(svc)
        on_busy = MagicMock()
        seen = []

        async def targets(_self, _base):
            seen.append(list(on_busy.call_args_list))
            return set()

        with patch.object(UpdateService, "_followup_targets", targets):
            assert await svc.run_followup(on_busy) == (False, False)
        assert seen == [[call(True)]]
        assert on_busy.call_args_list == [call(True), call(False)]

    @pytest.mark.asyncio
    async def test_crash_mid_update_still_counts_the_try(self, svc, env):
        self._mark(svc)
        env.side_effect = RuntimeError("boom")
        with (
            patch.object(
                UpdateService, "_followup_targets", AsyncMock(return_value={"Spoolman"})
            ),
            pytest.raises(RuntimeError),
        ):
            await svc.run_followup()
        assert svc._followup_path.read_text() == f"{self.BASE}\n1\n"

    @pytest.mark.asyncio
    async def test_failed_update_retries_then_leaves_it_to_update(self, svc, env):
        self._mark(svc)
        env.return_value = False
        tries = updater_service._FOLLOWUP_TRIES
        with patch.object(
            UpdateService, "_followup_targets", AsyncMock(return_value={"Spoolman"})
        ):
            results = [await svc.run_followup() for _ in range(tries)]
        assert results == [(True, True)] * (tries - 1) + [(False, True)]
        assert env.await_count == tries
        assert not svc._followup_path.exists()

    @pytest.mark.asyncio
    async def test_retry_after_failure_succeeds_and_clears(self, svc, env):
        self._mark(svc)
        env.side_effect = [False, True]
        with patch.object(
            UpdateService, "_followup_targets", AsyncMock(return_value={"Spoolman"})
        ):
            assert await svc.run_followup() == (True, True)
            assert await svc.run_followup() == (False, True)
        assert not svc._followup_path.exists()

    @pytest.mark.asyncio
    async def test_used_up_marker_is_dropped_without_updating(self, svc, env):
        self._mark(svc, f"{self.BASE}\n{updater_service._FOLLOWUP_TRIES}")
        with patch.object(
            UpdateService, "_followup_targets", AsyncMock(return_value={"Spoolman"})
        ):
            assert await svc.run_followup() == (False, False)
        env.assert_not_called()
        assert not svc._followup_path.exists()

    @pytest.mark.asyncio
    async def test_unwritable_marker_runs_once(self, svc, env):
        self._mark(svc)
        env.return_value = False
        with (
            patch.object(
                UpdateService, "_followup_targets", AsyncMock(return_value={"Spoolman"})
            ),
            patch.object(UpdateService, "_write_followup", return_value=False),
        ):
            assert await svc.run_followup() == (False, True)
        env.assert_awaited_once()
        assert not svc._followup_path.exists()

    @pytest.mark.asyncio
    async def test_undeletable_unwritable_marker_is_not_retried(self, svc, env):
        # The marker survives with its count unchanged, so a retry would loop forever.
        self._mark(svc)
        env.return_value = False
        with (
            patch.object(
                UpdateService, "_followup_targets", AsyncMock(return_value={"Spoolman"})
            ),
            patch.object(UpdateService, "_write_followup", return_value=False),
            patch.object(UpdateService, "_clear_followup"),
        ):
            assert await svc.run_followup() == (False, True)
        env.assert_awaited_once()

    def test_failed_marker_write_keeps_the_old_marker(self, svc):
        self._mark(svc)
        with patch.object(Path, "replace", side_effect=OSError("disk full")):
            assert svc._write_followup(self.BASE, 1) is False
        assert svc._followup_path.read_text().split() == [self.BASE]
        assert not svc._followup_path.with_name(
            svc._followup_path.name + ".tmp"
        ).exists()

    @pytest.mark.parametrize(
        ("text", "want"),
        [
            ("a" * 40, ("a" * 40, 0)),
            (f"{'a' * 40}\n2", ("a" * 40, 2)),
            (f"{'a' * 40}\nx", ("", 0)),
            (f"{'a' * 40}\n1\n2", ("", 0)),
        ],
    )
    def test_read_followup_formats(self, svc, text, want):
        self._mark(svc, text)
        assert svc._read_followup() == want
        assert svc._followup_path.exists() == bool(want[0])

    @pytest.mark.asyncio
    async def test_nothing_dirty_clears_marker(self, svc, env):
        self._mark(svc)
        with patch.object(
            UpdateService, "_followup_targets", AsyncMock(return_value=set())
        ):
            assert await svc.run_followup() == (False, False)
        env.assert_not_called()
        assert not svc._followup_path.exists()

    @pytest.mark.asyncio
    async def test_offline_defers_then_leaves_it_to_update(self, svc, env):
        self._mark(svc)
        tries = updater_service._OFFLINE_PROVISION_TRIES
        with (
            patch.object(
                UpdateService, "_followup_targets", AsyncMock(return_value={"Spoolman"})
            ),
            patch(
                "updater.service.git_remote_reachable", AsyncMock(return_value=False)
            ),
        ):
            results = [await svc.run_followup() for _ in range(tries)]
        assert results == [(True, False)] * (tries - 1) + [(False, False)]
        env.assert_not_called()
        assert not svc._followup_path.exists()

    @pytest.mark.asyncio
    async def test_targets_are_changed_and_dirty_entries_except_ui(self, svc):
        old = [
            ComponentConfig(name="BlocksScreen", kind="git"),  # changed, but excluded
            ComponentConfig(name="Spoolman", kind="git", url="https://x/s"),  # new pin
            ComponentConfig(name="klipper", kind="git", url="https://x/k"),  # same
        ]
        statuses = {
            n: ComponentStatus(name=n, commits_behind=1)
            for n in ("BlocksScreen", "Spoolman", "klipper")
        }
        with (
            patch(
                "updater.service.git_show_file", AsyncMock(return_value="yaml")
            ) as show,
            patch("updater.service.load_components", return_value=(old, 60.0)),
            patch.object(
                UpdateService, "check_status", AsyncMock(return_value=statuses)
            ),
        ):
            assert await svc._followup_targets(self.BASE) == {"Spoolman"}
        show.assert_awaited_once_with(
            svc._components[0].path, self.BASE, "updater/components.yaml"
        )

    @pytest.mark.asyncio
    async def test_clean_changed_entry_is_not_a_target(self, svc):
        statuses = {"Spoolman": ComponentStatus(name="Spoolman")}
        with (
            patch("updater.service.git_show_file", AsyncMock(return_value="yaml")),
            patch("updater.service.load_components", return_value=([], 60.0)),
            patch.object(
                UpdateService, "check_status", AsyncMock(return_value=statuses)
            ),
        ):
            assert await svc._followup_targets(self.BASE) == set()

    @pytest.mark.asyncio
    async def test_missing_base_manifest_has_no_targets(self, svc):
        with (
            patch("updater.service.git_show_file", AsyncMock(return_value="")),
            patch.object(UpdateService, "check_status") as check,
        ):
            assert await svc._followup_targets(self.BASE) == set()
        check.assert_not_called()


class TestReclone:
    """_reclone_component: temp-clone + atomic swap as the deepest corruption rung."""

    def _comp(self, tmp_path: Path) -> ComponentConfig:
        path = tmp_path / "klipper"
        path.mkdir()
        (path / "corrupt").write_text("x")  # marker proving the tree got replaced
        return ComponentConfig(
            name="klipper",
            kind="git",
            path=path,
            url="https://github.com/test/klipper",
            branch="master",
        )

    @staticmethod
    def _fake_clone(url, dest, branch, filter_spec=""):
        Path(dest).mkdir()
        (Path(dest) / ".git").mkdir()
        (Path(dest) / "fresh").write_text("y")
        return (True, "")

    @pytest.mark.asyncio
    async def test_swaps_in_fresh_clone(self, tmp_path):
        comp = self._comp(tmp_path)
        with patch("updater.service.git_clone", side_effect=self._fake_clone):
            svc = UpdateService()
            svc._components = [comp]
            ok = await svc._reclone_component(comp)
        assert ok is True
        assert (comp.path / "fresh").exists()  # fresh clone swapped in
        assert not (comp.path / "corrupt").exists()  # old tree gone
        assert not (comp.path.parent / ".klipper.reclone-old").exists()
        assert not (comp.path.parent / ".klipper.reclone-tmp").exists()

    @pytest.mark.asyncio
    async def test_carries_untracked_files_into_fresh_tree(self, tmp_path):
        # klipper .config, build out/ and a plugin symlink survive; a clash keeps fresh.
        comp = self._comp(tmp_path)
        (comp.path / ".config").write_text("menuconfig")
        (comp.path / "out").mkdir()
        (comp.path / "out" / "klipper.bin").write_text("fw")
        (comp.path / "mmu.py").symlink_to("/nonexistent")
        (comp.path / "fresh").write_text("stale")
        listed = AsyncMock(return_value=[".config", "out/", "mmu.py", "fresh"])
        with (
            patch("updater.service.git_clone", side_effect=self._fake_clone),
            patch("updater.service.git_untracked_paths", listed),
        ):
            ok = await UpdateService()._reclone_component(comp)
        assert ok is True
        assert listed.await_args.args == (
            comp.path.parent / ".klipper.reclone-old",
            comp.path / ".git",
        )
        assert (comp.path / ".config").read_text() == "menuconfig"
        assert (comp.path / "out" / "klipper.bin").read_text() == "fw"
        assert (comp.path / "mmu.py").is_symlink()
        assert (comp.path / "fresh").read_text() == "y"
        assert not (comp.path / "corrupt").exists()
        assert not (comp.path.parent / ".klipper.reclone-old").exists()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "listed",
        [AsyncMock(return_value=None), AsyncMock(side_effect=OSError("no git"))],
    )
    async def test_unlistable_untracked_still_completes_swap(self, tmp_path, listed):
        comp = self._comp(tmp_path)
        (comp.path / ".config").write_text("menuconfig")
        with (
            patch("updater.service.git_clone", side_effect=self._fake_clone),
            patch("updater.service.git_untracked_paths", listed),
        ):
            ok = await UpdateService()._reclone_component(comp)
        assert ok is True
        assert (comp.path / "fresh").exists()
        assert not (comp.path / ".config").exists()
        assert not (comp.path.parent / ".klipper.reclone-old").exists()

    @pytest.mark.asyncio
    async def test_clone_failure_leaves_original_intact(self, tmp_path):
        comp = self._comp(tmp_path)
        with patch("updater.service.git_clone", return_value=(False, "boom")):
            svc = UpdateService()
            svc._components = [comp]
            ok = await svc._reclone_component(comp)
        assert ok is False
        assert (comp.path / "corrupt").exists()  # original untouched on clone failure
        assert not (comp.path.parent / ".klipper.reclone-tmp").exists()

    @pytest.mark.asyncio
    async def test_no_url_returns_false(self, tmp_path):
        comp = self._comp(tmp_path)
        comp.url = None
        with patch("updater.service.git_clone") as mock_clone:
            svc = UpdateService()
            svc._components = [comp]
            ok = await svc._reclone_component(comp)
        assert ok is False
        mock_clone.assert_not_called()

    @pytest.mark.asyncio
    async def test_stage_reclones_when_repair_fails(self, tmp_path):
        comp = self._comp(tmp_path)
        with (
            patch("updater.service.git_fetch", return_value=(False, "corrupt")),
            patch("updater.service.git_has_corruption", return_value=True),
            patch("updater.service.git_repair", return_value=(False, "unrepairable")),
            patch("updater.service.git_ref_hash", return_value="a" * 40),
            patch.object(
                UpdateService, "_reclone_component", return_value=True
            ) as mock_reclone,
            patch("updater.service.git_checkout", return_value=(True, "")),
            patch("updater.service.git_reset_to_hash", return_value=(True, "")),
        ):
            svc = UpdateService()
            svc._components = [comp]
            ok, _reason = await svc._stage_component(comp)
        assert ok is True
        mock_reclone.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_reconcile_reclones_when_repair_fails(self, tmp_path):
        comp = self._comp(tmp_path)
        with (
            patch("updater.service.process_lock", lambda: nullcontext(True)),
            # gate "", post-reclone check, post-reclone hook hash
            patch(
                "updater.service.git_get_hash",
                side_effect=["", "abc123", "abc123"],
            ),
            patch("updater.service.git_repair", return_value=(False, "unrepairable")),
            patch("updater.service.run_hook", return_value=(True, "")) as mock_hook,
            patch.object(
                UpdateService, "_reclone_component", return_value=True
            ) as mock_reclone,
        ):
            svc = UpdateService()
            svc._components = [comp]
            await svc.reconcile()
        mock_reclone.assert_awaited_once()
        # A boot reclone drops in-repo artifacts: the hook must rebuild them.
        mock_hook.assert_awaited_once()


class TestReconcile:
    """Boot-time repo healing for every component (Blocker 1)."""

    def _git_comp(self, tmp_path: Path) -> ComponentConfig:
        path = tmp_path / "repo"
        path.mkdir()
        return ComponentConfig(name="klipper", kind="git", path=path)

    @pytest.mark.asyncio
    async def test_healthy_repo_is_skipped(self, tmp_path):
        comp = self._git_comp(tmp_path)
        with (
            patch("updater.service.process_lock", lambda: nullcontext(True)),
            patch("updater.service.git_get_hash", return_value="abc123"),
            patch("updater.service.git_repair") as mock_repair,
        ):
            svc = UpdateService()
            svc._components = [comp]
            await svc.reconcile()
        mock_repair.assert_not_called()

    @pytest.mark.asyncio
    async def test_unreadable_head_triggers_repair(self, tmp_path):
        comp = self._git_comp(tmp_path)
        with (
            patch("updater.service.process_lock", lambda: nullcontext(True)),
            patch("updater.service.git_get_hash", return_value=""),
            patch(
                "updater.service.git_repair", return_value=(True, "repaired")
            ) as mock_repair,
        ):
            svc = UpdateService()
            svc._components = [comp]
            await svc.reconcile()
        # No configured branch: git_repair derives the repo's own default.
        mock_repair.assert_called_once_with(comp.path, None)

    @pytest.mark.asyncio
    async def test_repair_failure_falls_back_to_prev_hash_reset(self, tmp_path):
        comp = self._git_comp(tmp_path)
        with (
            patch("updater.service.process_lock", lambda: nullcontext(True)),
            patch("updater.service.git_get_hash", return_value=""),
            patch("updater.service.git_repair", return_value=(False, "no fetch")),
            patch(
                "updater.service.git_reset_to_hash", return_value=(True, "")
            ) as mock_reset,
            patch.object(
                UpdateService,
                "_read_state",
                return_value={"klipper": {"prev_hash": "a" * 40}},
            ),
        ):
            svc = UpdateService()
            svc._components = [comp]
            await svc.reconcile()
        mock_reset.assert_called_once_with(comp.path, "a" * 40)

    @pytest.mark.asyncio
    async def test_apt_component_skipped(self, tmp_path):
        comp = ComponentConfig(name="system", kind="apt")
        with (
            patch("updater.service.process_lock", lambda: nullcontext(True)),
            patch("updater.service.git_get_hash") as mock_hash,
        ):
            svc = UpdateService()
            svc._components = [comp]
            await svc.reconcile()
        mock_hash.assert_not_called()

    @pytest.mark.asyncio
    async def test_skips_when_process_lock_held(self, tmp_path):
        # A concurrent update/CLI run owns the lock: reconcile must not touch git.
        comp = self._git_comp(tmp_path)
        with (
            patch("updater.service.process_lock", lambda: nullcontext(False)),
            patch("updater.service.git_get_hash") as mock_hash,
            patch("updater.service.git_repair") as mock_repair,
        ):
            svc = UpdateService()
            svc._components = [comp]
            assert await svc.reconcile() is False
        mock_hash.assert_not_called()
        mock_repair.assert_not_called()

    @pytest.mark.asyncio
    async def test_runs_once_per_process(self):
        with (
            patch("updater.service.process_lock", lambda: nullcontext(True)),
            patch.object(UpdateService, "_reconcile_locked") as mock_heal,
        ):
            svc = UpdateService()
            assert await svc.reconcile() is True
            assert await svc.reconcile() is True
            await svc.reconcile_if_pending()
        mock_heal.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_busy_lock_leaves_heal_pending(self):
        # A skipped boot heal must still run for the next lock holder, not be dropped.
        with patch.object(UpdateService, "_reconcile_locked") as mock_heal:
            svc = UpdateService()
            with patch("updater.service.process_lock", lambda: nullcontext(False)):
                assert await svc.reconcile() is False
            mock_heal.assert_not_called()
            await svc.reconcile_if_pending()
        mock_heal.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_crashing_heal_does_not_rerun(self):
        with patch.object(
            UpdateService, "_reconcile_locked", side_effect=RuntimeError("boom")
        ) as mock_heal:
            svc = UpdateService()
            with pytest.raises(RuntimeError):
                await svc.reconcile_if_pending()
            await svc.reconcile_if_pending()
        mock_heal.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("printing", "flag"), [(True, "1"), (False, "")])
    async def test_reclone_hook_flags_running_print(self, tmp_path, printing, flag):
        comp = self._git_comp(tmp_path)
        with (
            patch("updater.service.git_get_hash", return_value="a" * 40),
            patch("updater.service.klipper_printing", return_value=printing),
            patch("updater.service.run_hook", return_value=(True, "")) as hook,
        ):
            await UpdateService()._boot_reclone_hook(comp, {"moonraker.service"})
        assert hook.call_args.kwargs["extra_env"] == {
            "BS_UPDATER_PRINTING": flag,
            "BS_UPDATER_PENDING_RESTARTS": "moonraker.service",
        }

    @pytest.mark.asyncio
    async def test_reverted_services_restart_after_reclone_hooks(self, tmp_path):
        """Hooks defer to the pending restart, so it must run after them, not before."""
        comp = self._git_comp(tmp_path)
        svc = UpdateService()
        svc._components = [comp]
        order: list[str] = []
        with (
            patch.object(
                UpdateService,
                "_revert_inflight",
                AsyncMock(return_value={"moonraker.service"}),
            ),
            patch.object(
                UpdateService, "_boot_repair_component", AsyncMock(return_value=True)
            ),
            patch.object(
                UpdateService,
                "_boot_reclone_hook",
                AsyncMock(side_effect=lambda c, p: order.append(f"hook:{p}")),
            ),
            patch.object(UpdateService, "_reconcile_self_heal_state", AsyncMock()),
            patch(
                "updater.service.restart_service_noblock",
                AsyncMock(side_effect=lambda s: order.append(s) or (True, "")),
            ),
        ):
            await svc._reconcile_locked()
        assert order == ["hook:{'moonraker.service'}", "moonraker.service"]


class TestHealMmuServerLink:
    """Boot relinks mmu_server when an earlier HH clone ran without its hook (BUG-9)."""

    @staticmethod
    def _layout(tmp_path: Path, moonraker: bool = True) -> ComponentConfig:
        hh = tmp_path / "Happy-Hare"
        (hh / "components").mkdir(parents=True)
        (hh / "components" / "mmu_server.py").write_text("# mmu_server\n")
        if moonraker:
            (tmp_path / "moonraker" / "moonraker" / "components").mkdir(parents=True)
        return ComponentConfig(name="Happy-Hare", kind="git", path=hh)

    @staticmethod
    def _dst(tmp_path: Path) -> Path:
        return tmp_path / "moonraker" / "moonraker" / "components" / "mmu_server.py"

    async def _heal(self, comp: ComponentConfig) -> AsyncMock:
        svc = UpdateService()
        svc._components = [comp]
        with patch.object(UpdateService, "_boot_reclone_hook", AsyncMock()) as hook:
            await svc._heal_mmu_server_link({"klipper.service"})
        return hook

    @pytest.mark.asyncio
    async def test_missing_link_reruns_hook(self, tmp_path):
        comp = self._layout(tmp_path)
        hook = await self._heal(comp)
        hook.assert_awaited_once_with(comp, {"klipper.service"})

    @pytest.mark.asyncio
    async def test_stale_link_reruns_hook(self, tmp_path):
        comp = self._layout(tmp_path)
        self._dst(tmp_path).symlink_to(tmp_path / "old" / "mmu_server.py")
        hook = await self._heal(comp)
        hook.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_correct_link_is_left_alone(self, tmp_path):
        comp = self._layout(tmp_path)
        assert comp.path is not None
        self._dst(tmp_path).symlink_to(comp.path / "components" / "mmu_server.py")
        hook = await self._heal(comp)
        hook.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_moonraker_or_no_hh_is_skipped(self, tmp_path):
        hook = await self._heal(self._layout(tmp_path, moonraker=False))
        hook.assert_not_awaited()
        missing = ComponentConfig(
            name="Happy-Hare", kind="git", path=tmp_path / "absent"
        )
        hook = await self._heal(missing)
        hook.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_boot_reconcile_heals_link(self, tmp_path):
        comp = self._layout(tmp_path)
        svc = UpdateService()
        svc._components = [comp]
        with (
            patch.object(
                UpdateService, "_revert_inflight", AsyncMock(return_value=set())
            ),
            patch.object(
                UpdateService, "_boot_repair_component", AsyncMock(return_value=False)
            ),
            patch.object(UpdateService, "_reconcile_self_heal_state", AsyncMock()),
            patch.object(UpdateService, "_restart_reverted", AsyncMock()),
            patch.object(UpdateService, "_boot_reclone_hook", AsyncMock()) as hook,
        ):
            await svc._reconcile_locked()
        hook.assert_awaited_once_with(comp, set())

    @pytest.mark.asyncio
    async def test_real_hook_relinks(self, tmp_path, monkeypatch):
        """The shipped hook links on the empty-tree prev and defers the restart."""
        comp = self._layout(tmp_path)
        assert comp.path is not None
        svc = UpdateService()
        svc._components = [comp]
        # hermetic_home rebases repo paths under $HOME, the hooks dir included.
        hooks = Path(__file__).resolve().parents[2] / "updater" / "hooks"
        executor = importlib.import_module("updater.executor")
        monkeypatch.setattr(executor, "_HOOKS_DIR", hooks)
        with (
            patch("updater.service.git_get_hash", AsyncMock(return_value="a" * 40)),
            patch("updater.service.klipper_printing", AsyncMock(return_value=False)),
        ):
            await svc._heal_mmu_server_link({"moonraker.service"})
        dst = self._dst(tmp_path)
        assert dst.is_symlink()
        assert dst.readlink() == comp.path / "components" / "mmu_server.py"


class TestWriteStateDurability:
    """_write_state fsyncs file + parent dir (Major 4)."""

    @pytest.mark.asyncio
    async def test_fsync_called_on_write(self, tmp_path):
        svc = UpdateService()
        svc._state_path = tmp_path / "updater_state.json"
        with patch("updater.service.os.fsync") as mock_fsync:
            ok = svc._write_state({"klipper": {"prev_hash": "abc"}})
        assert ok is True
        assert mock_fsync.call_count >= 2  # temp file + parent dir
        assert json.loads(svc._state_path.read_text()) == {
            "klipper": {"prev_hash": "abc"}
        }


class TestRollbackVerifiesRestart:
    """_rollback confirms the unit is active, not just that restart returned ok."""

    @pytest.mark.asyncio
    async def test_rollback_false_when_service_not_active(self):
        cb = MagicMock()
        comp = ComponentConfig(
            name="klipper", kind="git", path=Path("/x"), service="klipper.service"
        )
        with (
            patch("updater.service.git_reset_to_hash", return_value=(True, "")),
            patch("updater.service.restart_service", return_value=(True, "killed")),
            patch("updater.service.wait_for_service_active", return_value=False),
        ):
            svc = UpdateService(callback=cb)
            await svc._rollback(comp, "abc123", "deps")
        cb.on_rollback.assert_called_once_with("klipper", False)


class _PeakFetch:
    """git_fetch stand-in recording how many fetches overlap."""

    def __init__(self) -> None:
        self.active = 0
        self.peak = 0

    async def __call__(self, _path: Path) -> tuple[bool, str]:
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(0.01)
        self.active -= 1
        return True, ""


class TestPreflightFetch:
    """update_all fetches up-front; an offline repo is dropped, the rest continue."""

    def _git(self, tmp_path: Path, name: str) -> ComponentConfig:
        path = tmp_path / name
        (path / ".git").mkdir(parents=True)
        return ComponentConfig(name=name, kind="git", path=path)

    @pytest.mark.asyncio
    async def test_all_ok_records_fetch_times(self, tmp_path):
        comps = [self._git(tmp_path, "klipper"), self._git(tmp_path, "moonraker")]
        with patch("updater.service.git_fetch", return_value=(True, "")):
            svc = UpdateService()
            svc._components = comps
            offline = await svc._preflight_fetch(comps)
        assert offline == {}
        assert set(svc._fetch_times) == {"klipper", "moonraker"}

    @pytest.mark.asyncio
    async def test_offline_components_are_returned(self, tmp_path):
        comps = [self._git(tmp_path, "klipper"), self._git(tmp_path, "moonraker")]
        with (
            patch("updater.service.git_fetch", return_value=(False, "timeout")),
            patch("updater.service.git_has_corruption", return_value=False),
        ):
            svc = UpdateService()
            svc._components = comps
            offline = await svc._preflight_fetch(comps)
        assert offline == {"klipper": "timeout", "moonraker": "timeout"}

    @pytest.mark.asyncio
    async def test_corrupt_repo_is_not_treated_as_offline(self, tmp_path):
        comps = [self._git(tmp_path, "klipper")]
        with (
            patch("updater.service.git_fetch", return_value=(False, "corrupt object")),
            patch("updater.service.git_has_corruption", return_value=True),
        ):
            svc = UpdateService()
            svc._components = comps
            offline = await svc._preflight_fetch(comps)
        assert offline == {}
        assert "klipper" not in svc._fetch_times  # left for the per-component flow

    @pytest.mark.asyncio
    async def test_recently_fetched_component_is_not_refetched(self, tmp_path):
        comp = self._git(tmp_path, "klipper")
        with patch("updater.service.git_fetch", return_value=(True, "")) as mock_fetch:
            svc = UpdateService()
            svc._components = [comp]
            svc._fetch_times["klipper"] = time.monotonic()
            offline = await svc._preflight_fetch([comp])
        assert offline == {}
        mock_fetch.assert_not_called()

    _DNS_ERROR = "fatal: unable to access: Could not resolve host: github.com"

    @pytest.mark.asyncio
    async def test_recent_network_failure_is_reused_as_offline(self, tmp_path):
        """The press's status check just failed: report offline without a refetch."""
        comp = self._git(tmp_path, "klipper")
        with patch("updater.service.git_fetch") as mock_fetch:
            svc = UpdateService()
            svc._components = [comp]
            svc._record_fetch_result("klipper", time.monotonic(), self._DNS_ERROR)
            offline = await svc._preflight_fetch([comp])
        assert offline == {"klipper": self._DNS_ERROR}
        mock_fetch.assert_not_called()

    @pytest.mark.asyncio
    async def test_stale_network_failure_is_refetched(self, tmp_path):
        comp = self._git(tmp_path, "klipper")
        with patch("updater.service.git_fetch", return_value=(True, "")) as mock_fetch:
            svc = UpdateService()
            svc._components = [comp]
            svc._fetch_failures["klipper"] = (time.monotonic() - 60, self._DNS_ERROR)
            offline = await svc._preflight_fetch([comp])
        assert offline == {}
        mock_fetch.assert_called_once()
        assert "klipper" not in svc._fetch_failures

    @pytest.mark.asyncio
    async def test_repos_are_fetched_concurrently(self, tmp_path):
        comps = [self._git(tmp_path, n) for n in ("klipper", "moonraker", "crowsnest")]
        probe = _PeakFetch()
        with patch("updater.service.git_fetch", new=probe):
            svc = UpdateService()
            svc._components = comps
            assert await svc._preflight_fetch(comps) == {}
        assert probe.peak == len(comps)

    @pytest.mark.asyncio
    async def test_update_all_drops_only_offline_components(self, tmp_path):
        offline_comp = self._git(tmp_path, "klipper")
        online_comp = self._git(tmp_path, "moonraker")
        cb = MagicMock()
        with (
            patch.object(
                UpdateService, "_preflight_fetch", return_value={"klipper": "timeout"}
            ),
            patch.object(
                UpdateService, "_run_git_batch", return_value=True
            ) as mock_batch,
        ):
            svc = UpdateService(callback=cb)
            svc._components = [offline_comp, online_comp]
            ok = await svc.update_all({"klipper", "moonraker"})
        assert ok is False  # the offline drop is a reported failure
        cb.on_error.assert_called_once_with(
            "klipper", "network error during pre-flight fetch"
        )
        batched = [c.name for c in mock_batch.call_args.args[0]]
        assert batched == ["moonraker"]

    @pytest.mark.asyncio
    async def test_update_all_reports_unsynced_clock(self, tmp_path):
        comp = self._git(tmp_path, "klipper")
        cb = MagicMock()
        offline = {
            "klipper": f"{CLOCK_UNSYNCED}: fatal: certificate verification failed"
        }
        with (
            patch.object(UpdateService, "_preflight_fetch", return_value=offline),
            patch.object(UpdateService, "_run_git_batch", return_value=True),
        ):
            svc = UpdateService(callback=cb)
            svc._components = [comp]
            assert await svc.update_all({"klipper"}) is False
        cb.on_error.assert_called_once_with("klipper", CLOCK_UNSYNCED)

    @staticmethod
    def _status(name: str, *_args: object, **_kwargs: object) -> ComponentStatus:
        return ComponentStatus(name=name, commits_behind=int(name == "klipper"))

    @pytest.mark.asyncio
    async def test_press_skips_repos_current_after_the_fetch(self, tmp_path):
        """A failed status fetch marks all dirty; only repos still behind are applied."""
        comps = [self._git(tmp_path, "klipper"), self._git(tmp_path, "moonraker")]
        cb = MagicMock()
        with (
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch("updater.service.check_git_status", side_effect=self._status),
            patch.object(
                UpdateService, "_run_git_batch", return_value=True
            ) as mock_batch,
        ):
            svc = UpdateService(callback=cb)
            svc._components = comps
            assert await svc.update_all({"klipper", "moonraker"}) is True
        assert [c.name for c in mock_batch.call_args.args[0]] == ["klipper"]
        cb.on_component_done.assert_called_once_with("moonraker", True)

    @pytest.mark.asyncio
    async def test_repo_with_a_failed_fetch_stays_in_the_batch(self, tmp_path):
        comp = self._git(tmp_path, "moonraker")
        with (
            patch("updater.service.git_fetch", return_value=(False, "bad pack")),
            patch("updater.service.git_has_corruption", return_value=True),
            patch("updater.service.check_git_status", side_effect=self._status),
            patch.object(
                UpdateService, "_run_git_batch", return_value=True
            ) as mock_batch,
        ):
            svc = UpdateService()
            svc._components = [comp]
            await svc.update_all({"moonraker"})
        assert [c.name for c in mock_batch.call_args.args[0]] == ["moonraker"]

    @pytest.mark.asyncio
    async def test_unnamed_update_all_keeps_every_repo(self, tmp_path):
        comp = self._git(tmp_path, "moonraker")
        with (
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch("updater.service.check_git_status", side_effect=self._status),
            patch.object(
                UpdateService, "_run_git_batch", return_value=True
            ) as mock_batch,
        ):
            svc = UpdateService()
            svc._components = [comp]
            await svc.update_all()
        assert [c.name for c in mock_batch.call_args.args[0]] == ["moonraker"]


class TestDeferredRestart:
    """_apply_deferred_restart: hooks record to the sentinel, daemon acts once."""

    def _svc_with_ui(self):
        svc = UpdateService()
        svc._components = [
            ComponentConfig(
                name="BlocksScreen",
                kind="git",
                path=Path("/home/blocks/BlocksScreen"),
                service="BlocksScreen.service",
            )
        ]
        return svc

    @pytest.mark.asyncio
    async def test_no_sentinel_is_noop(self, tmp_path: Path):
        sentinel = tmp_path / "updater-restart-needed"
        with (
            patch("updater.service.restart_sentinel_path", return_value=sentinel),
            patch("updater.service.restart_service_noblock") as mock_restart,
            patch.object(UpdateService, "_touch_deploy_flag") as mock_flag,
        ):
            svc = self._svc_with_ui()
            await svc._apply_deferred_restart()
        mock_restart.assert_not_called()
        mock_flag.assert_not_called()

    @pytest.mark.asyncio
    async def test_install_touches_deploy_flag_not_restart(self, tmp_path: Path):
        sentinel = tmp_path / "updater-restart-needed"
        sentinel.write_text("install\n")
        with (
            patch("updater.service.restart_sentinel_path", return_value=sentinel),
            patch("updater.service.restart_service_noblock") as mock_restart,
            patch(
                "updater.service.verify_updater_importable", new=AsyncMock()
            ) as mock_verify,
            patch.object(UpdateService, "_touch_deploy_flag") as mock_flag,
        ):
            svc = self._svc_with_ui()
            await svc._apply_deferred_restart()
        mock_flag.assert_called_once()
        mock_restart.assert_not_called()
        mock_verify.assert_not_called()
        assert not sentinel.exists()  # consumed
        assert svc.daemon_restart_pending is True

    @pytest.mark.asyncio
    async def test_code_restarts_only_when_importable(self, tmp_path: Path):
        sentinel = tmp_path / "updater-restart-needed"
        sentinel.write_text("code\n")
        with (
            patch("updater.service.restart_sentinel_path", return_value=sentinel),
            patch(
                "updater.service.verify_updater_importable",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "updater.service.restart_service_noblock", return_value=(True, "")
            ) as mock_restart,
        ):
            svc = self._svc_with_ui()
            await svc._apply_deferred_restart()
        mock_restart.assert_called_once_with("BlocksScreen-updater.service")
        assert svc.daemon_restart_pending is True

    @pytest.mark.asyncio
    async def test_failed_restart_request_is_not_pending(self, tmp_path: Path):
        sentinel = tmp_path / "updater-restart-needed"
        sentinel.write_text("code\n")
        with (
            patch("updater.service.restart_sentinel_path", return_value=sentinel),
            patch(
                "updater.service.verify_updater_importable",
                new=AsyncMock(return_value=True),
            ),
            patch("updater.service.restart_service_noblock", return_value=(False, "x")),
        ):
            svc = self._svc_with_ui()
            await svc._apply_deferred_restart()
        assert svc.daemon_restart_pending is False

    def test_restart_pending_expires(self):
        svc = self._svc_with_ui()
        svc._mark_restart_pending()
        with patch("updater.service.time.monotonic", return_value=1e12):
            assert svc.daemon_restart_pending is False

    @pytest.mark.asyncio
    async def test_code_skips_restart_when_not_importable(self, tmp_path: Path):
        """Brick-guard: a broken new updater must not restart the daemon."""
        sentinel = tmp_path / "updater-restart-needed"
        sentinel.write_text("code\n")
        with (
            patch("updater.service.restart_sentinel_path", return_value=sentinel),
            patch(
                "updater.service.verify_updater_importable",
                new=AsyncMock(return_value=False),
            ),
            patch("updater.service.restart_service_noblock") as mock_restart,
        ):
            svc = self._svc_with_ui()
            await svc._apply_deferred_restart()
        mock_restart.assert_not_called()
        assert svc.daemon_restart_pending is False

    def test_read_clear_sentinel_install_outranks_code(self, tmp_path: Path):
        sentinel = tmp_path / "updater-restart-needed"
        sentinel.write_text("code\ninstall\ncode\n")
        assert UpdateService._read_clear_sentinel(sentinel) == "install"
        assert not sentinel.exists()

    def test_read_clear_sentinel_missing_returns_empty(self, tmp_path: Path):
        assert UpdateService._read_clear_sentinel(tmp_path / "nope") == ""

    def test_touch_deploy_flag_rejects_planted_symlink(self, tmp_path: Path):
        target = tmp_path / "target"
        target.write_text("keep")
        flag = tmp_path / ".run-install-updater"
        flag.symlink_to(target)
        with patch("updater.service._DEPLOY_FLAG", flag):
            UpdateService()._touch_deploy_flag()
        assert flag.exists() and not flag.is_symlink()
        assert target.read_text() == "keep"  # symlink not followed

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("ok", "out", "running"),
        [
            (True, "active\n\ninactive\n", True),
            (True, "inactive\n\nactivating\n", True),
            (True, "failed\n\ninactive\n", False),
            (True, "inactive\n\ninactive\n", False),
            (False, "", True),
        ],
    )
    async def test_deploy_running_follows_unit_state(
        self, tmp_path: Path, ok: bool, out: str, running: bool
    ):
        """A failed/stopped path unit never fires; an unreadable state trusts the flag."""
        flag = tmp_path / ".run-install-updater"
        flag.touch()
        with (
            patch("updater.service._DEPLOY_FLAG", flag),
            patch("updater.service._DEPLOY_PATH_UNIT", flag),
            patch("updater.service._run", new=AsyncMock(return_value=(ok, out))),
        ):
            assert await UpdateService().deploy_running() is running

    @pytest.mark.asyncio
    async def test_deploy_running_skips_systemctl_without_flag(self, tmp_path: Path):
        with (
            patch("updater.service._DEPLOY_FLAG", tmp_path / "nope"),
            patch("updater.service._run", new=AsyncMock()) as mock_run,
        ):
            assert await UpdateService().deploy_running() is False
        mock_run.assert_not_called()

    def test_deploy_flag_stamp_tracks_each_touch(self, tmp_path: Path):
        flag = tmp_path / ".run-install-updater"
        with patch("updater.service._DEPLOY_FLAG", flag):
            assert UpdateService.deploy_flag_stamp() is None
            flag.touch()
            os.utime(flag, ns=(1, 1))
            assert UpdateService.deploy_flag_stamp() == 1


class TestInflightRollback:
    """Cross-reboot revert: an update cut off before commit is undone on boot."""

    def _git(self, tmp_path: Path, name: str = "klipper") -> ComponentConfig:
        path = tmp_path / name
        path.mkdir()
        return ComponentConfig(
            name=name, kind="git", path=path, service="klipper.service"
        )

    def test_write_read_clear_roundtrip(self, tmp_path):
        svc = UpdateService()
        svc._inflight_path = tmp_path / "inflight.json"
        assert svc._read_inflight() == {}
        assert svc._write_inflight({"klipper": "a" * 40}) is True
        assert svc._read_inflight() == {"klipper": "a" * 40}
        svc._clear_inflight()
        assert svc._read_inflight() == {}

    @pytest.mark.asyncio
    async def test_revert_resets_interrupted_repo(self, tmp_path):
        comp = self._git(tmp_path)
        svc = UpdateService()
        svc._components = [comp]
        svc._inflight_path = tmp_path / "inflight.json"
        svc._write_inflight({"klipper": "a" * 40})
        with (
            patch("updater.service.git_get_hash", return_value="b" * 40),
            patch(
                "updater.service.git_reset_to_hash", return_value=(True, "")
            ) as mock_reset,
        ):
            reverted = await svc._revert_inflight()
        mock_reset.assert_awaited_once_with(comp.path, "a" * 40)
        assert reverted == {"klipper.service"}
        assert svc._read_inflight() == {}

    @pytest.mark.asyncio
    async def test_revert_while_printing_skips_restart(self, tmp_path, printing):
        """Klipper booted unordered on the undone code, but a running print wins."""
        printing.return_value = True
        with patch("updater.service.restart_service_noblock") as mock_rs:
            await UpdateService()._restart_reverted({"klipper.service"})
        mock_rs.assert_not_called()

    @pytest.mark.asyncio
    async def test_revert_skips_repo_already_at_prev(self, tmp_path):
        comp = self._git(tmp_path)
        svc = UpdateService()
        svc._components = [comp]
        svc._inflight_path = tmp_path / "inflight.json"
        svc._write_inflight({"klipper": "a" * 40})
        with (
            patch("updater.service.git_get_hash", return_value="a" * 40),
            patch(
                "updater.service.git_reset_to_hash", return_value=(True, "")
            ) as mock_reset,
        ):
            await svc._revert_inflight()
        mock_reset.assert_not_called()
        assert svc._read_inflight() == {}

    @pytest.mark.asyncio
    async def test_revert_noop_without_marker(self, tmp_path):
        svc = UpdateService()
        svc._inflight_path = tmp_path / "inflight.json"
        with patch(
            "updater.service.git_reset_to_hash", return_value=(True, "")
        ) as mock_reset:
            await svc._revert_inflight()
        mock_reset.assert_not_called()

    @pytest.mark.asyncio
    async def test_revert_rejects_invalid_prev_hash(self, tmp_path):
        comp = self._git(tmp_path)
        svc = UpdateService()
        svc._components = [comp]
        svc._inflight_path = tmp_path / "inflight.json"
        svc._write_inflight({"klipper": "not-a-sha"})
        with (
            patch("updater.service.git_get_hash", return_value="b" * 40),
            patch(
                "updater.service.git_reset_to_hash", return_value=(True, "")
            ) as mock_reset,
        ):
            await svc._revert_inflight()
        mock_reset.assert_not_called()
        assert svc._read_inflight() == {}  # marker still cleared

    @pytest.mark.asyncio
    async def test_revert_failed_reset_keeps_marker_for_retry(self, tmp_path):
        """A failed boot revert keeps the entry marked so the next boot retries it."""
        comp = self._git(tmp_path)
        svc = UpdateService()
        svc._components = [comp]
        svc._inflight_path = tmp_path / "inflight.json"
        svc._write_inflight({"klipper": "a" * 40})
        with (
            patch("updater.service.git_get_hash", return_value="b" * 40),
            patch(
                "updater.service.git_reset_to_hash", return_value=(False, "disk full")
            ),
        ):
            reverted = await svc._revert_inflight()
        assert svc._read_inflight() == {"klipper": "a" * 40}  # kept for retry
        assert reverted == set()

    def _owed(self, tmp_path: Path) -> UpdateService:
        """A booted service whose last rollback failed and left the marker behind."""
        svc = UpdateService()
        svc._components = [
            ComponentConfig(
                name="BlocksScreen",
                kind="git",
                path=tmp_path,
                service=updater_service._UI_SERVICE,
            )
        ]
        svc._inflight_path = tmp_path / "inflight.json"
        svc._write_inflight({"BlocksScreen": "a" * 40})
        svc._reconciled = True
        return svc

    @pytest.mark.asyncio
    async def test_owed_revert_retried_and_ui_restarted(self, tmp_path):
        svc = self._owed(tmp_path)
        with (
            patch("updater.service.git_get_hash", return_value="b" * 40),
            patch("updater.service.git_reset_to_hash", return_value=(True, "")),
            patch(
                "updater.service.restart_service_noblock", return_value=(True, "")
            ) as mock_rs,
            patch.object(svc, "_apply_deferred_restart", AsyncMock()),
        ):
            assert await svc.retry_owed_revert() is False
        mock_rs.assert_awaited_once_with(updater_service._UI_SERVICE)
        assert not svc._inflight_path.exists()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("blocker", ["lock", "printing", "boot"])
    async def test_owed_revert_waits(self, tmp_path, printing, blocker):
        svc = self._owed(tmp_path)
        svc._reconciled = blocker != "boot"
        printing.return_value = blocker == "printing"
        lock = nullcontext(blocker != "lock")
        with (
            patch("updater.service.process_lock", lambda: lock),
            patch("updater.service.git_reset_to_hash") as mock_reset,
        ):
            assert await svc.retry_owed_revert() is (blocker != "boot")
        mock_reset.assert_not_called()
        assert svc._read_inflight() == {"BlocksScreen": "a" * 40}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("raw", "kept"), [('{"BlocksScreen": "zz"}', False), ("{trunc", True)]
    )
    async def test_marker_without_valid_entries_is_cleared(
        self, tmp_path, printing, raw, kept
    ):
        svc = self._owed(tmp_path)
        svc._inflight_path.write_text(raw)
        printing.return_value = False
        with patch("updater.service.process_lock", lambda: nullcontext(True)):
            assert await svc.retry_owed_revert() is kept
        assert svc._inflight_path.exists() is kept


class TestPingWhile:
    @pytest.mark.asyncio
    async def test_returns_result(self):
        svc = UpdateService(callback=MagicMock())

        async def fast():
            return (True, "ok")

        assert await svc._ping_while(fast(), "x", 3, 4) == (True, "ok")

    @pytest.mark.asyncio
    async def test_emits_on_step_while_waiting(self):
        cb = MagicMock()
        svc = UpdateService(callback=cb)

        async def slow():
            await asyncio.sleep(0.05)
            return "done"

        assert await svc._ping_while(slow(), "klipper", 3, 4, interval=0.01) == "done"
        cb.on_step.assert_called_with("klipper", 3, 4)

    @pytest.mark.asyncio
    async def test_cancellation_reaches_inner_task(self):
        svc = UpdateService(callback=MagicMock())
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def hang():
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        task = asyncio.create_task(svc._ping_while(hang(), "x", 3, 4, interval=0.01))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cancelled.is_set()


class TestHookTimeoutBudget:
    @pytest.mark.asyncio
    async def test_single_update_passes_hook_timeout(self, tmp_path):
        cb = MagicMock()
        with (
            patch("pathlib.Path.exists", return_value=True),
            patch("updater.service.git_get_hash", return_value="a" * 40),
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch("updater.service.git_checkout", return_value=(True, "")),
            patch("updater.service.git_pull", return_value=(True, "")),
            patch("updater.service.git_reset_to_hash", return_value=(True, "")),
            patch("updater.service.git_get_current_branch", return_value="master"),
            patch("updater.service.git_ref_hash", return_value="a" * 40),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")) as mock_hook,
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.restart_service_noblock", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
            patch(
                "updater.service._assert_https_remote",
                return_value=(True, "https://github.com/test/repo"),
            ),
        ):
            svc = UpdateService(callback=cb)
            svc._state_path = tmp_path / "state.json"
            svc._inflight_path = tmp_path / "inflight.json"
            svc._history_path = tmp_path / "history.jsonl"
            assert await svc.update_component("klipper") is True
        assert mock_hook.await_args.kwargs["timeout"] == updater_service.HOOK_TIMEOUT

    @pytest.mark.asyncio
    async def test_batch_passes_hook_timeout(self, tmp_path):
        cb = MagicMock()
        comp = ComponentConfig(name="klipper", kind="git", path=tmp_path)
        with (
            patch("updater.service.git_get_hash", return_value="a" * 40),
            patch(
                "updater.service.UpdateService._stage_component",
                return_value=(True, ""),
            ),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")) as mock_hook,
            patch(
                "updater.service._assert_https_remote",
                return_value=(True, "https://github.com/test/repo"),
            ),
        ):
            svc = UpdateService(callback=cb)
            svc._state_path = tmp_path / "state.json"
            svc._inflight_path = tmp_path / "inflight.json"
            svc._history_path = tmp_path / "history.jsonl"
            await svc._run_git_batch([comp])
        assert mock_hook.await_args.kwargs["timeout"] == updater_service.HOOK_TIMEOUT
        cb.on_component_done.assert_called_once_with("klipper", True)


class TestInflightClearedOnEarlyReturn:
    def _svc(self, tmp_path, cb):
        svc = UpdateService(callback=cb)
        svc._state_path = tmp_path / "state.json"
        svc._inflight_path = tmp_path / "inflight.json"
        svc._history_path = tmp_path / "history.jsonl"
        return svc

    @pytest.mark.asyncio
    async def test_single_insecure_remote_clears_marker(self, tmp_path):
        cb = MagicMock()
        with (
            patch("pathlib.Path.exists", return_value=True),
            patch("updater.service.git_get_hash", return_value="a" * 40),
            patch(
                "updater.service._assert_https_remote",
                return_value=(False, "origin remote uses non-https URL"),
            ),
        ):
            svc = self._svc(tmp_path, cb)
            assert await svc.update_component("klipper") is False
        assert not (tmp_path / "inflight.json").exists()
        cb.on_error.assert_called_once_with("klipper", "insecure remote")

    @pytest.mark.asyncio
    async def test_single_reset_failure_rolls_back_and_clears_marker(self, tmp_path):
        # The checkout before the failing reset may have moved the tree: the
        # component must roll back to prev_hash, then the marker clears.
        cb = MagicMock()

        async def fake_reset(path, ref=""):
            # Target reset (resolved tip) fails; the prev_hash rollback works.
            return (False, "boom") if ref == "b" * 40 else (True, "")

        with (
            patch("pathlib.Path.exists", return_value=True),
            patch("updater.service.git_get_hash", return_value="a" * 40),
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch("updater.service.git_ref_hash", return_value="b" * 40),
            patch("updater.service.git_get_current_branch", return_value="master"),
            patch("updater.service.git_checkout", return_value=(True, "")),
            patch("updater.service.git_reset_to_hash", side_effect=fake_reset),
            patch("updater.service.git_has_corruption", return_value=False),
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
            patch(
                "updater.service._assert_https_remote",
                return_value=(True, "https://github.com/test/repo"),
            ),
        ):
            svc = self._svc(tmp_path, cb)
            assert await svc.update_component("klipper") is False
        assert not (tmp_path / "inflight.json").exists()
        cb.on_error.assert_called_once_with("klipper", "reset")
        cb.on_rollback.assert_called_once_with("klipper", True)

    @pytest.mark.asyncio
    async def test_batch_insecure_remote_clears_marker(self, tmp_path):
        cb = MagicMock()
        comp = ComponentConfig(name="klipper", kind="git", path=tmp_path)
        with (
            patch("updater.service.git_get_hash", return_value="a" * 40),
            patch(
                "updater.service._assert_https_remote",
                return_value=(False, "origin remote uses non-https URL"),
            ),
        ):
            svc = self._svc(tmp_path, cb)
            await svc._run_git_batch([comp])
        assert not (tmp_path / "inflight.json").exists()
        cb.on_error.assert_called_once_with("klipper", "insecure remote")


class TestNonRepoComponent:
    """A dir without .git (pre-updater tarball install) must not poison updates."""

    def _comps(self, tmp_path):
        repo = tmp_path / "klipper"
        (repo / ".git").mkdir(parents=True)
        nonrepo = tmp_path / "Spoolman"
        nonrepo.mkdir()
        return (
            ComponentConfig(name="klipper", kind="git", path=repo),
            ComponentConfig(name="Spoolman", kind="git", path=nonrepo),
        )

    @pytest.mark.asyncio
    async def test_update_all_excludes_nonrepo_and_continues(self, tmp_path):
        cb = MagicMock()
        good, bad = self._comps(tmp_path)
        with (
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch(
                "updater.service.UpdateService._run_git_batch", new_callable=AsyncMock
            ) as mock_batch,
        ):
            svc = UpdateService(callback=cb)
            svc._components = [good, bad]
            await svc.update_all()
        mock_batch.assert_awaited_once_with([good])
        cb.on_error.assert_called_once_with(
            "Spoolman", "not a git repository - reinstall required"
        )
        cb.on_component_done.assert_called_once_with("Spoolman", False)

    @pytest.mark.asyncio
    async def test_preflight_skips_nonrepo_fetch(self, tmp_path):
        good, bad = self._comps(tmp_path)
        fetched: list[str] = []

        async def fake_fetch(path, **kw):
            fetched.append(path.name)
            return (True, "")

        with patch("updater.service.git_fetch", side_effect=fake_fetch):
            svc = UpdateService(callback=MagicMock())
            assert await svc._preflight_fetch([good, bad]) == {}
        assert fetched == ["klipper"]

    @pytest.mark.asyncio
    async def test_single_update_nonrepo_errors_cleanly(self, tmp_path):
        cb = MagicMock()
        _, bad = self._comps(tmp_path)
        svc = UpdateService(callback=cb)
        svc._components = [bad]
        assert await svc.update_component("Spoolman") is False
        cb.on_error.assert_called_once_with(
            "Spoolman", "not a git repository - reinstall required"
        )

    def _installable(self, tmp_path) -> ComponentConfig:
        nonrepo = tmp_path / "Spoolman"
        nonrepo.mkdir()
        (nonrepo / ".env").write_text("keep me")
        return ComponentConfig(
            name="Spoolman",
            kind="git",
            path=nonrepo,
            url="https://github.com/Donkie/Spoolman",
            install_if_missing=True,
        )

    @pytest.mark.asyncio
    async def test_update_all_quarantines_installable_and_provisions(self, tmp_path):
        cb = MagicMock()
        comp = self._installable(tmp_path)
        with (
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch(
                "updater.service.UpdateService._provision_component",
                new_callable=AsyncMock,
            ) as mock_prov,
        ):
            svc = UpdateService(callback=cb)
            svc._history_path = tmp_path / "history.jsonl"
            svc._components = [comp]
            await svc.update_all()
        mock_prov.assert_awaited_once_with(comp, "")
        cb.on_error.assert_not_called()
        assert not comp.path.exists()  # moved aside
        moved = list(tmp_path.glob("Spoolman.pre-updater-*"))
        assert len(moved) == 1
        assert (moved[0] / ".env").read_text() == "keep me"  # old dir intact

    @pytest.mark.asyncio
    async def test_single_update_quarantines_installable_and_provisions(self, tmp_path):
        cb = MagicMock()
        comp = self._installable(tmp_path)
        with patch(
            "updater.service.UpdateService._provision_component",
            new_callable=AsyncMock,
            return_value=True,
        ) as mock_prov:
            svc = UpdateService(callback=cb)
            svc._history_path = tmp_path / "history.jsonl"
            svc._components = [comp]
            assert await svc.update_component("Spoolman") is True
        mock_prov.assert_awaited_once_with(comp)
        assert list(tmp_path.glob("Spoolman.pre-updater-*"))

    @pytest.mark.asyncio
    async def test_quarantine_failure_falls_back_to_error(self, tmp_path):
        cb = MagicMock()
        comp = self._installable(tmp_path)
        with patch("updater.service.os.rename", side_effect=OSError("busy")):
            svc = UpdateService(callback=cb)
            svc._components = [comp]
            assert await svc.update_component("Spoolman") is False
        cb.on_error.assert_called_once_with(
            "Spoolman", "not a git repository - reinstall required"
        )
        assert comp.path.exists()  # nothing moved


class TestBackgroundAptUpgrade:
    @pytest.mark.asyncio
    async def test_honors_configured_apt_excludes(self):
        # Background path must honor the same kernel/firmware excludes as the foreground.
        svc = UpdateService()
        svc._components = [
            ComponentConfig(
                name="system",
                kind="apt",
                order=1,
                apt_exclude=("^linux-image", "^firmware-"),
            )
        ]
        with (
            patch("updater.service.apt_update", return_value=(True, "")),
            patch("updater.service.apt_upgrade", return_value=(True, "")) as mock_up,
            patch("updater.service.apt_autoremove", return_value=(True, "")),
        ):
            await svc.background_apt_upgrade()
        mock_up.assert_awaited_once_with(exclude=("^linux-image", "^firmware-"))

    @pytest.mark.asyncio
    async def test_printing_skips_upgrade(self, printing):
        svc = UpdateService()
        printing.return_value = True
        with patch("updater.service.apt_update", AsyncMock()) as mock_update:
            await svc.background_apt_upgrade()
        mock_update.assert_not_called()

    @pytest.mark.asyncio
    async def test_full_disk_skips_upgrade(self, disk):
        disk.free.return_value = 16.0
        with patch("updater.service.apt_update", AsyncMock()) as mock_update:
            await UpdateService().background_apt_upgrade()
        mock_update.assert_not_called()

    @pytest.mark.asyncio
    async def test_failed_preflight_skips_upgrade(self, apt_host):
        apt_host.preflight.return_value = (False, f"{APT_REFUSED}non-bookworm")
        with (
            patch("updater.service.apt_update", return_value=(True, "")),
            patch("updater.service.apt_upgrade", AsyncMock()) as mock_up,
        ):
            await UpdateService().background_apt_upgrade()
        mock_up.assert_not_called()


class TestBootDpkgHeal:
    @pytest.mark.parametrize("busy", [False, True])
    @pytest.mark.asyncio
    async def test_heals_unless_printing(self, apt_host, printing, busy):
        printing.return_value = busy
        await UpdateService().heal_dpkg_at_boot()
        assert apt_host.heal.await_count == (not busy)


class TestReviewHardeningFixes:
    """Regressions for the 2026-07 pre-main review fixes."""

    def _git(
        self, tmp_path: Path, name: str, service: str = "klipper.service"
    ) -> ComponentConfig:
        path = tmp_path / name
        (path / ".git").mkdir(parents=True)
        return ComponentConfig(name=name, kind="git", path=path, service=service)

    def _seeded_svc(self, tmp_path: Path, comp: ComponentConfig) -> UpdateService:
        svc = UpdateService(callback=MagicMock())
        svc._components = [comp]
        svc._state_path = tmp_path / "state.json"
        svc._inflight_path = tmp_path / "inflight.json"
        svc._write_state({comp.name: {"last_good": "b" * 40, "golden": "c" * 40}})
        return svc

    def _happy_patches(self, stack: ExitStack) -> None:
        for target, kw in (
            ("updater.service.git_get_hash", {"return_value": "a" * 40}),
            (
                "updater.service._assert_https_remote",
                {"return_value": (True, "https://x")},
            ),
            (
                "updater.service.UpdateService._stage_component",
                {"return_value": (True, "")},
            ),
            (
                "updater.service.UpdateService._install_dependencies",
                {"return_value": (True, "")},
            ),
            ("updater.service.run_hook", {"return_value": (True, "")}),
            ("updater.service.restart_service_noblock", {"new": AsyncMock()}),
        ):
            stack.enter_context(patch(target, **kw))
        stack.enter_context(
            patch.object(UpdateService, "_apply_deferred_restart", new=AsyncMock())
        )

    @pytest.mark.asyncio
    async def test_batch_update_preserves_self_heal_anchors(self, tmp_path):
        comp = self._git(tmp_path, "BlocksScreen", "BlocksScreen.service")
        svc = self._seeded_svc(tmp_path, comp)
        with ExitStack() as stack:
            self._happy_patches(stack)
            assert await svc._run_git_batch([comp]) is True
        state = svc._read_state()["BlocksScreen"]
        assert state["last_good"] == "b" * 40  # anchors survive the update
        assert state["golden"] == "c" * 40
        assert state["prev_hash"] == "a" * 40

    @pytest.mark.asyncio
    async def test_single_update_preserves_self_heal_anchors(self, tmp_path):
        comp = self._git(tmp_path, "BlocksScreen", "BlocksScreen.service")
        svc = self._seeded_svc(tmp_path, comp)
        with ExitStack() as stack:
            self._happy_patches(stack)
            assert await svc._run_git_update(comp) is True
        state = svc._read_state()["BlocksScreen"]
        assert state["last_good"] == "b" * 40
        assert state["golden"] == "c" * 40

    @pytest.mark.asyncio
    async def test_single_update_dead_branch_errors_without_stranding(self, tmp_path):
        comp = self._git(tmp_path, "klipper")
        comp.branch = "wip/deleted"
        cb = MagicMock()
        svc = UpdateService(callback=cb)
        svc._components = [comp]
        svc._state_path = tmp_path / "state.json"
        svc._inflight_path = tmp_path / "inflight.json"
        with (
            patch("updater.service.git_get_hash", return_value="a" * 40),
            patch(
                "updater.service._assert_https_remote",
                return_value=(True, "https://x"),
            ),
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch("updater.service.git_ref_hash", return_value=""),
            patch("updater.service.git_checkout") as mock_checkout,
        ):
            assert await svc._run_git_update(comp) is False
        mock_checkout.assert_not_called()  # never switched onto the dead branch
        assert not (tmp_path / "inflight.json").exists()
        assert "not found" in cb.on_error.call_args[0][1]

    @pytest.mark.asyncio
    async def test_supervise_ui_survives_handler_exception(self):
        svc = UpdateService()
        seen: list[int] = []

        async def fake_nrestarts(_svc=None):
            seen.append(1)
            if len(seen) >= 2:
                raise asyncio.CancelledError  # end the loop after the second pass
            return 99

        with (
            patch("updater.service._NRESTARTS_POLL_INTERVAL_S", 0.001),
            patch("updater.service.get_service_nrestarts", side_effect=fake_nrestarts),
            patch.object(UpdateService, "_check_crash_loop", return_value=True),
            patch.object(
                UpdateService, "_handle_crash_loop", side_effect=RuntimeError("boom")
            ),
            pytest.raises(asyncio.CancelledError),
        ):
            await svc.supervise_ui()
        assert len(seen) == 2  # the loop survived the first pass exception

    @pytest.mark.asyncio
    async def test_recover_tolerates_corrupt_state_shapes(self, tmp_path):
        comp = self._git(tmp_path, "klipper")
        svc = UpdateService(callback=MagicMock())
        svc._components = [comp]
        svc._state_path = tmp_path / "state.json"
        svc._state_path.write_text("[1, 2, 3]")  # valid JSON, wrong shape
        assert await svc.recover("klipper") is False
        svc._state_path.write_text('{"klipper": "not-a-dict"}')
        assert await svc.recover("klipper") is False

    @pytest.mark.asyncio
    async def test_revert_inflight_tolerates_corrupt_values(self, tmp_path):
        comp = self._git(tmp_path, "klipper")
        svc = UpdateService(callback=MagicMock())
        svc._components = [comp]
        svc._inflight_path = tmp_path / "inflight.json"
        svc._inflight_path.write_text('{"klipper": 42, "ghost": null}')
        with patch("updater.service.git_reset_to_hash") as mock_reset:
            await svc._revert_inflight()  # must not raise
        mock_reset.assert_not_called()

    @pytest.mark.asyncio
    async def test_reclone_invalidates_cached_pip_path(self, tmp_path):
        comp = self._git(tmp_path, "Spoolman", "Spoolman.service")
        comp.url = "https://github.com/test/spoolman"
        svc = UpdateService()
        svc._component_pip_cache[str(comp.path)] = "/stale/.venv/bin/pip"

        async def fake_clone(url, dest, branch, filter_spec=""):
            Path(dest).mkdir()
            (Path(dest) / ".git").mkdir()
            return (True, "")

        with patch("updater.service.git_clone", side_effect=fake_clone):
            assert await svc._reclone_component(comp) is True
        assert str(comp.path) not in svc._component_pip_cache

    @pytest.mark.asyncio
    async def test_update_all_returns_true_only_when_all_succeed(self, tmp_path):
        good = self._git(tmp_path, "klipper")
        for batch_result, expected in ((True, True), (False, False)):
            with (
                patch.object(UpdateService, "_preflight_fetch", return_value=set()),
                patch.object(
                    UpdateService, "_run_git_batch", return_value=batch_result
                ),
            ):
                svc = UpdateService()
                svc._components = [good]
                assert await svc.update_all() is expected


class TestUpdaterDowngradeGuard:
    """Refuse switching the host onto a tree without the updater (field brick)."""

    def _bs(self, tmp_path: Path) -> ComponentConfig:
        path = tmp_path / "BlocksScreen"
        (path / ".git").mkdir(parents=True)
        return ComponentConfig(
            name="BlocksScreen",
            kind="git",
            path=path,
            service="BlocksScreen.service",
            branch="main",
        )

    @pytest.mark.asyncio
    async def test_stage_refuses_target_without_updater(self, tmp_path):
        comp = self._bs(tmp_path)
        svc = UpdateService(callback=MagicMock())
        svc._components = [comp]
        with (
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch("updater.service.git_ref_hash", return_value="a" * 40),
            # target lacks updater/
            patch("updater.service.git_tree_has_path", return_value=False),
            patch("updater.service.git_checkout") as mock_checkout,
        ):
            ok, reason = await svc._stage_component(comp)
        assert ok is False
        assert "refusing" in reason
        mock_checkout.assert_not_called()  # never switched onto the brick

    @pytest.mark.asyncio
    async def test_stage_refuses_crash_looped_target(self, tmp_path):
        comp = self._bs(tmp_path)
        svc = UpdateService(callback=MagicMock())
        svc._components = [comp]
        svc._state_path = tmp_path / "state.json"
        svc._bad_commit_path.write_text("a" * 40 + "\n")
        with (
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch("updater.service.git_ref_hash", return_value="a" * 40),
            patch("updater.service.git_tree_has_path", return_value=True),
            patch("updater.service.git_checkout") as mock_checkout,
        ):
            ok, reason = await svc._stage_component(comp)
        assert (ok, reason) == (False, updater_service._REFUSE_BAD_COMMIT)
        mock_checkout.assert_not_called()

    @pytest.mark.asyncio
    async def test_stage_allows_target_with_updater(self, tmp_path):
        comp = self._bs(tmp_path)
        svc = UpdateService(callback=MagicMock())
        svc._components = [comp]
        with (
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch("updater.service.git_ref_hash", return_value="a" * 40),
            patch("updater.service.git_tree_has_path", return_value=True),
            patch("updater.service.git_checkout", return_value=(True, "")) as mc,
            patch("updater.service.git_reset_to_hash", return_value=(True, "")),
        ):
            ok, _ = await svc._stage_component(comp)
        assert ok is True
        mc.assert_called_once()

    @pytest.mark.asyncio
    async def test_stage_resets_the_guarded_sha_when_fetch_moves_ref(self, tmp_path):
        """A fetch landing between guard and reset must not swap in an unchecked tree."""
        comp = self._bs(tmp_path)
        svc = UpdateService(callback=MagicMock())
        svc._components = [comp]
        refs = {"origin/main": "a" * 40}
        landed: list[str] = []

        async def fake_tree(_path, ref, _marker):
            ok = refs.get(ref, ref) == "a" * 40  # only the checked tip has updater/
            refs["origin/main"] = "b" * 40  # concurrent fetch: markerless new tip
            return ok

        async def fake_reset(_path, ref):
            landed.append(refs.get(ref, ref))
            return (True, "")

        with (
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch("updater.service.git_ref_hash", side_effect=lambda _p, r: refs[r]),
            patch("updater.service.git_tree_has_path", side_effect=fake_tree),
            patch("updater.service.git_checkout", return_value=(True, "")),
            patch("updater.service.git_reset_to_hash", side_effect=fake_reset),
        ):
            ok, _ = await svc._stage_component(comp)
        assert ok is True
        assert landed == ["a" * 40]

    @pytest.mark.asyncio
    async def test_single_update_refusal_no_rollback_clears_marker(self, tmp_path):
        comp = self._bs(tmp_path)
        cb = MagicMock()
        svc = UpdateService(callback=cb)
        svc._components = [comp]
        svc._state_path = tmp_path / "state.json"
        svc._inflight_path = tmp_path / "inflight.json"
        with (
            patch("updater.service.git_get_hash", return_value="a" * 40),
            patch(
                "updater.service._assert_https_remote",
                return_value=(True, "https://x"),
            ),
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch("updater.service.git_ref_hash", return_value="a" * 40),
            patch("updater.service.git_tree_has_path", return_value=False),
            patch("updater.service.git_reset_to_hash") as mock_reset,
        ):
            assert await svc._run_git_update(comp) is False
        mock_reset.assert_not_called()  # nothing moved: no rollback
        assert not (tmp_path / "inflight.json").exists()
        assert "refusing" in cb.on_error.call_args[0][1]
        lines = svc._history_path.read_text().splitlines()
        events = [e for e in map(json.loads, lines) if e["event"].startswith("update_")]
        assert [e["event"] for e in events] == ["update_start", "update_aborted"]
        assert "refusing" in events[1]["reason"]

    @pytest.mark.asyncio
    async def test_batch_drops_host_keeps_others(self, tmp_path):
        bs = self._bs(tmp_path)
        klip_path = tmp_path / "klipper"
        (klip_path / ".git").mkdir(parents=True)
        klip = ComponentConfig(
            name="klipper", kind="git", path=klip_path, service="klipper.service"
        )
        cb = MagicMock()
        svc = UpdateService(callback=cb)
        svc._components = [klip, bs]
        svc._state_path = tmp_path / "state.json"
        svc._inflight_path = tmp_path / "inflight.json"

        async def fake_tree(path, ref, repo_path):
            return "klipper" in str(path)  # only klipper target has updater/

        with (
            patch("updater.service.git_get_hash", return_value="a" * 40),
            patch(
                "updater.service._assert_https_remote",
                return_value=(True, "https://x"),
            ),
            patch("updater.service.git_fetch", return_value=(True, "")),
            patch("updater.service.git_ref_hash", return_value="a" * 40),
            patch("updater.service.git_tree_has_path", side_effect=fake_tree),
            patch("updater.service.git_checkout", return_value=(True, "")),
            patch("updater.service.git_reset_to_hash", return_value=(True, "")),
            patch(
                "updater.service.UpdateService._install_dependencies",
                return_value=(True, ""),
            ),
            patch("updater.service.run_hook", return_value=(True, "")),
            patch("updater.service.restart_service", return_value=(True, "")),
            patch("updater.service.wait_for_service_active", return_value=True),
            patch.object(UpdateService, "_apply_deferred_restart", new=AsyncMock()),
        ):
            result = await svc._run_git_batch([klip, bs])
        assert result is False  # BlocksScreen dropped
        done = {c.args[0]: c.args[1] for c in cb.on_component_done.call_args_list}
        assert done == {"klipper": True, "BlocksScreen": False}


def _git_run(repo: Path, *args: str) -> str:
    """Run git in repo with a throwaway identity and no signing."""
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
        + ["-c", "commit.gpgsign=false", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class TestPinnedCheckoutIsEnforced:
    """A pinned repo (Happy-Hare v3) is put back on its pin whatever the user did to it."""

    def _clone(self, tmp_path: Path) -> tuple[Path, dict[str, str]]:
        """Clone of an origin with v3 (old -> pin -> v3tip) and main (old -> v4)."""
        src = tmp_path / "src"
        src.mkdir()
        _git_run(src, "init", "-q", "-b", "v3")
        shas = {}
        for n in ("old", "pin", "v3tip"):
            (src / "f.txt").write_text(n)
            _git_run(src, "add", "f.txt")
            _git_run(src, "commit", "-q", "-m", n)
            shas[n] = _git_run(src, "rev-parse", "HEAD")
        _git_run(src, "checkout", "-q", "-b", "main", shas["old"])
        (src / "f.txt").write_text("v4")
        _git_run(src, "commit", "-q", "-am", "v4")
        shas["v4"] = _git_run(src, "rev-parse", "HEAD")
        _git_run(tmp_path, "clone", "-q", "-b", "v3", str(src), "Happy-Hare")
        return tmp_path / "Happy-Hare", shas

    def _tamper(self, repo: Path, shas: dict[str, str], how: str) -> None:
        """Leave the checkout the way a user might."""
        if how == "edited":
            _git_run(repo, "reset", "-q", "--hard", shas["pin"])
            (repo / "f.txt").write_text("user edit")
        elif how == "v4":
            _git_run(repo, "checkout", "-q", "main")
        else:
            _git_run(repo, "reset", "-q", "--hard", shas[how])

    def _comp(self, repo: Path, pin: str) -> ComponentConfig:
        return ComponentConfig(
            name="Happy-Hare",
            kind="git",
            path=repo,
            branch="v3",
            version=pin,
            reset_mode="hard",
        )

    @pytest.mark.asyncio
    async def test_clean_checkout_on_pin_is_current(self, tmp_path):
        repo, shas = self._clone(tmp_path)
        _git_run(repo, "reset", "-q", "--hard", shas["pin"])
        status = await updater_service.check_git_status(
            "Happy-Hare", repo, "v3", shas["pin"], skip_fetch=True
        )
        assert status.needs_update is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("how", ["edited", "v4", "v3tip", "old"])
    async def test_tampered_checkout_needs_update(self, tmp_path, how):
        repo, shas = self._clone(tmp_path)
        self._tamper(repo, shas, how)
        status = await updater_service.check_git_status(
            "Happy-Hare", repo, "v3", shas["pin"], skip_fetch=True
        )
        assert status.needs_update is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("how", ["edited", "v4", "v3tip", "old"])
    async def test_apply_puts_tampered_checkout_back_on_pin(self, tmp_path, how):
        repo, shas = self._clone(tmp_path)
        self._tamper(repo, shas, how)
        svc = UpdateService(callback=MagicMock())
        ok, err = await svc._stage_apply_ref(
            self._comp(repo, shas["pin"]), shas["v3tip"]
        )
        assert (ok, err) == (True, "")
        assert _git_run(repo, "rev-parse", "HEAD") == shas["pin"]
        assert _git_run(repo, "branch", "--show-current") == "v3"
        assert _git_run(repo, "status", "--porcelain", "--untracked-files=no") == ""


class TestSyncMoonraker:
    @pytest.mark.asyncio
    async def test_refreshes_only_repos_moonraker_has_stale(self, tmp_path):
        head, old = "b" * 40, "a" * 40
        svc = UpdateService()
        svc._components = [
            ComponentConfig(name=n, kind="git", path=tmp_path / n, order=i)
            for i, n in enumerate(("BlocksScreen", "klipper", "Happy-Hare"))
        ] + [ComponentConfig(name="system", kind="apt", order=9)]
        recorded = {"BlocksScreen": old, "klipper": head, "system": old}
        refresh = AsyncMock(return_value=head)
        with (
            patch("updater.service.moonraker_repo_hashes", return_value=recorded),
            patch("updater.service.moonraker_refresh_repo", refresh),
            patch("updater.service.git_get_hash", return_value=head),
        ):
            assert await svc.sync_moonraker() is True
        refresh.assert_awaited_once_with("BlocksScreen")

    @pytest.mark.asyncio
    async def test_refused_or_unreachable_asks_for_retry(self, tmp_path):
        svc = UpdateService()
        svc._components = [
            ComponentConfig(name="klipper", kind="git", path=tmp_path, order=1)
        ]
        with (
            patch("updater.service.moonraker_repo_hashes", return_value=None),
        ):
            assert await svc.sync_moonraker() is False
        with (
            patch(
                "updater.service.moonraker_repo_hashes",
                return_value={"klipper": "a" * 40},
            ),
            patch("updater.service.moonraker_refresh_repo", return_value=None),
            patch("updater.service.git_get_hash", return_value="b" * 40),
        ):
            assert await svc.sync_moonraker() is False

    @pytest.mark.asyncio
    async def test_unrecorded_head_gives_up_until_head_moves(self, tmp_path):
        # No upstream or offline: Moonraker answers but records "?", retrying is futile.
        svc = UpdateService()
        svc._components = [
            ComponentConfig(name="klipper", kind="git", path=tmp_path, order=1)
        ]
        refresh = AsyncMock(return_value="?")
        heads = ["b" * 40, "b" * 40, "c" * 40]
        with (
            patch(
                "updater.service.moonraker_repo_hashes",
                return_value={"klipper": "?"},
            ),
            patch("updater.service.moonraker_refresh_repo", refresh),
            patch("updater.service.git_get_hash", side_effect=heads),
        ):
            assert await svc.sync_moonraker() is True
            assert await svc.sync_moonraker() is True
            assert refresh.await_count == 1
            assert await svc.sync_moonraker() is True
        assert refresh.await_count == 2


class TestDiskFull:
    """A full disk cancels the update after a reclaim attempt and tells the UI why."""

    def _comps(self, tmp_path: Path) -> list[ComponentConfig]:
        path = tmp_path / "BlocksScreen"
        (path / ".git").mkdir(parents=True)
        return [
            ComponentConfig(name="system", kind="apt", order=1),
            ComponentConfig(name="BlocksScreen", kind="git", path=path, order=99),
        ]

    @pytest.mark.asyncio
    async def test_still_full_after_reclaim_cancels_with_disk_full(
        self, tmp_path, disk
    ):
        disk.free.return_value = 50.0
        errors: list[tuple[str, str]] = []
        cb = MagicMock()
        cb.on_error.side_effect = lambda n, r: errors.append((n, r))
        with (
            patch("updater.service.UpdateService._preflight_fetch") as m_fetch,
            patch("updater.service.UpdateService._run_git_batch") as m_batch,
            patch("updater.service.UpdateService._run_apt_update") as m_apt,
        ):
            svc = UpdateService(callback=cb)
            svc._components = self._comps(tmp_path)
            assert await svc.update_all() is False
        disk.reclaim.assert_awaited_once()
        m_fetch.assert_not_called()
        m_batch.assert_not_called()
        m_apt.assert_not_called()
        assert [n for n, _ in errors] == ["system", "BlocksScreen"]
        assert all(r.startswith(DISK_FULL) for _, r in errors)

    @pytest.mark.asyncio
    async def test_space_used_by_apt_stops_git_before_it_starts(self, tmp_path, disk):
        disk.free.side_effect = [900.0, 50.0, 50.0]
        errors: list[tuple[str, str]] = []
        cb = MagicMock()
        cb.on_error.side_effect = lambda n, r: errors.append((n, r))
        with (
            patch("updater.service.UpdateService._preflight_fetch", return_value={}),
            patch("updater.service.UpdateService._run_git_batch") as m_batch,
            patch("updater.service.UpdateService._run_apt_update", return_value=True),
        ):
            svc = UpdateService(callback=cb)
            svc._components = self._comps(tmp_path)
            assert await svc.update_all() is False
        m_batch.assert_not_called()
        assert [n for n, r in errors if r.startswith(DISK_FULL)] == ["BlocksScreen"]

    @pytest.mark.asyncio
    async def test_reclaim_frees_enough_proceeds(self, tmp_path, disk):
        disk.free.side_effect = [50.0, 900.0, 900.0]
        with (
            patch("updater.service.UpdateService._preflight_fetch", return_value={}),
            patch("updater.service.UpdateService._run_git_batch") as m_batch,
            patch("updater.service.UpdateService._run_apt_update"),
        ):
            svc = UpdateService()
            svc._components = self._comps(tmp_path)
            await svc.update_all()
        disk.reclaim.assert_awaited_once()
        m_batch.assert_called_once()

    @pytest.mark.asyncio
    async def test_inode_exhaustion_refuses(self, tmp_path, disk):
        """GAP-7: free MB but no free inodes is still a full disk."""
        disk.inodes.return_value = 500.0
        cb = MagicMock()
        svc = UpdateService(callback=cb)
        svc._components = self._comps(tmp_path)
        assert await svc._ensure_disk_space(svc._components) is False
        disk.reclaim.assert_awaited_once()
        reason = cb.on_error.call_args[0][1]
        assert reason.startswith(DISK_FULL) and "file slots" in reason

    def test_inodes_unbounded_without_inode_table(self):
        st = MagicMock(f_files=0, f_favail=0)
        executor = importlib.import_module("updater.executor")
        with patch.object(executor.os, "statvfs", return_value=st):
            assert executor.free_disk_inodes(Path("/")) == float("inf")

    @pytest.mark.asyncio
    async def test_single_component_update_is_gated(self, tmp_path, disk):
        disk.free.return_value = 50.0
        with patch("updater.service.UpdateService._run_git_update") as m_git:
            svc = UpdateService()
            svc._components = self._comps(tmp_path)
            assert await svc.update_component("BlocksScreen") is False
        m_git.assert_not_called()


class TestGitSelfHeal:
    """BUG-15/16/17, GAP-9, OBS-7, OBS-18: git faults heal inside the press or boot."""

    _CORRUPT = "error: inflate: data stream error (incorrect header check)"

    def _comp(self, tmp_path: Path, **kw) -> ComponentConfig:
        path = tmp_path / "klipper"
        path.mkdir()
        return ComponentConfig(
            name="klipper", kind="git", path=path, branch="master", **kw
        )

    def _svc(self, tmp_path: Path, comp: ComponentConfig) -> UpdateService:
        svc = UpdateService()
        svc._components = [comp]
        svc._history_path = tmp_path / "history.jsonl"
        return svc

    def _events(self, svc: UpdateService) -> list[tuple[str, str]]:
        lines = svc._history_path.read_text().splitlines()
        return [(e["event"], e.get("detail", "")) for e in map(json.loads, lines)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("repair", "reclone", "ok", "events"),
        [
            ((True, "repaired"), False, True, [("repair", "repaired")]),
            ((False, "still corrupt"), True, True, [("repair", "recloned")]),
            ((False, "still corrupt"), False, False, []),
            ((False, f"{DISK_FULL}: no room"), True, False, []),
        ],
    )
    async def test_corrupt_op_repairs_or_reclones_then_retries(
        self, tmp_path, repair, reclone, ok, events
    ):
        comp = self._comp(tmp_path)
        svc = self._svc(tmp_path, comp)
        op = AsyncMock(side_effect=[(False, self._CORRUPT), (True, "")])
        with (
            patch("updater.service.git_has_corruption", AsyncMock(return_value=True)),
            patch("updater.service.git_repair", AsyncMock(return_value=repair)) as rep,
            patch.object(
                svc, "_reclone_component", AsyncMock(return_value=reclone)
            ) as rec,
        ):
            res, _ = await svc._git_op_with_repair(comp, op)
        assert res is ok
        # A full card skips the reclone, which needs the same room.
        recloned = not repair[0] and not repair[1].startswith(DISK_FULL)
        assert rec.await_count == int(recloned)
        assert op.await_count == (2 if ok else 1)
        rep.assert_awaited_once_with(comp.path, "master", hint=self._CORRUPT)
        assert (self._events(svc) if events else []) == events

    @pytest.mark.asyncio
    async def test_non_corrupt_failure_is_returned_untouched(self, tmp_path):
        comp = self._comp(tmp_path)
        svc = self._svc(tmp_path, comp)
        op = AsyncMock(return_value=(False, "would be overwritten by checkout"))
        with (
            patch("updater.service.git_has_corruption", AsyncMock(return_value=False)),
            patch("updater.service.git_repair", AsyncMock()) as rep,
        ):
            assert await svc._git_op_with_repair(comp, op) == (
                False,
                "would be overwritten by checkout",
            )
        rep.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_hard_mode_backs_up_edits_before_checkout_and_reset(self, tmp_path):
        comp = self._comp(tmp_path, reset_mode="hard")
        svc = self._svc(tmp_path, comp)
        order = MagicMock()
        with (
            patch("updater.service.git_stash_backup", AsyncMock(return_value="")) as b,
            patch(
                "updater.service.git_checkout", AsyncMock(return_value=(True, ""))
            ) as co,
            patch(
                "updater.service.git_reset_to_hash", AsyncMock(return_value=(True, ""))
            ) as rs,
        ):
            order.attach_mock(b, "backup")
            order.attach_mock(co, "checkout")
            order.attach_mock(rs, "reset")
            assert await svc._stage_apply_ref(comp, "a" * 40) == (True, "")
        assert [c[0] for c in order.mock_calls] == ["backup", "checkout", "reset"]
        co.assert_awaited_once_with(comp.path, "master", force=True)

    @pytest.mark.asyncio
    async def test_boot_fixes_garbage_head_offline_without_fetch(self, tmp_path):
        comp = self._comp(tmp_path)
        svc = self._svc(tmp_path, comp)
        with (
            patch(
                "updater.service.git_get_hash", AsyncMock(side_effect=["", "a" * 40])
            ),
            patch("updater.service.repair_git_files", return_value=["HEAD"]),
            patch("updater.service.git_repair", AsyncMock()) as rep,
        ):
            assert await svc._boot_repair_component(comp) is False
        rep.assert_not_awaited()
        assert self._events(svc) == [("repair", "HEAD")]

    @pytest.mark.asyncio
    async def test_boot_clears_stranded_locks_on_a_healthy_repo(self, tmp_path):
        comp = self._comp(tmp_path)
        svc = self._svc(tmp_path, comp)
        with (
            patch("updater.service.clear_boot_git_locks", return_value=["index.lock"]),
            patch("updater.service.git_get_hash", AsyncMock(return_value="a" * 40)),
        ):
            assert await svc._boot_repair_component(comp) is False
        assert self._events(svc) == [("repair", "index.lock")]

    @pytest.mark.asyncio
    async def test_boot_revert_resets_the_tree_after_a_ref_repair(self, tmp_path):
        comp = self._comp(tmp_path)
        svc = self._svc(tmp_path, comp)
        svc._inflight_path = tmp_path / "inflight.json"
        svc._write_inflight({"klipper": "a" * 40})
        with (
            patch("updater.service.repair_git_files", return_value=["ref"]) as fix,
            patch("updater.service.git_get_hash", AsyncMock(return_value="a" * 40)),
            patch(
                "updater.service.git_reset_to_hash", AsyncMock(return_value=(True, ""))
            ) as rs,
        ):
            await svc._revert_inflight()
        fix.assert_called_once_with(comp.path, "master")
        rs.assert_awaited_once_with(comp.path, "a" * 40)
        assert svc._read_inflight() == {}

    @pytest.mark.asyncio
    async def test_reclone_keeps_the_partial_clone_filter(self, tmp_path):
        comp = self._comp(tmp_path, url="https://github.com/test/klipper")
        svc = self._svc(tmp_path, comp)
        with (
            patch(
                "updater.service.git_partial_filter",
                AsyncMock(return_value="blob:none"),
            ),
            patch(
                "updater.service.git_clone", AsyncMock(return_value=(True, ""))
            ) as clone,
        ):
            assert await svc._reclone_into_tmp(comp, tmp_path / "tmp") is True
        clone.assert_awaited_once_with(
            comp.url, tmp_path / "tmp", "master", "blob:none"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("has_git", "origin", "expected"),
        [
            (
                True,
                "https://github.com/fork/klipper",
                "https://github.com/fork/klipper",
            ),
            (True, "", "https://github.com/test/klipper"),
            (
                True,
                "git@github.com:fork/klipper.git",
                "https://github.com/test/klipper",
            ),
            (
                False,
                "https://github.com/fork/klipper",
                "https://github.com/test/klipper",
            ),
        ],
    )
    async def test_reclone_source_prefers_the_https_origin(
        self, tmp_path, has_git, origin, expected
    ):
        comp = self._comp(tmp_path, url="https://github.com/test/klipper")
        if has_git:
            (comp.path / ".git").mkdir()
        with patch(
            "updater.service.git_config_origin_url", AsyncMock(return_value=origin)
        ) as get_url:
            source = await UpdateService._reclone_source(comp)
        assert (source.url, source.path) == (expected, comp.path)
        assert get_url.await_count == int(has_git)

    @pytest.mark.asyncio
    async def test_reclone_clones_and_records_the_origin_url(self, tmp_path):
        comp = self._comp(tmp_path, url="https://github.com/test/klipper")
        (comp.path / ".git").mkdir()
        svc = self._svc(tmp_path, comp)
        fork = "https://github.com/fork/klipper"
        with (
            patch(
                "updater.service.git_config_origin_url", AsyncMock(return_value=fork)
            ),
            patch("updater.service.git_export_stash_backup", AsyncMock()),
            patch.object(svc, "_reclone_into_tmp", AsyncMock(return_value=True)) as rc,
            patch.object(svc, "_reclone_swap", AsyncMock(return_value=True)),
        ):
            assert await svc._reclone_component(comp) is True
        assert rc.await_args.args[0].url == fork
        event = json.loads(svc._history_path.read_text().splitlines()[-1])
        assert (event["event"], event["url"]) == ("reclone", fork)
