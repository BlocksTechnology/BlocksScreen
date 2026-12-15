"""Tests for updater.executor, whose subprocess calls all use asyncio."""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from updater.models import CLOCK_UNSYNCED, DISK_FULL
from updater.executor import (
    APT_NOT_RUN,
    APT_REFUSED,
    git_commit_exists,
    git_is_ancestor,
    GIT,
    apt_preflight,
    _moonraker_call,
    moonraker_refresh_repo,
    moonraker_repo_hashes,
    _clear_named_git_locks,
    _git_running_in,
    clear_boot_git_locks,
    git_export_stash_backup,
    _git_repair_after_quarantine,
    _prune_unreadable_stash,
    _git_locked_write,
    _prune_stash_backups,
    _retry_past_stale_locks,
    _room_for_refetch,
    _git_status_preflight,
    _rebuild_unreadable_index,
    repair_git_files,
    _is_head_readable,
    _sync_fs,
    _make_clean_env,
    _repair_corrupt_head,
    _remove_broken_loose_ref,
    git_default_branch,
    _run,
    apt_update,
    apt_upgrade,
    check_apt_status,
    check_git_status,
    classify_apt_error,
    git_checkout,
    git_clone,
    git_commits_behind,
    git_describe,
    git_fetch,
    git_get_current_branch,
    git_get_hash,
    git_has_corruption,
    git_is_dirty,
    git_is_network_error,
    git_pull,
    git_remote_reachable,
    git_config_origin_url,
    git_remote_url,
    git_repair,
    git_reset_to_hash,
    git_show_file,
    git_stash_backup,
    git_prune_extra_remotes,
    git_untracked_paths,
    enable_service,
    foreign_apt_sources,
    heal_dpkg,
    stale_apt_lists,
    hold_kernel_firmware,
    _apt_restore_packages,
    _apt_snapshot_packages,
    _clock_heal,
    clock_verified,
    explain_fetch_error,
    heal_clock,
    ntp_synchronized,
    klipper_printing,
    restart_service,
    restart_service_noblock,
    service_unit_missing,
    run_hook,
    wait_for_http_ready,
)


def _make_proc(
    returncode: int = 0, stdout: bytes = b"", stderr: bytes = b""
) -> MagicMock:
    """Return a fake asyncio.subprocess.Process."""
    proc = MagicMock()
    proc.returncode = returncode
    proc.communicate = AsyncMock(return_value=(stdout, stderr))
    proc.kill = MagicMock()
    proc.terminate = MagicMock()
    proc.wait = AsyncMock(return_value=returncode)
    return proc


class TestMakeCleanEnv:
    def test_verify_git_terminal_prompt(self):
        result = _make_clean_env()
        assert result["GIT_TERMINAL_PROMPT"] == "0"

    def test_no_dangerous_keys(self):
        result = _make_clean_env()
        assert "LD_PRELOAD" not in result
        assert "PYTHONPATH" not in result

    def test_sets_git_low_speed_abort(self):
        result = _make_clean_env()
        assert int(result["GIT_HTTP_LOW_SPEED_LIMIT"]) > 0
        assert int(result["GIT_HTTP_LOW_SPEED_TIME"]) > 0

    def test_forces_untranslated_output(self):
        result = _make_clean_env()
        assert result["LC_ALL"] == "C"
        assert "LANG" not in result
        assert "LANGUAGE" not in result


def _read_or_empty(path: Path) -> str:
    """File text, or "" while git has it unlinked mid-checkout."""
    try:
        return path.read_text()
    except OSError:
        return ""


class TestRun:
    @pytest.mark.asyncio
    async def test_success_returns_stdout(self, tmp_path):
        proc = _make_proc(0, b"hello\n", b"")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            ok, out = await _run(["/bin/echo", "hello"], timeout=5.0, cwd=tmp_path)
        assert ok is True
        assert "hello" in out

    @pytest.mark.asyncio
    async def test_failure_returns_stderr(self, tmp_path):
        proc = _make_proc(1, b"", b"not found\n")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            ok, out = await _run(["/bin/false"], timeout=5.0, cwd=tmp_path)
        assert ok is False
        assert "not found" in out

    @pytest.mark.asyncio
    async def test_timeout_terminates_then_kills(self, tmp_path):
        proc = _make_proc(0)
        proc.returncode = None  # still running when timeout fires
        # communicate times out and so does wait() after SIGTERM, so SIGKILL follows
        proc.communicate = AsyncMock(side_effect=asyncio.TimeoutError)
        proc.wait = AsyncMock(side_effect=[asyncio.TimeoutError, None])
        proc.pid = 1234
        with (
            patch(
                "asyncio.create_subprocess_exec",
                new_callable=AsyncMock,
                return_value=proc,
            ),
            patch("os.killpg") as killpg_mock,
            patch("os.getpgid", return_value=1234),
        ):
            ok, msg = await _run(["/bin/sleep", "999"], timeout=0.01, cwd=tmp_path)
        assert ok is False
        assert "timed out" in msg
        # Should call killpg twice: once with SIGTERM, once with SIGKILL
        assert killpg_mock.call_count == 2

    @pytest.mark.asyncio
    async def test_timeout_terminate_succeeds_no_kill(self, tmp_path):
        proc = _make_proc(0)
        proc.returncode = None  # still running when timeout fires
        # communicate times out but the drain after SIGTERM succeeds: no SIGKILL
        proc.communicate = AsyncMock(side_effect=[asyncio.TimeoutError, (b"", b"")])
        proc.pid = 1234
        with (
            patch(
                "asyncio.create_subprocess_exec",
                new_callable=AsyncMock,
                return_value=proc,
            ),
            patch("os.killpg") as killpg_mock,
            patch("os.getpgid", return_value=1234),
        ):
            ok, msg = await _run(["/bin/sleep", "999"], timeout=0.01, cwd=tmp_path)
        assert ok is False
        assert "timed out" in msg
        # Should call killpg once with SIGTERM (waits successfully, no SIGKILL needed)
        assert killpg_mock.call_count == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("drains", "signals"),
        [
            ([(b"", b"")], [signal.SIGTERM]),
            ([asyncio.TimeoutError, (b"", b"")], [signal.SIGTERM, signal.SIGKILL]),
        ],
    )
    async def test_cancel_terminates_first_then_reraises(
        self, tmp_path, drains, signals
    ):
        proc = _make_proc(0)
        proc.returncode = None  # still running
        proc.pid = 1234
        replies = iter([asyncio.CancelledError, *drains])

        async def communicate(_input=None):
            reply = next(replies)
            if isinstance(reply, tuple):
                proc.returncode = 0  # a completed drain means the child exited
                return reply
            raise reply

        proc.communicate = communicate
        with (
            patch(
                "asyncio.create_subprocess_exec",
                new_callable=AsyncMock,
                return_value=proc,
            ),
            patch("os.killpg") as killpg_mock,
            patch("os.getpgid", return_value=1234),
        ):
            with pytest.raises(asyncio.CancelledError):
                await _run(["/bin/sleep", "999"], timeout=5.0, cwd=tmp_path)
        assert [c.args[1] for c in killpg_mock.call_args_list] == signals

    @pytest.mark.asyncio
    async def test_second_cancel_during_grace_still_sigkills(self, tmp_path):
        proc = _make_proc(0)
        proc.returncode = None  # still running
        proc.pid = 1234
        proc.communicate = AsyncMock(
            side_effect=[asyncio.CancelledError, asyncio.CancelledError]
        )
        with (
            patch(
                "asyncio.create_subprocess_exec",
                new_callable=AsyncMock,
                return_value=proc,
            ),
            patch("os.killpg") as killpg_mock,
            patch("os.getpgid", return_value=1234),
        ):
            with pytest.raises(asyncio.CancelledError):
                await _run(["/bin/sleep", "999"], timeout=5.0, cwd=tmp_path)
        sigs = [c.args[1] for c in killpg_mock.call_args_list]
        assert sigs == [signal.SIGTERM, signal.SIGKILL]

    @pytest.mark.asyncio
    async def test_cancel_mid_git_write_leaves_no_index_lock(self, tmp_path):
        """Regression: SIGKILL on cancel stranded .git/index.lock and blocked the revert."""
        repo = tmp_path / "r"
        (repo / "d").mkdir(parents=True)
        git = partial(subprocess.run, cwd=repo, check=True, capture_output=True)
        git([GIT, "init", "-q"])
        trees = []
        for tag in ("a", "b"):
            for i in range(5000):
                (repo / "d" / f"f{i}").write_text(f"{tag}{i}\n")
            git([GIT, "add", "-A"])
            trees.append(git([GIT, "write-tree"], text=True).stdout.strip())
        git([GIT, "read-tree", "--reset", "-u", trees[0]])
        lock = repo / ".git" / "index.lock"

        task = asyncio.create_task(
            _run([GIT, "read-tree", "--reset", "-u", trees[1]], timeout=60.0, cwd=repo)
        )
        first = repo / "d" / "f0"
        deadline = time.monotonic() + 30.0
        # git opens index.lock before arming its signal cleanup; cancel once it writes the worktree.
        while not (lock.exists() and _read_or_empty(first) == "b0\n"):
            assert not task.done(), "read-tree finished before the cancel"
            assert time.monotonic() < deadline, "read-tree never started writing"
            await asyncio.sleep(0.0005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert not lock.exists()
        # The index is only committed at the end, so trees[0] proves it was interrupted.
        index_tree = git([GIT, "write-tree"], text=True).stdout.strip()
        assert index_tree == trees[0]
        ok, err = await _run(
            [GIT, "read-tree", "--reset", "-u", trees[0]], timeout=60.0, cwd=repo
        )
        assert ok, err

    @pytest.mark.asyncio
    async def test_timeout_returns_with_flooding_child(self, tmp_path):
        """A chatty child that ignores SIGTERM must not park _run forever."""
        # >128KB unread output pauses the reader, so the pipe never sees EOF and
        # a bare proc.wait() is never woken; only draining releases it.
        script = "trap '' TERM; while :; do head -c 1000000 /dev/zero; done"
        ok, msg = await asyncio.wait_for(
            _run(["/bin/bash", "-c", script], timeout=0.5, cwd=tmp_path), timeout=20.0
        )
        assert ok is False
        assert "timed out" in msg

    @pytest.mark.asyncio
    async def test_uncapped_step_logs_while_running_and_stops_after(
        self, tmp_path, caplog
    ):
        with patch("updater.executor._UNCAPPED_LOG_S", 0.1):
            ok, _ = await _run(["/bin/sleep", "0.35"], timeout=None, cwd=tmp_path)
            logged = caplog.text.count("still running")
            await asyncio.sleep(0.3)
        assert ok is True
        assert logged >= 2
        # The watcher is cancelled with the step, so nothing logs after it ends.
        assert caplog.text.count("still running") == logged


class TestGitClone:
    @pytest.mark.asyncio
    async def test_rejects_non_https_url(self, tmp_path):
        ok, msg = await git_clone("git@github.com:x/y", tmp_path / "y")
        assert ok is False
        assert "https" in msg

    @pytest.mark.asyncio
    async def test_rejects_none_path(self):
        ok, msg = await git_clone("https://github.com/x/y", None)
        assert ok is False

    @pytest.mark.asyncio
    async def test_rejects_bad_branch(self, tmp_path):
        ok, msg = await git_clone(
            "https://github.com/x/y", tmp_path / "y", branch="../evil"
        )
        assert ok is False
        assert "branch" in msg

    @pytest.mark.asyncio
    async def test_builds_clone_argv_with_branch(self, tmp_path):
        dest = tmp_path / "y"
        with patch(
            "updater.executor._run", new_callable=AsyncMock, return_value=(True, "")
        ) as mock_run:
            ok, _ = await git_clone("https://github.com/x/y", dest, branch="main")
        assert ok is True
        argv = mock_run.call_args[0][0]
        assert argv[:2] == ["/usr/bin/git", "clone"]
        assert "--branch" in argv and "main" in argv
        assert argv[-2:] == ["https://github.com/x/y", str(dest)]


class TestGitRemoteReachable:
    @pytest.mark.asyncio
    async def test_rejects_non_https_without_running(self):
        with patch("updater.executor._run", new_callable=AsyncMock) as mock_run:
            assert await git_remote_reachable("git@github.com:x/y") is False
        mock_run.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ok", [True, False])
    async def test_short_bounded_ls_remote(self, ok):
        with patch(
            "updater.executor._run", new_callable=AsyncMock, return_value=(ok, "")
        ) as mock_run:
            assert await git_remote_reachable("https://github.com/x/y") is ok
        assert mock_run.call_args[0][0][1:] == [
            "ls-remote",
            "https://github.com/x/y",
            "HEAD",
        ]
        assert mock_run.call_args.kwargs["timeout"] <= 20.0


class TestGitGetHash:
    @pytest.mark.asyncio
    async def test_success(self, tmp_path):
        proc = _make_proc(0, b"abc1234\n", b"")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            result = await git_get_hash(tmp_path)
        assert result == "abc1234"

    @pytest.mark.asyncio
    async def test_none_path_returns_empty(self):
        assert await git_get_hash(None) == ""

    @pytest.mark.asyncio
    async def test_failure_returns_empty(self, tmp_path):
        proc = _make_proc(1, b"", b"fatal: not a repo\n")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            result = await git_get_hash(tmp_path)
        assert result == ""


class TestGitIsDirty:
    @pytest.mark.asyncio
    async def test_dirty(self, tmp_path):
        proc = _make_proc(0, b"M modified_file.py\n", b"")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            assert await git_is_dirty(tmp_path) is True

    @pytest.mark.asyncio
    async def test_clean(self, tmp_path):
        proc = _make_proc(0, b"", b"")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            assert await git_is_dirty(tmp_path) is False

    @pytest.mark.asyncio
    async def test_command_failure(self, tmp_path):
        proc = _make_proc(1, b"", b"error\n")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            assert await git_is_dirty(tmp_path) is False


@pytest.mark.skipif(shutil.which("git") is None, reason="needs a real git binary")
class TestGitUntrackedPaths:
    """Real git: untracked-vs-a-foreign-index listing used by the reclone carry-over."""

    @pytest.mark.asyncio
    async def test_lists_untracked_against_fresh_index(self, tmp_path):
        new, old = tmp_path / "new", tmp_path / "old"
        for tree in (new, old):
            (tree / "klippy" / "extras").mkdir(parents=True)
            (tree / "a.py").write_text("a")
            (tree / "klippy" / "extras" / "x.py").write_text("x")
        assert (await _run(["git", "init", "-q", str(new)], timeout=10.0))[0]
        assert (await _run(["git", "add", "-A"], cwd=new, timeout=10.0))[0]
        (old / ".config").write_text("cfg")
        (old / "out").mkdir()
        (old / "out" / "klipper.bin").write_text("bin")
        (old / "klippy" / "extras" / "mmu.py").symlink_to("/nonexistent")
        (old / ".git").mkdir()
        (old / ".git" / "HEAD").write_text("corrupt")  # old repo unreadable
        entries = await git_untracked_paths(old, new / ".git")
        assert entries is not None
        assert sorted(entries) == [".config", "klippy/extras/mmu.py", "out/"]

    @pytest.mark.asyncio
    async def test_bad_git_dir_returns_none(self, tmp_path):
        assert await git_untracked_paths(tmp_path, tmp_path / ".git") is None


class TestGitCommitsBehind:
    @pytest.mark.asyncio
    async def test_returns_count(self, tmp_path):
        proc = _make_proc(0, b"3\n", b"")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            assert await git_commits_behind(tmp_path) == 3

    @pytest.mark.asyncio
    async def test_failure_returns_minus_one(self, tmp_path):
        proc = _make_proc(1, b"", b"error\n")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            assert await git_commits_behind(tmp_path) == -1


class TestGitGetCurrentBranch:
    @pytest.mark.asyncio
    async def test_success(self, tmp_path):
        proc = _make_proc(0, b"main\n", b"")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            assert await git_get_current_branch(tmp_path) == "main"

    @pytest.mark.asyncio
    async def test_failure_returns_empty(self, tmp_path):
        proc = _make_proc(1, b"", b"error\n")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            assert await git_get_current_branch(tmp_path) == ""


class TestGitRemoteUrl:
    @pytest.mark.asyncio
    async def test_success(self, tmp_path):
        proc = _make_proc(0, b"https://github.com/user/repo.git\n", b"")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            result = await git_remote_url(tmp_path)
        assert result == "https://github.com/user/repo.git"

    @pytest.mark.asyncio
    async def test_failure_returns_empty(self, tmp_path):
        proc = _make_proc(1, b"", b"error\n")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            assert await git_remote_url(tmp_path) == ""


class TestGitConfigOriginUrl:
    """A broken .git must yield its own origin, never a parent repo's (get-url walks up)."""

    @staticmethod
    def _repo(path: Path, url: str) -> None:
        path.mkdir(parents=True, exist_ok=True)
        for args in (["init", "-q"], ["remote", "add", "origin", url]):
            subprocess.run(["git", *args], cwd=path, check=True, capture_output=True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "damage", ["none", "garbage_head", "no_head", "no_objects"]
    )
    async def test_reads_own_config_through_damage(self, tmp_path, monkeypatch, damage):
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
        outer, inner = tmp_path / "outer", tmp_path / "outer" / "inner"
        self._repo(outer, "https://example.com/outer")
        self._repo(inner, "https://example.com/inner")
        git_dir = inner / ".git"
        if damage == "garbage_head":
            (git_dir / "HEAD").write_bytes(b"\0garbage")
        elif damage == "no_head":
            (git_dir / "HEAD").unlink()
        elif damage == "no_objects":
            shutil.rmtree(git_dir / "objects")
        assert await git_config_origin_url(inner) == "https://example.com/inner"
        walked = "https://example.com/" + ("inner" if damage == "none" else "outer")
        assert await git_remote_url(inner) == walked

    @pytest.mark.asyncio
    async def test_missing_config_returns_empty(self, tmp_path):
        (tmp_path / ".git").mkdir()
        assert await git_config_origin_url(tmp_path) == ""


class TestGitDescribe:
    @pytest.mark.asyncio
    async def test_success(self, tmp_path):
        proc = _make_proc(0, b"v1.0.0\n", b"")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            assert await git_describe(tmp_path) == "v1.0.0"

    @pytest.mark.asyncio
    async def test_failure_returns_empty(self, tmp_path):
        proc = _make_proc(1, b"", b"no tags\n")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            assert await git_describe(tmp_path) == ""

    @pytest.mark.asyncio
    async def test_uses_custom_ref(self, tmp_path):
        proc = _make_proc(0, b"v2.0.0\n", b"")
        exec_mock = AsyncMock(return_value=proc)
        with patch("asyncio.create_subprocess_exec", exec_mock):
            await git_describe(tmp_path, ref="origin/main")
        cmd = exec_mock.call_args.args
        assert "origin/main" in cmd

    @pytest.mark.asyncio
    async def test_describes_with_tags_and_hash_fallback(self, tmp_path):
        proc = _make_proc(0, b"v1.0.0-12-gabc1234\n", b"")
        exec_mock = AsyncMock(return_value=proc)
        with patch("asyncio.create_subprocess_exec", exec_mock):
            assert await git_describe(tmp_path) == "v1.0.0-12-gabc1234"
        cmd = exec_mock.call_args.args
        assert "--tags" in cmd and "--always" in cmd


class TestGitResetToHash:
    @pytest.mark.asyncio
    async def test_success(self, tmp_path):
        proc = _make_proc(0, b"HEAD is now at abc1234\n", b"")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            ok, _ = await git_reset_to_hash(tmp_path, "abc1234")
        assert ok is True

    @pytest.mark.asyncio
    async def test_none_path_returns_false(self):
        ok, msg = await git_reset_to_hash(None, "abc1234")
        assert ok is False
        assert "path" in msg

    @pytest.mark.asyncio
    async def test_empty_hash_returns_false(self, tmp_path):
        ok, msg = await git_reset_to_hash(tmp_path, "")
        assert ok is False
        assert "prev_hash" in msg

    @pytest.mark.asyncio
    async def test_invalid_ref_rejected(self, tmp_path):
        ok, msg = await git_reset_to_hash(tmp_path, "'; rm -rf /")
        assert ok is False
        assert "invalid git ref" in msg

    @pytest.mark.asyncio
    async def test_valid_sha_accepted(self, tmp_path):
        proc = _make_proc(0, b"HEAD is now at abc1234\n", b"")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            ok, _ = await git_reset_to_hash(tmp_path, "abc1234f")
        assert ok is True

    @pytest.mark.asyncio
    async def test_valid_origin_ref_accepted(self, tmp_path):
        proc = _make_proc(0, b"HEAD is now at deadbeef\n", b"")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            ok, _ = await git_reset_to_hash(tmp_path, "origin/main")
        assert ok is True

    @pytest.mark.asyncio
    async def test_valid_tag_accepted(self, tmp_path):
        proc = _make_proc(0, b"HEAD is now at deadbeef\n", b"")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            ok, _ = await git_reset_to_hash(tmp_path, "v1.2.3")
        assert ok is True


class TestGitResetToHashEnv:
    def test_make_clean_env_excludes_dbus(self):
        import os

        with patch.dict(
            os.environ, {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus"}
        ):
            env = _make_clean_env()
        assert "DBUS_SESSION_BUS_ADDRESS" not in env

    def test_make_clean_env_excludes_xdg_runtime(self):
        import os

        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/run/user/1000"}):
            env = _make_clean_env()
        assert "XDG_RUNTIME_DIR" not in env


class TestGitPruneExtraRemotes:
    @pytest.mark.asyncio
    async def test_removes_extra_remote(self, tmp_path):
        list_proc = _make_proc(0, b"origin\neddy\n", b"")
        remove_proc = _make_proc(0, b"", b"")
        exec_mock = AsyncMock(side_effect=[list_proc, remove_proc])
        with patch("asyncio.create_subprocess_exec", exec_mock):
            await git_prune_extra_remotes(tmp_path)
        assert exec_mock.call_count == 2

    @pytest.mark.asyncio
    async def test_keeps_only_origin(self, tmp_path):
        list_proc = _make_proc(0, b"origin\n", b"")
        exec_mock = AsyncMock(return_value=list_proc)
        with patch("asyncio.create_subprocess_exec", exec_mock):
            await git_prune_extra_remotes(tmp_path)
        assert exec_mock.call_count == 1

    @pytest.mark.asyncio
    async def test_list_failure_is_noop(self, tmp_path):
        list_proc = _make_proc(1, b"", b"error\n")
        exec_mock = AsyncMock(return_value=list_proc)
        with patch("asyncio.create_subprocess_exec", exec_mock):
            await git_prune_extra_remotes(tmp_path)
        assert exec_mock.call_count == 1


_TLS_ERR = "fatal: server certificate verification failed. CAfile: none CRLfile: none"


def _mark_verified(marker: Path, jump: int = 0) -> None:
    """Write the marker as bs-clock-sync does; jump = wall-clock jump since then."""
    boot = int(time.clock_gettime(time.CLOCK_BOOTTIME))
    marker.write_text(f"{int(time.time()) - jump} {boot}\n")


class _GatedFetch:
    """Fetch stub: /slow fails only once the gate opens, like a fetch outlasting a heal."""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.calls: dict[str, int] = {}

    async def __call__(self, path: Path, **_: object) -> tuple[bool, str]:
        n = self.calls[str(path)] = self.calls.get(str(path), 0) + 1
        if n > 1:
            return (True, "")
        if str(path) == "/slow":
            await self.gate.wait()
        return (False, _TLS_ERR)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("output", "synced", "verified", "clock"),
    [
        (_TLS_ERR, False, False, True),
        (_TLS_ERR, True, False, False),
        (_TLS_ERR, False, True, False),  # bs-clock-sync confirmed the clock
        ("fatal: timed out", False, False, False),
    ],
)
async def test_explain_fetch_error(tmp_path, output, synced, verified, clock):
    marker = tmp_path / "verified"
    if verified:
        _mark_verified(marker)
    with (
        patch("updater.executor.CLOCK_VERIFIED_MARKER", marker),
        patch("updater.executor.ntp_synchronized", AsyncMock(return_value=synced)),
    ):
        result = await explain_fetch_error(output)
    assert result.startswith(CLOCK_UNSYNCED) is clock
    assert result.endswith(output)


@pytest.mark.parametrize(
    ("content", "valid"),
    [
        ("now", True),
        ("drift", True),  # under the jump threshold
        ("back", False),
        ("ahead", False),
        ("1700000000\n", False),  # single field from an older script
        ("garbage\n", False),
        (None, False),
    ],
)
def test_clock_verified(tmp_path, content, valid):
    """The marker holds only while wall time has kept pace with boot time."""
    marker = tmp_path / "verified"
    jumps = {"now": 0, "drift": 60, "back": 30 * 86400, "ahead": -3600}
    if content in jumps:
        _mark_verified(marker, jumps[content])
    elif content is not None:
        marker.write_text(content)
    with patch("updater.executor.CLOCK_VERIFIED_MARKER", marker):
        assert clock_verified() is valid


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("run", "synced"),
    [
        ((True, "no\n"), False),
        ((True, "yes\n"), True),
        ((False, "Failed to connect to bus"), True),  # unknown never blames the clock
        (FileNotFoundError("timedatectl"), True),
    ],
)
async def test_ntp_synchronized(run, synced):
    mock = (
        AsyncMock(side_effect=run)
        if isinstance(run, Exception)
        else AsyncMock(return_value=run)
    )
    with patch("updater.executor._run", mock):
        assert await ntp_synchronized() is synced


