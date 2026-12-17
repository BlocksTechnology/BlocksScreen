import json
import subprocess
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from updater.models import (
    APT_COOLING_DOWN,
    CLOCK_UNSYNCED,
    DISK_FULL,
    PRINTER_BUSY,
    ComponentStatus,
)

_UP_MOD = "BlocksScreen.lib.panels.widgets.MainWindow.updatePage"


@pytest.fixture
def page(qapp):
    """UpdatePage instance with all heavy UI deps mocked."""
    patches = [
        patch(
            "BlocksScreen.lib.panels.widgets.MainWindow.updatePage.LoadingOverlayWidget"
        ),
        patch(
            "BlocksScreen.lib.panels.widgets.MainWindow.updatePage.BlocksCustomButton"
        ),
        patch("BlocksScreen.lib.panels.widgets.MainWindow.updatePage.IconButton"),
    ]
    for p in patches:
        p.start()

    from BlocksScreen.lib.panels.widgets.MainWindow.updatePage import UpdatePage

    def _mock_setup(self):
        for attr in (
            "reload_btn",
            "update_all_btn",
            "reboot_btn",
            "update_back_btn",
            "_loadwidget",
            "_scroll_area",
            "_cards_layout",
            "_elapsed_time_label",
            "_progress_label",
            "_cancel_btn",
        ):
            setattr(self, attr, MagicMock())
        # build_cards() uses `while self._cards_layout.count():` to clear;
        # default MagicMock() is truthy, so force 0 to avoid infinite loop.
        self._cards_layout.count.return_value = 0
        self._font_family = "Arial"
        self._chevron_right = MagicMock()
        self._chevron_down = MagicMock()

    setup_patch = patch.object(UpdatePage, "_setup_ui", _mock_setup)
    setup_patch.start()
    from BlocksScreen.lib.printer import Printer

    printer = Printer(None, MagicMock())
    printer._set_klippy_ready(True)
    pg = UpdatePage(printer)
    printer.job_state_changed.connect(pg.on_job_state_changed)
    setup_patch.stop()
    pg._statuses = {}
    from PyQt6.QtWidgets import QFrame, QWidget

    pg._make_summary_row = MagicMock(return_value=QFrame())
    pg._make_details_widget = MagicMock(return_value=QWidget())

    yield pg

    for p in patches:
        p.stop()


def _make_payload(**overrides):
    defaults = dict(
        name="klipper",
        kind="git",
        commits_behind=0,
        current_hash="abc12345",
        current_version="v0.1.0",
        remote_version="v0.1.0",
        remote_url="",
        packages_upgradable=0,
        error=None,
        has_local_changes=False,
    )
    defaults.update(overrides)
    return json.dumps({"klipper": defaults})


def _make_status(**overrides: Any) -> ComponentStatus:
    defaults: dict[str, Any] = dict(
        name="klipper",
        kind="git",
        commits_behind=0,
        current_hash="abc12345",
        current_version="v0.1.0",
        remote_version="v0.1.1",
        remote_url="",
        packages_upgradable=0,
        error=None,
        has_local_changes=False,
    )
    defaults.update(overrides)
    return ComponentStatus(**defaults)


_NET_ERR = "fatal: unable to access 'https://github.com/x/': Could not resolve host: github.com"


_REFUSED = "refusing a release that crashed on this printer, waiting for a fix"


class TestNeedsUpdate:
    def test_commits_behind(self, page):
        assert page._needs_update(_make_status(commits_behind=1)) is True

    def test_packages_upgradable(self, page):
        assert page._needs_update(_make_status(packages_upgradable=5)) is True

    def test_errored_git_is_updatable(self, page):
        # An errored git repo (e.g. a corrupt repo) is updatable: pressing
        # the one Update button heals it via the update flow.
        assert page._needs_update(_make_status(error="boom")) is True

    def test_unreachable_git_not_updatable(self, page):
        # Offline is not an update: the daemon refuses the press as a network error.
        assert page._needs_update(_make_status(error=_NET_ERR)) is False

    def test_clock_error_stays_updatable(self, page):
        s = _make_status(error=f"{CLOCK_UNSYNCED}: {_NET_ERR}")
        assert page._needs_update(s) is True

    def test_errored_apt_not_updatable(self, page):
        s = _make_status(kind="apt", error="boom")
        assert page._needs_update(s) is False

    def test_has_local_changes(self, page):
        assert page._needs_update(_make_status(has_local_changes=True)) is True

    def test_up_to_date(self, page):
        assert page._needs_update(_make_status()) is False

    def test_apt_check_failed_not_updatable(self, page):
        # packages_upgradable == -1 means the apt status check failed; it must
        # not show as an available update (mirrors the daemon dirty-set's > 0).
        s = _make_status(kind="apt", packages_upgradable=-1)
        assert page._needs_update(s) is False


