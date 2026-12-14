import asyncio
import json
from contextlib import nullcontext
from functools import partial
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from updater.models import ComponentStatus


class TestUpdaterInterfaceImport:
    def test_importable(self):
        from updater.dbus_service import UpdaterInterface

        assert UpdaterInterface is not None


class TestDbusProgressCallback:
    def _make_cb(self):
        from updater.dbus_service import DbusProgressCallback

        mock_iface = MagicMock()
        return DbusProgressCallback(mock_iface), mock_iface

    def test_on_step_emits_signal(self):
        cb, iface = self._make_cb()
        cb.on_step("klipper", 1, 5)
        iface.step_complete.emit.assert_called_once_with(("klipper", 1, 5))

    def test_on_component_done_emits_signal(self):
        cb, iface = self._make_cb()
        cb.on_component_done("klipper", True)
        iface.component_done.emit.assert_called_once_with(("klipper", True))

    def test_on_committed_emits_signal(self):
        cb, iface = self._make_cb()
        cb.on_committed(True)
        iface.committed_changed.emit.assert_called_once_with((True,))

    def test_on_error_emits_signal(self):
        cb, iface = self._make_cb()
        cb.on_error("klipper", "network")
        iface.error.emit.assert_called_once_with(("klipper", "network"))

    def test_on_rollback_emits_signal(self):
        cb, iface = self._make_cb()
        cb.on_rollback("klipper", True)
        iface.rollback.emit.assert_called_once_with(("klipper", True))

    def test_on_recover_emits_signal(self):
        cb, iface = self._make_cb()
        cb.on_recover("klipper", False)
        iface.recover_done.emit.assert_called_once_with(("klipper", False))


class TestStatusWire:
    def test_unset_new_field_is_left_off_for_old_uis(self):
        assert "reboot_required" not in ComponentStatus(name="s", kind="apt").to_wire()

    def test_round_trip_keeps_a_set_field_and_drops_unknown_keys(self):
        wire = ComponentStatus(name="s", kind="apt", reboot_required=True).to_wire()
        parsed = ComponentStatus.from_wire({**wire, "added_later": 1})
        assert parsed == ComponentStatus(name="s", kind="apt", reboot_required=True)


class TestUpdaterDbusService:
    @pytest.mark.asyncio
    async def test_set_busy_emits_on_true_transition(self, svc):
        svc._set_busy(True)
        svc.busy_changed.emit.assert_called_once_with((True,))

    @pytest.mark.asyncio
    async def test_set_busy_no_emit_on_same_value(self, svc):
        svc._set_busy(True)
        svc.busy_changed.emit.reset_mock()
        svc._set_busy(True)
        svc.busy_changed.emit.assert_not_called()

    @pytest.mark.asyncio
    async def test_set_busy_emits_false_after_true(self, svc):
        svc._busy = True
        svc._set_busy(False)
        svc.busy_changed.emit.assert_called_once_with((False,))

    @pytest.mark.asyncio
    async def test_update_all_delegates_and_resets_busy(self, svc):
        await svc.update_all()
        await asyncio.sleep(0)
        svc._svc.update_all.assert_called_once()
        assert svc._busy is False

    @pytest.mark.asyncio
    async def test_update_component_delegates(self, svc):
        await svc.update_component("moonraker")
        await asyncio.sleep(0)
        svc._svc.update_component.assert_called_once_with("moonraker")

    @pytest.mark.asyncio
    async def test_request_status_emits_status_ready(self, svc):
        await svc.request_status()
        await asyncio.sleep(0)
        svc.status_ready.emit.assert_called_once()
        json_str = svc.status_ready.emit.call_args[0][0][0]
        data = json.loads(json_str)
        assert "klipper" in data
        assert data["klipper"]["commits_behind"] == 2

    @pytest.mark.asyncio
    async def test_emit_status_always_emits_on_check_failure(self, svc):
        svc._svc.check_status = AsyncMock(side_effect=RuntimeError("git fail"))
        await svc._emit_status()
        svc.status_ready.emit.assert_called_once()
        payload = json.loads(svc.status_ready.emit.call_args[0][0][0])
        assert isinstance(payload, dict)


class TestServiceRestartRollback:
    @pytest.mark.asyncio
    async def test_update_component_rolls_back_on_restart_failure(self):
        """If restart_service fails, _run_git_update must rollback, not emit done(True)."""
        import asyncio
        import logging
        from pathlib import Path
        from unittest.mock import AsyncMock

        from updater.models import ComponentConfig
        from updater.service import UpdateService

        cfg = ComponentConfig(
            name="klipper",
            kind="git",
            path=Path("/tmp/fake_klipper"),
            service="klipper.service",
        )

        svc_obj = UpdateService.__new__(UpdateService)
        svc_obj._components = [cfg]
        svc_obj._git_lock = asyncio.Lock()
        svc_obj._last_status_time = 0.0
        svc_obj._fetch_times = {}
        svc_obj._component_pip_cache = {}
        svc_obj._state_path = Path("/tmp/test_state.json")
        svc_obj.poll_interval = 86400.0

        done_calls = []
        error_calls = []

        class _CB:
            def on_step(self, name, step, total):
                pass

            def on_component_done(self, name, success):
                done_calls.append(success)

            def on_error(self, name, reason):
                error_calls.append(reason)

            def on_rollback(self, name, success):
                pass

            def on_recover(self, name, success):
                pass

        svc_obj._callback = _CB()
        svc_obj._log = logging.getLogger("test")

        with (
            patch("updater.service.git_get_hash", AsyncMock(return_value="abc1234")),
            patch("updater.service.git_fetch", AsyncMock(return_value=(True, ""))),
            patch("updater.service.git_pull", AsyncMock(return_value=(True, ""))),
            patch(
                "updater.service.UpdateService._install_dependencies",
                AsyncMock(return_value=(True, "")),
            ),
            patch("updater.service.run_hook", AsyncMock(return_value=(True, ""))),
            patch(
                "updater.service.restart_service",
                AsyncMock(return_value=(False, "permission denied")),
            ),
            patch(
                "updater.service.git_reset_to_hash", AsyncMock(return_value=(True, ""))
            ),
        ):
            result = await svc_obj._run_git_update(cfg)

        assert result is False
        assert True not in done_calls  # must NOT emit done(True)


