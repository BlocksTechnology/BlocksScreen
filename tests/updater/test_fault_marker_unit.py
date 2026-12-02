"""Self-heal fault marker reader shared with the UI, and the daemon's file log."""

import logging
import math
from pathlib import Path

import pytest
from updater import __main__ as upd
from updater.models import read_fault_marker


def test_absent_marker_is_none(tmp_path: Path) -> None:
    assert read_fault_marker(tmp_path / "missing.json") is None


def test_valid_marker(tmp_path: Path) -> None:
    p = tmp_path / "m.json"
    p.write_text('{"reason": "saturated", "sha": "abc123", "ts": 1700000000}')
    assert read_fault_marker(p) == {
        "reason": "saturated",
        "sha": "abc123",
        "ts": 1700000000.0,
    }


@pytest.mark.parametrize(
    "text",
    ["", "{garbage", "[1, 2]", '{"reason": 5, "sha": null, "ts": true}'],
)
def test_garbled_marker_still_counts(tmp_path: Path, text: str) -> None:
    p = tmp_path / "m.json"
    p.write_text(text)
    assert read_fault_marker(p) == {"reason": "", "sha": "", "ts": None}


def test_unreadable_marker_still_counts(tmp_path: Path) -> None:
    # A directory raises IsADirectoryError, an OSError that is not "missing".
    assert read_fault_marker(tmp_path) == {"reason": "", "sha": "", "ts": None}


def test_marker_infinity_is_passed_through(tmp_path: Path) -> None:
    p = tmp_path / "m.json"
    p.write_text('{"ts": Infinity}')
    marker = read_fault_marker(p)
    assert marker is not None and math.isinf(marker["ts"])  # type: ignore[arg-type]


def test_daemon_file_log_writes_to_log_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BS_LOG_DIR", str(tmp_path / "logs"))
    root = logging.getLogger()
    before = list(root.handlers)
    upd._add_daemon_file_log()
    added = [h for h in root.handlers if h not in before]
    try:
        assert len(added) == 1
        logging.getLogger("updater.test").warning("hello daemon")
        added[0].flush()
        text = (tmp_path / "logs" / upd.DAEMON_LOG_NAME).read_text()
        assert "WARNING updater.test: hello daemon" in text
    finally:
        for h in added:
            root.removeHandler(h)
            h.close()


def test_daemon_file_log_failure_is_not_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setenv("BS_LOG_DIR", str(blocker / "logs"))
    before = list(logging.getLogger().handlers)
    upd._add_daemon_file_log()
    assert logging.getLogger().handlers == before