class TestVersionString:
    def test_git_current_and_remote(self, page):
        s = _make_status(current_version="v0.1.0", remote_version="v0.1.1")
        assert page._version_string(s) == "v0.1.0 → v0.1.1"

    def test_git_falls_back_to_hash_when_no_current_version(self, page):
        s = _make_status(
            current_version="", current_hash="deadbeef", remote_version="v0.1.1"
        )
        assert page._version_string(s) == "deadbeef → v0.1.1"

    def test_git_falls_back_to_unknown_when_no_remote(self, page):
        s = _make_status(current_version="v0.1.0", remote_version="")
        assert page._version_string(s) == "v0.1.0 → unknown"

    def test_same_tag_commits_ahead_stay_distinguishable(self, page):
        s = _make_status(
            current_version="v1.0.0-12-gabc1234", remote_version="v1.0.0-15-gdef5678"
        )
        assert page._version_string(s) == "v1.0.0+12 → v1.0.0+15"

    def test_system_returns_updates_available(self, page):
        s = _make_status(kind="system", packages_upgradable=12)
        assert page._version_string(s) == "updates available"

    @pytest.mark.parametrize(
        ("error", "label"),
        [
            (f"{CLOCK_UNSYNCED}: fatal", "clock not synchronized"),
            ("fatal", "status error"),
            (_NET_ERR, "server unreachable"),
        ],
    )
    def test_error_label(self, page, error, label):
        assert page._version_string(_make_status(error=error)) == label


class TestBuildCards:
    def test_no_statuses_shows_no_information_label(self, page):
        page._statuses = {}
        page.build_cards()
        page._cards_layout.addWidget.assert_called_once()
        args = page._cards_layout.addWidget.call_args[0]
        from PyQt6.QtWidgets import QLabel

        assert isinstance(args[0], QLabel)
        assert "no update information" in args[0].text().lower()

    def test_all_clean_shows_up_to_date_label(self, page):
        page._statuses = {"klipper": _make_status(), "moonraker": _make_status()}
        page.build_cards()
        page._cards_layout.addWidget.assert_called_once()
        args = page._cards_layout.addWidget.call_args[0]
        from PyQt6.QtWidgets import QLabel

        assert isinstance(args[0], QLabel)
        assert "up to date" in args[0].text().lower()

    def test_reboot_needed_waits_for_print_end_and_fires_once(self, page):
        fired = []
        page.reboot_needed.connect(lambda: fired.append(1))
        page._statuses = {
            "system": _make_status(name="system", kind="apt", reboot_required=True)
        }
        page._printer._print_stats_object_updated({"state": "printing"})
        page._announce_reboot()
        assert fired == []
        page._printer._print_stats_object_updated({"state": "complete"})
        page._printer._print_stats_object_updated({"state": "standby"})
        page._announce_reboot()
        assert fired == [1]

    # Klippy halted: nothing prints, so the reboot notice must not wait for a ready Klipper.
    def test_reboot_needed_fires_while_klippy_halted(self, page):
        fired = []
        page.reboot_needed.connect(lambda: fired.append(1))
        page._statuses = {
            "system": _make_status(name="system", kind="apt", reboot_required=True)
        }
        page._printer._print_stats_object_updated({"state": "printing"})
        page._printer.on_klippy_status("error")
        assert fired == [1]

    def test_pending_reboot_replaces_up_to_date(self, page):
        page._statuses = {
            "klipper": _make_status(),
            "system": _make_status(name="system", kind="apt", reboot_required=True),
        }
        page.build_cards()
        label = page._cards_layout.addWidget.call_args[0][0]
        assert label.text() == "Reboot the printer to finish the update"
        page.reboot_btn.show.assert_called_once()

    def test_pending_reboot_shown_alongside_updates(self, page):
        page._statuses = {
            "klipper": _make_status(commits_behind=3),
            "system": _make_status(name="system", kind="apt", reboot_required=True),
        }
        page.build_cards()
        page.update_all_btn.setVisible.assert_called_with(True)
        page.reboot_btn.show.assert_called_once()
        texts = [
            c.args[0].text()
            for c in page._cards_layout.addWidget.call_args_list
            if hasattr(c.args[0], "text")
        ]
        assert "Reboot the printer to finish the update" in texts

    def test_pending_reboot_shown_when_a_check_fails(self, page):
        page._statuses = {
            "klipper": _make_status(error=_NET_ERR),
            "system": _make_status(name="system", kind="apt", reboot_required=True),
        }
        page.build_cards()
        page.reboot_btn.show.assert_called_once()
        texts = [
            c.args[0].text()
            for c in page._cards_layout.addWidget.call_args_list
            if hasattr(c.args[0], "text")
        ]
        assert texts[0].endswith("\nReboot the printer to finish the update")

    @pytest.mark.parametrize(
        ("other", "text"),
        [
            (
                _make_status(error=_NET_ERR),
                "Update server unreachable\nCheck the network and tap refresh",
            ),
            (
                _make_status(kind="apt", error="apt status check failed"),
                "Could not check 2 components for updates\nTap refresh to try again",
            ),
        ],
    )
    def test_offline_rows_explain_instead_of_offering_update(self, page, other, text):
        page._statuses = {"klipper": _make_status(error=_NET_ERR), "other": other}
        page.build_cards()
        page.update_all_btn.setVisible.assert_called_with(False)
        assert page._cards_layout.addWidget.call_args[0][0].text() == text

    def test_no_statuses_hides_update_all_btn(self, page):
        page._statuses = {}
        page.build_cards()
        page.update_all_btn.setVisible.assert_called_with(False)

    def test_updatable_component_shows_update_all_btn(self, page):

        page._statuses = {"klipper": _make_status(commits_behind=3)}
        page.build_cards()
        page.update_all_btn.setVisible.assert_called_with(True)

    def test_card_added_per_updatable_component(self, page):
        from PyQt6.QtWidgets import QFrame

        page._statuses = {
            "klipper": _make_status(commits_behind=3),
            "moonraker": _make_status(commits_behind=1),
            "firmware": _make_status(),
        }
        page.build_cards()
        calls = [
            c
            for c in page._cards_layout.addWidget.call_args_list
            if isinstance(c[0][0], QFrame)
        ]
        assert len(calls) == 1

    def test_error_component_gets_card(self, page):
        from PyQt6.QtWidgets import QFrame

        page._statuses = {"klipper": _make_status(error="git error")}
        page.build_cards()
        calls = [
            c
            for c in page._cards_layout.addWidget.call_args_list
            if isinstance(c[0][0], QFrame)
        ]
        assert len(calls) == 1