def test_build_parser_accepts_daemon():
    from updater.__main__ import build_parser

    args = build_parser().parse_args(["daemon"])
    assert args.command == "daemon"


class TestCancelAwaitsCleanup:
    @pytest.mark.asyncio
    async def test_cancel_busy_false_only_after_task_done(self, svc):
        """_set_busy(False) must not fire before cancelled task's finally block."""
        busy_sequence = []

        async def slow_update():
            try:
                await asyncio.sleep(10)
            finally:
                busy_sequence.append("task_finally")

        svc._busy = True
        task = asyncio.create_task(slow_update(), name="update_test")
        svc._background_tasks = {task}

        def tracking_set_busy(busy):
            busy_sequence.append(f"set_busy({busy})")
            svc._busy = busy

        svc._set_busy = tracking_set_busy

        # Let task start and enter sleep before cancelling
        await asyncio.sleep(0.01)

        await svc.cancel()

        assert "task_finally" in busy_sequence
        assert "set_busy(False)" in busy_sequence
        finally_idx = busy_sequence.index("task_finally")
        busy_idx = busy_sequence.index("set_busy(False)")
        assert finally_idx < busy_idx


class TestEmitStatusErrorFallback:
    @pytest.mark.asyncio
    async def test_emits_error_status_per_component_on_check_failure(self, svc):
        """When check_status raises, status_ready must contain per-component error entries."""
        from pathlib import Path

        from updater.models import ComponentConfig

        svc._svc.check_status = AsyncMock(side_effect=RuntimeError("boom"))
        svc._svc._components = [
            ComponentConfig(name="klipper", kind="git", path=Path("/tmp/k")),
            ComponentConfig(name="system", kind="apt"),
        ]
        svc._status_check_in_progress = False

        await svc._emit_status()

        assert svc.status_ready.emit.called
        payload_str = svc.status_ready.emit.call_args[0][0][0]
        payload = json.loads(payload_str)
        assert "klipper" in payload
        assert "system" in payload
        assert payload["klipper"]["error"] is not None
        assert "boom" in payload["klipper"]["error"]


class TestStatusPendingFlag:
    @pytest.mark.asyncio
    async def test_request_status_while_in_progress_queues_retry(self, svc):
        """When _emit_status is called while already in progress, it should queue a retry."""
        svc._status_check_in_progress = True
        svc._status_pending = False

        # Call _emit_status while in progress
        await svc._emit_status()

        # Should have set the pending flag
        assert svc._status_pending is True

    @pytest.mark.asyncio
    async def test_emit_status_spawns_pending_retry_on_completion(self, svc):
        """When _emit_status completes with _status_pending=True, it should spawn a retry."""
        svc._status_check_in_progress = False
        svc._status_pending = True
        spawned_tasks = []

        original_spawn = svc._spawn

        def mock_spawn(coro, *, name=None):
            spawned_tasks.append(name)
            return original_spawn(coro, name=name)

        svc._spawn = mock_spawn

        await svc._emit_status()

        # Should have spawned a pending_status task
        assert "pending_status" in spawned_tasks
        # Should have cleared the flag
        assert svc._status_pending is False


@pytest.mark.usefixtures("reconciled")
class TestPollIntervalUsage:
    @pytest.mark.asyncio
    async def test_periodic_status_check_uses_poll_interval(self, svc):
        """_periodic_status_check must use self._svc.poll_interval, not hardcoded 86_400."""
        svc._svc.poll_interval = 42.0
        svc._svc.check_status = AsyncMock(return_value={"klipper": MagicMock()})

        task = asyncio.create_task(svc._periodic_status_check())
        await asyncio.sleep(3.5)  # pass initial sleep
        await asyncio.sleep(0.1)  # allow first emit

        # Verify first sleep happened (3 seconds), then poll interval scheduled
        # by checking the task is still running (hasn't timed out waiting 86_400)
        assert not task.done()

        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _record_sleeps(self, svc, count=2):
        """Drive _periodic_status_check with a stubbed sleep, returning the delays it asked for."""
        from updater import dbus_service

        sleeps: list[float] = []

        async def fake_sleep(delay):
            sleeps.append(delay)
            if len(sleeps) >= count:
                raise asyncio.CancelledError

        with (
            patch.object(dbus_service.asyncio, "sleep", fake_sleep),
            pytest.raises(asyncio.CancelledError),
        ):
            await svc._periodic_status_check()
        sleeps.pop(0)  # startup settle delay, 0 or _BOOT_DELAY_S by uptime
        return sleeps

    @pytest.mark.asyncio
    async def test_periodic_check_retries_soon_on_fetch_failure(self, svc):
        """A failing git fetch must re-poll at the retry interval, not hide updates for a full poll."""
        from updater import dbus_service

        svc._svc.poll_interval = 86_400.0
        svc._svc.fetch_retry_in = MagicMock(return_value=900.0)
        svc._svc.check_status = AsyncMock(return_value={})

        sleeps = await self._record_sleeps(svc)

        assert sleeps == [dbus_service._FETCH_RETRY_INTERVAL_S]

    @pytest.mark.asyncio
    async def test_periodic_check_follows_short_fetch_backoff(self, svc):
        """Boot before DHCP: the first 30 s breaker window sets the re-poll, not 300 s."""
        svc._svc.poll_interval = 86_400.0
        svc._svc.fetch_retry_in = MagicMock(return_value=30.0)
        svc._svc.check_status = AsyncMock(return_value={})

        sleeps = await self._record_sleeps(svc)

        assert sleeps == [31.0]

    @pytest.mark.asyncio
    async def test_periodic_check_keeps_full_interval_when_healthy(self, svc):
        """No fetch failures: the loop must sleep the configured poll interval."""
        svc._svc.poll_interval = 86_400.0
        svc._svc.fetch_retry_in = MagicMock(return_value=None)
        svc._svc.check_status = AsyncMock(return_value={})

        sleeps = await self._record_sleeps(svc)

        assert sleeps == [86_400.0]

    @pytest.mark.asyncio
    async def test_periodic_check_never_lengthens_a_short_poll_interval(self, svc):
        """A poll interval below the retry interval wins: min(), not a blind override."""
        svc._svc.poll_interval = 42.0
        svc._svc.fetch_retry_in = MagicMock(return_value=900.0)
        svc._svc.check_status = AsyncMock(return_value={})

        sleeps = await self._record_sleeps(svc)

        assert sleeps == [42.0]