class TestClockHeal:
    @pytest.fixture(autouse=True)
    def _fresh(self, tmp_path):
        marker = tmp_path / "verified"
        with (
            patch("updater.executor.CLOCK_VERIFIED_MARKER", marker),
            patch("updater.executor.CLOCK_HEAL_DISABLED", tmp_path / "disabled"),
            patch.dict("updater.executor._clock_heal", {"last": float("-inf")}),
        ):
            yield marker

    @pytest.mark.asyncio
    async def test_kill_switch_never_starts_the_unit(self, tmp_path):
        """With the kill switch the clock error is reported but nothing runs as root."""
        (tmp_path / "disabled").touch()
        fetch = AsyncMock(return_value=(False, _TLS_ERR))
        run = AsyncMock()
        with (
            patch("updater.executor._git_fetch_once", fetch),
            patch("updater.executor.ntp_synchronized", AsyncMock(return_value=False)),
            patch("updater.executor._run", run),
        ):
            assert await git_fetch(Path("/x")) == (False, _TLS_ERR)
        run.assert_not_called()
        assert fetch.await_count == 1

    @pytest.mark.asyncio
    async def test_fetch_retries_after_heal(self, _fresh):
        fetch = AsyncMock(side_effect=[(False, _TLS_ERR), (True, "")])
        run = AsyncMock(
            side_effect=lambda *a, **k: _mark_verified(_fresh) or (True, "")
        )
        with (
            patch("updater.executor._git_fetch_once", fetch),
            patch("updater.executor.ntp_synchronized", AsyncMock(return_value=False)),
            patch("updater.executor._run", run),
        ):
            assert await git_fetch(Path("/x")) == (True, "")
        assert run.call_args.args[0][-2:] == ["start", "BlocksScreen-clock.service"]
        assert fetch.await_count == 2

    @pytest.mark.asyncio
    async def test_clock_jump_after_verification_heals_again(self, _fresh):
        """A clock that went wrong again after a heal is relabelled and healed again."""
        _mark_verified(_fresh, jump=30 * 86400)
        fetch = AsyncMock(side_effect=[(False, _TLS_ERR), (True, "")])
        run = AsyncMock(
            side_effect=lambda *a, **k: _mark_verified(_fresh) or (True, "")
        )
        with (
            patch("updater.executor._git_fetch_once", fetch),
            patch("updater.executor.ntp_synchronized", AsyncMock(return_value=False)),
            patch("updater.executor._run", run),
        ):
            assert (await explain_fetch_error(_TLS_ERR)).startswith(CLOCK_UNSYNCED)
            assert await git_fetch(Path("/x")) == (True, "")
        assert run.await_count == 1

    @pytest.mark.asyncio
    async def test_unhealed_clock_keeps_error_and_rate_limits(self, _fresh):
        fetch = AsyncMock(return_value=(False, _TLS_ERR))
        run = AsyncMock(return_value=(True, ""))
        with (
            patch("updater.executor._git_fetch_once", fetch),
            patch("updater.executor.ntp_synchronized", AsyncMock(return_value=False)),
            patch("updater.executor._run", run),
        ):
            assert await git_fetch(Path("/x")) == (False, _TLS_ERR)
            assert await git_fetch(Path("/x")) == (False, _TLS_ERR)
        assert run.await_count == 1  # second failure inside the retry window
        assert fetch.await_count == 2

    @pytest.mark.asyncio
    async def test_retry_window_starts_when_the_run_ends(self, _fresh):
        """A run longer than the window must not let the next repo start another."""
        seen: list[float] = []
        run = AsyncMock(
            side_effect=lambda *a, **k: seen.append(time.monotonic()) or (True, "")
        )
        with (
            patch("updater.executor.ntp_synchronized", AsyncMock(return_value=False)),
            patch("updater.executor._run", run),
        ):
            assert await heal_clock() is False
        assert _clock_heal["last"] >= seen[0]

    @pytest.mark.asyncio
    async def test_failure_outlasting_a_concurrent_heal_retries(self, _fresh):
        """A fetch that fails after another fetch healed the clock still retries."""
        fetch = _GatedFetch()
        run = AsyncMock(
            side_effect=lambda *a, **k: (
                _mark_verified(_fresh) or fetch.gate.set() or (True, "")
            )
        )
        with (
            patch("updater.executor._git_fetch_once", fetch),
            patch("updater.executor.ntp_synchronized", AsyncMock(return_value=False)),
            patch("updater.executor._run", run),
        ):
            slow = asyncio.create_task(git_fetch(Path("/slow")))
            await asyncio.sleep(0)
            assert await git_fetch(Path("/fast")) == (True, "")
            assert await slow == (True, "")
        assert run.await_count == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "err",
        [
            "E: Release file for http://deb.debian.org/debian/dists/bookworm-updates/"
            "InRelease is expired (invalid since 3d 2h). Updates for this repository "
            "will not be applied.",
            "E: Release file for http://archive.raspberrypi.com/debian/dists/bookworm/"
            "InRelease is not valid yet (invalid for another 40d 1h). Updates for this "
            "repository will not be applied.",
        ],
    )
    async def test_apt_release_date_heals_and_retries(self, _fresh, err):
        runs = [(False, err), (True, ""), (True, "Hit:1")]
        run = AsyncMock(
            side_effect=lambda cmd, **k: (
                ("start" in cmd and _mark_verified(_fresh)) or runs.pop(0)
            )
        )
        with (
            patch("updater.executor.ntp_synchronized", AsyncMock(return_value=False)),
            patch("updater.executor._run", run),
        ):
            assert await apt_update() == (True, "Hit:1")
        assert run.call_args_list[1].args[0][-2:] == [
            "start",
            "BlocksScreen-clock.service",
        ]

    @pytest.mark.asyncio
    async def test_apt_network_failure_never_heals(self, _fresh):
        run = AsyncMock(return_value=(False, "E: Failed to fetch: Temporary failure"))
        with (
            patch("updater.executor.ntp_synchronized", AsyncMock(return_value=False)),
            patch("updater.executor._run", run),
        ):
            assert (await apt_update())[0] is False
        assert run.await_count == 1

    @pytest.mark.asyncio
    async def test_non_clock_failure_never_heals(self):
        run = AsyncMock()
        with (
            patch(
                "updater.executor._git_fetch_once",
                AsyncMock(return_value=(False, "timeout")),
            ),
            patch("updater.executor._run", run),
        ):
            assert await git_fetch(Path("/x")) == (False, "timeout")
        run.assert_not_called()


