"""Tests for bs-common.sh bs_selfheal_engaged (start-script rollback hand-off)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
_FN = _SCRIPTS / "bs-common.sh"


def _engaged(tmp_path: Path, state: object, *, daemon_active: bool = True) -> bool:
    # systemctl shim: the helper only asks whether the daemon unit is active.
    shim = tmp_path / "bin"
    shim.mkdir(exist_ok=True)
    fake = shim / "systemctl"
    fake.write_text(f"#!/bin/sh\nexit {0 if daemon_active else 3}\n")
    fake.chmod(0o755)
    path = tmp_path / "updater_state.json"
    if state is not None:
        path.write_text(state if isinstance(state, str) else json.dumps(state))
    env = {**os.environ, "PATH": f"{shim}:{os.environ.get('PATH', '')}"}
    res = subprocess.run(
        ["bash", "-c", f'. "{_FN}"; bs_selfheal_engaged "{path}" "{sys.executable}"'],
        check=False,
        env=env,
        timeout=20,
    )
    return res.returncode == 0


@pytest.mark.parametrize("attempt", [1, 2, 3])
def test_engaged_while_ladder_runs(tmp_path: Path, attempt: int) -> None:
    assert _engaged(tmp_path, {"BlocksScreen": {"fast_attempt": attempt}})


@pytest.mark.parametrize(
    "state",
    [
        None,
        "{not json",
        "[]",
        {},
        {"BlocksScreen": "x"},
        {"BlocksScreen": {}},
        {"BlocksScreen": {"fast_attempt": 0}},
        {"BlocksScreen": {"fast_attempt": True}},
        {"BlocksScreen": {"fast_attempt": "2"}},
        {"klipper": {"fast_attempt": 2}},
    ],
)
def test_not_engaged_without_active_ladder(tmp_path: Path, state: object) -> None:
    assert not _engaged(tmp_path, state)


def test_dead_daemon_hands_rollback_back(tmp_path: Path) -> None:
    # A stale fast_attempt must not disable the legacy rollback when nobody is healing.
    state = {"BlocksScreen": {"fast_attempt": 2}}
    assert not _engaged(tmp_path, state, daemon_active=False)


def test_saturated_ladder_hands_rollback_back(tmp_path: Path) -> None:
    (tmp_path / "selfheal_fault.json").write_text("{}")
    assert not _engaged(tmp_path, {"BlocksScreen": {"fast_attempt": 3}})


def test_start_script_consults_helper_before_rolling_back() -> None:
    text = (_SCRIPTS / "BlocksScreen-start.sh").read_text()
    assert text.index("bs_selfheal_engaged") < text.index('reset --hard "$_last_good"')


def _git(repo: Path, *args: str) -> str:
    """Run git in repo with a throwaway identity and no signing."""
    cmd = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    cmd += ["-c", "commit.gpgsign=false", *args]
    res = subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=20)
    return res.stdout.strip()


def test_rollback_records_the_bad_commit(tmp_path: Path) -> None:
    repo = tmp_path / "BlocksScreen"
    repo.mkdir()
    _git(repo, "init", "-q")
    for msg in ("good", "bad"):
        (repo / "f").write_text(msg)
        _git(repo, "add", "f")
        _git(repo, "commit", "-qm", msg)
    bad = _git(repo, "rev-parse", "HEAD")
    good = _git(repo, "rev-parse", "HEAD~1")
    boot = tmp_path / ".cache" / "blockscreen"
    boot.mkdir(parents=True)
    (boot / "last_good_commit").write_text(good + "\n")
    (boot / "boot_attempts").write_text("2\n")
    text = (_SCRIPTS / "BlocksScreen-start.sh").read_text()
    start = text.index("# -- Crash-loop auto-rollback")
    block = text[start : text.index("# ------", start)]
    # Daemon not healing: the legacy rollback owns this boot.
    script = "bs_selfheal_engaged() { return 1; }\n" + block
    env = {
        **os.environ,
        "_BSENV_HOME": str(tmp_path),
        "BS_PATH": str(repo),
        "BSENV": str(tmp_path / "env"),
    }
    subprocess.run(["bash", "-c", script], check=True, env=env, timeout=20)
    assert _git(repo, "rev-parse", "HEAD") == good
    assert (boot / "crashloop_bad_commit").read_text().strip() == bad
    entry = json.loads((boot / "update_history.jsonl").read_text())
    assert entry["event"] == "crashloop_rollback"
    assert (entry["bad"], entry["ok"]) == (bad[:12], True)


def _backoff(boot: Path) -> subprocess.CompletedProcess[str]:
    script = f'. "{_FN}"; bs_fault_backoff "{boot}" 0.3'
    return subprocess.run(
        ["bash", "-c", script], check=True, capture_output=True, text=True, timeout=20
    )


def test_backoff_waits_while_saturated(tmp_path: Path) -> None:
    (tmp_path / "selfheal_fault.json").write_text("{}")
    t0 = time.monotonic()
    res = _backoff(tmp_path)
    assert time.monotonic() - t0 >= 0.3
    assert "saturated" in res.stdout


def test_backoff_is_free_without_a_fault(tmp_path: Path) -> None:
    t0 = time.monotonic()
    res = _backoff(tmp_path)
    assert time.monotonic() - t0 < 0.3
    assert res.stdout == ""


def test_start_script_backs_off_before_every_launch_path() -> None:
    text = (_SCRIPTS / "BlocksScreen-start.sh").read_text()
    call = text.index('bs_fault_backoff "$_BOOT_DIR" 30')
    assert call < text.index("launch_BlocksScreen.sh ]") < text.index("_XCLIENT=")


def test_unit_start_timeout_covers_the_backoff() -> None:
    unit = (_SCRIPTS / "BlocksScreen.service").read_text()
    m = re.search(r"^TimeoutStartSec=(\d+)$", unit, re.M)
    # Lock wait 20 s + backoff 30 s + ~25 s Pi startup exceed the 90 s default margin.
    assert m and int(m.group(1)) >= 120