class TestBootNotBusy:
    @staticmethod
    def _build(deploy_pending: bool, followup_pending: bool = False):
        from updater import dbus_service

        mock_svc = MagicMock()
        mock_svc.deploy_pending = MagicMock(return_value=deploy_pending)
        mock_svc.followup_pending = MagicMock(return_value=followup_pending)
        with (
            patch.object(dbus_service, "UpdateService", return_value=mock_svc),
            patch.object(
                dbus_service.UpdaterDbusService,
                "_spawn",
                MagicMock(side_effect=lambda coro, **_: coro.close()),
            ),
        ):
            return dbus_service.UpdaterDbusService()

    def test_idle_at_construction(self):
        """Offline boots must not open on the install overlay: busy waits for a real clone."""
        built = self._build(deploy_pending=False)
        assert (built._busy, built._provisioning) == (False, False)

    def test_busy_at_construction_while_deploy_runs(self):
        """install-updater restarts the daemon mid-run: the new one resumes the hold."""
        built = self._build(deploy_pending=True)
        assert built._busy is True
        assert built._boot_pass_done is False

    def test_busy_at_construction_with_pending_followup(self):
        """No deploy flag but a follow-up marker: busy must already be up when clients connect."""
        built = self._build(deploy_pending=False, followup_pending=True)
        assert (built._busy, built._followup_hold) == (True, True)


class TestDeployHold:
    @pytest.mark.asyncio
    async def test_busy_held_until_flag_clears(self, svc, monkeypatch):
        from updater import dbus_service

        monkeypatch.setattr(dbus_service, "_DEPLOY_POLL_S", 0.01)
        svc._busy = True
        svc._svc.deploy_pending.return_value = True
        svc._set_busy(False)
        await asyncio.sleep(0.05)
        assert svc._busy is True
        svc.busy_changed.emit.assert_not_called()

        svc._svc.deploy_pending.return_value = False
        await asyncio.sleep(0.05)
        assert svc._busy is False
        svc.busy_changed.emit.assert_called_once_with((False,))
        assert svc._deploy_hold is None

    @pytest.mark.asyncio
    async def test_hold_released_at_cap(self, svc, monkeypatch):
        """A flag nothing clears must not lock the screen forever."""
        from updater import dbus_service

        monkeypatch.setattr(dbus_service, "_DEPLOY_POLL_S", 0.01)
        monkeypatch.setattr(dbus_service, "_DEPLOY_HOLD_CAP_S", 0.03)
        svc._busy = True
        svc._svc.deploy_pending.return_value = True
        svc._set_busy(False)
        await asyncio.sleep(0.1)
        assert svc._busy is False

    @pytest.mark.asyncio
    async def test_capped_flag_never_holds_again(self, svc, monkeypatch):
        """A stuck flag costs the cap once, not again at the end of every update."""
        from updater import dbus_service

        monkeypatch.setattr(dbus_service, "_DEPLOY_POLL_S", 0.01)
        monkeypatch.setattr(dbus_service, "_DEPLOY_HOLD_CAP_S", 0.03)
        svc._svc.deploy_pending.return_value = True
        svc._set_busy(False)
        await asyncio.sleep(0.1)
        svc._set_busy(True)
        svc._set_busy(False)
        assert (svc._busy, svc._deploy_hold) == (False, None)

        svc._svc.deploy_flag_stamp.return_value = 2
        svc._set_busy(False)
        assert svc._busy is True
        svc._svc.deploy_pending.return_value = False
        await asyncio.sleep(0.05)

    @pytest.mark.asyncio
    async def test_dead_deploy_units_release_at_once(self, svc, monkeypatch):
        """A failed or stopped path unit never runs install-updater: its flag is stale."""
        from updater import dbus_service

        monkeypatch.setattr(dbus_service, "_DEPLOY_POLL_S", 0.01)
        svc._busy = True
        svc._svc.deploy_pending.return_value = True
        svc._svc.deploy_running = AsyncMock(return_value=False)
        svc._set_busy(False)
        await asyncio.sleep(0.02)
        assert (svc._busy, svc._deploy_hold) == (False, None)

    @pytest.mark.asyncio
    async def test_print_releases_hold_once(self, svc, monkeypatch, printing):
        """install-updater waits the print out: the overlay must not hide Pause meanwhile."""
        from updater import dbus_service

        monkeypatch.setattr(dbus_service, "_DEPLOY_POLL_S", 0.01)
        svc._busy = True
        svc._svc.deploy_pending.return_value = True
        printing.return_value = True
        svc._set_busy(False)
        await asyncio.sleep(0.05)
        assert (svc._busy, svc._deploy_hold) == (False, None)
        svc._set_busy(False)
        assert svc._deploy_hold is None, "the same flag must not re-cover the print"

    @pytest.mark.asyncio
    async def test_hold_spawned_once(self, svc, monkeypatch):
        from updater import dbus_service

        monkeypatch.setattr(dbus_service, "_DEPLOY_POLL_S", 0.01)
        svc._svc.deploy_pending.return_value = True
        svc._set_busy(False)
        first = svc._deploy_hold
        svc._set_busy(False)
        assert svc._deploy_hold is first
        svc._svc.deploy_pending.return_value = False
        await asyncio.sleep(0.05)

    @pytest.mark.asyncio
    async def test_hold_end_leaves_running_provision_busy(self, svc, monkeypatch):
        """A clone that started under the hold drops busy itself when it finishes."""
        from updater import dbus_service

        monkeypatch.setattr(dbus_service, "_DEPLOY_POLL_S", 0.01)
        svc._svc.deploy_pending.return_value = True
        svc._set_busy(False)
        svc._provision_busy(True)
        svc._svc.deploy_pending.return_value = False
        await asyncio.sleep(0.05)
        assert svc._busy is True
        svc._provision_busy(False)
        assert svc._busy is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("followed_up", [False, True])
    async def test_hold_end_runs_pending_followup(self, svc, monkeypatch, followed_up):
        """The boot hold blocks the follow-up; it runs on release, not a poll later."""
        from updater import dbus_service

        monkeypatch.setattr(dbus_service, "_DEPLOY_POLL_S", 0.01)
        svc._provisioned = True
        svc._followed_up = followed_up
        svc._svc.run_followup = AsyncMock(return_value=(False, False))
        svc._svc.deploy_pending.return_value = True
        svc._set_busy(False)
        await asyncio.sleep(0.03)
        svc._svc.run_followup.assert_not_awaited()
        svc._svc.deploy_pending.return_value = False
        await asyncio.sleep(0.05)
        assert svc._svc.run_followup.await_count == (0 if followed_up else 1)

    @pytest.mark.asyncio
    async def test_update_rejected_during_hold(self, svc):
        """install-updater restarts moonraker: no new batch may start under it."""
        svc._svc.deploy_pending.return_value = True
        svc._set_busy(False)
        assert await svc.update_all() is False
        svc._svc.deploy_pending.return_value = False
        await asyncio.sleep(0)

    @pytest.mark.asyncio
    async def test_cancel_keeps_hold(self, svc):
        svc._busy = True
        svc._svc.deploy_pending.return_value = True
        await svc.cancel()
        assert svc._busy is True
        svc._svc.deploy_pending.return_value = False


