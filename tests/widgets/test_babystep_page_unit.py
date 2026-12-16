"""BabystepPage move buttons follow the ready-gated job state (babystepPage.py)."""

import pytest
from PyQt6 import QtWidgets

from BlocksScreen.lib.panels.widgets.PrintTab import babystepPage
from BlocksScreen.lib.panels.widgets.PrintTab.babystepPage import BabystepPage


class _IconButton(QtWidgets.QPushButton):
    """Conftest stubs IconButton as QPushButton, which lacks setPixmap."""

    def setPixmap(self, *_args) -> None:
        pass


@pytest.fixture
def page(qtbot, monkeypatch):
    monkeypatch.setattr(babystepPage, "IconButton", _IconButton)
    parent = QtWidgets.QWidget()
    qtbot.addWidget(parent)
    yield BabystepPage(parent)


def _enabled(page: BabystepPage) -> tuple[bool, bool]:
    return page.bbp_mvup.isEnabled(), page.bbp_mvdown.isEnabled()


def test_buttons_start_disabled(page) -> None:
    assert _enabled(page) == (False, False)


@pytest.mark.parametrize(
    ("current", "enabled"),
    [
        ("printing", True),
        ("paused", False),
        ("standby", False),
        ("complete", False),
        # Klippy left ready mid-job: the store blanks the job state
        ("", False),
    ],
)
def test_buttons_follow_job_state(page, current, enabled) -> None:
    page.on_job_state_changed("printing" if current != "printing" else "", current)
    assert _enabled(page) == (enabled, enabled)


def test_buttons_reenable_when_klippy_returns_mid_job(page) -> None:
    page.on_job_state_changed("", "printing")
    page.on_job_state_changed("printing", "")
    assert _enabled(page) == (False, False)
    page.on_job_state_changed("", "printing")
    assert _enabled(page) == (True, True)