class TestShowLoading:
    def test_loading_true_shows_loadwidget(self, page):
        page.show_loading(True)
        page._loadwidget.setVisible.assert_called_with(True)

    def test_loading_true_hides_scroll_area(self, page):
        page.show_loading(True)
        page._scroll_area.setVisible.assert_called_with(False)

    def test_loading_true_hides_update_all_btn(self, page):
        page.show_loading(True)
        page.update_all_btn.setVisible.assert_called_with(False)

    def test_loading_false_hides_loadwidget(self, page):
        page.show_loading(False)
        page._loadwidget.setVisible.assert_called_with(False)

    def test_loading_false_shows_scroll_area(self, page):
        page.show_loading(False)
        page._scroll_area.setVisible.assert_called_with(True)

    def test_loading_false_shows_btn_only_when_updates_avail(self, page):
        page._update_avail = True
        page.show_loading(False)
        page.update_all_btn.setVisible.assert_called_with(True)

    def test_loading_false_hides_btn_when_no_updates(self, page):
        page._update_avail = False
        page.show_loading(False)
        page.update_all_btn.setVisible.assert_called_with(False)


class TestHandleStatusReady:
    def test_updates_statuses_dict(self, page):
        page.build_cards = MagicMock()
        page.handle_status_ready(_make_payload(commits_behind=3))
        assert page._statuses["klipper"].commits_behind == 3

    def test_calls_build_cards(self, page):
        page.build_cards = MagicMock()
        page.handle_status_ready(_make_payload())
        page.build_cards.assert_called_once()

    def test_emits_update_available_true_when_commits_behind(self, page, qtbot):
        page.build_cards = MagicMock()
        with qtbot.waitSignal(page.update_available, timeout=200) as blocker:
            page.handle_status_ready(_make_payload(commits_behind=1))
        assert blocker.args == [True]

    def test_emits_update_available_false_when_up_to_date(self, page, qtbot):
        page.build_cards = MagicMock()
        with qtbot.waitSignal(page.update_available, timeout=200) as blocker:
            page.handle_status_ready(_make_payload())
        assert blocker.args == [False]

    def test_update_all_btn_show_when_updates_available(self, page):
        page.build_cards = MagicMock()
        page.handle_status_ready(_make_payload(commits_behind=1))
        page.update_all_btn.setVisible.assert_called_with(True)

    def test_update_all_btn_hidden_when_up_to_date(self, page):
        page.build_cards = MagicMock()
        page.handle_status_ready(_make_payload())
        page.update_all_btn.setVisible.assert_called_with(False)

    def test_emits_call_load_panel_false_after_update(self, page, qtbot):
        page.build_cards = MagicMock()
        page._post_update_status_pending = True
        with qtbot.waitSignal(page.call_load_panel, timeout=200) as blocker:
            page.handle_status_ready(_make_payload())
        assert blocker.args == [False, "", False]
        assert page._post_update_status_pending is False

    def test_does_not_emit_call_load_panel_on_normal_refresh(self, page, qtbot):
        page.build_cards = MagicMock()
        page._post_update_status_pending = False
        with qtbot.assertNotEmitted(page.call_load_panel):
            page.handle_status_ready(_make_payload())