class TestStatusAfterBootPass:
    @pytest.mark.asyncio
    async def test_request_status_deferred_until_boot_pass(self, svc):
        """A status before provisioning would let the UI drop its overlay mid-install."""
        svc._boot_pass_done = False
        await svc.request_status()
        await asyncio.sleep(0)
        svc.status_ready.emit.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("reconciled")
    async def test_boot_pass_enables_request_status(self, svc, monkeypatch):
        from updater import dbus_service

        monkeypatch.setattr(dbus_service, "_BOOT_DELAY_S", 0.0)
        svc._boot_pass_done = False
        svc._svc.poll_interval = 3600.0
        task = asyncio.create_task(svc._periodic_status_check())
        await asyncio.sleep(0.05)
        assert svc._boot_pass_done is True
        svc.status_ready.emit.assert_called_once()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("reconciled")
    async def test_failed_boot_pass_still_emits_status(self, svc, monkeypatch):
        """A raising provision pass must not leave the UI without status for a poll."""
        from updater import dbus_service

        monkeypatch.setattr(dbus_service, "_BOOT_DELAY_S", 0.0)
        svc._boot_pass_done = False
        svc._provisioned = False
        svc._svc.provision_missing = AsyncMock(side_effect=RuntimeError("boom"))
        svc._svc.poll_interval = 3600.0
        task = asyncio.create_task(svc._periodic_status_check())
        await asyncio.sleep(0.05)
        assert svc._boot_pass_done is True
        svc.status_ready.emit.assert_called_once()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.parametrize(("uptime", "want"), [(15.0, 3.0), (900.0, 0.0)])
def test_boot_delay_only_while_booting(uptime, want):
    """Deploy restarts long after boot skip the settle delay."""
    from updater import dbus_service

    with patch.object(dbus_service.time, "clock_gettime", return_value=uptime):
        assert dbus_service._boot_delay_s() == want


@pytest.mark.usefixtures("reconciled")
class TestBootProvision:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("raised", [False, True])
    async def test_provisions_only_after_boot_reconcile(self, svc, raised, monkeypatch):
        """Reconcile holds the process lock: provisioning first would always defer."""
        from updater import dbus_service

        monkeypatch.setattr(dbus_service, "_BOOT_DELAY_S", 0.0)
        gate = asyncio.get_running_loop().create_future()
        svc._reconcile_task = gate
        svc._svc.poll_interval = 3600.0
        task = asyncio.create_task(svc._periodic_status_check())
        await asyncio.sleep(0.05)
        svc._svc.provision_missing.assert_not_awaited()

        if raised:
            gate.set_exception(RuntimeError("reconcile crashed"))
        else:
            gate.set_result(None)
        await asyncio.sleep(0.05)
        svc._svc.provision_missing.assert_awaited_once()

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        if raised:
            gate.exception()

    async def _run_polls(self, svc, polls: int) -> list[float]:
        from updater import dbus_service

        sleeps: list[float] = []

        async def fake_sleep(delay):
            sleeps.append(delay)
            if len(sleeps) > polls:
                raise asyncio.CancelledError

        # The resync task's own sleeps would land in the poll intervals.
        svc._schedule_moonraker_sync = MagicMock()
        with (
            patch.object(dbus_service.asyncio, "sleep", fake_sleep),
            pytest.raises(asyncio.CancelledError),
        ):
            await svc._periodic_status_check()
        sleeps.pop(0)  # startup settle delay, 0 or _BOOT_DELAY_S by uptime
        return sleeps

    @pytest.mark.asyncio
    async def test_failed_install_not_retried_on_later_polls(self, svc):
        """Boot tries once; later polls never re-clone (user Update does)."""
        svc._svc.poll_interval = 86_400.0
        svc._svc.provision_missing = AsyncMock(return_value=False)
        sleeps = await self._run_polls(svc, polls=3)
        svc._svc.provision_missing.assert_awaited_once()
        assert sleeps == [86_400.0] * 3

    @pytest.mark.asyncio
    async def test_deferred_provision_repolls_soon_then_stops(self, svc):
        """A lock deferral is retried at the retry interval, not left for a full poll."""
        from updater import dbus_service

        svc._svc.poll_interval = 86_400.0
        svc._svc.provision_missing = AsyncMock(side_effect=[True, False])
        sleeps = await self._run_polls(svc, polls=3)
        assert svc._svc.provision_missing.await_count == 2
        assert sleeps == [dbus_service._FETCH_RETRY_INTERVAL_S, 86_400.0, 86_400.0]

    @pytest.mark.asyncio
    async def test_followup_runs_once_after_provisioning(self, svc):
        svc._svc.poll_interval = 86_400.0
        sleeps = await self._run_polls(svc, polls=3)
        svc._svc.run_followup.assert_awaited_once_with(svc._set_busy)
        assert sleeps == [86_400.0] * 3

    @pytest.mark.asyncio
    async def test_deferred_followup_repolls_soon(self, svc):
        from updater import dbus_service

        svc._svc.poll_interval = 86_400.0
        svc._svc.run_followup = AsyncMock(side_effect=[(True, False), (False, False)])
        sleeps = await self._run_polls(svc, polls=3)
        assert svc._svc.run_followup.await_count == 2
        assert sleeps == [dbus_service._FETCH_RETRY_INTERVAL_S, 86_400.0, 86_400.0]

    @pytest.mark.asyncio
    async def test_followup_that_ran_sweeps_apt(self, svc):
        svc._provisioned = True
        svc._svc.run_followup = AsyncMock(return_value=(False, True))
        await svc._followup_pass()
        await asyncio.gather(*svc._background_tasks)
        svc._svc.background_apt_upgrade.assert_awaited_once()
        assert svc._followed_up is True

    @pytest.mark.asyncio
    async def test_retrying_followup_emits_status_without_apt(self, svc):
        svc._provisioned = True
        svc._emit_status = AsyncMock()
        svc._svc.run_followup = AsyncMock(return_value=(True, True))
        await svc._followup_pass()
        svc._emit_status.assert_awaited_once()
        svc._svc.background_apt_upgrade.assert_not_called()
        assert svc._followed_up is False

    @pytest.mark.asyncio
    async def test_followup_skips_apt_when_restart_pending(self, svc):
        svc._provisioned = True
        svc._svc.daemon_restart_pending = True
        svc._svc.run_followup = AsyncMock(return_value=(False, True))
        await svc._followup_pass()
        svc._svc.background_apt_upgrade.assert_not_called()

    @pytest.mark.asyncio
    async def test_followup_waits_while_busy(self, svc):
        svc._provisioned = True
        svc._busy = True
        await svc._followup_pass()
        svc._svc.run_followup.assert_not_awaited()
        assert svc._followed_up is False

    @pytest.mark.asyncio
    async def test_failed_followup_is_not_retried(self, svc):
        svc._provisioned = True
        svc._svc.run_followup = AsyncMock(side_effect=RuntimeError("boom"))
        await svc._followup_pass()
        assert svc._followed_up is True


