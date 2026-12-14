"""LedsPage shows the colour Klipper reports and restores it on ON."""

import importlib.util
import sys
import types
from pathlib import Path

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
    """LED page with two LEDs, the chamber light open, sends recorded."""
    for name in ("blocks_button", "blocks_slider", "icon_button"):
        _load(monkeypatch, f"lib.utils.{name}", _LIB / "utils" / f"{name}.py")
    module = _load(
        monkeypatch,
        "_leds_sync_page",
        _LIB / "panels" / "widgets" / "UtilitiesTab" / "ledsPage.py",
    )
    top = QtWidgets.QWidget()
    qtbot.addWidget(top)
    widget = module.LedsPage(top)
    widget.sent = []
    widget.run_gcode_signal.connect(widget.sent.append)
    widget.on_object_list(["led chamber", "neopixel strip", "fan"])
    widget.handle_led_button("chamber")
    yield widget


def test_shows_reported_brightness_and_state(page):
    page.on_object_updated("led", "chamber", {"color_data": [[0, 0, 0, 0.4]]})
    assert page.leds_w_slider.value() == 40
    assert page.leds_off_btn.isEnabled() and not page.leds_on_btn.isEnabled()
    page.on_object_updated("neopixel", "strip", {"color_data": [[1, 0, 0, 0]]})
    assert page.leds_w_slider.value() == 40, "another LED must not move this page"
    page.on_object_updated("led", "chamber", {"color_data": [[0, 0, 0, 0]]})
    assert page.leds_w_slider.value() == 0
    assert page.leds_on_btn.isEnabled() and not page.leds_off_btn.isEnabled()
    assert page.sent == []


def test_off_keeps_colour_for_on_and_slider_scales_it(page):
    page.on_object_updated("led", "chamber", {"color_data": [[0.2, 0, 0, 0.5]]})
    page.set_led_state(False)
    assert page.sent[-1].endswith(
        "RED=0.000000 GREEN=0.000000 BLUE=0.000000 WHITE=0.000000 SYNC=0 TRANSMIT=1"
    )
    page.on_object_updated("led", "chamber", {"color_data": [[0, 0, 0, 0]]})
    page.set_led_state(True)
    assert "RED=0.200000 GREEN=0.000000 BLUE=0.000000 WHITE=0.500000" in page.sent[-1]
    page.leds_w_slider.setValue(100)
    page.update_led_values()
    assert "RED=0.400000 GREEN=0.000000 BLUE=0.000000 WHITE=1.000000" in page.sent[-1]


def test_no_jump_while_dragging_and_state_survives_object_list(page):
    page.on_object_updated("led", "chamber", {"color_data": [[0, 0, 0, 0.3]]})
    page.leds_w_slider.setSliderDown(True)
    page.on_object_updated("led", "chamber", {"color_data": [[0, 0, 0, 0.9]]})
    assert page.leds_w_slider.value() == 30
    page.leds_w_slider.setSliderDown(False)
    page.on_object_list(["led chamber"])
    assert page.leds["chamber"].brightness == 90


def test_never_lit_led_turns_on_full_and_bad_reports_are_ignored(page):
    page.on_object_updated("led", "unknown", {"color_data": [[1, 1, 1, 1]]})
    page.on_object_updated("led", "chamber", {"value": 1})
    assert page.leds["chamber"].brightness == 0 and "unknown" not in page.leds
    page.set_led_state(True)
    assert "RED=1.000000 GREEN=1.000000 BLUE=1.000000 WHITE=1.000000" in page.sent[-1]


def test_dimming_keeps_the_colour_ratio(page):
    page.on_object_updated("led", "chamber", {"color_data": [[0.3, 0, 0, 0.7]]})
    page.leds_w_slider.setValue(1)
    page.update_led_values()
    red, white = (
        float(page.sent[-1].split(f"{c}=")[1].split()[0]) for c in ("RED", "WHITE")
    )
    page.on_object_updated("led", "chamber", {"color_data": [[red, 0, 0, white]]})
    page.leds_w_slider.setValue(100)
    page.update_led_values()
    red = float(page.sent[-1].split("RED=")[1].split()[0])
    assert abs(red - 0.3 / 0.7) < 1e-3, "rounding at 1 % must not shift the hue"
    assert "WHITE=1.000000" in page.sent[-1]
