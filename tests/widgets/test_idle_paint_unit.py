"""Idle repaint tests for pages whose paintEvent used to change child widgets."""

import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PyQt6 import QtCore, QtGui, QtWidgets

_LIB = Path(__file__).resolve().parents[2] / "BlocksScreen" / "lib"
_UTILS = (
    "blocks_label",
    "blocks_button",
    "blocks_frame",
    "blocks_slider",
    "check_button",
    "display_button",
    "icon_button",
    "toggleAnimatedButton",
)


def _load(monkeypatch, name: str, path: Path) -> types.ModuleType:
    """Load a real module by path; other conftests stub several of these."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


@pytest.fixture()
def real_utils(monkeypatch):
    """Real lib.utils widgets plus a stub lib.printer for the page imports."""
    printer = types.ModuleType("lib.printer")
    printer.Printer = MagicMock  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "lib.printer", printer)
    loader = types.ModuleType("lib.utils.gcode_loader")
    loader.get_loader = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "lib.utils.gcode_loader", loader)
    import lib.utils  # noqa: PLC0415  pylint: disable=import-outside-toplevel

    monkeypatch.setattr(lib.utils, "gcode_loader", loader, raising=False)
    for name in _UTILS:
        _load(monkeypatch, f"lib.utils.{name}", _LIB / "utils" / f"{name}.py")
    _load(monkeypatch, "lib.utils.gcode", _LIB / "utils" / "gcode.py")


def _page(monkeypatch, relpath: str) -> types.ModuleType:
    """Load a page module under a private name so no cached stub is reused."""
    name = "_idle_paint_" + Path(relpath).stem
    return _load(monkeypatch, name, _LIB / "panels" / "widgets" / relpath)


@pytest.fixture()
def top(qtbot):
    """Plain shown parent; yield keeps it referenced so Qt does not delete children."""
    widget = QtWidgets.QWidget()
    qtbot.addWidget(widget)
    widget.resize(720, 420)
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


def _sensor(monkeypatch, top):
    module = _page(monkeypatch, "PrintTab/sensorWidget.py")
    widget = module.SensorWidget(top, "filament_switch_sensor runout")
    widget.setGeometry(0, 0, 300, 400)
    return widget


def _tune(monkeypatch, top):
    widget = _page(monkeypatch, "PrintTab/tunePage.py").TuneWidget(top)
    widget.setGeometry(0, 0, 720, 420)
    return widget


def _slider_page(monkeypatch, top):
    widget = _page(monkeypatch, "Common/slider_selector_page.py").SliderPage(top)
    widget.setGeometry(0, 0, 720, 420)
    return widget


def _extruder(monkeypatch, top):
    module = _page(monkeypatch, "ControlTab/extruderPage.py")
    widget = module.ExtruderPage(top, MagicMock())
    widget.setGeometry(0, 0, 720, 420)
    return widget


def _confirm(monkeypatch, top):
    widget = _page(monkeypatch, "PrintTab/confirmPage.py").ConfirmWidget(top)
    widget.setGeometry(0, 0, 720, 420)
    return widget


def _slider(monkeypatch, top):
    widget = sys.modules["lib.utils.blocks_slider"].BlocksSlider(top)
    widget.setGeometry(0, 0, 400, 100)
    return widget


@pytest.mark.parametrize(
    "build", [_sensor, _tune, _slider_page, _extruder, _confirm, _slider]
)
def test_idle_page_does_not_repaint_forever(real_utils, top, qtbot, monkeypatch, build):
    """A paintEvent that changes a child (pixmap, text, style) repainted forever."""
    widget = build(monkeypatch, top)
    assert _idle_paints(qtbot, monkeypatch, top, widget) < 5


def test_sensor_icon_follows_filament_state(real_utils, top, monkeypatch):
    """The icon switches when the state changes, not on the next paint."""
    widget = _sensor(monkeypatch, top)
    missing = widget.FilamentState.MISSING
    widget.set_filament_state(missing)
    assert (
        widget._icon_label.icon_pixmap.cacheKey() == widget.icon_pixmap_fnp.cacheKey()
    )
    widget.set_filament_state(widget.FilamentState.PRESENT)
    assert widget._icon_label.icon_pixmap.cacheKey() == widget.icon_pixmap_fp.cacheKey()


def test_tune_speed_display_follows_override(real_utils, top, monkeypatch):
    """Speed text shows only what Klipper reports, never the unconfirmed slider value."""
    widget = _tune(monkeypatch, top)
    sent = []
    widget.run_gcode.connect(sent.append)
    assert widget.speed_display.text() == "100%"
    widget._on_speed_slider_change("Speed", 150)
    assert sent == ["M220 S150"]
    assert widget.speed_display.text() == "100%"
    widget.on_gcode_move_update("speed_factor", 1.5)
    assert widget.speed_display.text() == "150%"
    # Klipper stores S/6000 and reports it x60; int() would show 89% for M220 S90.
    for percent in range(10, 301):
        widget.on_gcode_move_update("speed_factor", percent / (60.0 * 100.0) * 60.0)
        assert widget.speed_display.text() == f"{percent}%"
        assert widget._speed_percent() == percent


def test_slider_page_labels_follow_value_and_name(real_utils, top, monkeypatch):
    """Labels update on value and name changes, not on the next paint."""
    widget = _slider_page(monkeypatch, top)
    widget.set_name("Fan")
    widget.set_slider_position(42)
    assert widget.object_name_label.text() == "Fan"
    assert widget.current_value_label.text() == "42 %"


def test_logo_fallback_loads_outside_repo_cwd(
    real_utils, top, qtbot, monkeypatch, tmp_path
):
    """Confirm and cancel logos resolve from the source file, not the CWD."""
    monkeypatch.chdir(tmp_path)
    confirm = _confirm(monkeypatch, top)
    assert not confirm._blocksthumbnail.isNull()
    top.show()
    qtbot.waitExposed(top)
    assert confirm.cf_thumbnail.isVisible()
    loader = sys.modules["lib.utils.gcode_loader"]
    monkeypatch.setattr(loader, "cached_pixmap", lambda _path: None, raising=False)
    cancel = _page(monkeypatch, "MainWindow/cancelPage.py")
    assert not cancel.CancelPage._embedded_pixmap(MagicMock(), "a.gcode").isNull()


def test_confirm_thumbnail_scaled_on_change(real_utils, top, qtbot, monkeypatch):
    """A new thumbnail is scaled into the view once, outside paintEvent."""
    widget = _confirm(monkeypatch, top)
    top.show()
    qtbot.waitExposed(top)
    image = QtGui.QImage(QtCore.QSize(40, 20), QtGui.QImage.Format.Format_ARGB32)
    image.fill(QtGui.QColor("red"))
    widget._current_gcode = "a.gcode"
    widget._on_embedded_ready("a.gcode", image)
    pixmap = widget._pixmap_item.pixmap()
    view = widget.cf_thumbnail.rect().size()
    assert pixmap.width() == view.width() or pixmap.height() == view.height()
