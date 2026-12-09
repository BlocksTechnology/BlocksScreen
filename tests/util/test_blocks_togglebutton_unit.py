"""Idle repaint tests for NetworkWidgetbuttons and ToggleAnimatedButton."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest
from PyQt6 import QtCore, QtGui, QtWidgets

_UTILS = Path(__file__).resolve().parents[2] / "BlocksScreen" / "lib" / "utils"


def _load(monkeypatch, name: str, filename: str) -> ModuleType:
    """Load a real utils module by path; `lib` resolves to tests/lib and conftests stub these."""
    spec = importlib.util.spec_from_file_location(name, _UTILS / filename)
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


@pytest.fixture()
def modules(monkeypatch):
    """Real label, toggle and network-button modules, wired to each other."""
    _load(monkeypatch, "lib.utils.blocks_label", "blocks_label.py")
    toggle = _load(
        monkeypatch, "lib.utils.toggleAnimatedButton", "toggleAnimatedButton.py"
    )
    network = _load(
        monkeypatch, "_blocks_togglebutton_under_test", "blocks_togglebutton.py"
    )
    return toggle, network


@pytest.fixture()
def top(qtbot):
    """Plain shown parent; yield keeps it referenced so Qt does not delete children."""
    widget = QtWidgets.QWidget()
    qtbot.addWidget(widget)
    widget.resize(400, 200)
    yield widget


def _idle_paints(qtbot, monkeypatch, top, widget) -> int:
    """Count paintEvents of an idle widget over 500 ms after it settles."""
    count = {"n": 0}
    original = type(widget).paintEvent

    def counting_paint(self, event):
        count["n"] += 1
        original(self, event)

    monkeypatch.setattr(type(widget), "paintEvent", counting_paint)
    top.show()
    qtbot.waitExposed(top)
    qtbot.wait(300)
    count["n"] = 0
    qtbot.wait(500)
    return count["n"]


def test_idle_toggle_does_not_repaint_forever(modules, top, qtbot, monkeypatch):
    """Setting handleColor through its property inside paintEvent looped forever."""
    toggle_module, _ = modules
    toggle = toggle_module.ToggleAnimatedButton(top)
    toggle.setGeometry(0, 0, 80, 40)
    assert _idle_paints(qtbot, monkeypatch, top, toggle) < 5


def test_idle_network_button_does_not_repaint_forever(modules, top, qtbot, monkeypatch):
    """Setting the icon pixmap inside paintEvent looped forever."""
    _, network_module = modules
    button = network_module.NetworkWidgetbuttons(top)
    button.setGeometry(0, 0, 380, 190)
    assert _idle_paints(qtbot, monkeypatch, top, button) < 5


def test_set_pixmap_updates_icon_label(modules, top):
    """setPixmap forwards to the icon label now that paintEvent no longer does."""
    _, network_module = modules
    button = network_module.NetworkWidgetbuttons(top)
    pixmap = QtGui.QPixmap(QtCore.QSize(8, 8))
    pixmap.fill(QtGui.QColor("red"))
    button.setPixmap(pixmap)
    assert button._icon_label.icon_pixmap.cacheKey() == pixmap.cacheKey()