class TestGitFetch:
    @pytest.mark.asyncio
    async def test_success(self, tmp_path):
        # git remote (for prune) returns only origin, then fetch succeeds
        prune_proc = _make_proc(0, b"origin\n", b"")
        fetch_proc = _make_proc(0, b"From https://github.com\n", b"")
        exec_mock = AsyncMock(side_effect=[prune_proc, fetch_proc])
        with patch("asyncio.create_subprocess_exec", exec_mock):
            ok, _ = await git_fetch(tmp_path)
        assert ok is True

    @pytest.mark.asyncio
    async def test_status_fetch_ignores_extra_remote(self, tmp_path):
        """An extra remote must not fail the non-pruning status fetch (--all + --atomic)."""
        repo, origin = tmp_path / "repo", tmp_path / "origin.git"
        assert (await _run(["git", "init", "-q", "--bare", str(origin)], timeout=10.0))[
            0
        ]
        assert (await _run(["git", "init", "-q", str(repo)], timeout=10.0))[0]
        for name, url in (("origin", origin), ("extra", tmp_path / "missing.git")):
            ok, _ = await _run(
                ["git", "remote", "add", name, str(url)], cwd=repo, timeout=10.0
            )
            assert ok
        ok, out = await git_fetch(repo, prune_remotes=False)
        assert ok, out
        assert (await _run(["git", "remote"], cwd=repo, timeout=10.0))[1].split() == [
            "extra",
            "origin",
        ]

    @pytest.mark.asyncio
    async def test_unreachable_origin_reads_as_network_error(self, tmp_path):
        """Real git output from a fetch whose host never resolves (.invalid, RFC 6761)."""
        repo = tmp_path / "repo"
        assert (await _run(["git", "init", "-q", str(repo)], timeout=10.0))[0]
        url = "https://bs-offline.invalid/repo.git"
        assert (
            await _run(["git", "remote", "add", "origin", url], cwd=repo, timeout=10.0)
        )[0]
        ok, out = await git_fetch(repo, prune_remotes=False)
        assert not ok
        assert git_is_network_error(out), out

    @pytest.mark.asyncio
    async def test_stalled_transfer_aborts_as_network_error(
        self, tmp_path, monkeypatch
    ):
        """A server that accepts and never answers, like a WAN drop after connect."""
        # Held so a collected StreamWriter cannot close the socket (Python 3.12+).
        writers: list[asyncio.StreamWriter] = []
        server = await asyncio.start_server(
            lambda _r, w: writers.append(w), "127.0.0.1", 0, reuse_address=True
        )
        port = server.sockets[0].getsockname()[1]
        repo = tmp_path / "repo"
        assert (await _run(["git", "init", "-q", str(repo)], timeout=10.0))[0]
        url = f"http://127.0.0.1:{port}/repo.git"
        assert (
            await _run(["git", "remote", "add", "origin", url], cwd=repo, timeout=10.0)
        )[0]
        monkeypatch.setattr(
            sys.modules[git_fetch.__module__], "_GIT_LOW_SPEED_TIME", "2"
        )
        start = time.monotonic()
        async with server:
            ok, out = await git_fetch(repo, prune_remotes=False)
            for w in writers:
                w.close()
        assert not ok
        assert time.monotonic() - start < 15
        assert "too slow" in out.lower() and git_is_network_error(out), out

    @pytest.mark.parametrize(
        ("output", "expected"),
        [
            (
                "fatal: unable to access 'u': The requested URL returned error: 403",
                True,
            ),
            (
                "fatal: unable to access 'u': SSL certificate problem: not yet valid",
                True,
            ),
            ("timed out after 120.0s", True),
            (
                "error: RPC failed; curl 28 Operation too slow. Less than 1000 "
                "bytes/sec transferred the last 30 seconds\nfatal: early EOF",
                True,
            ),
            ("fatal: --atomic can only be used when fetching from one remote", False),
            ("error: object file .git/objects/ab/cd is empty", False),
        ],
    )
    def test_network_error_classifier(self, output, expected):
        assert git_is_network_error(output) is expected

    @pytest.mark.asyncio
    async def test_none_path_returns_false(self):
        ok, _ = await git_fetch(None)
        assert ok is False

    @pytest.mark.asyncio
    async def test_fetch_failure(self, tmp_path):
        prune_proc = _make_proc(0, b"origin\n", b"")
        fail_proc = _make_proc(1, b"", b"network error\n")
        exec_mock = AsyncMock(side_effect=[prune_proc, fail_proc])
        with patch("asyncio.create_subprocess_exec", exec_mock):
            ok, out = await git_fetch(tmp_path)
        assert ok is False
        assert "network error" in out

    @pytest.mark.asyncio
    async def test_repairs_broken_ref_then_retries(self, tmp_path):
        broken = (
            b"error: cannot lock ref 'refs/remotes/origin/fix/x': unable to "
            b"resolve reference 'refs/remotes/origin/fix/x': reference broken\n"
        )
        prune_proc = _make_proc(0, b"origin\n", b"")
        fail_proc = _make_proc(1, b"", broken)
        del_proc = _make_proc(0, b"", b"")
        retry_proc = _make_proc(0, b"From https://github.com\n", b"")
        exec_mock = AsyncMock(side_effect=[prune_proc, fail_proc, del_proc, retry_proc])
        with patch("asyncio.create_subprocess_exec", exec_mock):
            ok, _ = await git_fetch(tmp_path)
        assert ok is True
        argvs = [call.args for call in exec_mock.call_args_list]
        assert any(
            "update-ref" in a and "refs/remotes/origin/fix/x" in a for a in argvs
        )

    @pytest.mark.asyncio
    async def test_broken_ref_unparseable_does_not_retry(self, tmp_path):
        prune_proc = _make_proc(0, b"origin\n", b"")
        fail_proc = _make_proc(1, b"", b"fatal: reference broken somewhere\n")
        exec_mock = AsyncMock(side_effect=[prune_proc, fail_proc])
        with patch("asyncio.create_subprocess_exec", exec_mock):
            ok, _ = await git_fetch(tmp_path)
        assert ok is False
        assert exec_mock.call_count == 2

    @pytest.mark.asyncio
    async def test_update_ref_failure_falls_back_to_unlink(self, tmp_path):
        ref = "refs/remotes/origin/fix/x"
        (tmp_path / ".git" / ref).parent.mkdir(parents=True)
        (tmp_path / ".git" / ref).write_text("")
        broken = (
            f"error: cannot lock ref '{ref}': unable to "
            f"resolve reference '{ref}': reference broken\n"
        ).encode()
        prune_proc = _make_proc(0, b"origin\n", b"")
        fail_proc = _make_proc(1, b"", broken)
        del_proc = _make_proc(1, b"", b"error: unable to resolve reference\n")
        retry_proc = _make_proc(0, b"From https://github.com\n", b"")
        exec_mock = AsyncMock(side_effect=[prune_proc, fail_proc, del_proc, retry_proc])
        with patch("asyncio.create_subprocess_exec", exec_mock):
            ok, _ = await git_fetch(tmp_path)
        assert ok is True
        assert not (tmp_path / ".git" / ref).exists()

    def test_remove_broken_loose_ref_deletes_file_and_reflog(self, tmp_path):
        ref = "refs/remotes/origin/fix/x"
        (tmp_path / ".git" / ref).parent.mkdir(parents=True)
        (tmp_path / ".git" / ref).write_text("")
        (tmp_path / ".git" / "logs" / ref).parent.mkdir(parents=True)
        (tmp_path / ".git" / "logs" / ref).write_text("")
        _remove_broken_loose_ref(tmp_path, ref)
        assert not (tmp_path / ".git" / ref).exists()
        assert not (tmp_path / ".git" / "logs" / ref).exists()


class TestGitPull:
    @pytest.mark.asyncio
    async def test_success(self, tmp_path):
        proc = _make_proc(0, b"Already up to date.\n", b"")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            ok, _ = await git_pull(tmp_path)
        assert ok is True

    @pytest.mark.asyncio
    async def test_failure(self, tmp_path):
        proc = _make_proc(1, b"", b"conflict\n")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            ok, out = await git_pull(tmp_path)
        assert ok is False
        assert "conflict" in out

    @pytest.mark.asyncio
    async def test_none_path_returns_false(self):
        ok, _ = await git_pull(None)
        assert ok is False


class TestGitCheckout:
    @pytest.mark.asyncio
    async def test_success(self, tmp_path):
        branch_proc = _make_proc(0, b"main\n", b"")
        checkout_proc = _make_proc(0, b"Switched to branch 'develop'\n", b"")
        exec_mock = AsyncMock(side_effect=[branch_proc, checkout_proc])
        with patch("asyncio.create_subprocess_exec", exec_mock):
            ok, _ = await git_checkout(tmp_path, "develop")
        assert ok is True

    @pytest.mark.asyncio
    async def test_already_on_branch(self, tmp_path):
        branch_proc = _make_proc(0, b"develop\n", b"")
        exec_mock = AsyncMock(return_value=branch_proc)
        with patch("asyncio.create_subprocess_exec", exec_mock):
            ok, msg = await git_checkout(tmp_path, "develop")
        assert ok is True
        assert "already" in msg
        assert exec_mock.call_count == 1

    @pytest.mark.asyncio
    async def test_invalid_branch_name_rejected(self, tmp_path):
        ok, msg = await git_checkout(tmp_path, "bad branch!")
        assert ok is False
        assert "invalid" in msg

    @pytest.mark.asyncio
    async def test_empty_branch_rejected(self, tmp_path):
        ok, _ = await git_checkout(tmp_path, "")
        assert ok is False

    @pytest.mark.asyncio
    async def test_failure(self, tmp_path):
        branch_proc = _make_proc(0, b"main\n", b"")
        checkout_proc = _make_proc(1, b"", b"branch not found\n")
        exec_mock = AsyncMock(side_effect=[branch_proc, checkout_proc])
        with patch("asyncio.create_subprocess_exec", exec_mock):
            ok, out = await git_checkout(tmp_path, "missing-branch")
        assert ok is False
        assert "branch not found" in out

    @pytest.mark.asyncio
    async def test_force_adds_f_flag(self, tmp_path):
        # force=True overwrites untracked collisions that would abort a plain switch.
        branch_proc = _make_proc(0, b"main\n", b"")
        checkout_proc = _make_proc(0, b"", b"")
        exec_mock = AsyncMock(side_effect=[branch_proc, checkout_proc])
        with patch("asyncio.create_subprocess_exec", exec_mock):
            ok, _ = await git_checkout(tmp_path, "develop", force=True)
        assert ok is True
        argv = list(exec_mock.call_args_list[1].args)
        assert argv[:3] == ["/usr/bin/git", "checkout", "-f"]


_LOCKED = "E: Could not get lock /var/lib/apt/lists/lock. It is held by process 7\n"


def _write_release(lists: Path, name: str, files: dict[str, bytes]) -> None:
    """Write a minimal InRelease whose SHA256 section names the given list files."""
    rows = "".join(
        f" {hashlib.sha256(b).hexdigest()} {len(b)} {rel}\n" for rel, b in files.items()
    )
    md5 = "".join(f" {'0' * 32} {len(b)} {rel}\n" for rel, b in files.items())
    (lists / name).write_text(
        "-----BEGIN PGP SIGNED MESSAGE-----\nCodename: bookworm\n"
        f"MD5Sum:\n{md5}SHA256:\n{rows}"
        "-----BEGIN PGP SIGNATURE-----\n"
    )