@pytest.mark.usefixtures("reconciled")
class TestFollowupHold:
    """Busy stays up from daemon start through the follow-up pass, then drops once."""

    @staticmethod
    def _emitted(svc) -> list[bool]:
        return [c.args[0][0] for c in svc.busy_changed.emit.call_args_list]

    @staticmethod
    def _hold(svc) -> None:
        svc._busy = True
        svc._followup_hold = True

    @staticmethod
    async def _provision(on_busy) -> bool:
        on_busy(True)
        on_busy(False)
        return False

    async def _followup(self, svc, seen, on_busy) -> tuple[bool, bool]:
        seen.append((svc._busy, self._emitted(svc)))
        on_busy(True)
        on_busy(False)
        return False, True

    @pytest.mark.asyncio
    async def test_boot_pass_keeps_busy_up_until_followup_done(self, svc):
        """The provisioning and status passes before the follow-up must not unlock the UI."""
        seen: list[tuple[bool, list[bool]]] = []
        self._hold(svc)
        svc._svc.poll_interval = 86_400.0
        svc._svc.provision_missing = self._provision
        svc._svc.run_followup = partial(self._followup, svc, seen)
        await TestBootProvision()._run_polls(svc, polls=1)
        assert seen == [(True, [])]
        assert self._emitted(svc) == [False]
        assert svc._followup_hold is False

    @pytest.mark.asyncio
    async def test_deferred_followup_releases_busy(self, svc):
        """A print defers the follow-up: busy must not stay up for the whole print."""
        self._hold(svc)
        svc._provisioned = True
        svc._svc.run_followup = AsyncMock(return_value=(True, False))
        await svc._followup_pass()
        assert (svc._busy, svc._followup_hold) == (False, False)
        assert self._emitted(svc) == [False]
        assert svc._followed_up is False

    @pytest.mark.asyncio
    async def test_failed_followup_releases_busy(self, svc):
        self._hold(svc)
        svc._provisioned = True
        svc._svc.run_followup = AsyncMock(side_effect=RuntimeError("boom"))
        await svc._followup_pass()
        assert (svc._busy, svc._followup_hold) == (False, False)

    @pytest.mark.asyncio
    async def test_unprovisioned_boot_releases_busy(self, svc):
        """Provisioning deferred: the follow-up cannot run, so the hold must not outlive the pass."""
        self._hold(svc)
        svc._provisioned = False
        await svc._followup_pass()
        svc._svc.run_followup.assert_not_awaited()
        assert (svc._busy, svc._followup_hold) == (False, False)

    @pytest.mark.asyncio
    async def test_no_followup_leaves_busy_alone(self, svc):
        """Without a marker nothing is held and no busy signal is emitted."""
        svc._provisioned = True
        await svc._followup_pass()
        assert (svc._busy, svc._followup_hold) == (False, False)
        svc.busy_changed.emit.assert_not_called()

    @pytest.mark.asyncio
    async def test_deploy_hold_end_hands_busy_to_followup(self, svc, monkeypatch):
        """The deploy hold ending must not open a gap before the follow-up takes busy."""
        from updater import dbus_service

        seen: list[tuple[bool, list[bool]]] = []
        monkeypatch.setattr(dbus_service, "_DEPLOY_POLL_S", 0.01)
        svc._provisioned = True
        svc._svc.run_followup = partial(self._followup, svc, seen)
        svc._svc.followup_pending.return_value = True
        svc._svc.deploy_pending.return_value = True
        svc._busy = True
        svc._set_busy(False)
        await asyncio.sleep(0.03)
        svc._svc.deploy_pending.return_value = False
        await asyncio.sleep(0.05)
        assert seen == [(True, [])]
        assert self._emitted(svc) == [False]
        assert svc._followup_hold is False

    @pytest.mark.asyncio
    async def test_deploy_hold_end_without_followup_still_releases(
        self, svc, monkeypatch
    ):
        from updater import dbus_service

        monkeypatch.setattr(dbus_service, "_DEPLOY_POLL_S", 0.01)
        svc._provisioned = True
        svc._svc.deploy_pending.return_value = True
        svc._busy = True
        svc._set_busy(False)
        svc._svc.deploy_pending.return_value = False
        await asyncio.sleep(0.05)
        assert self._emitted(svc) == [False]

    @staticmethod
    async def _blocking_followup(gate, calls, on_busy) -> tuple[bool, bool]:
        calls.append(len(calls))
        if len(calls) > 1:
            # The real one defers here: process_lock is held by the first pass.
            return True, False
        on_busy(True)
        await gate.wait()
        on_busy(False)
        return False, True

    @pytest.mark.asyncio
    async def test_second_pass_during_followup_keeps_busy_up(self, svc):
        """Periodic pass racing followup_after_deploy must not drop busy mid-apply."""
        gate = asyncio.Event()
        calls: list[int] = []
        self._hold(svc)
        svc._provisioned = True
        svc._svc.run_followup = partial(self._blocking_followup, gate, calls)
        first = asyncio.create_task(svc._followup_pass())
        await asyncio.sleep(0)
        await svc._followup_pass()
        assert self._emitted(svc) == []
        assert (svc._busy, svc._followup_hold, svc._followed_up) == (True, True, False)
        gate.set()
        await first
        assert calls == [0]
        assert self._emitted(svc) == [False]
        assert svc._followed_up is True

    @pytest.mark.asyncio
    async def test_print_at_start_releases_the_hold(self, svc, printing):
        """A marker left by a mid-print daemon restart must not cover the print."""
        printing.return_value = True
        self._hold(svc)
        await svc._release_hold_if_printing()
        assert (svc._busy, svc._followup_hold) == (False, False)
        printing.assert_awaited_once_with(unanswered=True)

    @pytest.mark.asyncio
    async def test_idle_at_start_keeps_the_hold(self, svc):
        self._hold(svc)
        await svc._release_hold_if_printing()
        assert (svc._busy, svc._followup_hold) == (True, True)
        svc.busy_changed.emit.assert_not_called()

    @pytest.mark.asyncio
    async def test_print_check_leaves_a_running_followup_alone(self, svc, printing):
        """Once the follow-up pass owns busy, its own finally releases it."""
        printing.return_value = True
        self._hold(svc)
        svc._followup_running = True
        await svc._release_hold_if_printing()
        assert (svc._busy, svc._followup_hold) == (True, True)


