"""UDisksDBusAsync.close() must never hang or abort the app."""

import asyncio
import os
import pathlib
import subprocess  # nosec B404
import sys
import types

import pytest

# Reuse its path loader: tests/panels and tests/lib stub these modules.
from tests.storage.test_udisks_symlinks_unit import UDisksDBusAsync

_MOD = sys.modules[UDisksDBusAsync.__module__]

_SRC = pathlib.Path(__file__).resolve().parents[2] / "BlocksScreen"

# A GIL deadlock or qFatal is only observable from outside the process.
_CHILD = """
import gc, importlib.util, pathlib, sys, types
from PyQt6 import QtCore, sip

src = pathlib.Path(sys.argv[1])
sys.path.insert(0, str(src))
pkg = types.ModuleType("_u")
pkg.__path__ = [str(src / "devices/storage")]
sys.modules["_u"] = pkg
spec = importlib.util.spec_from_file_location("_u.udisks2", src / "devices/storage/udisks2.py")
mod = importlib.util.module_from_spec(spec)
sys.modules["_u.udisks2"] = mod
spec.loader.exec_module(mod)
mod._STOP_WAIT_MS = 300


class Monitor(mod.UDisksDBusAsync):
    def __init__(self, parent, mode):
        QtCore.QThread.__init__(self, parent)
        self.loop, self.controlled_devs, self._active, self.mode = None, {}, False, mode
        self._closing = False

    def run(self):
        if self.mode == "self":  # SdBusBaseError path
            self.close()
            self.returned = True
            return
        while True:  # busy past the stop deadline
            sum(range(1000))


app = QtCore.QCoreApplication(sys.argv)
owner = QtCore.QObject()
mon = Monitor(owner, sys.argv[2])
mon.start()
if sys.argv[2] == "self":
    assert mon.wait(5000)
    assert getattr(mon, "returned", False), "close() killed its own thread"
    assert not mon._closing, "in-thread close() would block restarts"
else:
    QtCore.QThread.msleep(200)
    mon.close()
    assert not sip.ispyowned(mon), "detached monitor still Python-owned"
    assert mon in mod._DETACHED
    sip.delete(owner)  # as USBManager.close() does
    del mon
    gc.collect()
sum(range(10**6))
sys.stdout.write("alive\\n")
sys.stdout.flush()
"""


@pytest.mark.parametrize("mode", ["stuck", "self"])
def test_close_never_wedges_the_process(mode: str) -> None:
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen"}
    try:
        res = subprocess.run(  # nosec B603
            [sys.executable, "-I", "-c", _CHILD, str(_SRC), mode],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"{mode}: close() wedged the process (QThread.terminate)")
    assert res.stdout == "alive\n", res.stderr
    assert res.returncode == 0, res.stderr
    assert "Destroyed while thread" not in res.stderr


class _Dev:
    def __init__(self) -> None:
        self.deleted = 0

    def delete(self) -> None:
        self.deleted += 1


class _Run:
    """UDisksDBusAsync.run on a fake: no QThread, no D-Bus."""

    def __init__(self, exit_with: BaseException | None) -> None:
        self._run = UDisksDBusAsync.run.__get__(self)
        self._drain_loop = UDisksDBusAsync._drain_loop.__get__(self)
        self._release_devices = UDisksDBusAsync._release_devices.__get__(self)
        self._open_bus = UDisksDBusAsync._open_bus.__get__(self)
        self._close_bus = UDisksDBusAsync._close_bus.__get__(self)
        self.stop_event = asyncio.Event()
        self.loop, self._active, self.exit_with = None, False, exit_with
        self.system_bus = self.obj_manager = None
        self.devs = [_Dev(), _Dev()]
        self.controlled_devs = {"/a": self.devs[0], "/b": self.devs[1]}
        self.buses_seen: list[object] = []

    async def monitor_dbus(self) -> None:
        self.buses_seen.append(self.system_bus)
        if self.exit_with is not None:
            raise self.exit_with


class _Bus:
    def __init__(self) -> None:
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


class _Sdbus:
    """Stands in for the sdbus module: hands out a new _Bus per open."""

    class SdBusBaseError(Exception):
        pass

    def __init__(self) -> None:
        self.fail: Exception | None = None
        self.opened: list[_Bus] = []

    def sd_bus_open_system(self) -> _Bus:
        if self.fail is not None:
            raise self.fail
        self.opened.append(_Bus())
        return self.opened[-1]

    def set_default_bus(self, _bus: _Bus) -> None:
        pass


class _Manager:
    @staticmethod
    def new_proxy(**kwargs) -> dict:
        return kwargs


@pytest.fixture
def fake_sdbus(monkeypatch: pytest.MonkeyPatch) -> _Sdbus:
    fake = _Sdbus()
    monkeypatch.setattr(_MOD, "sdbus", fake)
    monkeypatch.setattr(_MOD, "UDisks2AsyncManager", _Manager)
    return fake


@pytest.mark.parametrize("exit_with", [None, RuntimeError("bus gone")])
def test_run_releases_tracked_devices_on_every_exit(exit_with, fake_sdbus) -> None:
    mon = _Run(exit_with)
    mon._run()
    assert mon.controlled_devs == {}
    assert [d.deleted for d in mon.devs] == [1, 1]
    assert mon._active is False


def test_each_run_opens_a_fresh_bus_and_closes_it(fake_sdbus) -> None:
    mon = _Run(RuntimeError("bus gone"))
    mon._run()
    mon._run()
    first, second = fake_sdbus.opened
    assert mon.buses_seen == [first, second]
    assert (first.closed, second.closed) == (1, 1)
    assert mon.system_bus is None


@pytest.mark.parametrize(
    ("error", "logged"),
    [
        (_Sdbus.SdBusBaseError("no system bus"), "could not open the system bus"),
        (TypeError("bad proxy argument"), "UDisks2 monitor failed"),
    ],
)
def test_bus_open_failure_stays_inside_run(fake_sdbus, caplog, error, logged) -> None:
    fake_sdbus.fail = error
    mon = _Run(None)
    mon._run()
    assert mon.buses_seen == []
    assert mon._active is False
    assert logged in caplog.text


def test_close_before_the_loop_runs_still_stops_the_run() -> None:
    mon = types.SimpleNamespace(
        loop=None,
        isRunning=lambda: False,
        deleteLater=lambda: None,
    )
    mon._closing = False
    UDisksDBusAsync.close(mon)
    assert mon._closing is True
    # Returns before creating listeners: the fake has none to start.
    asyncio.run(UDisksDBusAsync.monitor_dbus(mon))
