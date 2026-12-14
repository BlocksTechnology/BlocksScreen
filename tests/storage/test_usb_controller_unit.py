"""USBManager restarts a stopped monitor after a delay, never once closing."""

import importlib.util
import pathlib
import sys
import types
from unittest.mock import MagicMock

import pytest
from PyQt6 import QtCore

_STORAGE = pathlib.Path(__file__).resolve().parents[2] / "BlocksScreen/devices/storage"
_PKG = "_usb_controller_under_test"


class _FakeUdisks(QtCore.QObject):
    """UDisksDBusAsync signal surface, no D-Bus or thread."""

    Priority = QtCore.QThread.Priority
    hardware_detected = QtCore.pyqtSignal(str)
    hardware_removed = QtCore.pyqtSignal(str)
    device_added = QtCore.pyqtSignal(str, dict)
    device_removed = QtCore.pyqtSignal(str, str)
    device_mounted = QtCore.pyqtSignal(str, str)
    device_unmounted = QtCore.pyqtSignal(str)
    started = QtCore.pyqtSignal()
    finished = QtCore.pyqtSignal()

    def __init__(self, parent=None, gcodes_dir=None):
        super().__init__(parent)
        self.active = False
        self.starts = 0

    def start(self, _priority=None):
        self.starts += 1
        self.active = True

    def close(self):
        self.active = False


@pytest.fixture
def usb_controller(monkeypatch):
    """Load usb_controller by path with udisks2 and BannerPopup stubbed."""
    pkg = types.ModuleType(_PKG)
    pkg.__path__ = [str(_STORAGE)]
    monkeypatch.setitem(sys.modules, _PKG, pkg)
    monkeypatch.setitem(
        sys.modules,
        f"{_PKG}.udisks2",
        types.SimpleNamespace(UDisksDBusAsync=_FakeUdisks),
    )
    monkeypatch.setitem(
        sys.modules,
        "lib.panels.widgets.Common.bannerPopup",
        types.SimpleNamespace(BannerPopup=MagicMock),
    )
    spec = importlib.util.spec_from_file_location(
        f"{_PKG}.usb_controller", _STORAGE / "usb_controller.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_restart(mgr, qtbot) -> None:
    """Fire the pending delayed restart now."""
    starts = mgr.udisks.starts
    mgr._restart_timer.setInterval(0)
    qtbot.waitUntil(lambda: mgr.udisks.starts == starts + 1, timeout=1000)


def test_finished_after_close_does_not_restart(qapp, usb_controller):
    parent = QtCore.QObject()
    mgr = usb_controller.USBManager(parent, gcodes_dir=None)
    assert mgr.udisks.starts == 1
    mgr.close()
    mgr.udisks.finished.emit()
    assert not mgr._restart_timer.isActive()
    assert mgr.udisks.starts == 1


def test_restart_is_delayed(qapp, qtbot, usb_controller):
    # A failing system D-Bus would otherwise restart the monitor in a tight loop
    parent = QtCore.QObject()
    mgr = usb_controller.USBManager(parent, gcodes_dir=None)
    mgr.udisks.close()
    mgr.udisks.finished.emit()
    assert mgr.udisks.starts == 1
    assert mgr._restart_timer.isActive()
    assert mgr._restart_timer.interval() == usb_controller.USBManager._RESTART_DELAY_MS
    _run_restart(mgr, qtbot)


def test_every_stop_restarts_once(qapp, qtbot, usb_controller):
    parent = QtCore.QObject()
    mgr = usb_controller.USBManager(parent, gcodes_dir=None)
    for _ in range(2):
        mgr.udisks.finished.emit()
        _run_restart(mgr, qtbot)
    assert mgr.udisks.starts == 3


def test_close_during_delay_cancels_restart(qapp, usb_controller):
    parent = QtCore.QObject()
    mgr = usb_controller.USBManager(parent, gcodes_dir=None)
    mgr.udisks.finished.emit()
    mgr.close()
    assert not mgr._restart_timer.isActive()
    mgr._restart_monitor()
    assert mgr.udisks.starts == 1


def test_quick_failures_back_off_to_cap(qapp, qtbot, usb_controller):
    parent = QtCore.QObject()
    mgr = usb_controller.USBManager(parent, gcodes_dir=None)
    seen = []
    for _ in range(7):
        mgr.udisks.finished.emit()
        seen.append(mgr._restart_timer.interval())
        _run_restart(mgr, qtbot)
    assert seen == [2000, 4000, 8000, 16000, 32000, 60000, 60000]


def test_long_run_resets_backoff(qapp, qtbot, usb_controller):
    parent = QtCore.QObject()
    mgr = usb_controller.USBManager(parent, gcodes_dir=None)
    mgr.udisks.finished.emit()
    _run_restart(mgr, qtbot)
    mgr._run_clock = MagicMock(**{"elapsed.return_value": 60_000})
    mgr.udisks.finished.emit()
    assert mgr._restart_timer.interval() == usb_controller.USBManager._RESTART_DELAY_MS