class TestHandleBusyChanged:
    def test_true_shows_loading(self, page):
        page.show_loading = MagicMock()
        page.handle_busy_changed(True)
        page.show_loading.assert_called_once_with(True)

    def test_false_hides_loading(self, page):
        page.show_loading = MagicMock()
        page.handle_busy_changed(False)
        page.show_loading.assert_called_once_with(False)

    def test_false_emits_request_status(self, page, qtbot):
        page.show_loading = MagicMock()
        with qtbot.waitSignal(page.request_status, timeout=700):
            page.handle_busy_changed(False)

    def test_true_does_not_emit_request_status(self, page, qtbot):
        page.show_loading = MagicMock()
        with qtbot.assertNotEmitted(page.request_status):
            page.handle_busy_changed(True)

    def test_false_does_not_emit_call_load_panel_when_no_overlay(self, page, qtbot):
        page.show_loading = MagicMock()
        page._overlay_shown = False
        with qtbot.assertNotEmitted(page.call_load_panel, wait=200):
            page.handle_busy_changed(False)

    def test_false_holds_overlay_until_status_ready(self, page, qtbot):
        page.show_loading = MagicMock()
        page._overlay_shown = True
        with qtbot.assertNotEmitted(page.call_load_panel, wait=200):
            page.handle_busy_changed(False)
        assert page._overlay_shown is True
        with qtbot.waitSignal(page.call_load_panel, timeout=200) as blocker:
            page.handle_status_ready(_make_payload())
        assert blocker.args == [False, "", False]
        assert page._overlay_shown is False

    def test_stale_overlay_fallback_dismisses(self, page, qtbot):
        page._overlay_shown = True
        page._busy = False
        with qtbot.waitSignal(page.call_load_panel, timeout=200):
            page._dismiss_stale_overlay()
        assert page._overlay_shown is False

    def test_true_starts_elapsed_timer(self, page):
        page.show_loading = MagicMock()
        page.handle_busy_changed(True)
        assert page._elapsed_timer.isActive()
        assert page._elapsed_time_seconds == 0

    def test_true_shows_elapsed_time_label_and_cancel_btn(self, page):
        page.show_loading = MagicMock()
        page.handle_busy_changed(True)
        page._elapsed_time_label.show.assert_called_once()
        page._cancel_btn.setVisible.assert_called_once_with(True)

    def test_false_stops_elapsed_timer(self, page):
        page.show_loading = MagicMock()
        page.handle_busy_changed(True)
        page.handle_busy_changed(False)
        assert not page._elapsed_timer.isActive()

    def test_false_hides_elapsed_time_label_and_cancel_btn(self, page):
        page.show_loading = MagicMock()
        page.handle_busy_changed(True)
        page._elapsed_time_label.reset_mock()
        page._cancel_btn.reset_mock()
        page.handle_busy_changed(False)
        page._elapsed_time_label.hide.assert_called_once()
        page._cancel_btn.hide.assert_called_once()

    def test_true_starts_busy_timeout_timer(self, page):
        page.show_loading = MagicMock()
        page.handle_busy_changed(True)
        assert page._busy_timeout_timer.isActive()

    def test_false_stops_busy_timeout_timer(self, page):
        page.show_loading = MagicMock()
        page.handle_busy_changed(True)
        page.handle_busy_changed(False)
        assert not page._busy_timeout_timer.isActive()

    def test_busy_timeout_explains_dropped_overlay(self, page):
        page.show_loading = MagicMock()
        page._show_toast = MagicMock()
        page.handle_busy_changed(True)
        page._on_busy_timeout()
        assert page._busy is False
        page._show_toast.assert_called_once()


class TestUpdateAllClicked:
    def test_emits_request_update_with_empty_string(self, page, qtbot):
        # on_update_all_clicked shows a confirm dialog; _do_update fires the signal
        with qtbot.waitSignal(page.request_update, timeout=200) as blocker:
            page._do_update()
        assert blocker.args == [""]

    # Reported bug: an E-stop mid-print left "paused" and a heater target, blocking Update.
    @pytest.mark.parametrize("klippy", ["shutdown", "error"])
    def test_allowed_after_halt_with_stale_job_and_heater(self, page, klippy):
        page._printer._extruder_object_updated({"target": 210.0})
        page._printer._print_stats_object_updated({"state": "printing"})
        page._printer.on_klippy_status(klippy)
        page._printer._print_stats_object_updated({"state": "paused"})
        page._printer._extruder_object_updated({"target": 210.0})
        page._show_toast = MagicMock()
        page._show_update_confirm = MagicMock()
        page.on_update_all_clicked()
        page._show_toast.assert_not_called()
        page._show_update_confirm.assert_called_once()

    def test_refused_while_printing(self, page):
        page._printer._print_stats_object_updated({"state": "paused"})
        page._show_toast = MagicMock()
        page._show_update_confirm = MagicMock()
        page.on_update_all_clicked()
        page._show_update_confirm.assert_not_called()
        assert "during a print" in page._show_toast.call_args[0][0]


class TestCancelButton:
    def test_cancel_btn_emits_request_cancel(self, page, qtbot):
        with qtbot.waitSignal(page.request_cancel, timeout=200):
            page._on_cancel_clicked()

    def test_cancel_btn_visible_only_when_busy(self, page):
        page.show_loading = MagicMock()
        page.handle_busy_changed(True)
        page._cancel_btn.setVisible.assert_called_with(True)
        page._cancel_btn.reset_mock()
        page.handle_busy_changed(False)
        page._cancel_btn.hide.assert_called()


class TestElapsedTimeCounter:
    def test_update_elapsed_time_increments_seconds(self, page):
        page._elapsed_time_seconds = 0
        page._update_elapsed_time()
        assert page._elapsed_time_seconds == 1

    def test_update_elapsed_time_formats_display(self, page):
        page._elapsed_time_seconds = (
            124  # Will be incremented to 125 (2 minutes, 5 seconds)
        )
        page._update_elapsed_time()
        page._elapsed_time_label.setText.assert_called_with("02:05")

    def test_elapsed_timer_starts_on_busy(self, page):
        page.show_loading = MagicMock()
        page.handle_busy_changed(True)
        assert page._elapsed_timer.isActive()

    def test_elapsed_timer_stops_on_not_busy(self, page):
        page.show_loading = MagicMock()
        page.handle_busy_changed(True)
        page.handle_busy_changed(False)
        assert not page._elapsed_timer.isActive()

    def test_elapsed_time_resets_on_new_update(self, page):
        page.show_loading = MagicMock()
        page.handle_busy_changed(True)
        page._elapsed_time_seconds = 100
        page.handle_busy_changed(False)
        page.handle_busy_changed(True)
        assert page._elapsed_time_seconds == 0


