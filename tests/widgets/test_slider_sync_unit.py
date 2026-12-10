"""SliderPage follows Klipper's value while open, without fighting the user."""

import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PyQt6 import QtWidgets

_LIB = Path(__file__).resolve().parents[2] / "BlocksScreen" / "lib"


def _load(monkeypatch, name: str, path: Path) -> types.ModuleType:
    """Load a real module by path; other conftests stub several of these."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


@pytest.fixture()
def page(qtbot, monkeypatch):
    """Open slider page for a fan at 40 %, with sends recorded."""
    for name in ("blocks_slider", "icon_button"):
        _load(monkeypatch, f"lib.utils.{name}", _LIB / "utils" / f"{name}.py")
    module = _load(
        monkeypatch,
        "_slider_sync_page",
        _LIB / "panels" / "widgets" / "Common" / "slider_selector_page.py",
    )
    top = QtWidgets.QWidget()
    qtbot.addWidget(top)
    widget = module.SliderPage(top)
    widget.sent = []
    widget.value_selected.connect(lambda _n, v: widget.sent.append(v))
    widget.set_name("Fan")
    widget.set_slider_position(40)
    yield widget


def test_follows_klipper_and_steps_from_live_value(page):
    page.follow("Other fan", 10)
    assert page.slider.value() == 40
    page.follow("Fan", 70)
    assert page.slider.value() == 70
    assert page.current_value_label.text() == "70 %"
    page.increase_button.pressed.emit()
    assert page.sent == [75]


def test_no_jump_while_dragging_or_before_klipper_applies(page):
    page.slider.setSliderDown(True)
    page.follow("Fan", 70)
    assert page.slider.value() == 40
    page.slider.setSliderDown(False)
    page.on_slider_value_change()
    page.follow("Fan", 70)
    assert page.slider.value() == 40, "a stale report during the hold must not win"
    page.follow("Fan", 40)
    page.follow("Fan", 55)
    assert page.slider.value() == 55, "the hold ends once Klipper reports the send"


def test_hold_times_out_to_klipper_value(page, qtbot):
    page._hold.setInterval(20)
    page.on_slider_value_change()
    page.follow("Fan", 30)
    assert page.slider.value() == 40
    qtbot.waitUntil(lambda: page.slider.value() == 30, timeout=1000)


def test_tune_page_reports_rounded_speed(qtbot, monkeypatch):
    for name in ("blocks_label", "blocks_button", "display_button", "icon_button"):
        _load(monkeypatch, f"lib.utils.{name}", _LIB / "utils" / f"{name}.py")
    printer = types.ModuleType("lib.printer")
    printer.Printer = MagicMock  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "lib.printer", printer)
    module = _load(
        monkeypatch,
        "_slider_sync_tune",
        _LIB / "panels" / "widgets" / "PrintTab" / "tunePage.py",
    )
    top = QtWidgets.QWidget()
    qtbot.addWidget(top)
    tune = module.TuneWidget(top)
    seen = []
    tune.live_value.connect(lambda n, v: seen.append((n, v)))
    tune.on_gcode_move_update("speed_factor", 0.8999999999999999)
    assert seen == [("Speed", 90)]


def test_queued_send_keeps_its_value_until_klipper_reports(page, qtbot):
    page._hold.setInterval(20)
    page.increase_button.pressed.emit()
    qtbot.wait(60)
    assert page.slider.value() == 45, "no report yet: the send is queued, no jump back"
    page.follow("Fan", 45)
    page.follow("Fan", 60)
    assert page.slider.value() == 60