class TestProvisioningFlag:
    def test_provision_busy_emits_provisioning_then_busy(self, svc):
        svc._provisioning = False
        svc._provision_busy(True)
        svc.provisioning_changed.emit.assert_called_once_with((True,))
        svc.busy_changed.emit.assert_called_once_with((True,))
        assert svc._provisioning is True

    @pytest.mark.asyncio
    async def test_get_provisioning_reports_flag(self, svc):
        svc._provisioning = True
        assert await svc.get_provisioning() is True

    @pytest.mark.asyncio
    async def test_cancel_ignored_while_provisioning(self, svc):
        svc._provisioning = svc._busy = True
        await svc.cancel()
        assert svc._busy is True

    @pytest.mark.asyncio
    async def test_cancel_ignored_after_commit(self, svc):
        task = asyncio.ensure_future(asyncio.sleep(10))
        task.set_name("update_all")
        svc._background_tasks.add(task)
        svc._svc.update_committed = svc._busy = True
        await svc.cancel()
        assert not task.cancelled() and svc._busy is True
        task.cancel()

    @pytest.mark.asyncio
    async def test_get_committed_reports_service_flag(self, svc):
        svc._svc.update_committed = True
        assert await svc.get_committed() is True


class TestMethodReturnValues:
    @pytest.mark.asyncio
    async def test_update_all_rejected_when_busy_returns_false(self, svc):
        """Return False when busy without calling underlying service."""
        svc._busy = True
        result = await svc.update_all()
        assert result is False
        svc._svc.update_all.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_component_rejected_when_busy_returns_false(self, svc):
        """Return False when busy without calling underlying service."""
        svc._busy = True
        result = await svc.update_component("klipper")
        assert result is False
        svc._svc.update_component.assert_not_called()

    @pytest.mark.asyncio
    async def test_recover_rejected_when_busy_returns_false(self, svc):
        """Return False when busy without calling underlying service."""
        svc._busy = True
        result = await svc.recover("klipper", False)
        assert result is False
        svc._svc.recover.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_all_accepted_when_not_busy_returns_true(self, svc):
        """Return True and spawn task when not busy."""
        svc._busy = False
        result = await svc.update_all()
        assert result is True
        await asyncio.sleep(0)  # yield to spawned task
        # Task should have been spawned
        assert len(svc._background_tasks) > 0

    @pytest.mark.asyncio
    async def test_update_component_accepted_when_not_busy_returns_true(self, svc):
        """Return True and spawn task when not busy."""
        svc._busy = False
        result = await svc.update_component("klipper")
        assert result is True
        await asyncio.sleep(0)  # yield to spawned task
        # Task should have been spawned
        assert len(svc._background_tasks) > 0

    @pytest.mark.asyncio
    async def test_recover_accepted_when_not_busy_returns_true(self, svc):
        """Return True and spawn task when not busy."""
        svc._busy = False
        result = await svc.recover("klipper", False)
        assert result is True
        await asyncio.sleep(0)  # yield to spawned task
        # Task should have been spawned
        assert len(svc._background_tasks) > 0

    @pytest.mark.asyncio
    async def test_recover_announces_itself_before_busy(self, svc):
        """The UI labels the overlay from recover_started, so it must precede busy."""
        order = []
        svc.recover_started.emit.side_effect = lambda a: order.append(("started", a))
        svc.busy_changed.emit.side_effect = lambda a: order.append(("busy", a))
        assert await svc.recover("klipper", False) is True
        assert order[:2] == [("started", ("klipper",)), ("busy", (True,))]

    @pytest.mark.asyncio
    async def test_get_recovering_reports_name_until_recover_ends(self, svc):
        svc._run_with_lock = AsyncMock(return_value=True)
        assert await svc.recover("klipper", False) is True
        assert await svc.get_recovering() == "klipper"
        await asyncio.gather(*svc._background_tasks)
        assert await svc.get_recovering() == ""

    @pytest.mark.asyncio
    async def test_rejected_recover_announces_nothing(self, svc):
        svc._busy = True
        assert await svc.recover("klipper", False) is False
        svc.recover_started.emit.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_all_includes_errored_git_repo(self, svc):
        """The one Update button must reach an errored (e.g. corrupt) git repo."""
        svc._svc.check_status = AsyncMock(
            return_value={
                "RF50-Klipper": ComponentStatus(
                    name="RF50-Klipper", kind="git", error="repo is corrupt"
                ),
                "klipper": ComponentStatus(name="klipper", kind="git"),
            }
        )
        svc._svc.update_all = AsyncMock()
        svc._svc.background_apt_upgrade = AsyncMock()
        await svc._run_update_all()
        called_with = svc._svc.update_all.call_args[0][0]
        assert "RF50-Klipper" in called_with
        assert "klipper" not in called_with  # clean repo not updated

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("restart_pending", "apt_spawned"), [(True, False), (False, True)]
    )
    async def test_background_apt_skipped_when_daemon_restart_pending(
        self, svc, restart_pending, apt_spawned
    ):
        """A pending daemon restart would SIGKILL apt mid-run, so the pass is skipped."""
        svc._svc.check_status = AsyncMock(return_value={})
        svc._svc.background_apt_upgrade = AsyncMock()
        svc._svc.daemon_restart_pending = restart_pending
        await svc._run_update_all()
        await asyncio.sleep(0)  # let a spawned task run
        assert svc._svc.background_apt_upgrade.called is apt_spawned