class TestHandleStepComplete:
    def test_emits_call_load_panel_with_step_message(self, page, qtbot):
        with qtbot.waitSignal(page.call_load_panel, timeout=200) as blocker:
            page.handle_step_complete("klipper", 1, 4)
        assert blocker.args == [True, "klipper: fetching", False]
        page._progress_label.setText.assert_called_with("Step 1/4")

    def test_unknown_steps_falls_back_to_working(self, page, qtbot):
        with qtbot.waitSignal(page.call_load_panel, timeout=200) as blocker:
            page.handle_step_complete("moonraker", 99, 4)
        assert blocker.args == [True, "moonraker: working", False]
        page._progress_label.setText.assert_called_with("Step 99/4")


class TestDaemonUnavailable:
    def test_daemon_unavailable_shows_toast(self, page, qtbot):
        page.show_loading = MagicMock()
        page._show_toast = MagicMock()
        page.handle_daemon_unavailable()
        page._show_toast.assert_called_once()
        args = page._show_toast.call_args[0]
        assert "not responding" in args[0].lower()
        assert "retrying" in args[0].lower()

    def test_daemon_unavailable_disables_update_btn(self, page):
        page.show_loading = MagicMock()
        page._show_toast = MagicMock()
        page.handle_daemon_unavailable()
        page.update_all_btn.setEnabled.assert_called_with(False)

    def test_daemon_unavailable_hides_loading(self, page):
        page.show_loading = MagicMock()
        page._show_toast = MagicMock()
        page.handle_daemon_unavailable()
        page.show_loading.assert_called_once_with(False)

    def test_daemon_unavailable_sets_busy_false(self, page):
        page.show_loading = MagicMock()
        page._show_toast = MagicMock()
        page._busy = True
        page.handle_daemon_unavailable()
        assert page._busy is False

    def test_later_idle_signal_restores_page(self, page):
        page.show_loading = MagicMock()
        page._show_toast = MagicMock()
        page._request_status_debounced = MagicMock()
        page.handle_daemon_unavailable()
        page.handle_busy_changed(False)
        page.update_all_btn.setEnabled.assert_called_with(True)
        page._request_status_debounced.assert_called_once()


class TestProgressLabelDisplay:
    def test_progress_label_shown_when_busy(self, page):
        page.show_loading = MagicMock()
        page.handle_busy_changed(True)
        page._progress_label.show.assert_called_once()

    def test_progress_label_hidden_when_not_busy(self, page):
        page.show_loading = MagicMock()
        page.handle_busy_changed(True)
        page._progress_label.reset_mock()
        page.handle_busy_changed(False)
        page._progress_label.hide.assert_called_once()

    def test_progress_label_cleared_at_start(self, page):
        page.show_loading = MagicMock()
        page.handle_busy_changed(True)
        page._progress_label.setText.assert_called_with("")


class TestErrorMessageActionability:
    @pytest.mark.parametrize(
        ("reason", "text"),
        [
            ("network error during pre-flight fetch", "klipper: no connection"),
            (
                "fatal: unable to access 'https://x/': timed out",
                "klipper: no connection",
            ),
            (CLOCK_UNSYNCED, "The printer clock is not set."),
            ("cancelled", "klipper update cancelled."),
            ("prev_hash empty", "contact support@blockstec.com."),
            (_REFUSED, "Waiting for a fixed release."),
        ],
    )
    def test_reason_maps_to_plain_text(self, page, reason, text):
        page._show_toast = MagicMock()
        page.handle_error_occurred("klipper", reason)
        msg = page._show_toast.call_args[0][0]
        assert text in msg and (reason in text or reason not in msg)

    @pytest.mark.parametrize(
        ("reason", "level"),
        [("cancelled", "warning"), (_REFUSED, "warning"), ("prev_hash empty", "error")],
    )
    def test_reason_sets_the_toast_level(self, page, reason, level):
        page._show_toast = MagicMock()
        page.handle_error_occurred("klipper", reason)
        assert page._show_toast.call_args.kwargs["level"] == level


class TestPrinterBusyRefusal:
    def test_busy_reason_gets_its_own_message(self, page):
        page._show_toast = MagicMock()
        page.handle_error_occurred("updater", PRINTER_BUSY)
        msg = page._show_toast.call_args[0][0]
        assert "print" in msg.lower() and "updater" not in msg.lower()


class TestAptCooldownRefusal:
    @pytest.mark.parametrize(
        ("reason", "tail"),
        [
            (f"{APT_COOLING_DOWN}: 12 min", "Try again in 12 min."),
            (APT_COOLING_DOWN, "Try again later."),
        ],
        ids=["minutes", "bare"],
    )
    def test_cooldown_says_when_to_retry(self, page, reason, tail):
        page._show_toast = MagicMock()
        page.handle_error_occurred("system", reason)
        msg = page._show_toast.call_args[0][0]
        assert msg == f"System updates paused after a failure. {tail}"


class TestBadStatusPayload:
    def test_bad_payload_keeps_statuses_and_toasts(self, page):
        page._statuses = {"klipper": ComponentStatus(name="klipper")}
        page._show_toast = MagicMock()
        page.handle_status_ready("{not json")
        assert "klipper" in page._statuses
        page._show_toast.assert_called_once()