class TestAptUpdate:
    @pytest.mark.asyncio
    async def test_success(self):
        proc = _make_proc(0, b"Hit:1 http://archive\n", b"")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            ok, _ = await apt_update()
        assert ok is True

    @pytest.mark.asyncio
    async def test_failure(self):
        proc = _make_proc(1, b"", b"network error\n")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            ok, out = await apt_update()
        assert ok is False
        assert "network error" in out

    @pytest.mark.asyncio
    async def test_unreachable_source_on_exit_0_is_warned(
        self, tmp_path, monkeypatch, caplog
    ):
        monkeypatch.setattr(
            importlib.import_module("updater.executor"), "_APT_LISTS", tmp_path
        )
        proc = _make_proc(
            0,
            b"Hit:1 http://archive bookworm InRelease\n",
            b"W: Failed to fetch https://invalid.invalid/dists/bookworm/InRelease"
            b"  Could not resolve 'invalid.invalid'\n"
            b"W: Some index files failed to download.\n",
        )
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            ok, _ = await apt_update()
        assert ok is True
        assert "sources unreachable" in caplog.text
        assert "invalid.invalid" in caplog.text

    @pytest.mark.asyncio
    async def test_corrupt_lists_cleared_and_refetched(self):
        run = AsyncMock(
            side_effect=[
                (False, "E: Problem with MergeList /var/lib/apt/lists/x_Packages\n"),
                (True, ""),
                (True, "Hit:1 http://archive\n"),
            ]
        )
        with patch("updater.executor._run", run):
            ok, _ = await apt_update()
        assert ok is True
        assert [c.args[0][2] for c in run.call_args_list] == [
            "update",
            "clear-lists",
            "update",
        ]

    @pytest.mark.parametrize(
        ("err", "want"),
        [
            ("E: The repository 'https://x bookworm Release' is not signed.\n", True),
            (
                "E: The repository 'https://x Release' does not have a Release file.\n",
                True,
            ),
            (
                "E: The repository 'https://x Release' is not signed.\nE: dpkg lock\n",
                False,
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_only_per_source_errors_are_tolerated(self, err, want):
        with patch("updater.executor._run", AsyncMock(return_value=(False, err))):
            ok, _ = await apt_update()
        assert ok is want

    @pytest.mark.parametrize(
        ("results", "ok", "calls"),
        [
            ([(False, _LOCKED), (True, "Hit:1\n")], True, 2),
            ([(False, _LOCKED)] * 4, False, 4),
            ([(False, "E: Failed to fetch x\n")], False, 1),
        ],
    )
    @pytest.mark.asyncio
    async def test_lock_held_by_other_apt_is_waited_out(
        self, monkeypatch, results, ok, calls
    ):
        monkeypatch.setattr(
            importlib.import_module("updater.executor"), "_APT_LOCK_WAIT_S", 0.0
        )
        run = AsyncMock(side_effect=results)
        with patch("updater.executor._run", run):
            got, _ = await apt_update()
        assert got is ok
        assert run.await_count == calls

    @pytest.mark.parametrize(
        ("dropped", "verbs"),
        [
            (True, ["update", "drop-lists", "update"]),
            (False, ["update", "drop-lists", "clear-lists", "update"]),
        ],
    )
    @pytest.mark.asyncio
    async def test_truncated_list_is_refetched(
        self, tmp_path, monkeypatch, dropped, verbs
    ):
        lists = tmp_path / "lists"
        lists.mkdir()
        good = b"Package: a\n\n"
        _write_release(
            lists, "m_dists_b_InRelease", {"main/binary-arm64/Packages": good}
        )
        (lists / "m_dists_b_main_binary-arm64_Packages").write_bytes(good[:4])
        monkeypatch.setattr(
            importlib.import_module("updater.executor"), "_APT_LISTS", lists
        )
        results = [(True, "Hit:1\n"), (dropped, "")]
        results += [] if dropped else [(True, "")]
        run = AsyncMock(side_effect=[*results, (True, "Get:1\n")])
        with patch("updater.executor._run", run):
            ok, _ = await apt_update()
        assert ok is True
        assert [c.args[0][2] for c in run.call_args_list] == verbs
        assert run.call_args_list[1].args[0][3:] == [
            "m_dists_b_main_binary-arm64_Packages"
        ]


class TestStaleAptLists:
    @pytest.fixture
    def lists(self, tmp_path, monkeypatch):
        lists = tmp_path / "lists"
        lists.mkdir()
        monkeypatch.setattr(
            importlib.import_module("updater.executor"), "_APT_LISTS", lists
        )
        return lists

    def test_matching_missing_and_compressed_lists_are_not_stale(self, lists):
        body = b"Package: a\n\n"
        _write_release(
            lists,
            "m_dists_b_InRelease",
            {
                "main/binary-arm64/Packages": body,
                "main/binary-arm64/Packages.xz": b"xz",
                "contrib/binary-arm64/Packages": b"never fetched",
            },
        )
        (lists / "m_dists_b_main_binary-arm64_Packages").write_bytes(body)
        assert stale_apt_lists() == []

    @pytest.mark.parametrize(
        "on_disk",
        [b"Pack", b"Package: b\n\n", b"\0" * 12],
        ids=["truncated", "same-size-other-bytes", "nul-padded"],
    )
    def test_size_or_hash_mismatch_is_stale(self, lists, on_disk):
        _write_release(
            lists,
            "m_dists_b_InRelease",
            {"main/binary-arm64/Packages": b"Package: a\n\n"},
        )
        (lists / "m_dists_b_main_binary-arm64_Packages").write_bytes(on_disk)
        assert stale_apt_lists() == ["m_dists_b_main_binary-arm64_Packages"]

    def test_unreadable_lists_dir_is_not_stale(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            importlib.import_module("updater.executor"),
            "_APT_LISTS",
            tmp_path / "missing",
        )
        assert stale_apt_lists() == []


class TestAptUpgrade:
    @pytest.mark.asyncio
    async def test_success(self):
        proc = _make_proc(0, b"0 upgraded\n", b"")
        with patch(
            "updater.executor._list_upgradable_packages", return_value=(True, ["pkg1"])
        ):
            with patch(
                "asyncio.create_subprocess_exec",
                new_callable=AsyncMock,
                return_value=proc,
            ):
                ok, _ = await apt_upgrade()
        assert ok is True

    @pytest.mark.asyncio
    async def test_failure(self):
        proc = _make_proc(1, b"", b"dpkg error\n")
        with patch(
            "updater.executor._list_upgradable_packages", return_value=(True, ["pkg1"])
        ):
            with patch(
                "asyncio.create_subprocess_exec",
                new_callable=AsyncMock,
                return_value=proc,
            ):
                ok, out = await apt_upgrade()
        assert ok is False
        assert "dpkg error" in out

    @pytest.mark.asyncio
    async def test_simulates_then_downloads_then_installs_uncapped(self):
        sim = "Inst pkg1 [1.0] (1.1 Debian:12.13/oldstable [arm64])\n"
        run = AsyncMock(side_effect=[(True, sim), (True, ""), (True, "")])
        with (
            patch(
                "updater.executor._list_upgradable_packages",
                return_value=(True, ["pkg1"]),
            ),
            patch("updater.executor._run", run),
        ):
            ok, _ = await apt_upgrade(exclude=("^linux-",))
        assert ok is True
        simulate, download, install = run.call_args_list
        # Unprivileged dry run with the same by-source opt the wrapper sets.
        assert simulate.args[0] == [
            "/usr/bin/apt-get",
            "-s",
            "-o",
            "APT::Get::Upgrade-By-Source-Package=false",
            "install",
            "--only-upgrade",
            "pkg1",
        ]
        assert download.args[0][1:] == [
            "/usr/local/sbin/bs-apt-helper",
            "download",
            "pkg1",
        ]
        assert install.args[0][1:] == [
            "/usr/local/sbin/bs-apt-helper",
            "upgrade",
            "pkg1",
        ]
        assert install.kwargs["timeout"] is None  # a killed dpkg breaks the db
        wrapper = (
            Path(__file__).resolve().parents[2] / "scripts" / "bs-apt-helper.sh"
        ).read_text()
        assert "DPkg::Lock::Timeout=60" in wrapper  # wait for the lock
        assert "--force-confold" in wrapper  # no conffile prompt
        assert "DEBIAN_FRONTEND=noninteractive" in wrapper
        assert "NEEDRESTART_MODE=a" in wrapper
        assert "APT::Get::Upgrade-By-Source-Package=false" in wrapper

    @pytest.mark.parametrize(
        ("results", "prefix", "calls"),
        [
            # libc-dev upgrade dragging in the kernel meta.
            (
                [(True, "Inst linux-image-rpi-v8 [1] (2 RPi:stable [arm64])\n")],
                APT_REFUSED,
                1,
            ),
            ([(True, ""), (False, "E: Failed to fetch")], APT_NOT_RUN, 2),
        ],
    )
    @pytest.mark.asyncio
    async def test_stops_before_install(self, results, prefix, calls):
        run = AsyncMock(side_effect=results)
        with (
            patch(
                "updater.executor._list_upgradable_packages",
                return_value=(True, ["linux-libc-dev"]),
            ),
            patch("updater.executor._run", run),
        ):
            ok, out = await apt_upgrade(exclude=("^linux-image",))
        assert ok is False
        assert out.startswith(prefix)
        assert run.await_count == calls

    @pytest.mark.asyncio
    async def test_list_failure(self):
        with patch(
            "updater.executor._list_upgradable_packages", return_value=(False, [])
        ):
            ok, out = await apt_upgrade()
        assert ok is False
        assert "list" in out

    @pytest.mark.asyncio
    async def test_no_packages(self):
        with patch(
            "updater.executor._list_upgradable_packages", return_value=(True, [])
        ):
            ok, out = await apt_upgrade()
        assert ok is True
        assert "no packages" in out


class TestAptPreflight:
    def test_foreign_codename_listed(self, tmp_path, monkeypatch):
        lists = tmp_path / "lists"
        lists.mkdir()
        for name, body in {
            "deb_InRelease": "-----BEGIN PGP SIGNED MESSAGE-----\n\nCodename: bookworm\n",
            "sec_InRelease": "Codename: bookworm-security\n",
            "flat_Release": "Origin: flat\n",
            "new_Release": "Codename: trixie\n",
            "new-sec_InRelease": "Codename: trixie-security\n",
            "vendor_InRelease": "Codename: stable\n",
            "new_Packages": "Codename: trixie\n",
        }.items():
            (lists / name).write_text(body)
        monkeypatch.setattr(
            importlib.import_module("updater.executor"), "_APT_LISTS", lists
        )
        assert foreign_apt_sources() == [
            "new-sec_InRelease (trixie-security)",
            "new_Release (trixie)",
        ]

    @pytest.mark.parametrize(
        ("pending", "audit", "healed"),
        [
            (True, (True, ""), True),
            (False, (True, "pkg half-configured\n"), True),
            (False, (True, ""), False),
        ],
    )
    @pytest.mark.asyncio
    async def test_heal_dpkg_configures_only_when_interrupted(
        self, tmp_path, monkeypatch, pending, audit, healed
    ):
        updates = tmp_path / "updates"
        updates.mkdir()
        if pending:
            (updates / "0001").write_text("")
        monkeypatch.setattr(
            importlib.import_module("updater.executor"), "_DPKG_UPDATES", updates
        )
        run = AsyncMock(side_effect=[audit, (True, ""), (True, "")])
        with patch("updater.executor._run", run):
            ok, _ = await heal_dpkg()
        assert ok is True
        argvs = [c.args[0] for c in run.call_args_list]
        assert (
            ["/usr/local/sbin/bs-apt-helper", "configure"] in [a[1:] for a in argvs]
        ) is healed

    @pytest.mark.parametrize(
        ("query", "ok", "reinstalled"),
        [
            ((True, "ii  bash\niHR vim-runtime\nhHR libc6:arm64\n"), True, True),
            ((True, "ii  bash\nhi  raspi-firmware\n"), True, False),
            ((False, "dpkg-query: error"), False, False),
        ],
    )
    @pytest.mark.asyncio
    async def test_heal_dpkg_reinstalls_half_unpacked_packages(
        self, tmp_path, monkeypatch, query, ok, reinstalled
    ):
        updates = tmp_path / "updates"
        updates.mkdir()
        (updates / "0001").write_text("")
        monkeypatch.setattr(
            importlib.import_module("updater.executor"), "_DPKG_UPDATES", updates
        )
        run = AsyncMock(side_effect=[(True, ""), query, (True, "")])
        with patch("updater.executor._run", run):
            got, _ = await heal_dpkg()
        assert got is ok
        argvs = [c.args[0] for c in run.call_args_list]
        assert (
            argvs[-1][1:]
            == [
                "/usr/local/sbin/bs-apt-helper",
                "reinstall",
                "vim-runtime",
                "libc6:arm64",
            ]
        ) is reinstalled

    @pytest.mark.parametrize(
        ("query", "steps", "ok"),
        [
            (
                (True, "iHR vim-runtime\n"),
                ["configure", "reinstall", "configure"],
                True,
            ),
            ((True, "ii  bash\n"), ["configure"], False),
        ],
    )
    @pytest.mark.asyncio
    async def test_heal_dpkg_reinstalls_after_failed_configure(
        self, tmp_path, monkeypatch, query, steps, ok
    ):
        """A failed configure -a must still reinstall half-unpacked packages, then rerun."""
        updates = tmp_path / "updates"
        updates.mkdir()
        (updates / "0001").write_text("")
        monkeypatch.setattr(
            importlib.import_module("updater.executor"), "_DPKG_UPDATES", updates
        )
        run = AsyncMock(
            side_effect=[
                (False, "very bad inconsistent state"),
                query,
                (True, ""),
                (True, ""),
            ]
        )
        with patch("updater.executor._run", run):
            got, _ = await heal_dpkg()
        assert got is ok
        helper = [
            c.args[0][2] for c in run.call_args_list if "bs-apt-helper" in c.args[0][1]
        ]
        assert helper == steps

    @pytest.mark.asyncio
    async def test_holds_only_unheld_installed_kernel_firmware(self):
        query = (
            "install installed linux-image-rpi-v8\n"
            "hold installed linux-headers-rpi-v8\n"
            "install installed bash\n"
            "deinstall config-files firmware-brcm80211\n"
            "install installed raspi-firmware\n"
            "install installed raspberrypi-archive-keyring\n"
        )
        run = AsyncMock(side_effect=[(True, query), (True, "")])
        with patch("updater.executor._run", run):
            await hold_kernel_firmware()
        assert run.call_args.args[0][1:] == [
            "/usr/local/sbin/bs-apt-helper",
            "hold",
            "linux-image-rpi-v8",
            "raspi-firmware",
        ]

    @pytest.mark.parametrize(
        ("healed", "foreign", "ok", "held"),
        [
            ((False, "E: lock"), [], False, False),
            ((True, ""), ["new_Release (trixie)"], False, True),
            ((True, ""), [], True, True),
        ],
    )
    @pytest.mark.asyncio
    async def test_preflight_heals_then_holds_then_refuses_foreign(
        self, healed, foreign, ok, held
    ):
        hold = AsyncMock()
        with (
            patch("updater.executor.heal_dpkg", AsyncMock(return_value=healed)),
            patch("updater.executor.hold_kernel_firmware", hold),
            patch("updater.executor.foreign_apt_sources", return_value=foreign),
        ):
            got, why = await apt_preflight()
        assert got is ok
        assert hold.await_count == held
        # A foreign suite is a refusal, so the press reports it without a dpkg repair.
        assert why.startswith(APT_REFUSED) is bool(foreign)


class TestAptRestore:
    _QUERY = (
        "installed bash\ninstalled gcc-12-base:arm64\nconfig-files firmware-brcm80211\n"
    )

    @pytest.mark.asyncio
    async def test_snapshot_lists_installed_names(self, tmp_path):
        run = AsyncMock(return_value=(True, self._QUERY))
        with (
            patch("updater.executor.Path.home", return_value=tmp_path),
            patch("updater.executor._run", run),
        ):
            ok, path = await _apt_snapshot_packages()
        assert ok is True
        assert path.read_text() == "bash\ngcc-12-base:arm64\n"

    @pytest.mark.parametrize(
        ("snapshot", "argv"),
        [
            ("bash\ngcc-12-base:arm64\n", None),
            (
                "bash\ngcc-12-base:arm64\nlibfoo1:arm64\nnano\n",
                ["install-missing", "libfoo1:arm64", "nano"],
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_reinstalls_only_removed_packages(self, tmp_path, snapshot, argv):
        # Present packages are never passed to apt, so nothing gets upgraded.
        snap = tmp_path / "snap.txt"
        snap.write_text(snapshot)
        run = AsyncMock(side_effect=[(True, self._QUERY), (True, "")])
        with patch("updater.executor._run", run):
            ok, _ = await _apt_restore_packages(snap)
        assert ok is True
        if argv is None:
            assert run.await_count == 1
        else:
            assert run.call_args.args[0][2:] == argv

    @pytest.mark.asyncio
    async def test_query_failure_installs_nothing(self, tmp_path):
        snap = tmp_path / "snap.txt"
        snap.write_text("nano\n")
        run = AsyncMock(return_value=(False, "dpkg-query: error"))
        with patch("updater.executor._run", run):
            ok, _ = await _apt_restore_packages(snap)
        assert ok is False
        assert run.await_count == 1


class TestRestartService:
    @pytest.mark.asyncio
    async def test_success(self):
        proc = _make_proc(0, b"", b"")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            ok, _ = await restart_service("klipper.service")
        assert ok is True

    @pytest.mark.asyncio
    async def test_invalid_name_rejected(self):
        ok, msg = await restart_service("Service.notservice")
        assert ok is False
        assert "invalid" in msg

    @pytest.mark.asyncio
    async def test_none_name_returns_false(self):
        ok, _ = await restart_service(None)
        assert ok is False

    @pytest.mark.asyncio
    async def test_restart_fail_then_reset_failed_and_retry_succeeds(self):
        # restart fails (e.g. start-limit), reset-failed runs, retry restart succeeds.
        fail = _make_proc(1, b"", b"start request repeated too quickly\n")
        reset = _make_proc(0, b"", b"")
        retry = _make_proc(0, b"", b"")
        exec_mock = AsyncMock(side_effect=[fail, reset, retry])
        with patch("asyncio.create_subprocess_exec", exec_mock):
            ok, msg = await restart_service("klipper.service")
        assert ok is True
        assert "reset-failed" in msg
        assert exec_mock.call_count == 3  # restart, reset-failed, restart

    @pytest.mark.asyncio
    async def test_restart_fail_then_retry_also_fails(self):
        fail = _make_proc(1, b"", b"boom\n")
        reset = _make_proc(0, b"", b"")
        retry_fail = _make_proc(1, b"", b"still failing\n")
        exec_mock = AsyncMock(side_effect=[fail, reset, retry_fail])
        with patch("asyncio.create_subprocess_exec", exec_mock):
            ok, _ = await restart_service("klipper.service")
        assert ok is False

    @pytest.mark.asyncio
    async def test_no_systemctl_kill_used(self):
        # Regression: the systemctl-kill fallback must be gone (it needed a
        # password and did not clear a start-limit). reset-failed is used instead.
        procs = [
            _make_proc(1, b"", b"boom\n"),  # restart fails
            _make_proc(0, b"", b""),  # reset-failed
            _make_proc(0, b"", b""),  # retry restart
        ]
        calls: list[list[str]] = []

        async def _spawn(*args, **kwargs):
            calls.append([str(a) for a in args])
            return procs[len(calls) - 1]

        with patch("asyncio.create_subprocess_exec", side_effect=_spawn):
            await restart_service("klipper.service")
        flat = [tok for c in calls for tok in c]
        assert "kill" not in flat
        assert "reset-failed" in flat


class TestRestartServiceNoblock:
    @pytest.mark.asyncio
    async def test_uses_no_block_flag(self):
        calls: list[list[str]] = []

        async def _spawn(*args, **kwargs):
            calls.append([str(a) for a in args])
            return _make_proc(0, b"", b"")

        with patch("asyncio.create_subprocess_exec", side_effect=_spawn):
            ok, _ = await restart_service_noblock("BlocksScreen.service")
        assert ok is True
        flat = [tok for c in calls for tok in c]
        assert "--no-block" in flat and "restart" in flat
        assert "BlocksScreen.service" in flat

    @pytest.mark.asyncio
    async def test_invalid_name_rejected(self):
        ok, _ = await restart_service_noblock("bad name")
        assert ok is False


class TestCheckGitStatus:
    @pytest.mark.asyncio
    async def test_missing_path_returns_error(self, tmp_path):
        result = await check_git_status("klipper", None)
        assert result.error is not None

    @pytest.mark.asyncio
    async def test_nonexistent_path_returns_error(self, tmp_path):
        result = await check_git_status("klipper", tmp_path / "nonexistent")
        assert result.error is not None

    @pytest.mark.asyncio
    async def test_fetch_failure_returns_error(self, tmp_path):
        # git remote (prune) succeeds with origin only, then git fetch fails
        prune_proc = _make_proc(0, b"origin\n", b"")
        fetch_proc = _make_proc(1, b"", b"network error\n")
        exec_mock = AsyncMock(side_effect=[prune_proc, fetch_proc])
        with patch("asyncio.create_subprocess_exec", exec_mock):
            result = await check_git_status("klipper", tmp_path)
        assert result.error is not None

    @pytest.mark.asyncio
    async def test_success_skip_fetch(self, tmp_path):
        # skip_fetch=True: hash + current_branch + commits_behind + url + dirty + describe x2
        procs = [
            _make_proc(0, b"abc1234\n", b""),  # git_get_hash
            _make_proc(0, b"main\n", b""),  # git_get_current_branch
            _make_proc(0, b"2\n", b""),  # git_commits_behind
            _make_proc(0, b"https://github.com/x/y\n", b""),  # git_remote_url
            _make_proc(0, b"", b""),  # git_is_dirty (clean)
            _make_proc(0, b"v1.0\n", b""),  # git_describe current
            _make_proc(0, b"v1.2\n", b""),  # git_describe remote
        ]
        exec_mock = AsyncMock(side_effect=procs)
        with patch("asyncio.create_subprocess_exec", exec_mock):
            result = await check_git_status("klipper", tmp_path, skip_fetch=True)
        assert result.error is None
        assert result.current_hash == "abc1234"
        assert result.commits_behind == 2
        assert result.has_local_changes is False
        assert result.branch_mismatch is False

    @pytest.mark.asyncio
    async def test_branch_mismatch_flagged_when_on_wrong_branch(self, tmp_path):
        # Configured branch differs from checked-out branch: flag it even at 0 behind.
        procs = [
            _make_proc(0, b"abc1234\n", b""),  # git_get_hash
            _make_proc(0, b"main\n", b""),  # git_get_current_branch
            _make_proc(0, b"0\n", b""),  # git_commits_behind (0, not ahead)
            _make_proc(0, b"https://github.com/x/y\n", b""),  # git_remote_url
            _make_proc(0, b"", b""),  # git_is_dirty (clean)
            _make_proc(0, b"v1.0\n", b""),  # git_describe current
            _make_proc(0, b"v1.0\n", b""),  # git_describe remote
        ]
        exec_mock = AsyncMock(side_effect=procs)
        with patch("asyncio.create_subprocess_exec", exec_mock):
            result = await check_git_status(
                "klipper", tmp_path, branch="wip/feat/beacon", skip_fetch=True
            )
        assert result.commits_behind == 0
        assert result.branch_mismatch is True

    @pytest.mark.asyncio
    async def test_dead_configured_branch_reports_actionable_error(self, tmp_path):
        # origin/<branch> deleted upstream: report "fix components.yaml", not the
        # generic git_commits_behind failure.
        procs = [
            _make_proc(0, b"abc1234\n", b""),  # git_get_hash
            _make_proc(0, b"wip/dead\n", b""),  # git_get_current_branch
            _make_proc(128, b"", b"fatal: unknown revision\n"),  # git_commits_behind -1
            _make_proc(128, b"", b"fatal: unknown revision\n"),  # git_ref_hash -> ""
        ]
        exec_mock = AsyncMock(side_effect=procs)
        with patch("asyncio.create_subprocess_exec", exec_mock):
            result = await check_git_status(
                "klipper", tmp_path, branch="wip/dead", skip_fetch=True
            )
        assert result.error == "branch origin/wip/dead not found - fix components.yaml"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("pin", "behind"), [(b"abc1234\n", 0), (b"def5678\n", 1)])
    async def test_pinned_version_dirty_only_off_the_pin(self, tmp_path, pin, behind):
        # A moved pin must count as pending, or Update never applies it.
        procs = [
            _make_proc(0, b"abc1234\n", b""),  # git_get_hash
            _make_proc(0, b"main\n", b""),  # git_get_current_branch
            _make_proc(0, pin, b""),  # git_ref_hash version^{commit}
            _make_proc(0, b"https://github.com/x/y\n", b""),  # git_remote_url
            _make_proc(0, b"", b""),  # git_is_dirty (clean)
            _make_proc(0, b"v1.0\n", b""),  # git_describe current
            _make_proc(0, b"v1.1\n", b""),  # git_describe version
        ]
        exec_mock = AsyncMock(side_effect=procs)
        with patch("asyncio.create_subprocess_exec", exec_mock):
            result = await check_git_status(
                "Spoolman", tmp_path, version="def5678", skip_fetch=True
            )
        assert result.commits_behind == behind
        assert result.remote_version == "v1.1"
        describe_args = exec_mock.await_args_list[-1].args
        assert describe_args[-1] == "def5678"


class TestGitShowFile:
    @pytest.mark.asyncio
    async def test_returns_content_at_ref(self, tmp_path):
        exec_mock = AsyncMock(return_value=_make_proc(0, b"components: []\n", b""))
        with patch("asyncio.create_subprocess_exec", exec_mock):
            out = await git_show_file(tmp_path, "a" * 40, "updater/components.yaml")
        assert out == "components: []\n"
        assert exec_mock.await_args.args[-1] == f"{'a' * 40}:updater/components.yaml"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ref", ["main", "--output=/tmp/x", ""])
    async def test_rejects_non_sha_ref_without_running_git(self, tmp_path, ref):
        exec_mock = AsyncMock()
        with patch("asyncio.create_subprocess_exec", exec_mock):
            assert await git_show_file(tmp_path, ref, "updater/components.yaml") == ""
        exec_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_git_failure_returns_empty(self, tmp_path):
        exec_mock = AsyncMock(return_value=_make_proc(128, b"", b"fatal: bad object\n"))
        with patch("asyncio.create_subprocess_exec", exec_mock):
            assert await git_show_file(tmp_path, "a" * 40, "x") == ""


def _git_out(repo: Path, *args: str) -> str:
    cmd = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    cmd += ["-c", "commit.gpgsign=false", *args]
    res = subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=20)
    return res.stdout.strip()


@pytest.fixture
def history(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    """Real repo: a -> b -> c on main, d forked from a (a force-push lookalike)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_out(repo, "init", "-q", "-b", "main")
    shas: dict[str, str] = {}
    for name in ("a", "b", "c"):
        _git_out(repo, "commit", "-q", "--allow-empty", "-m", name)
        shas[name] = _git_out(repo, "rev-parse", "HEAD")
    _git_out(repo, "checkout", "-q", "-b", "fork", shas["a"])
    _git_out(repo, "commit", "-q", "--allow-empty", "-m", "d")
    shas["d"] = _git_out(repo, "rev-parse", "HEAD")
    shas["tree"] = _git_out(repo, "rev-parse", "HEAD^{tree}")
    return repo, shas


class TestGitAncestry:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("anc", "desc", "expected"),
        [
            ("a", "c", True),
            ("c", "c", True),
            ("c", "a", False),  # rewound remote: a downgrade
            ("b", "d", False),  # diverged history
        ],
    )
    async def test_is_ancestor_follows_history(self, history, anc, desc, expected):
        repo, s = history
        assert await git_is_ancestor(repo, s[anc], s[desc]) is expected

    @pytest.mark.asyncio
    async def test_is_ancestor_fails_closed(self, history, tmp_path):
        repo, s = history
        unknown = "f" * 40
        assert not await git_is_ancestor(repo, unknown, s["c"])
        assert not await git_is_ancestor(repo, "main", s["c"])
        assert not await git_is_ancestor(tmp_path / "gone", s["a"], s["c"])
        assert not await git_is_ancestor(None, s["a"], s["c"])

    @pytest.mark.asyncio
    async def test_commit_exists(self, history, tmp_path):
        repo, s = history
        assert await git_commit_exists(repo, s["b"])
        assert await git_commit_exists(repo, "main")
        assert not await git_commit_exists(repo, "f" * 40)
        assert not await git_commit_exists(repo, s["tree"])  # an object, not a commit
        assert not await git_commit_exists(repo, "--output=/tmp/x")
        assert not await git_commit_exists(tmp_path / "gone", s["b"])


class TestCheckAptStatus:
    @pytest.mark.asyncio
    async def test_success(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))  # writes the apt cache under ~/.cache
        proc = _make_proc(0, b"", b"")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            result = await check_apt_status()
        assert result.name == "system"
        assert result.kind == "apt"

    @pytest.mark.asyncio
    async def test_failed_count_sets_error(self, tmp_path, monkeypatch):
        # A failed upgradable-package count (-1) must surface as an error so the
        # UI renders "status check failed" instead of a phantom update.
        monkeypatch.setenv("HOME", str(tmp_path))
        with patch(
            "updater.executor._count_apt_upgradable",
            new_callable=AsyncMock,
            return_value=-1,
        ):
            result = await check_apt_status()
        assert result.kind == "apt"
        assert result.packages_upgradable == -1
        assert result.error == "apt status check failed"


class TestCorruption:
    @pytest.mark.asyncio
    async def test_has_corruption_true_on_fsck_failure(self):
        proc = _make_proc(1, b"", b"error: object file ... is empty\n")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            assert await git_has_corruption(Path("/x")) is True

    @pytest.mark.asyncio
    async def test_has_corruption_false_when_clean(self):
        proc = _make_proc(0, b"", b"")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            assert await git_has_corruption(Path("/x")) is False

    @pytest.mark.asyncio
    async def test_has_corruption_from_hint_skips_fsck(self):
        # The fetch error alone proves corruption even if fsck would miss it;
        # no subprocess should be spawned when the hint already matches.
        exec_mock = AsyncMock()
        with patch("asyncio.create_subprocess_exec", exec_mock):
            result = await git_has_corruption(
                Path("/x"), hint="error: object file ... is empty"
            )
        assert result is True
        exec_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_repair_deletes_empty_objects_then_fetches(self, tmp_path):
        objdir = tmp_path / ".git" / "objects" / "5d"
        objdir.mkdir(parents=True)
        (objdir / "deadbeef").write_bytes(b"")  # 0-byte = corrupt
        (objdir / "good").write_bytes(b"x")  # non-empty kept
        with (
            patch(
                "updater.executor.git_fetch",
                new_callable=AsyncMock,
                return_value=(True, ""),
            ),
            patch(
                "updater.executor.git_has_corruption",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "updater.executor._repair_corrupt_head",
                new_callable=AsyncMock,
                return_value=True,
            ),
        ):
            ok, _msg = await git_repair(tmp_path)
        assert ok is True
        assert not (objdir / "deadbeef").exists()
        assert (objdir / "good").exists()

    @pytest.mark.asyncio
    async def test_repair_fails_when_still_corrupt(self, tmp_path):
        # Empty-object prune + fetch left it corrupt and fsck found nothing to
        # quarantine: repair gives up rather than looping.
        (tmp_path / ".git" / "objects").mkdir(parents=True)
        with (
            patch(
                "updater.executor.git_fetch",
                new_callable=AsyncMock,
                return_value=(True, ""),
            ),
            patch(
                "updater.executor.git_has_corruption",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch(
                "updater.executor._quarantine_corrupt_objects",
                new_callable=AsyncMock,
                return_value=0,
            ),
        ):
            ok, msg = await git_repair(tmp_path)
        assert ok is False
        assert "still corrupt" in msg

    @pytest.mark.asyncio
    async def test_repair_quarantines_non_empty_corrupt_then_succeeds(self, tmp_path):
        # Non-empty corrupt loose object: first verify fails, quarantine moves it,
        # the re-fetch re-downloads it, and the second verify is clean.
        (tmp_path / ".git" / "objects").mkdir(parents=True)
        with (
            patch(
                "updater.executor.git_fetch",
                new_callable=AsyncMock,
                return_value=(True, ""),
            ),
            patch(
                "updater.executor.git_has_corruption",
                new_callable=AsyncMock,
                side_effect=[True, False],
            ),
            patch(
                "updater.executor._quarantine_corrupt_objects",
                new_callable=AsyncMock,
                return_value=1,
            ) as mock_quarantine,
            patch(
                "updater.executor._repair_corrupt_head",
                new_callable=AsyncMock,
                return_value=True,
            ),
        ):
            ok, msg = await git_repair(tmp_path)
        assert ok is True
        assert "1 corrupt" in msg
        mock_quarantine.assert_awaited_once_with(tmp_path, "")

    @pytest.mark.asyncio
    async def test_quarantine_moves_fsck_flagged_object(self, tmp_path):
        objdir = tmp_path / ".git" / "objects" / "ab"
        objdir.mkdir(parents=True)
        name = "a" * 38
        (objdir / name).write_bytes(b"garbage")  # non-empty but corrupt
        from updater.executor import _quarantine_corrupt_objects

        proc = _make_proc(
            1, b"", f"error: object file .git/objects/ab/{name} is corrupt\n".encode()
        )
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            moved = await _quarantine_corrupt_objects(tmp_path)
        assert moved == 1
        assert not (objdir / name).exists()
        assert (
            tmp_path / ".git" / "objects" / "objects-corrupt" / "ab" / name
        ).exists()

    @pytest.mark.asyncio
    async def test_quarantine_noop_when_fsck_clean(self, tmp_path):
        (tmp_path / ".git" / "objects").mkdir(parents=True)
        from updater.executor import _quarantine_corrupt_objects

        proc = _make_proc(0, b"", b"")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            assert await _quarantine_corrupt_objects(tmp_path) == 0


class TestSelfUpdateEnvStamp:
    def test_clean_env_marks_self_update(self):
        from updater.executor import _make_clean_env

        env = _make_clean_env()
        assert env["BS_UPDATER_SELF_UPDATE"] == "1"
        assert env["BS_UPDATER_RESTART_SENTINEL"].endswith("updater-restart-needed")


class TestVerifyUpdaterImportable:
    @pytest.mark.asyncio
    async def test_returns_false_for_missing_path(self):
        from updater.executor import verify_updater_importable

        assert await verify_updater_importable(Path("/no/such/path")) is False

    @pytest.mark.asyncio
    async def test_true_when_import_subprocess_succeeds(self, tmp_path):
        from updater.executor import verify_updater_importable

        with patch(
            "updater.executor._run", new=AsyncMock(return_value=(True, ""))
        ) as mock_run:
            assert await verify_updater_importable(tmp_path) is True
        assert mock_run.await_args.kwargs["cwd"] == tmp_path

    @pytest.mark.asyncio
    async def test_false_when_import_subprocess_fails(self, tmp_path):
        from updater.executor import verify_updater_importable

        with patch(
            "updater.executor._run",
            new=AsyncMock(return_value=(False, "ModuleNotFoundError: sdbus")),
        ):
            assert await verify_updater_importable(tmp_path) is False


class TestServiceUnitMissing:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("returncode", "stdout", "expected"),
        [
            (0, b"not-found\n", True),
            (0, b"loaded\n", False),
            (0, b"masked\n", False),
            (1, b"", False),  # query failed: not a definite "missing"
        ],
    )
    async def test_only_definite_not_found_is_missing(
        self, returncode, stdout, expected
    ):
        proc = _make_proc(returncode=returncode, stdout=stdout)
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ) as mock_exec:
            assert await service_unit_missing("device-discoveryd.service") is expected
        assert "--property=LoadState" in mock_exec.call_args[0]

    @pytest.mark.asyncio
    async def test_invalid_name_never_queries(self):
        with patch("asyncio.create_subprocess_exec") as mock_exec:
            assert await service_unit_missing("bad;name.service") is False
        mock_exec.assert_not_called()


class TestRunHook:
    """run_hook: resolve under hooks dir, pass timeout, reject traversal."""

    @pytest.mark.asyncio
    async def test_run_hook_passes_timeout(self, tmp_path, monkeypatch):
        import updater.executor as ex

        monkeypatch.setattr(ex, "_HOOKS_DIR", tmp_path)
        (tmp_path / "comp.sh").write_text("#!/bin/bash\nexit 0\n")
        (tmp_path / "comp.sh").chmod(0o755)
        with patch.object(ex, "_run", new=AsyncMock(return_value=(True, ""))) as run:
            await run_hook("comp", tmp_path, "newh", "prevh", timeout=600.0)
        assert run.await_args.kwargs["timeout"] == 600.0
        assert run.await_args.kwargs["env"]["NEW_HASH"] == "newh"

    @pytest.mark.asyncio
    async def test_run_hook_default_timeout(self, tmp_path, monkeypatch):
        import updater.executor as ex

        monkeypatch.setattr(ex, "_HOOKS_DIR", tmp_path)
        (tmp_path / "comp.sh").write_text("#!/bin/bash\nexit 0\n")
        (tmp_path / "comp.sh").chmod(0o755)
        with patch.object(ex, "_run", new=AsyncMock(return_value=(True, ""))) as run:
            await run_hook("comp", tmp_path, "n", "p")
        assert run.await_args.kwargs["timeout"] == 60.0

    @pytest.mark.asyncio
    async def test_extra_env_never_overrides_component_vars(
        self, tmp_path, monkeypatch
    ):
        import updater.executor as ex

        monkeypatch.setattr(ex, "_HOOKS_DIR", tmp_path)
        monkeypatch.setenv("PATH", "/usr/bin")
        (tmp_path / "comp.sh").write_text("#!/bin/bash\nexit 0\n")
        (tmp_path / "comp.sh").chmod(0o755)
        extra = {"X": "1", "NEW_HASH": "bad", "PATH": "/tmp/evil", "LC_ALL": "xx"}
        with patch.object(ex, "_run", new=AsyncMock(return_value=(True, ""))) as run:
            await run_hook("comp", tmp_path, "n", "p", extra_env=extra)
        env = run.await_args.kwargs["env"]
        assert env["X"] == "1"
        assert env["NEW_HASH"] == "n"
        assert env["PATH"] == "/usr/bin"
        assert env["LC_ALL"] == "C"

    @pytest.mark.asyncio
    async def test_hook_path_traversal_rejected(self, tmp_path, monkeypatch):
        import updater.executor as ex

        monkeypatch.setattr(ex, "_HOOKS_DIR", tmp_path)
        ok, msg = await run_hook("../../etc/passwd", tmp_path, "n", "p")
        assert ok is False
        assert "escapes" in msg

    @pytest.mark.asyncio
    async def test_non_executable_hook_fails_cleanly(self, tmp_path, monkeypatch):
        """A hook without the exec bit is a hook failure, not an unexpected error."""
        import updater.executor as ex

        monkeypatch.setattr(ex, "_HOOKS_DIR", tmp_path)
        (tmp_path / "comp.sh").write_text("#!/bin/bash\nexit 0\n")
        (tmp_path / "comp.sh").chmod(0o644)
        with patch.object(ex, "_run", new=AsyncMock()) as run:
            assert await run_hook("comp", tmp_path, "n", "p") == (
                False,
                "hook not executable",
            )
        run.assert_not_awaited()


class TestEnableService:
    """enable_service: validate name, build the sudo systemctl enable argv."""

    @pytest.mark.asyncio
    async def test_enables_valid_service(self):
        with patch(
            "updater.executor._run", new=AsyncMock(return_value=(True, ""))
        ) as run:
            ok, _ = await enable_service("Spoolman.service")
        assert ok is True
        argv = run.await_args.args[0]
        assert argv[-2:] == ["enable", "Spoolman.service"]

    @pytest.mark.asyncio
    async def test_rejects_invalid_name(self):
        ok, msg = await enable_service("evil; rm -rf /")
        assert ok is False
        assert "invalid" in msg

    @pytest.mark.asyncio
    async def test_none_name(self):
        ok, _ = await enable_service(None)
        assert ok is False


class TestClassifyAptError:
    @pytest.mark.parametrize(
        "err",
        [
            "No such file or directory",
            "sudo: a password is required",
            "Permission denied",
            "user is not allowed to execute",
            f"{APT_REFUSED}upgrade would install excluded linux-image-rpi-v8",
        ],
    )
    def test_permanent(self, err):
        assert classify_apt_error(err) == "permanent"

    @pytest.mark.parametrize(
        "err",
        [
            "Could not resolve host",
            "Temporary failure",
            "dpkg lock held",
            "",
            # A missing apt helper self-heals once bootstrap installs it.
            "sudo: /usr/local/sbin/bs-apt-helper: command not found",
            "/usr/local/sbin/bs-apt-helper: no such file or directory",
        ],
    )
    def test_transient(self, err):
        assert classify_apt_error(err) == "transient"

    @pytest.mark.parametrize(
        "err",
        [
            "E: Could not get lock /var/lib/apt/lists/lock. It is held by process 7",
            "E: Unable to lock directory /var/lib/apt/lists/",
            "E: Unable to acquire the dpkg frontend lock (/var/lib/dpkg/lock-frontend)",
            "E: Unable to lock the administration directory (/var/lib/dpkg/)",
            "dpkg: error: dpkg frontend lock was locked by another process with pid 7",
        ],
    )
    def test_busy(self, err):
        assert classify_apt_error(err) == "busy"


def _lock_err(lock: Path) -> str:
    return f"fatal: Unable to create '{lock}': File exists."


class TestStaleIndexLockHandling:
    def test_clear_stale_git_index_lock_removes_old_lock(self, tmp_path):
        lock_path = tmp_path / ".git" / "index.lock"
        lock_path.parent.mkdir(parents=True)
        lock_path.touch()
        _age(lock_path, 30)
        assert _clear_named_git_locks(tmp_path, _lock_err(lock_path)) is True
        assert not lock_path.exists()

    @pytest.mark.parametrize(("skew", "cleared"), [(3600, True), (5, False)])
    def test_future_lock_after_clock_step_back(self, tmp_path, skew, cleared):
        lock_path = tmp_path / ".git" / "index.lock"
        lock_path.parent.mkdir(parents=True)
        lock_path.touch()
        os.utime(lock_path, (time.time(), time.time() + skew))
        assert _clear_named_git_locks(tmp_path, _lock_err(lock_path)) is cleared
        assert lock_path.exists() is not cleared

    def test_clear_stale_git_index_lock_preserves_fresh_lock(self, tmp_path):
        lock_path = tmp_path / ".git" / "index.lock"
        lock_path.parent.mkdir(parents=True)
        lock_path.touch()
        assert _clear_named_git_locks(tmp_path, _lock_err(lock_path)) is False
        assert lock_path.exists()

    def test_error_naming_no_lock_clears_nothing(self, tmp_path):
        assert _clear_named_git_locks(tmp_path, "fatal: bad object HEAD") is False

    @pytest.mark.asyncio
    async def test_git_reset_to_hash_clears_lock_on_index_lock_error(self):
        fail_proc = _make_proc(1, b"", b"error: index.lock blocked git")
        ok_proc = _make_proc(0, b"abc123\n", b"")
        procs = [fail_proc, ok_proc]
        idx = [0]

        async def mock_exec(*_args, **_kwargs):
            result = procs[idx[0]]
            idx[0] = min(idx[0] + 1, len(procs) - 1)
            return result

        with (
            patch(
                "updater.executor._clear_named_git_locks", return_value=True
            ) as mock_clear,
            patch(
                "asyncio.create_subprocess_exec",
                new_callable=AsyncMock,
                side_effect=mock_exec,
            ),
        ):
            ok, _msg = await git_reset_to_hash(Path("/x"), "abc123")
        assert ok is True
        mock_clear.assert_called_once_with(Path("/x"), "error: index.lock blocked git")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rc", [0, 1])
    async def test_git_reset_to_hash_syncs_only_on_success(self, rc):
        proc = _make_proc(rc, b"", b"fatal: bad revision")
        with (
            patch("updater.executor._sync_fs") as mock_sync,
            patch(
                "asyncio.create_subprocess_exec",
                new_callable=AsyncMock,
                return_value=proc,
            ),
        ):
            ok, _msg = await git_reset_to_hash(Path("/x"), "abc123")
        assert ok is (rc == 0)
        assert mock_sync.call_count == (1 if rc == 0 else 0)

    def test_sync_fs_uses_syncfs_then_falls_back_to_os_sync(self, tmp_path):
        libc = MagicMock()
        libc.syncfs.return_value = 0
        with (
            patch("updater.executor.ctypes.CDLL", return_value=libc),
            patch("updater.executor.os.sync") as mock_sync,
        ):
            _sync_fs(tmp_path)
            mock_sync.assert_not_called()
            libc.syncfs.return_value = -1
            _sync_fs(tmp_path)
            mock_sync.assert_called_once()


class TestCorruptHeadHandling:
    @pytest.mark.asyncio
    async def test_is_head_readable_true_when_valid(self):
        proc = _make_proc(0, b"abc123\n", b"")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            assert await _is_head_readable(Path("/x")) is True

    @pytest.mark.asyncio
    async def test_is_head_readable_false_when_corrupt(self):
        proc = _make_proc(1, b"", b"fatal: Not a git repository")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            assert await _is_head_readable(Path("/x")) is False

    @pytest.mark.asyncio
    async def test_repair_corrupt_head_succeeds_when_head_already_readable(self):
        proc = _make_proc(0, b"", b"")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            ok = await _repair_corrupt_head(Path("/x"), "main")
        assert ok is True

    @pytest.mark.asyncio
    async def test_repair_corrupt_head_fixes_by_symbolic_ref(self):
        fail_proc = _make_proc(1, b"", b"fatal: corrupt HEAD")
        ok_proc = _make_proc(0, b"", b"")
        procs = [fail_proc, ok_proc]
        idx = [0]

        async def mock_exec(*_args, **_kwargs):
            result = procs[idx[0]]
            idx[0] = min(idx[0] + 1, len(procs) - 1)
            return result

        with patch(
            "asyncio.create_subprocess_exec",
            new_callable=AsyncMock,
            side_effect=mock_exec,
        ):
            ok = await _repair_corrupt_head(Path("/x"), "main")
        assert ok is True

    @pytest.mark.asyncio
    async def test_repair_corrupt_head_uses_custom_branch(self):
        fail_proc = _make_proc(1, b"", b"fatal: corrupt HEAD")
        ok_proc = _make_proc(0, b"", b"")
        procs = [fail_proc, ok_proc]
        idx = [0]

        async def mock_exec(*_args, **_kwargs):
            result = procs[idx[0]]
            idx[0] = min(idx[0] + 1, len(procs) - 1)
            return result

        with patch(
            "asyncio.create_subprocess_exec",
            new_callable=AsyncMock,
            side_effect=mock_exec,
        ) as mock_exec_obj:
            ok = await _repair_corrupt_head(Path("/x"), "dev")
        assert ok is True
        calls = mock_exec_obj.call_args_list
        assert any("refs/heads/dev" in str(call) for call in calls)


class TestCorruptionSignatures:
    @pytest.mark.asyncio
    async def test_has_corruption_detects_unable_to_unpack(self):
        proc = _make_proc(1, b"", b"error: unable to unpack objects\n")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            assert await git_has_corruption(Path("/x")) is True

    @pytest.mark.asyncio
    async def test_has_corruption_detects_inflate_error(self):
        proc = _make_proc(1, b"", b"error: inflate: data stream error\n")
        with patch(
            "asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=proc
        ):
            assert await git_has_corruption(Path("/x")) is True


class TestGitDefaultBranch:
    """git_default_branch: HEAD symref, else origin/HEAD target, else master."""

    @pytest.mark.asyncio
    async def test_prefers_head_symref(self, tmp_path):
        with patch(
            "updater.executor._run", return_value=(True, "master\n")
        ) as mock_run:
            assert await git_default_branch(tmp_path) == "master"
        assert mock_run.call_count == 1

    @pytest.mark.asyncio
    async def test_falls_back_to_origin_head(self, tmp_path):
        with patch(
            "updater.executor._run",
            side_effect=[(False, ""), (True, "origin/master\n")],
        ):
            assert await git_default_branch(tmp_path) == "master"

    @pytest.mark.asyncio
    async def test_last_resort_is_master(self, tmp_path):
        with patch("updater.executor._run", side_effect=[(False, ""), (False, "")]):
            assert await git_default_branch(tmp_path) == "master"

    @pytest.mark.asyncio
    async def test_none_path_returns_master(self):
        assert await git_default_branch(None) == "master"


class TestWaitForHttpReady:
    @pytest.mark.asyncio
    async def test_returns_true_on_2xx(self):
        with patch("updater.executor._http_probe", return_value=True):
            assert await wait_for_http_ready("http://127.0.0.1:7912/x") is True

    @pytest.mark.asyncio
    async def test_times_out_when_never_ready(self):
        with patch("updater.executor._http_probe", return_value=False):
            assert (
                await wait_for_http_ready("http://127.0.0.1:7912/x", timeout=0) is False
            )

    @pytest.mark.asyncio
    async def test_polls_until_ready(self):
        with (
            patch("updater.executor._http_probe", side_effect=[False, True]) as probe,
            patch("updater.executor.asyncio.sleep", new=AsyncMock()),
        ):
            assert await wait_for_http_ready("http://127.0.0.1:7912/x") is True
        assert probe.call_count == 2


class TestKlipperPrinting:
    @staticmethod
    async def _serve(sock: Path, reply: bytes) -> asyncio.Server:
        async def handle(reader, writer):
            await reader.readuntil(b"\x03")
            writer.write(reply)
            await writer.drain()
            await reader.read()
            writer.close()

        return await asyncio.start_unix_server(handle, sock)

    @staticmethod
    def _state(state: str, klippy: str = "ready") -> bytes:
        status = {"webhooks": {"state": klippy}, "print_stats": {"state": state}}
        body = {"id": 1, "result": {"eventtime": 1.0, "status": status}}
        return json.dumps(body).encode() + b"\x03"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("state", "active"),
        [
            ("printing", True),
            ("paused", True),
            ("standby", False),
            ("complete", False),
            ("cancelled", False),
            ("error", False),
        ],
    )
    async def test_state(self, tmp_path, state, active):
        sock = tmp_path / "k.sock"
        async with await self._serve(sock, self._state(state)):
            assert await klipper_printing(sock) is active

    @pytest.mark.asyncio
    @pytest.mark.parametrize("klippy", ["shutdown", "error", "startup"])
    async def test_stale_job_while_not_ready_is_idle(self, tmp_path, klippy):
        # A shutdown mid-print leaves print_stats "paused"; the update must still run.
        sock = tmp_path / "k.sock"
        async with await self._serve(sock, self._state("paused", klippy)):
            assert await klipper_printing(sock) is False

    @pytest.mark.asyncio
    async def test_reply_without_webhooks_is_idle(self, tmp_path):
        status = {"print_stats": {"state": "printing"}}
        reply = json.dumps({"id": 1, "result": {"status": status}}).encode() + b"\x03"
        sock = tmp_path / "k.sock"
        async with await self._serve(sock, reply):
            assert await klipper_printing(sock) is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "reply",
        [
            b"garbage\x03",
            b'{"id": 1, "error": {"message": "Klippy not ready"}}\x03',
            b"[]\x03",
            b'{"id": 1',
        ],
    )
    async def test_bad_reply_is_idle(self, tmp_path, reply):
        sock = tmp_path / "k.sock"
        async with await self._serve(sock, reply):
            assert await klipper_printing(sock) is False

    @pytest.mark.asyncio
    async def test_missing_socket_is_idle(self, tmp_path):
        assert await klipper_printing(tmp_path / "absent.sock") is False

    @pytest.mark.asyncio
    async def test_unresponsive_klipper_times_out_idle(self, tmp_path):
        async def handle(reader, writer):
            await reader.read()
            writer.close()

        sock = tmp_path / "k.sock"
        async with await asyncio.start_unix_server(handle, sock):
            assert await klipper_printing(sock, timeout=0.05) is False
            assert await klipper_printing(sock, timeout=0.05, unanswered=True)

    @pytest.mark.asyncio
    async def test_missing_socket_stays_idle_when_failing_closed(self, tmp_path):
        assert not await klipper_printing(tmp_path / "absent.sock", unanswered=True)


class TestMoonrakerRepoHashes:
    @pytest.mark.asyncio
    async def test_keeps_git_repos_including_unknown_hash(self):
        sha = "a" * 40
        info = {
            "BlocksScreen": {"current_hash": sha},
            "klipper": {"current_hash": "?"},
            "mainsail": {"version": "v2.14.0"},
            "system": {"package_count": 0},
        }
        with patch(
            "updater.executor._moonraker_call", return_value={"version_info": info}
        ):
            assert await moonraker_repo_hashes() == {
                "BlocksScreen": sha,
                "klipper": "?",
            }

    @pytest.mark.asyncio
    async def test_unreachable_is_none(self):
        with patch("updater.executor._moonraker_call", return_value=None):
            assert await moonraker_repo_hashes() is None

    @pytest.mark.asyncio
    async def test_refresh_posts_by_name(self):
        result = {"version_info": {"RF50 Klipper": {"current_hash": "b" * 40}}}
        with patch("updater.executor._moonraker_call", return_value=result) as call:
            assert await moonraker_refresh_repo("RF50 Klipper") == "b" * 40
        call.assert_called_once_with(
            "POST", "/machine/update/refresh?name=RF50+Klipper", 120.0
        )

    @pytest.mark.asyncio
    async def test_refresh_returns_unknown_hash_from_failed_fetch(self):
        # Moonraker answers 200 with "?" when its git fetch fails (offline).
        result = {"version_info": {"RF50 Klipper": {"current_hash": "?"}}}
        with patch("updater.executor._moonraker_call", return_value=result):
            assert await moonraker_refresh_repo("RF50 Klipper") == "?"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("result", [None, {}, {"version_info": {}}])
    async def test_refused_refresh_is_none(self, result):
        with patch("updater.executor._moonraker_call", return_value=result):
            assert await moonraker_refresh_repo("RF50 Klipper") is None

    @pytest.mark.parametrize(("status", "expected"), [(200, {"a": 1}), (503, None)])
    def test_call_returns_result_only_on_2xx(self, status, expected):
        resp = MagicMock(status=status)
        resp.read.return_value = json.dumps({"result": {"a": 1}}).encode()
        with patch("updater.executor.http.client.HTTPConnection") as conn:
            conn.return_value.getresponse.return_value = resp
            assert _moonraker_call("GET", "/x", 1.0) == expected


class TestDiskReclaim:
    def test_purge_pycache_removes_truncated_bytecode(self, tmp_path):
        from updater.executor import purge_pycache

        cache = tmp_path / "pkg" / "__pycache__"
        cache.mkdir(parents=True)
        (cache / "mod.cpython-311.pyc").write_bytes(b"\xa7\x0d\x0d\x0a" + b"\0" * 12)
        (tmp_path / "pkg" / "mod.py").write_text("x = 1\n")
        assert purge_pycache(tmp_path) == 1
        assert not cache.exists()
        assert (tmp_path / "pkg" / "mod.py").exists()

    @pytest.mark.asyncio
    async def test_reclaim_drops_caches_and_runs_apt_clean(self, tmp_path):
        from updater.executor import reclaim_disk

        pip, uv = tmp_path / "pip", tmp_path / "uv"
        for d in (pip, uv):
            (d / "wheels").mkdir(parents=True)
        with (
            patch("updater.executor._RECLAIM_DIRS", (pip, uv)),
            patch(
                "updater.executor._run", new_callable=AsyncMock, return_value=(True, "")
            ) as mock_run,
            patch("updater.executor.free_disk_mb", side_effect=[50.0, 300.0]) as free,
        ):
            assert await reclaim_disk(tmp_path) == 300.0
        assert not pip.exists() and not uv.exists()
        assert mock_run.call_args[0][0][-1] == "clean"
        assert free.call_args_list == [call(tmp_path), call(tmp_path)]


_SHA_A = "a" * 40
_SHA_B = "b" * 40


def _bare_git_dir(tmp_path: Path) -> Path:
    """A minimal hand-written .git layout with no commits."""
    git_dir = tmp_path / ".git"
    (git_dir / "refs" / "heads").mkdir(parents=True)
    (git_dir / "objects").mkdir()
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n")
    return git_dir


def _age(path: Path, seconds: float) -> None:
    past = time.time() - seconds
    os.utime(path, (past, past))


class TestOfflineGitMetadataRepair:
    """Metadata a power cut leaves unreadable to git is fixed without network."""

    def test_only_the_named_stale_lock_is_removed(self, tmp_path):
        git_dir = _bare_git_dir(tmp_path)
        named = git_dir / "refs" / "heads" / "main.lock"
        other = git_dir / "HEAD.lock"
        for lock in (named, other):
            lock.touch()
            _age(lock, 60)
        assert _clear_named_git_locks(tmp_path, f"cannot lock ref: {_lock_err(named)}")
        assert not named.exists()
        assert other.exists()

    def test_lock_outside_git_dir_is_ignored(self, tmp_path):
        _bare_git_dir(tmp_path)
        outside = tmp_path / "work.lock"
        outside.touch()
        _age(outside, 60)
        assert _clear_named_git_locks(tmp_path, _lock_err(outside)) is False
        assert outside.exists()

    def test_fresh_lock_skips_the_proc_scan(self, tmp_path):
        lock = _bare_git_dir(tmp_path) / "index.lock"
        lock.touch()
        with patch("updater.executor._git_running_in") as scan:
            assert _clear_named_git_locks(tmp_path, _lock_err(lock)) is False
        scan.assert_not_called()

    @pytest.mark.parametrize(("comm", "running"), [("git\n", True), ("bash\n", False)])
    def test_git_with_a_hidden_cwd_counts_as_running(self, tmp_path, comm, running):
        proc = tmp_path / "proc" / "42"
        proc.mkdir(parents=True)
        (proc / "comm").write_text(comm)
        with (
            patch("updater.executor._PROC", tmp_path / "proc"),
            patch("updater.executor.os.readlink", side_effect=PermissionError),
        ):
            assert _git_running_in(tmp_path / "repo") is running

    def test_boot_sweep_clears_only_stranded_locks(self, tmp_path):
        git_dir = _bare_git_dir(tmp_path)
        for lock in (git_dir / "index.lock", git_dir / "refs" / "heads" / "main.lock"):
            lock.touch()
            _age(lock, 60)
        (git_dir / "HEAD.lock").touch()
        with patch("updater.executor._git_running_in", return_value=False):
            cleared = clear_boot_git_locks(tmp_path)
        assert sorted(cleared) == ["index.lock", "refs/heads/main.lock"]
        assert (git_dir / "HEAD.lock").exists()

    def test_boot_sweep_keeps_locks_while_git_runs(self, tmp_path):
        lock = _bare_git_dir(tmp_path) / "index.lock"
        lock.touch()
        _age(lock, 60)
        with patch("updater.executor._git_running_in", return_value=True):
            assert clear_boot_git_locks(tmp_path) == []
        assert lock.exists()

    def test_live_git_process_keeps_an_old_lock(self, tmp_path):
        lock = _bare_git_dir(tmp_path) / "index.lock"
        lock.touch()
        _age(lock, 60)
        with patch("updater.executor._git_running_in", return_value=True):
            assert _clear_named_git_locks(tmp_path, _lock_err(lock)) is False
        assert lock.exists()

    @pytest.mark.asyncio
    async def test_each_stranded_lock_is_cleared_in_turn_up_to_a_bound(self, tmp_path):
        git_dir = _bare_git_dir(tmp_path)
        locks = [git_dir / "index.lock", git_dir / "HEAD.lock"]
        for lock in locks:
            lock.touch()
            _age(lock, 60)
        # Git names one lock per failure, so each retry uncovers the next one.
        fails = [(False, _lock_err(lock)) for lock in locks]
        run = AsyncMock(side_effect=[*fails, (True, "")])
        ok, _ = await _retry_past_stale_locks(run, ["git"], tmp_path, 1.0)
        assert ok is True
        assert run.await_count == 3
        assert not any(lock.exists() for lock in locks)
        stuck = AsyncMock(return_value=(False, _lock_err(locks[0])))
        ok, _ = await _retry_past_stale_locks(stuck, ["git"], tmp_path, 1.0)
        assert ok is False
        assert stuck.await_count == 5

    @pytest.mark.parametrize(("age", "written"), [(60, True), (0, False)])
    def test_locked_write_takes_over_only_a_stale_lock(self, tmp_path, age, written):
        git_dir = _bare_git_dir(tmp_path)
        head = git_dir / "HEAD"
        lock = git_dir / "HEAD.lock"
        lock.touch()
        _age(lock, age)
        assert _git_locked_write(git_dir, head, b"ref: refs/heads/dev\n") is written
        assert (head.read_text() == "ref: refs/heads/dev\n") is written
        assert lock.exists() is not written

    def test_locked_write_failure_drops_its_lock_and_keeps_the_file(self, tmp_path):
        git_dir = _bare_git_dir(tmp_path)
        head = git_dir / "HEAD"
        before = head.read_bytes()
        with (
            patch("updater.executor.os.fsync", side_effect=OSError(28, "ENOSPC")),
            pytest.raises(OSError),
        ):
            _git_locked_write(git_dir, head, b"ref: refs/heads/dev\n")
        # A lock left behind would block every later git command in the repo.
        assert not (git_dir / "HEAD.lock").exists()
        assert head.read_bytes() == before

    @pytest.mark.parametrize(
        ("text", "kept"),
        [
            (
                f"{_SHA_A} refs/heads/main\n{_SHA_B} refs/ta",
                [f"{_SHA_A} refs/heads/main"],
            ),
            (f"garbage\n{_SHA_A} refs/heads/main\n", [f"{_SHA_A} refs/heads/main"]),
            # A peel line survives only behind the tag it peels.
            (
                f"{_SHA_A} refs/tags/v1\n^{_SHA_B}\nxx\n^{_SHA_B}\n",
                [f"{_SHA_A} refs/tags/v1", f"^{_SHA_B}"],
            ),
        ],
    )
    def test_salvages_packed_refs_and_keeps_the_original(self, tmp_path, text, kept):
        git_dir = _bare_git_dir(tmp_path)
        (git_dir / "packed-refs").write_text(text)
        assert repair_git_files(tmp_path) == ["packed-refs"]
        assert (git_dir / "packed-refs").read_text().splitlines() == kept
        (backup,) = git_dir.glob("packed-refs.corrupt-*")
        assert backup.read_text() == text

    def test_valid_metadata_is_untouched(self, tmp_path):
        git_dir = _bare_git_dir(tmp_path)
        packed = (
            f"# pack-refs with: peeled fully-peeled sorted \n{_SHA_A} refs/heads/main\n"
        )
        (git_dir / "packed-refs").write_text(packed)
        assert repair_git_files(tmp_path) == []
        assert (git_dir / "packed-refs").read_text() == packed

    @pytest.mark.parametrize(
        ("branch", "loose", "reflog", "expected"),
        [
            ("dev", ["main"], "", "dev"),
            (
                None,
                ["main", "dev"],
                "x y n <e> 1 +0\tcheckout: moving from main to dev\n",
                "dev",
            ),
            (None, ["main"], "", "main"),
        ],
    )
    def test_garbage_head_points_back_at_its_branch(
        self, tmp_path, branch, loose, reflog, expected
    ):
        git_dir = _bare_git_dir(tmp_path)
        for name in loose:
            (git_dir / "refs" / "heads" / name).write_text(f"{_SHA_A}\n")
        (git_dir / "logs").mkdir()
        (git_dir / "logs" / "HEAD").write_text(reflog)
        (git_dir / "HEAD").write_bytes(b"\x00\xff" * 20)
        assert "HEAD" in repair_git_files(tmp_path, branch)
        assert (git_dir / "HEAD").read_text() == f"ref: refs/heads/{expected}\n"

    def test_garbage_head_with_no_known_branch_is_left_alone(self, tmp_path):
        git_dir = _bare_git_dir(tmp_path)
        for name in ("main", "dev"):
            (git_dir / "refs" / "heads" / name).write_text(f"{_SHA_A}\n")
        (git_dir / "HEAD").write_bytes(b"")
        assert repair_git_files(tmp_path) == []
        assert (git_dir / "HEAD").read_bytes() == b""

    @pytest.mark.parametrize(
        ("head", "branch", "expected"),
        [
            # Cut mid-write: parseable, but the branch it names never existed.
            ("ref: refs/heads/mai", None, "ref: refs/heads/main\n"),
            ("ref: refs/heads/mai", "main", "ref: refs/heads/main\n"),
            # An existing branch, or a configured one that is not local, stays as is.
            ("ref: refs/heads/main\n", "dev", "ref: refs/heads/main\n"),
            ("ref: refs/heads/mai", "dev", "ref: refs/heads/mai"),
            # Shorter tears are not parseable.
            ("ref: refs/heads/", None, "ref: refs/heads/main\n"),
            ("ref: refs/he", None, "ref: refs/heads/main\n"),
        ],
    )
    def test_head_naming_a_missing_branch(self, tmp_path, head, branch, expected):
        git_dir = _bare_git_dir(tmp_path)
        (git_dir / "refs" / "heads" / "main").write_text(f"{_SHA_A}\n")
        (git_dir / "HEAD").write_text(head)
        repair_git_files(tmp_path, branch)
        assert (git_dir / "HEAD").read_text() == expected

    def test_emptied_branch_ref_is_restored_from_its_reflog(self, tmp_path):
        git_dir = _bare_git_dir(tmp_path)
        (git_dir / "refs" / "heads" / "main").write_text("")
        log = git_dir / "logs" / "refs" / "heads" / "main"
        log.parent.mkdir(parents=True)
        log.write_text(
            f"{'0' * 40} {_SHA_A} n <e> 1 +0\tclone\n{_SHA_A} {_SHA_B} n <e> 2 +0\tpull\n"
        )
        assert repair_git_files(tmp_path) == ["ref"]
        assert (git_dir / "refs" / "heads" / "main").read_text() == f"{_SHA_B}\n"

    def test_torn_reflog_tail_leaves_the_ref_to_git_repair(self, tmp_path):
        git_dir = _bare_git_dir(tmp_path)
        (git_dir / "refs" / "heads" / "main").write_text("")
        log = git_dir / "logs" / "refs" / "heads" / "main"
        log.parent.mkdir(parents=True)
        log.write_bytes(
            f"{'0' * 40} {_SHA_A} n <e> 1 +0\tclone\n".encode() + b"\0" * 64
        )
        assert repair_git_files(tmp_path) == []
        assert (git_dir / "refs" / "heads" / "main").read_text() == ""

    def test_boot_sweep_does_not_report_a_lock_git_released(self, tmp_path):
        lock = _bare_git_dir(tmp_path) / "index.lock"
        lock.touch()
        _age(lock, 60)
        with (
            patch("updater.executor._git_running_in", return_value=False),
            patch("updater.executor._remove_lock", return_value=False),
        ):
            assert clear_boot_git_locks(tmp_path) == []

    @pytest.mark.asyncio
    async def test_backup_stash_is_exported_as_a_patch(self, tmp_path):
        repo = tmp_path / "repo"
        subprocess.run([GIT, "init", "-q", "-b", "main", str(repo)], check=True)
        (repo / "f.txt").write_text("one\n")
        ident = ["-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run([GIT, "-C", str(repo), "add", "f.txt"], check=True)
        subprocess.run([GIT, "-C", str(repo), *ident, "commit", "-qm", "c"], check=True)
        dest = tmp_path / "cache" / "repo-backup.patch"
        assert await git_export_stash_backup(repo, dest) is False
        (repo / "f.txt").write_text("two\n")
        assert await git_stash_backup(repo)
        assert await git_export_stash_backup(repo, dest) is True
        assert "+two" in dest.read_text()

    def test_real_git_reads_the_repaired_repo(self, tmp_path):
        repo = tmp_path / "repo"
        subprocess.run([GIT, "init", "-q", "-b", "main", str(repo)], check=True)
        (repo / ".git" / "HEAD").write_bytes(b"\x00garbage")
        (repo / ".git" / "packed-refs").write_text(f"{_SHA_A} refs/remotes/origin/ma")
        assert repair_git_files(repo, "main") == ["packed-refs", "HEAD"]
        out = subprocess.run(
            [GIT, "-C", str(repo), "symbolic-ref", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert out.stdout.strip() == "refs/heads/main"

    def test_not_a_repo_is_a_no_op(self, tmp_path):
        assert repair_git_files(tmp_path) == []
        assert repair_git_files(None) == []


class TestHintedRepair:
    """A corrupt object only the failing op saw is repaired, not reported as clean."""

    @pytest.mark.asyncio
    async def test_hint_skips_the_clean_shortcut_and_refetches(self, tmp_path):
        _bare_git_dir(tmp_path)
        fetch = AsyncMock(return_value=(True, ""))
        with (
            patch("updater.executor.git_fetch", fetch),
            patch("updater.executor._rebuild_unreadable_index", AsyncMock()),
            patch("updater.executor._run", AsyncMock(return_value=(True, ""))),
            patch(
                "updater.executor.git_has_corruption", AsyncMock(return_value=False)
            ) as has_corruption,
        ):
            ok, _ = await git_repair(
                tmp_path, "main", hint="error: inflate: data stream error"
            )
        assert ok is True
        # Only the post-refetch recheck runs; the hint bypassed the clean shortcut.
        has_corruption.assert_awaited_once_with(tmp_path)
        assert fetch.await_args_list[-1].kwargs["refetch"] is True

    @pytest.mark.asyncio
    async def test_fetch_retries_once_past_a_stale_ref_lock(self, tmp_path):
        busy = "cannot lock ref 'refs/remotes/origin/main': Unable to create '/x/main.lock': File exists."
        run = AsyncMock(side_effect=[(False, busy), (True, "")])
        with (
            patch("updater.executor._run", run),
            patch("updater.executor._clear_named_git_locks", return_value=True),
        ):
            ok, _ = await git_fetch(tmp_path, prune_remotes=False, refetch=True)
        assert ok is True
        assert run.await_count == 2
        assert run.await_args.args[0][:3] == [GIT, "fetch", "--refetch"]
        assert all(c.kwargs["timeout"] == 600.0 for c in run.await_args_list)

    def test_refetch_needs_min_free_plus_twice_the_pack_size(self, tmp_path):
        pack_dir = tmp_path / ".git" / "objects" / "pack"
        pack_dir.mkdir(parents=True)
        (pack_dir / "p.pack").write_bytes(b"\0" * 1_048_576 * 2)
        with patch("updater.executor.free_disk_mb", return_value=203.0):
            assert _room_for_refetch(tmp_path) is False
        with patch("updater.executor.free_disk_mb", return_value=205.0):
            assert _room_for_refetch(tmp_path) is True

    @pytest.mark.asyncio
    async def test_repair_refuses_a_refetch_that_would_fill_the_disk(self, tmp_path):
        fetch = AsyncMock()
        with (
            patch(
                "updater.executor._quarantine_corrupt_objects",
                AsyncMock(return_value=1),
            ),
            patch("updater.executor._room_for_refetch", return_value=False),
            patch("updater.executor.git_fetch", fetch),
        ):
            ok, msg = await _git_repair_after_quarantine(tmp_path, None, 0)
        assert ok is False
        assert msg.startswith(DISK_FULL)
        fetch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_checkout_retries_once_past_a_stale_head_lock(self, tmp_path):
        busy = "fatal: Unable to create '/x/.git/HEAD.lock': File exists."
        run = AsyncMock(side_effect=[(False, busy), (True, "")])
        with (
            patch(
                "updater.executor.git_get_current_branch",
                AsyncMock(return_value="main"),
            ),
            patch("updater.executor._run_durable", run),
            patch(
                "updater.executor._clear_named_git_locks", return_value=True
            ) as clear,
        ):
            ok, _ = await git_checkout(tmp_path, "dev", force=True)
        assert ok is True
        clear.assert_called_once_with(tmp_path, busy)


_GIT_TEST_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _git(cwd: Path, *args: str) -> str:
    """Run real git with a throwaway identity and no user config."""
    env = {**os.environ, **_GIT_TEST_ENV}
    res = subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True
    )
    return res.stdout


def _clone_with_corrupt_packed_head(tmp_path: Path) -> tuple[Path, str]:
    """Clone a file:// remote, stash an edit, repack, then corrupt HEAD inside the pack."""
    src = tmp_path / "src"
    src.mkdir()
    _git(src, "init", "-q", "-b", "main")
    for i in range(3):
        (src / f"f{i}").write_text(os.urandom(2000).hex())
        _git(src, "add", ".")
        _git(src, "commit", "-qm", f"c{i}")
    _git(tmp_path, "clone", "-q", "--bare", str(src), str(tmp_path / "remote.git"))
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", f"file://{tmp_path}/remote.git", str(work))
    (work / "f0").write_text("local edit")
    _git(work, "stash", "push", "-q", "-m", "bs-autostash test")
    _git(work, "repack", "-adq")
    head = _git(work, "rev-parse", "HEAD").strip()
    pack = next((work / ".git" / "objects" / "pack").glob("*.pack"))
    index = subprocess.run(
        ["git", "show-index"],
        input=pack.with_suffix(".idx").read_bytes(),
        capture_output=True,
        check=True,
    ).stdout.decode()
    off = next(int(ln.split()[0]) for ln in index.splitlines() if head in ln)
    data = bytearray(pack.read_bytes())
    for i in range(off + 4, off + 12):
        data[i] ^= 0xFF
    pack.chmod(0o644)
    pack.write_bytes(data)
    return work, pack.stem


@pytest.mark.skipif(shutil.which("git") is None, reason="needs a real git binary")
class TestCorruptPackRepair:
    """A corrupt packed object fails every fetch until its pack is moved aside."""

    @pytest.mark.asyncio
    async def test_repair_heals_corrupt_pack_and_keeps_stash(
        self, tmp_path, monkeypatch
    ):
        for key, val in _GIT_TEST_ENV.items():
            monkeypatch.setenv(key, val)
        work, stem = _clone_with_corrupt_packed_head(tmp_path)
        ok, msg = await git_repair(work, "main")
        assert ok, msg
        assert "1 pack(s)" in msg
        _git(work, "fsck")
        assert "bs-autostash test" in _git(work, "stash", "list")
        assert "local edit" in _git(work, "stash", "show", "-p")
        quarantine = work / ".git" / "objects" / "objects-corrupt"
        assert not (quarantine / "pack" / f"{stem}.pack").exists()
        assert not (quarantine / "stash.reflog").exists()

    @pytest.mark.asyncio
    async def test_failed_refetch_restores_pack_and_stash(self, tmp_path, monkeypatch):
        for key, val in _GIT_TEST_ENV.items():
            monkeypatch.setenv(key, val)
        work, stem = _clone_with_corrupt_packed_head(tmp_path)
        stale = work / ".git" / "objects" / "objects-corrupt" / "pack" / "pack-old.pack"
        stale.parent.mkdir(parents=True)
        stale.write_bytes(b"x")
        stash = _git(work, "rev-parse", "refs/stash").strip()
        hint = f"fatal: packed object x (stored in .git/objects/pack/{stem}.pack) is corrupt"
        with patch(
            "updater.executor.git_fetch", AsyncMock(return_value=(False, "offline"))
        ):
            ok, msg = await _git_repair_after_quarantine(work, "main", 0, hint)
        assert not ok
        assert "offline" in msg
        assert not stale.exists()
        assert (work / ".git" / "objects" / "pack" / f"{stem}.pack").is_file()
        assert _git(work, "rev-parse", "refs/stash").strip() == stash
        assert _git(work, "stash", "list").strip()

    @pytest.mark.asyncio
    async def test_unreadable_stash_entry_dropped_others_kept(
        self, tmp_path, monkeypatch
    ):
        for key, val in _GIT_TEST_ENV.items():
            monkeypatch.setenv(key, val)
        _git(tmp_path, "init", "-q", "-b", "main")
        (tmp_path / "f").write_text("a")
        _git(tmp_path, "add", ".")
        _git(tmp_path, "commit", "-qm", "c0")
        for msg in ("user work", "lost", "newest"):
            (tmp_path / "f").write_text(msg)
            _git(tmp_path, "stash", "push", "-q", "-m", msg)
        tip = _git(tmp_path, "rev-parse", "refs/stash").strip()
        lost = _git(tmp_path, "rev-parse", "stash@{1}").strip()
        (tmp_path / ".git" / "objects" / lost[:2] / lost[2:]).unlink()
        assert await _prune_unreadable_stash(tmp_path) == tip
        entries = _git(tmp_path, "stash", "list").splitlines()
        assert [e.rsplit(": ", 1)[1] for e in entries] == ["newest", "user work"]
        assert _git(tmp_path, "rev-parse", "refs/stash").strip() == tip

    @pytest.mark.asyncio
    @pytest.mark.parametrize("count", [1, 2])
    async def test_all_stash_entries_unreadable_removes_ref(
        self, tmp_path, monkeypatch, count
    ):
        for key, val in _GIT_TEST_ENV.items():
            monkeypatch.setenv(key, val)
        _git(tmp_path, "init", "-q", "-b", "main")
        (tmp_path / "f").write_text("a")
        _git(tmp_path, "add", ".")
        _git(tmp_path, "commit", "-qm", "c0")
        for n in range(count):
            (tmp_path / "f").write_text(f"edit {n}")
            _git(tmp_path, "stash", "push", "-q", "-m", f"edit {n}")
        tip = _git(tmp_path, "rev-parse", "refs/stash").strip()
        for n in range(count):
            sha = _git(tmp_path, "rev-parse", f"stash@{{{n}}}").strip()
            (tmp_path / ".git" / "objects" / sha[:2] / sha[2:]).unlink()
        assert await _prune_unreadable_stash(tmp_path) == tip
        verify = subprocess.run(
            ["git", "rev-parse", "--verify", "-q", "refs/stash"],
            cwd=tmp_path,
            capture_output=True,
        )
        assert verify.returncode != 0
        _git(tmp_path, "fsck")
        _git(tmp_path, "gc", "-q")


class TestCloneFilterAndStatusRemote:
    """Clone keeps its partial-clone filter; status checks the https remote before fetching."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("spec", "ok"), [("blob:none", True), ("", True), ("--upload-pack=x", False)]
    )
    async def test_clone_filter_is_validated_and_passed(self, tmp_path, spec, ok):
        run = AsyncMock(return_value=(True, ""))
        with patch("updater.executor._run_durable", run):
            res, _ = await git_clone("https://h/x.git", tmp_path / "x", "main", spec)
        assert res is ok
        if spec and ok:
            assert f"--filter={spec}" in run.await_args.args[0]
        if not ok:
            run.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_status_refuses_a_non_https_origin_without_fetching(self, tmp_path):
        fetch = AsyncMock()
        with (
            patch(
                "updater.executor._assert_https_remote",
                AsyncMock(return_value=(False, "origin remote uses non-https URL")),
            ),
            patch("updater.executor.git_fetch", fetch),
        ):
            sha, status = await _git_status_preflight("klipper", tmp_path, False)
        assert sha == ""
        assert status.error == "origin remote uses non-https URL"
        fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_truncated_index_is_rebuilt_from_head(tmp_path):
    repo = tmp_path / "repo"
    subprocess.run([GIT, "init", "-q", str(repo)], check=True)
    (repo / ".git" / "index").write_bytes(b"DIRC\x00")
    with patch(
        "updater.executor._run_durable", AsyncMock(return_value=(True, ""))
    ) as reset:
        assert await _rebuild_unreadable_index(repo) is True
    assert not (repo / ".git" / "index").exists()
    assert reset.await_args.args[0] == [GIT, "reset", "-q"]


class TestStashBackup:
    """Hard mode keeps tracked edits as a stash entry, never blocking the update."""

    @pytest.mark.asyncio
    async def test_dirty_tree_is_stored_as_named_stash(self, tmp_path):
        run = AsyncMock(side_effect=[(True, _SHA_A + "\n"), (True, ""), (True, "")])
        with (
            patch("updater.executor.git_is_dirty", AsyncMock(return_value=True)),
            patch("updater.executor._run", run),
        ):
            assert await git_stash_backup(tmp_path) == _SHA_A
        store = run.await_args_list[1].args[0]
        assert store[-4:-2] == ["store", "-m"]
        assert store[-2].startswith("updater backup ")
        assert store[-1] == _SHA_A

    @pytest.mark.asyncio
    async def test_unreachable_tree_returns_empty_instead_of_raising(self, tmp_path):
        with patch(
            "updater.executor.git_is_dirty", AsyncMock(side_effect=FileNotFoundError)
        ):
            assert await git_stash_backup(tmp_path / "gone") == ""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "results",
        [
            [(False, "fatal: bad")],
            [(True, "not-a-sha\n")],
            [(True, _SHA_A), (False, "x")],
        ],
    )
    async def test_failed_create_or_store_returns_empty_and_skips_prune(
        self, tmp_path, results
    ):
        run = AsyncMock(side_effect=results)
        with (
            patch("updater.executor.git_is_dirty", AsyncMock(return_value=True)),
            patch("updater.executor._run", run),
        ):
            assert await git_stash_backup(tmp_path) == ""
        assert run.await_count == len(results)

    @pytest.mark.asyncio
    async def test_prune_keeps_newest_backups_and_every_user_stash(self, tmp_path):
        entries = [
            f"stash@{{{i}}} updater backup 2026-11-{27 - i:02d}" for i in range(7)
        ]
        entries.insert(3, "stash@{x} On dev: my work")
        run = AsyncMock(side_effect=[(True, "\n".join(entries)), *[(True, "")] * 2])
        with patch("updater.executor._run", run):
            await _prune_stash_backups(tmp_path)
        drops = [c.args[0][-1] for c in run.await_args_list[1:]]
        assert drops == ["stash@{6}", "stash@{5}"]