class TestLockHeldSurfacesError:
    def _held_lock(self):
        lock = MagicMock()
        lock.return_value.__enter__.return_value = False
        return lock

    @pytest.mark.asyncio
    async def test_update_all_lock_held_emits_error(self, svc):
        with patch("updater.dbus_service.process_lock", self._held_lock()):
            await svc._run_update_all()
        svc.error.emit.assert_called_once_with(("updater", "another update is running"))
        svc._svc.update_all.assert_not_called()
        assert svc._busy is False

    @pytest.mark.asyncio
    async def test_update_component_lock_held_emits_error(self, svc):
        with patch("updater.dbus_service.process_lock", self._held_lock()):
            await svc._run_update_component("klipper")
        svc.error.emit.assert_called_once_with(("klipper", "another update is running"))
        svc._svc.update_component.assert_not_called()

    @pytest.mark.asyncio
    async def test_recover_lock_held_emits_error(self, svc):
        with patch("updater.dbus_service.process_lock", self._held_lock()):
            await svc._run_recover("klipper", hard=False)
        svc.error.emit.assert_called_once_with(("klipper", "another update is running"))
        svc._svc.recover.assert_not_called()

    @pytest.mark.asyncio
    async def test_forward_heal_lock_held_is_quiet(self, svc):
        svc._svc.forward_heal_target = AsyncMock(return_value="c" * 40)
        with patch("updater.dbus_service.process_lock", self._held_lock()):
            await svc._forward_heal_pass()
        svc.error.emit.assert_not_called()
        assert svc._busy is False

    @pytest.mark.asyncio
    async def test_lock_miss_keeps_busy_owned_by_install(self, svc):
        """A user task losing the lock to an install must not drop its overlay."""
        svc._provision_busy(True)
        with patch("updater.dbus_service.process_lock", self._held_lock()):
            await svc._run_update_all()
        assert svc._busy is True
        svc._provision_busy(False)
        assert svc._busy is False

    @pytest.mark.asyncio
    async def test_printing_refuses_update(self, svc, printing):
        """A print started while the UI confirm popup was open must not get restarted."""
        printing.return_value = True
        with patch("updater.dbus_service.process_lock", lambda: nullcontext(True)):
            await svc._run_update_all()
        svc.error.emit.assert_called_once_with(("updater", "printer is busy"))
        printing.assert_awaited_once_with(unanswered=True)
        svc._svc.update_all.assert_not_called()
        svc._svc.background_apt_upgrade.assert_not_called()
        assert svc._busy is False


class TestBootReconcileRetry:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("acquired", [True, False])
    async def test_retry_spawned_only_when_lock_busy(self, svc, acquired):
        """The start script holds the lock on UI start; a busy lock must defer, not drop."""
        svc._svc.reconcile = AsyncMock(return_value=acquired)
        with patch.object(
            svc, "_spawn", MagicMock(side_effect=lambda coro, **_: coro.close())
        ) as spawn:
            await svc._boot_reconcile()
        if acquired:
            spawn.assert_not_called()
        else:
            spawn.assert_called_once()
            assert spawn.call_args.kwargs["name"] == "boot_reconcile_retry"

    @pytest.mark.asyncio
    async def test_retry_polls_until_heal_runs(self, svc):
        from updater import dbus_service

        svc._svc.reconcile = AsyncMock(side_effect=[False, False, True])
        sleep = AsyncMock()
        with patch.object(dbus_service.asyncio, "sleep", sleep):
            await svc._retry_reconcile()
        assert svc._svc.reconcile.await_count == 3
        assert sleep.await_count == 3
        sleep.assert_awaited_with(dbus_service._RECONCILE_RETRY_S)

    @pytest.mark.asyncio
    async def test_lock_holder_heals_before_work(self, svc):
        """A batch overwrites the in-flight marker, so a pending heal must run first."""
        order: list[str] = []
        svc._svc.reconcile_if_pending = AsyncMock(
            side_effect=lambda: order.append("heal")
        )
        work = AsyncMock(side_effect=lambda: order.append("work"))
        with patch("updater.dbus_service.process_lock", lambda: nullcontext(True)):
            assert await svc._run_with_lock(work, "update_all", "updater") is True
        assert order == ["heal", "work"]


class TestShutdown:
    @pytest.mark.asyncio
    async def test_drains_status_respawned_during_shutdown(self, svc):
        """The pending_status respawn from _emit_status's finally must not outlive the loop."""
        started = asyncio.Event()

        async def blocking_check(**_kw):
            started.set()
            await asyncio.Event().wait()

        svc._svc.check_status = AsyncMock(side_effect=blocking_check)
        task = svc._spawn(svc._emit_status(), name="status")
        await started.wait()
        svc._status_pending = True
        await svc.shutdown()
        assert task.cancelled()
        assert svc._svc.check_status.await_count == 1
        assert svc._background_tasks == set()

    @pytest.mark.asyncio
    async def test_spawn_after_shutdown_never_runs(self, svc):
        ran = []

        async def late():
            ran.append(True)

        await svc.shutdown()
        task = svc._spawn(late(), name="late")
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
        assert ran == []

    @pytest.mark.asyncio
    async def test_shielded_rollback_cannot_outlast_stop_timeout(
        self, svc, monkeypatch
    ):
        """systemd SIGKILLs at 90s; shutdown must return first, even mid-rollback."""
        from updater import dbus_service

        monkeypatch.setattr(dbus_service, "_SHUTDOWN_DRAIN_S", 0.05)
        release = asyncio.Event()

        async def stubborn():
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    continue

        task = svc._spawn(stubborn(), name="update_all")
        await asyncio.sleep(0)
        await asyncio.wait_for(svc.shutdown(), timeout=1.0)
        assert not task.done()
        release.set()
        await task