class TestRebootButton:
    def test_reboot_waits_for_the_print_to_end(self, page):
        page._printer._print_stats_object_updated({"state": "printing"})
        page._show_toast = MagicMock()
        page._show_confirm = MagicMock()
        page._on_reboot_clicked()
        page._show_confirm.assert_not_called()
        assert "during a print" in page._show_toast.call_args[0][0]

    @pytest.mark.parametrize(("target", "blocked"), [(200.0, True), (40.0, False)])
    def test_heater_target_blocks_with_heater_on_toast(self, page, target, blocked):
        page._printer._extruder_object_updated({"target": target})
        page._show_toast = MagicMock()
        page._show_confirm = MagicMock()
        page._on_reboot_clicked()
        assert page._show_confirm.called is not blocked
        if blocked:
            assert "heater is on" in page._show_toast.call_args[0][0]

    def test_confirmed_reboot_emits_request(self, page, qtbot):
        with patch(
            "BlocksScreen.lib.panels.widgets.MainWindow.updatePage.BasePopup"
        ) as popup_cls:
            page._on_reboot_clicked()
        on_accept = popup_cls.return_value.accepted.connect.call_args[0][0]
        with qtbot.waitSignal(page.request_reboot, timeout=200):
            on_accept()


class TestToastLevels:
    @pytest.mark.parametrize(
        ("restored", "background"), [(True, "#ffb300"), (False, "#d32f2f")]
    )
    def test_rollback_is_a_warning_and_failed_restore_an_error(
        self, page, restored, background
    ):
        page._toast, page._toast_timer = MagicMock(), MagicMock()
        page.handle_rollback_done("BlocksScreen", restored)
        assert f"background: {background}" in page._toast.setStyleSheet.call_args[0][0]


class TestConfirmPopupCleanup:
    def test_second_confirm_deletes_previous_popup(self, page):
        with patch(
            "BlocksScreen.lib.panels.widgets.MainWindow.updatePage.BasePopup"
        ) as popup_cls:
            first = MagicMock()
            second = MagicMock()
            popup_cls.side_effect = [first, second]
            page._show_update_confirm()
            page._show_update_confirm()
        first.deleteLater.assert_called_once()
        second.deleteLater.assert_not_called()


class TestCommittedCancel:
    def test_committed_hides_cancel_and_false_restores_it(self, page):
        page.show_loading = MagicMock()
        page.handle_busy_changed(True)
        page._cancel_btn.reset_mock()
        page.handle_committed_changed(True)
        page._cancel_btn.hide.assert_called_once()
        page.handle_committed_changed(False)
        page._cancel_btn.show.assert_called_once()

    def test_busy_while_committed_keeps_cancel_hidden(self, page):
        page.show_loading = MagicMock()
        page.handle_committed_changed(True)
        page.handle_busy_changed(True)
        page._cancel_btn.setVisible.assert_called_with(False)

    def test_committed_false_keeps_cancel_hidden_while_provisioning(self, page):
        page.show_loading = MagicMock()
        page.handle_busy_changed(True)
        page.handle_provisioning_changed(True)
        page._cancel_btn.reset_mock()
        page.handle_committed_changed(False)
        page._cancel_btn.show.assert_not_called()


class TestBootProvisioning:
    def test_declared_provisioning_shows_installing_message(self, page, qtbot):
        page.show_loading = MagicMock()
        page.handle_provisioning_changed(True)
        with qtbot.waitSignal(page.call_load_panel, timeout=200) as blocker:
            page.handle_busy_changed(True)
        assert blocker.args == [True, "Installing a required component...", False]

    def test_provisioning_after_busy_still_shows_message(self, page, qtbot):
        page.show_loading = MagicMock()
        page.handle_busy_changed(True)
        with qtbot.waitSignal(page.call_load_panel, timeout=200) as blocker:
            page.handle_provisioning_changed(True)
        assert blocker.args == [True, "Installing a required component...", False]

    def test_undeclared_busy_shows_update_overlay(self, page, qtbot):
        page.show_loading = MagicMock()
        with qtbot.waitSignal(page.call_load_panel, timeout=200) as blocker:
            page.handle_busy_changed(True)
        assert blocker.args == [True, "Updating...", False]
        assert page._provisioning is False

    def test_busy_with_own_overlay_keeps_its_message(self, page, qtbot):
        page.show_loading = MagicMock()
        page._overlay_shown = True
        with qtbot.assertNotEmitted(page.call_load_panel, wait=200):
            page.handle_busy_changed(True)

    def test_provision_end_while_busy_shows_finishing(self, page, qtbot):
        page.show_loading = MagicMock()
        page.handle_provisioning_changed(True)
        page.handle_busy_changed(True)
        with qtbot.waitSignal(page.call_load_panel, timeout=200) as blocker:
            page.handle_provisioning_changed(False)
        assert blocker.args == [
            True,
            "Finishing the update...\nThis can take a few minutes. Keep the printer on.",
            False,
        ]

    def test_provision_end_while_idle_emits_nothing(self, page, qtbot):
        page.show_loading = MagicMock()
        with qtbot.assertNotEmitted(page.call_load_panel, wait=200):
            page.handle_provisioning_changed(False)

    def test_daemon_restarting_keeps_overlay_and_hides_cancel(self, page, qtbot):
        page.show_loading = MagicMock()
        page.handle_busy_changed(True)
        page._cancel_btn.reset_mock()
        with qtbot.waitSignal(page.call_load_panel, timeout=200) as blocker:
            page.handle_daemon_restarting()
        assert blocker.args == [
            True,
            "Finishing the update...\nThis can take a few minutes. Keep the printer on.",
            False,
        ]
        assert page._overlay_shown is True
        page._cancel_btn.hide.assert_called_once()

    def test_provision_steps_name_the_component(self, page, qtbot):
        page.show_loading = MagicMock()
        page.handle_provisioning_changed(True)
        page.handle_busy_changed(True)
        with qtbot.waitSignal(page.call_load_panel, timeout=200) as blocker:
            page.handle_step_complete("Spoolman", 1, 4)
        assert blocker.args == [True, "Installing Spoolman: cloning", False]

    def test_user_update_keeps_update_labels(self, page, qtbot):
        page.show_loading = MagicMock()
        page._overlay_shown = True
        page.handle_busy_changed(True)
        with qtbot.waitSignal(page.call_load_panel, timeout=200) as blocker:
            page.handle_step_complete("klipper", 1, 4)
        assert blocker.args == [True, "klipper: fetching", False]

    def test_provisioning_clears_when_busy_ends(self, page):
        page.show_loading = MagicMock()
        page.handle_provisioning_changed(True)
        page.handle_busy_changed(True)
        page.handle_busy_changed(False)
        assert page._provisioning is False


