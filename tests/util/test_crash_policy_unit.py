"""CrashHandler log+continue policy, crash ring and durable writes (OBS-27/28)."""

import json
import os
import subprocess
import sys
import textwrap
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from BlocksScreen import logger as bslog
from BlocksScreen.logger import CrashHandler

_REPO = Path(__file__).resolve().parents[2]


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    c = _Clock()
    monkeypatch.setattr(bslog.time, "monotonic", c)
    return c


@pytest.fixture
def exits(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []
    monkeypatch.setattr(bslog.os, "_exit", calls.append)
    return calls


@pytest.fixture
def handler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CrashHandler:
    h = CrashHandler(str(tmp_path / "crash.log"), str(tmp_path / "fault.log"))
    monkeypatch.setattr(CrashHandler, "_instance", h)
    return h


def _fail_a() -> None:
    raise ValueError("a")


def _fail_b() -> None:
    raise ValueError("b")


def _fail_c() -> None:
    raise KeyError("c")


def _oom() -> None:
    raise MemoryError


def _exc_info(fn) -> tuple:
    try:
        fn()
    except BaseException:  # noqa: BLE001
        return sys.exc_info()
    raise AssertionError("did not raise")


def _main(h: CrashHandler, fn=_fail_a) -> None:
    h._exception_hook(*_exc_info(fn))


def _ring(h: CrashHandler) -> list[dict]:
    return json.loads(h._ring_path.read_text())


def test_main_fault_before_window_exits(handler, exits) -> None:
    _main(handler)
    assert exits == [1]


def test_main_fault_after_window_continues_and_records(handler, exits) -> None:
    handler._window_up = True
    _main(handler)
    assert exits == []
    assert "ValueError: a" in handler._crash_log_path.read_text()
    [entry] = _ring(handler)
    assert entry["sig"].startswith("ValueError@test_crash_policy_unit.py:")
    assert (entry["kind"], entry["count"], entry["fatal"]) == ("main", 1, False)


def test_memory_error_always_exits(handler, exits) -> None:
    handler._window_up = True
    _main(handler, _oom)
    assert exits == [1]
    assert _ring(handler)[0]["fatal"] is True


def test_same_signature_storm_exits_on_fifth(handler, exits, clock) -> None:
    handler._window_up = True
    for _ in range(4):
        _main(handler)
        clock.now += 1
    assert exits == []
    _main(handler)
    assert exits == [1]


def test_same_signature_spread_out_is_no_storm(handler, exits, clock) -> None:
    handler._window_up = True
    for _ in range(5):
        _main(handler)
        clock.now += 16
    assert exits == []


def test_total_storm_exits_at_twenty_in_ten_minutes(handler, exits, clock) -> None:
    handler._window_up = True
    for _ in range(19):
        _main(handler)
        clock.now += 16
    assert exits == []
    _main(handler)
    assert exits == [1]


def test_total_window_forgets_old_faults(handler, exits, clock) -> None:
    handler._window_up = True
    for _ in range(19):
        _main(handler)
        clock.now += 40
    assert exits == []
    _main(handler)
    assert exits == []


def _thread_args(fn, daemon: bool) -> threading.ExceptHookArgs:
    t = threading.Thread(target=lambda: None, daemon=daemon)
    return threading.ExceptHookArgs((*_exc_info(fn), t))


def test_non_daemon_thread_fault_exits(handler, exits) -> None:
    handler._window_up = True
    handler._threading_exception_hook(_thread_args(_fail_a, daemon=False))
    assert exits == [1]


def test_daemon_thread_fault_continues_and_skips_storm(handler, exits) -> None:
    for _ in range(10):
        handler._threading_exception_hook(_thread_args(_fail_a, daemon=True))
    assert exits == []
    assert not handler._events
    assert handler._signatures and _ring(handler)[0]["kind"] == "thread"


def test_daemon_thread_memory_error_exits(handler, exits) -> None:
    handler._threading_exception_hook(_thread_args(_oom, daemon=True))
    assert exits == [1]


def test_thread_system_exit_is_ignored(handler, exits) -> None:
    handler._threading_exception_hook(_thread_args(lambda: sys.exit(0), daemon=False))
    assert exits == [] and not handler._ring_path.exists()


def _unraisable(fn) -> SimpleNamespace:
    t, v, tb = _exc_info(fn)
    return SimpleNamespace(
        exc_type=t, exc_value=v, exc_traceback=tb, err_msg=None, object=None
    )


def test_unraisable_never_exits_or_counts(handler, exits) -> None:
    for fn in (_fail_a, _fail_b, _fail_c, _oom):
        handler._unraisable_hook(_unraisable(fn))
    assert exits == []
    assert not handler._signatures and not CrashHandler.bless_withheld()
    assert "UNRAISABLE EXCEPTION" in handler._crash_log_path.read_text()


def test_bless_withheld_at_three_distinct_signatures(handler, exits) -> None:
    handler._window_up = True
    _main(handler, _fail_a)
    _main(handler, _fail_a)
    _main(handler, _fail_b)
    assert not CrashHandler.bless_withheld()
    handler._threading_exception_hook(_thread_args(_fail_c, daemon=True))
    assert CrashHandler.bless_withheld()


def test_bless_not_withheld_without_handler(monkeypatch) -> None:
    monkeypatch.setattr(CrashHandler, "_instance", None)
    assert not CrashHandler.bless_withheld()


def test_detailed_log_only_on_first_occurrence(handler, exits, clock) -> None:
    handler._window_up = True
    _main(handler)
    history = handler._crash_log_path.with_suffix(".history.log")
    size = history.stat().st_size
    clock.now += 30
    _main(handler)
    assert history.stat().st_size == size


def test_ring_repeats_are_batched(handler, exits, clock) -> None:
    handler._window_up = True
    for _ in range(3):
        _main(handler)
        clock.now += 1
    assert _ring(handler)[0]["count"] == 1
    clock.now += 60
    _main(handler)
    assert _ring(handler)[0]["count"] == 4


def test_ring_dedupes_and_caps_entries(handler) -> None:
    for i in range(8):
        handler._ring_record(f"E{i}@x.py:1", "main", "m", False)
    handler._ring_record("E7@x.py:1", "main", "m", False)
    ring = _ring(handler)
    assert [e["sig"] for e in ring] == [f"E{i}@x.py:1" for i in range(2, 8)]
    assert ring[-1]["count"] == 2


def test_ring_stays_under_byte_cap(handler) -> None:
    for i in range(6):
        handler._ring_record(f"E{i}@" + "x" * 1500, "main", "m" * 500, False)
    assert len(handler._ring_path.read_bytes()) <= bslog.RING_BYTES
    assert _ring(handler)[-1]["sig"].startswith("E5@")


def test_ring_recovers_from_garbage(handler) -> None:
    handler._ring_path.write_text('{"not": "a list"')
    handler._ring_record("E@x.py:1", "main", "m", False)
    handler._ring_path.write_text('[1, "x", {"sig": "E@x.py:1", "count": "bad"}]')
    handler._ring_record("E@x.py:1", "main", "m", False)
    [entry] = _ring(handler)
    assert entry["count"] == 1


def test_broken_hook_falls_back_to_exit(handler, exits, monkeypatch) -> None:
    handler._window_up = True
    monkeypatch.setattr(handler, "_handle", _raise_runtime)
    _main(handler)
    assert exits == [1]
    handler._unraisable_hook(_unraisable(_fail_a))
    assert exits == [1]


def _raise_runtime(*_a: object) -> bool:
    raise RuntimeError("hook broke")


def test_keyboard_interrupt_goes_to_original_hook(handler, exits) -> None:
    calls: list = []
    handler._original_excepthook = lambda *a: calls.append(a)
    _main(handler, _raise_interrupt)
    assert len(calls) == 1 and exits == []


def _raise_interrupt() -> None:
    raise KeyboardInterrupt


def test_atomic_write_replaces_without_leftovers(tmp_path: Path) -> None:
    target = tmp_path / "f.json"
    target.write_text("old")
    bslog.atomic_write(target, "new")
    assert target.read_text() == "new"
    assert [p.name for p in tmp_path.iterdir()] == ["f.json"]


def test_rotate_if_large(tmp_path: Path) -> None:
    f = tmp_path / "h.log"
    f.write_text("x" * 10)
    bslog._rotate_if_large(f, 100)
    assert f.exists()
    bslog._rotate_if_large(f, 5)
    assert not f.exists() and (tmp_path / "h.log.1").read_text() == "x" * 10


_SEGV_CHILD = textwrap.dedent(
    """
    import faulthandler, sys
    from BlocksScreen.logger import CrashHandler
    crash, fault, segv = sys.argv[1], sys.argv[2], sys.argv[3] == "1"
    CrashHandler.install(crash_log_path=crash, fault_log_path=fault)
    if segv:
        faulthandler._sigsegv()
    """
)


def _run_child(tmp_path: Path, segv: bool) -> None:
    subprocess.run(
        [
            sys.executable,
            "-c",
            _SEGV_CHILD,
            str(tmp_path / "crash.log"),
            str(tmp_path / "fault.log"),
            "1" if segv else "0",
        ],
        cwd=_REPO,
        capture_output=True,
        timeout=20,
        check=False,
    )


def test_previous_segv_is_folded_into_ring_once(tmp_path: Path) -> None:
    _run_child(tmp_path, segv=True)
    ring_path = tmp_path / bslog.RING_NAME
    assert not ring_path.exists()
    _run_child(tmp_path, segv=False)
    [entry] = json.loads(ring_path.read_text())
    assert entry["kind"] == "fault" and entry["fatal"] is True
    assert entry["sig"].startswith("Segmentation fault@")
    assert entry["msg"].startswith("Fatal Python error")
    _run_child(tmp_path, segv=False)
    assert json.loads(ring_path.read_text())[0]["count"] == 1


def test_fold_ignores_clean_previous_run(handler) -> None:
    handler._fault_log_path.write_text("--- run started x pid 1 ---\n")
    handler._fold_previous_fault()
    assert not handler._ring_path.exists()


def test_log_dir_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from updater.models import log_dir as daemon_log_dir

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("BS_LOG_DIR", str(tmp_path / "override"))
    assert bslog.log_dir() == daemon_log_dir() == tmp_path / "override"
    monkeypatch.delenv("BS_LOG_DIR")
    assert bslog.log_dir() == daemon_log_dir() == Path("logs")
    logs = tmp_path / "printer_data" / "logs"
    logs.mkdir(parents=True)
    assert bslog.log_dir() == daemon_log_dir() == logs
    if os.geteuid() != 0:
        logs.chmod(0o500)
        try:
            assert bslog.log_dir() == daemon_log_dir() == Path("logs")
        finally:
            logs.chmod(0o700)
