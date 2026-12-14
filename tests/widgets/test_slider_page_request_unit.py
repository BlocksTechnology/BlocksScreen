"""on_slidePage_request must set the slider's range before its position.

Otherwise the position is clamped to the previous control's range (e.g. Fan 0-100
after Speed 10-300). Uses the real SliderPage with the tabs' unbound method on a
minimal ``self``, since a full PrintTab/ControlTab pulls in heavy UI deps.
"""

import sys
import types
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

# fresh stubs, not setdefault: patching an already-imported real configfile leaks
for _name in ("configfile", "lib.files", "lib.printer"):
    sys.modules[_name] = types.ModuleType(_name)
sys.modules["configfile"].BlocksScreenConfig = MagicMock
sys.modules["configfile"].get_configparser = MagicMock(return_value=MagicMock())
sys.modules["lib.files"].Files = MagicMock
sys.modules["lib.printer"].Printer = MagicMock

# SliderPage needs the real IconButton (has setPixmap); undo the
# QPushButton stand-in the widgets conftest installs for other tests.
sys.modules.pop("lib.utils.icon_button", None)

# tests/panels/conftest.py stubs these for the whole session; evict them so
# the real classes and controlTab's real Ui import resolve here.
sys.modules.pop("lib.panels.printTab", None)
sys.modules.pop("lib.panels.controlTab", None)
sys.modules.pop("lib.ui", None)
for _stubbed in [_m for _m in sys.modules if _m.startswith("lib.panels.widgets")]:
    sys.modules.pop(_stubbed, None)

from lib.panels.controlTab import ControlTab  # noqa: E402
from lib.panels.printTab import PrintTab  # noqa: E402
from lib.panels.widgets.Common.slider_selector_page import SliderPage  # noqa: E402


@pytest.fixture
def slider_stub(qtbot):
    slider_page = SliderPage(None)
    qtbot.addWidget(slider_page)
    return SimpleNamespace(
        sliderPage=slider_page,
        indexOf=lambda widget: 0,
        change_page=lambda index: None,
    )


class TestOnSlidePageRequestRangeOrdering:
    @pytest.mark.parametrize("tab_class", [PrintTab, ControlTab])
    def test_position_not_clamped_by_stale_range(self, slider_stub, tab_class):
        # Fan slider opened first: range 0-100.
        tab_class.on_slidePage_request(slider_stub, "Fan", 100, lambda v: None, 0, 100)
        # Speed slider opened next: range 10-300, value 150, outside the old
        # 0-100 range.
        tab_class.on_slidePage_request(
            slider_stub, "Speed", 150, lambda v: None, 10, 300
        )
        assert slider_stub.sliderPage.slider.value() == 150