class TestRecoverLabel:
    def test_recover_started_before_busy_labels_overlay(self, page, qtbot):
        page.show_loading = MagicMock()
        page.handle_recover_started("klipper")
        with qtbot.waitSignal(page.call_load_panel, timeout=200) as blocker:
            page.handle_busy_changed(True)
        assert blocker.args == [True, "Repairing klipper...", False]

    def test_recover_started_after_busy_relabels_overlay(self, page, qtbot):
        page.show_loading = MagicMock()
        page.handle_busy_changed(True)
        with qtbot.waitSignal(page.call_load_panel, timeout=200) as blocker:
            page.handle_recover_started("klipper")
        assert blocker.args == [True, "Repairing klipper...", False]

    def test_busy_end_resets_label_for_next_update(self, page, qtbot):
        page.show_loading = MagicMock()
        page.handle_recover_started("klipper")
        page.handle_busy_changed(True)
        page.handle_busy_changed(False)
        page._overlay_shown = False
        with qtbot.waitSignal(page.call_load_panel, timeout=200) as blocker:
            page.handle_busy_changed(True)
        assert blocker.args == [True, "Updating...", False]


class TestRestartPending:
    def test_ui_restart_step_holds_overlay(self, page):
        page.handle_step_complete("BlocksScreen", 4, 4)
        assert page._restart_pending is True

    def test_later_step_does_not_clear_the_latch(self, page):
        page.handle_step_complete("BlocksScreen", 4, 4)
        page.handle_step_complete("updater", 2, 4)
        assert page._restart_pending is True

    def test_new_busy_period_clears_the_latch(self, page):
        page.show_loading = MagicMock()
        page.handle_step_complete("BlocksScreen", 4, 4)
        page.handle_busy_changed(True)
        assert page._restart_pending is False


class TestDismissTimers:
    def test_busy_true_stops_pending_dismiss_timers(self, page):
        page.show_loading = MagicMock()
        page._overlay_shown = True
        page.handle_busy_changed(True)
        page.handle_busy_changed(False)
        assert page._stale_overlay_timer.isActive()
        page.handle_busy_changed(True)
        assert not page._stale_overlay_timer.isActive()
        assert not page._restart_grace_timer.isActive()

    def test_restart_grace_uses_the_reusable_timer(self, page):
        page.show_loading = MagicMock()
        page.handle_busy_changed(True)
        page.handle_step_complete("BlocksScreen", 4, 4)
        page.handle_busy_changed(False)
        assert page._restart_grace_timer.isActive()
        assert not page._stale_overlay_timer.isActive()


class TestCancelHiddenWhileProvisioning:
    def test_provisioning_busy_hides_cancel(self, page):
        page.show_loading = MagicMock()
        page.handle_provisioning_changed(True)
        page.handle_busy_changed(True)
        page._cancel_btn.setVisible.assert_called_with(False)

    def test_provisioning_after_busy_hides_cancel(self, page):
        page.show_loading = MagicMock()
        page.handle_busy_changed(True)
        page._cancel_btn.reset_mock()
        page.handle_provisioning_changed(True)
        page._cancel_btn.hide.assert_called_once()


@pytest.fixture
def deploy_flag(tmp_path):
    """Point the page at a tmp deploy flag with an installed path unit; yields the flag."""
    flag = tmp_path / ".run-install-updater"
    unit = tmp_path / "BlocksScreen-deploy.path"
    unit.touch()
    mod = "BlocksScreen.lib.panels.widgets.MainWindow.updatePage"
    with (
        patch(f"{mod}.DEPLOY_FLAG", flag),
        patch(f"{mod}.DEPLOY_PATH_UNIT", unit),
        patch(f"{mod}.UpdatePage._deploy_units_live", return_value=True),
    ):
        yield flag


