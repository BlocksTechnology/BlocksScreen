"""Tests for install-updater.sh's BS_INSTALL_IF_STALE exit: skip an install another caller finished."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "install-updater.sh"
_SKIP = re.compile(r'^if \[ -n "\$\{BS_INSTALL_IF_STALE:-\}" \].*?^fi$', re.M | re.S)


def test_skip_check_runs_after_the_install_lock() -> None:
    text = _SCRIPT.read_text()
    skip = _SKIP.search(text)
    assert skip
    assert text.index("flock -x -w 30 200") < skip.start()


@pytest.mark.parametrize(
    ("stale", "stamp", "skipped"),
    [("1", "abc", True), ("1", "old", False), ("", "abc", False)],
)
def test_skip_only_when_requested_and_stamp_current(
    tmp_path: Path, stale: str, stamp: str, skipped: bool
) -> None:
    skip = _SKIP.search(_SCRIPT.read_text())
    assert skip
    (tmp_path / ".blockscreen-updater-hash").write_text(stamp + "\n")
    # Real block with the hash pinned to "abc"; falling through prints REACHED.
    script = (
        "set -euo pipefail\nbs_updater_install_hash() { echo abc; }\n"
        f'echo_info() {{ :; }}\nBSENV="{tmp_path}"\nSCRIPT_PATH=/x\n'
        f"{skip.group(0)}\necho REACHED\n"
    )
    res = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        check=False,
        env={**os.environ, "BS_INSTALL_IF_STALE": stale},
        text=True,
        timeout=20,
    )
    assert res.returncode == 0
    assert ("REACHED" not in res.stdout) is skipped