class TestMoonrakerSync:
    @pytest.mark.asyncio
    async def test_busy_release_resyncs_once(self, svc):
        from updater import dbus_service

        svc._busy = True
        with patch.object(dbus_service.asyncio, "sleep", AsyncMock()):
            svc._set_busy(False)
            svc._schedule_moonraker_sync()
            await svc._moonraker_sync
        svc._svc.sync_moonraker.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_retries_while_refused_and_skips_while_busy(self, svc):
        from updater import dbus_service

        svc._svc.sync_moonraker = AsyncMock(side_effect=[False, True])
        busy_on_sleep = [False, True, False]

        async def fake_sleep(_s):
            svc._busy = busy_on_sleep.pop(0)

        with patch.object(dbus_service.asyncio, "sleep", fake_sleep):
            await svc._moonraker_sync_loop()
        # Tries: refused, busy (skipped), then synced.
        assert svc._svc.sync_moonraker.await_count == 2
        assert busy_on_sleep == []

    @pytest.mark.asyncio
    async def test_update_started_while_waiting_for_guard_is_not_raced(self, svc):
        from updater import dbus_service

        svc._busy = False
        svc._svc.sync_moonraker = AsyncMock(return_value=True)
        sleeps = 0

        async def fake_sleep(_s):
            nonlocal sleeps
            sleeps += 1
            if sleeps == 2:
                svc._busy = False

        real_sleep = asyncio.sleep
        await svc._git_guard.acquire()
        with patch.object(dbus_service.asyncio, "sleep", fake_sleep):
            task = asyncio.ensure_future(svc._moonraker_sync_loop())
            await real_sleep(0)
            # An update grabs busy while the loop waits on the guard.
            svc._busy = True
            svc._git_guard.release()
            await task
        assert sleeps == 2
        svc._svc.sync_moonraker.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_keeps_retrying_through_a_long_print_with_capped_backoff(self, svc):
        from updater import dbus_service

        svc._busy = False
        svc._svc.sync_moonraker = AsyncMock(side_effect=[False] * 20 + [True])
        delays = []

        async def fake_sleep(s):
            delays.append(s)

        with patch.object(dbus_service.asyncio, "sleep", fake_sleep):
            await svc._moonraker_sync_loop()
        assert svc._svc.sync_moonraker.await_count == 21
        assert delays[:5] == [60.0, 120.0, 240.0, 480.0, 600.0]
        assert max(delays) == 600.0

    @pytest.mark.asyncio
    async def test_status_check_waits_for_a_moonraker_refresh(self, svc):
        await svc._git_guard.acquire()
        task = asyncio.ensure_future(svc._emit_status())
        await asyncio.sleep(0)
        svc._svc.check_status.assert_not_awaited()
        svc._git_guard.release()
        await task
        svc._svc.check_status.assert_awaited_once()


class TestForwardHealPass:
    @pytest.mark.asyncio
    async def test_busy_skips_the_branch_check(self, svc):
        svc._svc.forward_heal_target = AsyncMock(return_value="c" * 40)
        svc._busy = True
        await svc._forward_heal_pass()
        svc._svc.forward_heal_target.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tip", ["", "c" * 40])
    async def test_tip_runs_under_the_update_lock(self, svc, tip):
        svc._svc.forward_heal_target = AsyncMock(return_value=tip)
        svc._svc.forward_heal = AsyncMock(return_value=True)
        with patch("updater.dbus_service.process_lock", lambda: nullcontext(True)):
            await svc._forward_heal_pass()
        if tip:
            svc._svc.forward_heal.assert_awaited_once_with(tip)
        else:
            svc._svc.forward_heal.assert_not_awaited()
        assert svc._busy is False


class TestOwedRevertPass:
    @pytest.mark.asyncio
    async def test_nothing_owed_is_silent(self, svc):
        svc._svc.revert_owed = MagicMock(return_value=False)
        svc._svc.retry_owed_revert = AsyncMock()
        assert await svc._owed_revert_pass() is False
        svc._svc.retry_owed_revert.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("blocker", ["busy", "printing"])
    async def test_waits_without_raising_busy(self, svc, blocker):
        svc._svc.revert_owed = MagicMock(return_value=True)
        svc._svc.retry_owed_revert = AsyncMock()
        svc._busy = blocker == "busy"
        printing = AsyncMock(return_value=blocker == "printing")
        with patch("updater.dbus_service.klipper_printing", printing):
            assert await svc._owed_revert_pass() is False
        svc._svc.retry_owed_revert.assert_not_awaited()
        svc.busy_changed.emit.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_started_during_the_print_check_keeps_busy(self, svc):
        svc._svc.revert_owed = MagicMock(return_value=True)
        svc._svc.retry_owed_revert = AsyncMock()

        async def printing(**_kw: object) -> bool:
            svc._busy = True
            return False

        with patch("updater.dbus_service.klipper_printing", printing):
            assert await svc._owed_revert_pass() is False
        assert svc._busy is True
        svc._svc.retry_owed_revert.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("still_owed", [True, False])
    async def test_retry_runs_under_busy(self, svc, still_owed):
        svc._svc.revert_owed = MagicMock(return_value=True)
        seen: list[bool] = []

        async def retry() -> bool:
            seen.append(svc._busy)
            return still_owed

        svc._svc.retry_owed_revert = retry
        with patch(
            "updater.dbus_service.klipper_printing", AsyncMock(return_value=False)
        ):
            assert await svc._owed_revert_pass() is still_owed
        assert seen == [True]
        assert svc._busy is False

    @pytest.mark.asyncio
    async def test_loop_backs_off_only_while_retries_fail(self, svc):
        import updater.dbus_service as dbus_mod

        delays: list[float] = []

        async def sleep(delay: float) -> None:
            delays.append(delay)
            if len(delays) > 4:
                raise asyncio.CancelledError

        passes = AsyncMock(side_effect=[True, True, RuntimeError("x"), False])
        with (
            patch("updater.dbus_service.asyncio.sleep", sleep),
            patch.object(svc, "_owed_revert_pass", passes),
            pytest.raises(asyncio.CancelledError),
        ):
            await svc._owed_revert_loop()
        base = dbus_mod._OWED_REVERT_BASE_S
        assert delays == [base, base * 2, base * 4, base * 8, base]