class TestDeployHold:
    def test_print_states_match_the_daemon(self):
        from updater.executor import PRINT_ACTIVE_STATES

        from BlocksScreen.lib.panels.widgets.MainWindow.updatePage import UpdatePage

        assert UpdatePage._PRINT_ACTIVE == PRINT_ACTIVE_STATES

    def test_old_daemon_idle_during_deploy_keeps_screen_locked(
        self, page, deploy_flag, qtbot
    ):
        # Release-2.0 daemons drop busy before install-updater ends.
        page.show_loading = MagicMock()
        deploy_flag.touch()
        with qtbot.waitSignal(page.call_load_panel, timeout=200) as blocker:
            page.handle_busy_changed(False)
        assert blocker.args == [
            True,
            "Finishing the update...\nThis can take a few minutes. Keep the printer on.",
            False,
        ]
        emitted: list[bool] = []
        page.call_load_panel.connect(lambda show, *_: emitted.append(show))
        page.handle_status_ready(_make_payload())
        assert False not in emitted
        assert page._deploy_poll_timer.isActive()

    def test_flag_cleared_rides_the_daemon_restart(self, page, deploy_flag, qtbot):
        page.show_loading = MagicMock()
        page._show_toast = MagicMock()
        deploy_flag.touch()
        assert page.hold_for_deploy() is True
        deploy_flag.unlink()
        page._poll_deploy_flag()
        assert not page._deploy_poll_timer.isActive()
        assert page._restart_pending and page._restart_grace_timer.isActive()
        # MainWindow drops the overlay when the daemon leaves the bus; the page re-locks.
        with qtbot.waitSignal(page.call_load_panel, timeout=200) as blocker:
            page.handle_daemon_unavailable()
        assert blocker.args[0] is True

    def test_no_path_unit_means_no_hold(self, page, deploy_flag):
        # Nothing ever clears the flag without the unit: holding would lock forever.
        deploy_flag.touch()
        (deploy_flag.parent / "BlocksScreen-deploy.path").unlink()
        assert page.hold_for_deploy() is False

    def test_cap_releases_and_never_rearms_for_that_flag(self, page, deploy_flag):
        deploy_flag.touch()
        assert page.hold_for_deploy() is True
        page._on_deploy_cap()
        assert page._deploy_hold is False
        assert page.hold_for_deploy() is False

    def test_print_never_starts_a_hold(self, page, deploy_flag):
        page._show_toast = MagicMock()
        deploy_flag.touch()
        page._printer._print_stats_object_updated({"state": "printing"})
        assert page.hold_for_deploy() is False
        page._show_toast.assert_called_once_with(
            "Finishing update after the print", level="success"
        )
        page._printer._print_stats_object_updated({"state": "complete"})
        # Released once per flag, like the daemon.
        assert page.hold_for_deploy() is False

    def test_print_starting_mid_hold_drops_the_overlay(self, page, deploy_flag, qtbot):
        page.show_loading = MagicMock()
        page._show_toast = MagicMock()
        deploy_flag.touch()
        assert page.hold_for_deploy() is True
        page._printer._print_stats_object_updated({"state": "paused"})
        with qtbot.waitSignal(page.call_load_panel, timeout=200) as blocker:
            page._poll_deploy_flag()
        assert blocker.args[0] is False
        assert page._deploy_hold is False
        assert not page._deploy_poll_timer.isActive()
        assert not page._deploy_cap_timer.isActive()

    def test_stale_pause_after_shutdown_keeps_the_hold(self, page, deploy_flag):
        # A shutdown mid-print leaves print_stats "paused"; no job runs, so keep the lock.
        page.show_loading = MagicMock()
        page._show_toast = MagicMock()
        deploy_flag.touch()
        assert page.hold_for_deploy() is True
        page._printer._webhooks_object_updated({"state": "shutdown"})
        page._printer._print_stats_object_updated({"state": "paused"})
        page._poll_deploy_flag()
        assert page._deploy_hold is True
        assert page._deploy_poll_timer.isActive()
        page._show_toast.assert_not_called()

    def test_dead_units_never_hold_for_a_stale_flag(self, page, deploy_flag):
        # A failed/stopped path unit never clears the flag: holding would lock 900 s per boot.
        deploy_flag.touch()
        with patch.object(page, "_deploy_units_live", return_value=False):
            assert page.hold_for_deploy() is False
        assert page.hold_for_deploy() is False
        assert not page._deploy_cap_timer.isActive()


class TestDeployUnitsLive:
    @pytest.mark.parametrize(
        ("stdout", "live"),
        [
            ("active\ninactive\n", True),
            ("inactive\nactivating\n", True),
            ("failed\ninactive\n", False),
            ("inactive\ninactive\n", False),
        ],
    )
    def test_reads_systemctl_active_state(self, stdout, live):
        from BlocksScreen.lib.panels.widgets.MainWindow.updatePage import UpdatePage

        done = subprocess.CompletedProcess([], 0, stdout=stdout)
        with patch(f"{_UP_MOD}.subprocess.run", return_value=done):
            assert UpdatePage._deploy_units_live() is live

    def test_systemctl_failure_trusts_the_flag(self):
        from BlocksScreen.lib.panels.widgets.MainWindow.updatePage import UpdatePage

        # Same fallback as the daemon's deploy_running(); the 900 s cap still bounds it.
        with patch(f"{_UP_MOD}.subprocess.run", side_effect=OSError):
            assert UpdatePage._deploy_units_live() is True


class TestDiskFullPopup:
    def test_disk_full_opens_one_persistent_popup(self, page):
        page._show_toast = MagicMock()
        reason = f"{DISK_FULL}: 50 MB free, 200 MB needed"
        with patch(f"{_UP_MOD}.BasePopup") as popup_cls:
            popup = popup_cls.return_value
            popup.isVisible.return_value = True
            page.handle_error_occurred("system", reason)
            page.handle_error_occurred("BlocksScreen", reason)
        popup_cls.assert_called_once()
        msg = popup.set_message.call_args[0][0]
        assert msg == (
            "Not enough storage to update.\n"
            "50 MB free, 200 MB required.\n"
            "Delete print files and try again."
        )
        popup.open.assert_called_once()
        page._show_toast.assert_not_called()
