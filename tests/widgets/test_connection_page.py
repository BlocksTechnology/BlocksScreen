import pytest
from unittest.mock import MagicMock
from BlocksScreen.lib.klippy_status import KlippyStatus
from BlocksScreen.lib.panels.widgets.MainWindow.connectionPage import (
    ConnectionState,
    ConnectionPage,
)


@pytest.fixture
def mock_ws():
    ws = MagicMock()
    ws.api = MagicMock()
    return ws


@pytest.fixture
def page(qtbot, mock_ws):
    widget = ConnectionPage(None, mock_ws)
    qtbot.addWidget(widget)
    widget.conn_toggle = False
    return widget


@pytest.fixture
def shown_page(qtbot, mock_ws):
    widget = ConnectionPage(None, mock_ws)
    qtbot.addWidget(widget)
    return widget


class _Feed:
    """Drives ConnectionPage through KlippyStatus, the way mainWindow wires it."""

    def __init__(self, page: ConnectionPage) -> None:
        self.page = page
        self.ws = MagicMock()
        self.ws.send_request.return_value = True
        self.status = KlippyStatus(self.ws)
        self.status.changed.connect(page.render)
        self.status.on_connected()

    def webhooks(self, state: str, message: str) -> None:
        self.status.on_webhooks(state, message)

    def server_info(self, state: str) -> None:
        self.status.on_klippy_state(state)
        self.status.on_server_info_tick(state != "disconnected")

    def notify(self, state: str) -> None:
        self.status.on_klippy_notify(state)

    def printer_info(self, state: str, message: str) -> None:
        self.status._poll()
        callback = self.ws.send_request.call_args.kwargs["callback"]
        callback({"state": state, "state_message": message})


@pytest.fixture
def feed(page):
    return _Feed(page)


class TestSetState:
    def test_disconnected(self, page):
        page._set_state(ConnectionState.DISCONNECTED)
        assert page._state == ConnectionState.DISCONNECTED
        assert "offline" in page.status_label.text()

    def test_connecting(self, page):
        page.render("connecting", "", "")
        assert page._state == ConnectionState.CONNECTING
        assert page.status_label.text().endswith("Attempting to reconnect.")

    def test_websocket_lost(self, page):
        page._set_state(ConnectionState.WEBSOCKET_LOST)
        assert page._state == ConnectionState.WEBSOCKET_LOST
        assert "interrupted" in page.status_label.text()

    def test_moonraker_connected(self, page):
        page._set_state(ConnectionState.MOONRAKER_CONNECTED)
        assert page._state == ConnectionState.MOONRAKER_CONNECTED
        assert "Connection established" in page.status_label.text()

    def test_klipper_startup(self, page):
        page._set_state(ConnectionState.KLIPPER_STARTUP)
        assert page._state == ConnectionState.KLIPPER_STARTUP
        assert "starting up" in page.status_label.text()

    def test_klipper_ready(self, page):
        page._set_state(ConnectionState.KLIPPER_READY)
        assert page._state == ConnectionState.KLIPPER_READY
        assert "ready" in page.status_label.text()

    def test_klipper_disconnected(self, page):
        page._set_state(ConnectionState.KLIPPER_DISCONNECTED)
        assert page._state == ConnectionState.KLIPPER_DISCONNECTED
        assert "not responding" in page.status_label.text()

    def test_klipper_error(self, page):
        page._set_state(ConnectionState.KLIPPER_ERROR)
        assert page._state == ConnectionState.KLIPPER_ERROR
        assert "error" in page.status_label.text()

    def test_klipper_shutdown_context(self, page):
        page._set_state(ConnectionState.KLIPPER_SHUTDOWN, context="heater fault")
        assert page._state == ConnectionState.KLIPPER_SHUTDOWN
        assert "heater fault" in page.status_label.text()

    def test_real_shutdown_survives_bare_server_info(self, feed):
        feed.webhooks("shutdown", "heater fault")
        feed.server_info("shutdown")
        assert "Heater fault" in feed.page.status_label.text()

    def test_reason_cleared_after_recovery(self, feed):
        feed.webhooks("shutdown", "heater fault")
        feed.server_info("ready")
        feed.server_info("shutdown")
        assert "Heater fault" not in feed.page.status_label.text()
        assert feed.page._FALLBACK_REASON in feed.page.status_label.text()

    def test_real_shutdown_reason_can_be_overwritten_by_another_real_reason(self, feed):
        feed.webhooks("shutdown", "heater fault")
        feed.webhooks("shutdown", "thermistor short")
        assert "Thermistor short" in feed.page.status_label.text()


class TestDotTimer:
    def test_connecting_starts_timer(self, page):
        page._set_state(ConnectionState.CONNECTING)
        assert page.dot_timer.isActive()

    def test_non_connecting_stops_timer(self, page):
        page._set_state(ConnectionState.CONNECTING)
        page._set_state(ConnectionState.MOONRAKER_CONNECTED)
        assert not page.dot_timer.isActive()

    def test_add_dot_cycles(self, page):
        page.base_text = "Connecting"
        page.dot_count = 0
        for dots in [".", "..", "...", "."]:
            page._add_dot()
            assert page.status_label.text() == f"Connecting{dots}"

    def test_dot_count_resets_on_connecting(self, page):
        page.dot_count = 2
        page._set_state(ConnectionState.CONNECTING)
        assert page.dot_count == 1

    def test_repeat_attempts_keep_dot_beat(self, page):
        # Attempts come every 3s from the retry thread, off the 1s dot beat
        page.render("connecting", "", "")
        page._add_dot()
        page.render("connecting", "", "")
        assert page.status_label.text().endswith("reconnect..")
        assert page.dot_count == 2


class TestVisibility:
    def test_all_non_ready_states_auto_show(self, shown_page):
        for state in ConnectionState:
            if state == ConnectionState.KLIPPER_READY:
                continue
            shown_page._state = ConnectionState.DISCONNECTED
            shown_page.hide()
            shown_page._set_state(state)
            assert shown_page.isVisible(), f"{state} should auto-show"

    def test_klipper_ready_hides(self, shown_page):
        shown_page.show()
        shown_page._set_state(ConnectionState.KLIPPER_READY)
        assert not shown_page.isVisible()

    def test_conn_toggle_false_suppresses_show(self, shown_page):
        shown_page.conn_toggle = False
        shown_page.hide()
        shown_page._set_state(ConnectionState.DISCONNECTED)
        assert not shown_page.isVisible()

    def test_show_emits_page_shown(self, shown_page, qtbot):
        shown_page.hide()
        with qtbot.waitSignal(shown_page.page_shown):
            shown_page._set_state(ConnectionState.WEBSOCKET_LOST)

    def test_show_sends_no_update_request(self, shown_page, mock_ws):
        # machine.update.refresh 503s while printing and raised an ERROR popup on start
        shown_page.hide()
        shown_page.show()
        mock_ws.api.refresh_update_status.assert_not_called()
        mock_ws.api.update_status.assert_not_called()

    def test_manual_show_emits_page_shown_with_toggle_off(self, page, qtbot):
        # Top-level popups cover this frame whether or not it auto-showed.
        page.hide()
        with qtbot.waitSignal(page.page_shown):
            page.show()


class TestRestartButton:
    def test_error_state_emits_firmware_restart(self, page, qtbot):
        page._set_state(ConnectionState.KLIPPER_ERROR)
        with qtbot.waitSignal(page.firmware_restart_clicked):
            page._on_restart_clicked()

    def test_shutdown_state_emits_firmware_restart(self, page, qtbot):
        page._set_state(ConnectionState.KLIPPER_SHUTDOWN)
        with qtbot.waitSignal(page.firmware_restart_clicked):
            page._on_restart_clicked()

    def test_other_state_emits_restart_klipper(self, page, qtbot):
        page._set_state(ConnectionState.KLIPPER_DISCONNECTED)
        with qtbot.waitSignal(page.restart_klipper_clicked):
            page._on_restart_clicked()

    def test_error_label_says_firmware_restart(self, page, qtbot):
        page._set_state(ConnectionState.KLIPPER_ERROR)
        assert page.restart_klipper_button.text() == "Firmware Restart"

    def test_normal_label_says_restart_klipper(self, page, qtbot):
        page._set_state(ConnectionState.KLIPPER_DISCONNECTED)
        assert page.restart_klipper_button.text() == "Restart Printer"

    def test_websocket_lost_offers_restart_not_retry(self, page, qtbot):
        # Reconnect is automatic, so the button only restarts Klipper
        page._set_state(ConnectionState.WEBSOCKET_LOST)
        assert page.restart_klipper_button.text() == "Restart Printer"
        with qtbot.waitSignal(page.restart_klipper_clicked):
            page._on_restart_clicked()


class TestSignalWiring:
    def test_reboot_button(self, page, qtbot):
        with qtbot.waitSignal(page.reboot_clicked):
            page.reboot_system_button.click()

    def test_wifi_button(self, page, qtbot):
        with qtbot.waitSignal(page.wifi_button_clicked):
            page.wifi_button.click()

    def test_notification_button(self, page, qtbot):
        with qtbot.waitSignal(page.notification_button_clicked):
            page.notification_button.click()

    def test_update_button(self, page, qtbot):
        with qtbot.waitSignal(page.update_button_clicked):
            page.update_page_button.click()

    def test_update_button_emits_true(self, page, qtbot):
        with qtbot.waitSignal(page.update_button_clicked) as blocker:
            page.update_page_button.click()
        assert blocker.args == [True]


class TestKlippyNotify:
    def test_klippy_disconnected_notify(self, feed):
        feed.notify("disconnected")
        assert feed.page._state == ConnectionState.KLIPPER_DISCONNECTED

    def test_klippy_ready_notify(self, feed):
        feed.notify("ready")
        assert feed.page._state == ConnectionState.KLIPPER_READY

    def test_disconnected_after_shutdown_keeps_reason(self, feed):
        feed.webhooks("shutdown", "heater fault")
        feed.notify("disconnected")
        assert feed.page._state == ConnectionState.KLIPPER_SHUTDOWN
        assert "Heater fault" in feed.page.status_label.text()

    def test_save_config_restart_shows_page_then_hides(self, shown_page, qtbot):
        # SAVE_CONFIG from ready: the page replaces the caller's overlay until ready
        feed = _Feed(shown_page)
        feed.server_info("ready")
        assert not shown_page.isVisible()
        with qtbot.waitSignal(shown_page.call_load_panel) as blocker:
            feed.notify("disconnected")
        assert blocker.args == [False, "", False]
        assert shown_page._state == ConnectionState.KLIPPER_DISCONNECTED
        assert shown_page.isVisible()
        feed.server_info("startup")
        feed.server_info("ready")
        assert not shown_page.isVisible()


class TestBugRegressions:
    def test_base_text_initialized(self, page):
        assert page.base_text == ""

    def test_signal_names_are_distinct(self, page):
        assert page.call_cancel_panel.signal != page.call_load_panel.signal

    def test_no_self_panel_attribute(self, page):
        assert not hasattr(page, "panel")

    def test_dot_count_resets_on_connecting(self, page):
        page.dot_count = 3
        page._set_state(ConnectionState.CONNECTING)
        assert page.dot_count == 1

    def test_websocket_lost_does_not_show_when_toggle_off(self, page):
        page.conn_toggle = False
        page._set_state(ConnectionState.WEBSOCKET_LOST)
        assert not page.isVisible()

    @pytest.mark.parametrize(
        "raw",
        ["Printers Emergency Button Pressed.", "Printer Emergency Button Pressed."],
    )
    def test_button_estop_says_release_the_button(self, page, raw):
        assert ConnectionPage._build_reason(raw) == ConnectionPage._BUTTON_ESTOP_TEXT

    @pytest.mark.parametrize(
        "raw", ["Shutdown due to M112 command", "Shutdown due to webhooks request"]
    )
    def test_software_estop_has_no_button(self, page, raw):
        reason = ConnectionPage._build_reason(raw)
        assert reason == ConnectionPage._SOFTWARE_ESTOP_TEXT
        assert "button" not in reason

    def test_unmapped_shutdown_reason_strips_prefix(self, page):
        result = ConnectionPage._clean_shutdown_context(
            "Shutdown due to some obscure fault"
        )
        assert result == "Some obscure fault"


class TestErrorMessages:
    # Verbatim Klipper state_message after an E-stop + host reboot (mcu.py + error_mcu.py)
    MCU_STILL_SHUTDOWN = (
        "Can not update MCU 'mcu' config as it is shutdown\n"
        "Once the underlying issue is corrected, use the\n"
        '"FIRMWARE_RESTART" command to reset the firmware, reload the\n'
        "config, and restart the host software.\n"
        "Error configuring printer\n"
    )

    def test_mcu_still_shutdown_after_reboot(self, feed):
        feed.webhooks("error", self.MCU_STILL_SHUTDOWN)
        text = feed.page.status_label.text()
        assert feed.page._state == ConnectionState.KLIPPER_ERROR
        assert "emergency button" in text
        assert "Error configuring printer" not in text

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("mcu 'mcu': Unable to connect", "Cannot reach the controller board"),
            ("mcu 'beacon': Unable to connect", "Cannot reach the 'beacon' board"),
            ("Failed automated reset of MCU 'mcu'", "did not reset"),
            ("MCU Protocol error\n\nThis is frequently caused", "out of date"),
        ],
    )
    def test_known_error_reasons(self, feed, raw, expected):
        feed.webhooks("error", raw)
        assert expected in feed.page.status_label.text()

    def test_previous_mcu_shutdown_after_reboot(self, feed):
        # Real order: server.info's bare "shutdown", then the printer.info reply; no subscription
        feed.server_info("shutdown")
        feed.printer_info(
            "shutdown",
            "Previous MCU 'mcu' shutdown: Command request\n"
            "Once the underlying issue is corrected, use the\n"
            '"FIRMWARE_RESTART" command to reset the firmware',
        )
        assert feed.page._state == ConnectionState.KLIPPER_SHUTDOWN
        assert "emergency button" in feed.page.status_label.text()
        assert not feed.page.manual_restart_pending

    def test_error_during_config_after_reboot(self, feed):
        # mcu.py _send_get_config: the other message an E-stop + reboot can produce
        feed.webhooks("error", "MCU 'mcu' error during config: Command request")
        assert "emergency button" in feed.page.status_label.text()

    def test_live_command_request_is_not_previous_stop(self, feed):
        feed.webhooks("shutdown", "MCU 'mcu' shutdown: Command request")
        text = feed.page.status_label.text()
        assert "Emergency stop activated." in text
        assert "previous stop" not in text

    def test_unknown_error_keeps_name_case(self, feed):
        feed.webhooks("error", "pin PA1 used multiple times in config")
        assert "Pin PA1 used multiple times in config" in feed.page.status_label.text()

    def test_unknown_error_shows_klipper_line(self, feed):
        feed.webhooks(
            "error", "Option 'step_pin' in section 'stepper_x' must be specified"
        )
        text = feed.page.status_label.text()
        assert "step_pin" in text
        assert "Firmware Restart" in text

    def test_empty_error_keeps_generic_text(self, feed):
        feed.webhooks("error", "")
        assert feed.page.status_label.text() == (
            "A printer error has occurred.\nPress 'Firmware Restart' to recover."
        )

    def test_ready_after_error_hides_page(self, feed):
        # Last write wins
        feed.webhooks("error", "boom")
        feed.webhooks("ready", "Printer is ready")
        assert feed.page._state == ConnectionState.KLIPPER_READY

    def test_printer_info_error_shows_reason(self, feed):
        feed.server_info("error")
        feed.printer_info("error", self.MCU_STILL_SHUTDOWN)
        assert "emergency button" in feed.page.status_label.text()

    def test_printer_info_new_error_reason_replaces_old(self, feed):
        # Failed FIRMWARE_RESTART: same state, new message
        feed.webhooks("error", "mcu 'mcu': Unable to connect")
        feed.printer_info("error", "Failed automated reset of MCU 'mcu'")
        assert "did not reset" in feed.page.status_label.text()

    def test_printer_info_startup_is_applied(self, feed):
        feed.server_info("disconnected")
        feed.printer_info("startup", "Printer is starting")
        assert feed.page._state == ConnectionState.KLIPPER_STARTUP


class TestRestartOverlay:
    def _start_restart(self, feed):
        feed.webhooks("shutdown", "Timer too close")
        feed.page._on_restart_clicked()
        assert feed.page.manual_restart_pending

    def test_closes_on_ready(self, feed):
        self._start_restart(feed)
        feed.notify("disconnected")
        feed.server_info("startup")
        assert feed.page.manual_restart_pending
        feed.server_info("ready")
        assert not feed.page.manual_restart_pending

    def test_holds_through_short_link_loss(self, feed):
        self._start_restart(feed)
        feed.status.on_connection_lost("gone")
        assert feed.page.manual_restart_pending
        feed.status.on_connected()
        feed.server_info("ready")
        assert not feed.page.manual_restart_pending

    def test_link_still_down_ends_restart_after_escalation(self, feed):
        self._start_restart(feed)
        feed.status.on_connection_lost("gone")
        feed.page._on_restart_30s_elapsed()
        assert feed.page.manual_restart_pending
        feed.page._on_restart_30s_elapsed()
        assert not feed.page.owns_overlay

    def test_capped_restart_with_klipper_down_drops_stale_shutdown(self, feed):
        self._start_restart(feed)
        feed.notify("disconnected")
        assert feed.page._state == ConnectionState.KLIPPER_SHUTDOWN
        feed.page._finish_restart()
        assert feed.page._state == ConnectionState.KLIPPER_DISCONNECTED
        assert "not responding" in feed.page.status_label.text()

    def test_closes_on_new_failure(self, feed):
        self._start_restart(feed)
        feed.notify("disconnected")
        assert feed.page.manual_restart_pending
        feed.server_info("error")
        assert not feed.page.manual_restart_pending

    def test_reason_update_keeps_overlay(self, feed):
        self._start_restart(feed)
        feed.printer_info("shutdown", "Lost communication with MCU 'mcu'")
        assert feed.page.manual_restart_pending


class TestKlippyStateRegressions:
    TIMER_TOO_CLOSE = "MCU 'mcu' shutdown: Timer too close"
    ESTOP = "Shutdown due to Printers Emergency Button Pressed."

    @pytest.mark.parametrize("state", ["shutdown", "error"])
    def test_r1_bare_server_info_keeps_reason(self, feed, state):
        feed.webhooks(state, self.TIMER_TOO_CLOSE)
        feed.server_info(state)
        assert "MCU overload" in feed.page.status_label.text()

    def test_r2_repeated_shutdown_keeps_restart_overlay(self, feed, qtbot):
        feed.webhooks("shutdown", self.TIMER_TOO_CLOSE)
        feed.page._on_restart_clicked()
        with qtbot.assertNotEmitted(feed.page.call_load_panel):
            feed.webhooks("shutdown", self.TIMER_TOO_CLOSE)
            feed.printer_info("shutdown", self.TIMER_TOO_CLOSE)
        assert feed.page.manual_restart_pending
        assert feed.page._restart_30s_timer.isActive()

    def test_firmware_restart_escalates_once_then_closes(self, feed, qtbot):
        feed.webhooks("shutdown", self.TIMER_TOO_CLOSE)
        page = feed.page
        page._on_restart_clicked()
        page._restart_10s_timer.stop()  # the 10 s hint already fired
        page._restart_cap_timer.stop()  # stands in for 30 s of the cap spent
        with qtbot.waitSignal(page.restart_klipper_clicked):
            page._on_restart_30s_elapsed()
        assert page.manual_restart_pending
        assert page._restart_cap_timer.isActive()  # Klipper phase gets the full cap
        assert page._restart_10s_timer.isActive()
        assert page._restart_30s_timer.isActive()
        with qtbot.assertNotEmitted(page.restart_klipper_clicked):
            page._on_restart_30s_elapsed()
        assert not page.manual_restart_pending

    def test_slow_startup_holds_until_cap(self, feed, qtbot):
        feed.server_info("disconnected")
        page = feed.page
        page._on_restart_clicked()
        feed.server_info("startup")
        with qtbot.assertNotEmitted(page.restart_klipper_clicked):
            page._on_restart_30s_elapsed()
        assert page.manual_restart_pending
        assert page._restart_cap_timer.interval() == 120_000
        page._restart_cap_timer.start(0)
        qtbot.waitUntil(lambda: not page.manual_restart_pending, timeout=1000)

    def test_firmware_restart_in_startup_does_not_escalate(self, feed, qtbot):
        feed.webhooks("shutdown", self.TIMER_TOO_CLOSE)
        page = feed.page
        page._on_restart_clicked()
        feed.server_info("startup")
        with qtbot.assertNotEmitted(page.restart_klipper_clicked):
            page._on_restart_30s_elapsed()
        assert page.manual_restart_pending

    def test_show_during_restart_keeps_overlay(self, shown_page, qtbot):
        shown_page._on_restart_clicked()
        shown_page.hide()
        with qtbot.assertNotEmitted(shown_page.call_load_panel):
            shown_page.show()

    def test_unchanged_failure_closes_at_30s(self, feed):
        feed.webhooks("error", _CONFIG_ERROR)
        page = feed.page
        page._on_restart_clicked()
        page._on_restart_30s_elapsed()
        assert not page.manual_restart_pending
        assert page._NOT_CLEARED in page.status_label.text()

    def test_cap_after_escalation_stops_timers(self, feed, qtbot):
        feed.webhooks("shutdown", self.TIMER_TOO_CLOSE)
        page = feed.page
        page._on_restart_clicked()
        page._on_restart_30s_elapsed()
        feed.status.on_connection_lost("gone")
        assert page.manual_restart_pending
        page._restart_cap_timer.start(0)
        qtbot.waitUntil(lambda: not page.manual_restart_pending, timeout=1000)
        assert not page._restart_10s_timer.isActive()
        assert not page._restart_30s_timer.isActive()

    def test_r3_estop_arms_nothing(self, feed):
        feed.webhooks("shutdown", self.ESTOP)
        page = feed.page
        assert not page.manual_restart_pending
        assert not page._restart_10s_timer.isActive()
        assert not page._restart_30s_timer.isActive()
        assert "Release the emergency button" in page.status_label.text()
        assert page.restart_klipper_button.text() == "Firmware Restart"


# Klipper message tails verbatim: klippy.py message_restart, error_mcu.py message_mcu_connect_error
_CONFIG_ERROR = (
    "Unable to open config file /home/pi/printer_data/config/x.cfg\n\n"
    'Once the underlying issue is corrected, use the "RESTART"\n'
    "command to reload the config and restart the host software.\n"
    "Printer is halted\n"
)
_MCU_CONNECT_ERROR = (
    "Failed automated reset of MCU 'mcu'\n"
    "Once the underlying issue is corrected, use the\n"
    '"FIRMWARE_RESTART" command to reset the firmware, reload the\n'
    "config, and restart the host software.\n"
    "Error configuring printer\n"
)
# error_mcu.py _check_protocol_error layout
_PROTOCOL_ERROR = (
    "MCU Protocol error\n\n"
    "This is frequently caused by running an older version of the\n"
    "firmware on the MCU(s). Fix by recompiling and flashing the\n"
    "firmware.\n\n"
    "Your Klipper version is: v0.13.0-300\n"
    "MCU(s) which should be updated:\n"
    "mcu: Current version v0.13.0-225\n"
    "Up-to-date MCU(s):\n<none>\n\n"
    'Once the underlying issue is corrected, use the "RESTART"\n'
    "command to reload the config and restart the host software.\n\n"
    "Unknown command: config_trigger_analog\n"
)


class TestConfigErrorRestart:
    def test_config_error_offers_service_restart(self, feed, qtbot):
        feed.webhooks("error", _CONFIG_ERROR)
        page = feed.page
        assert page.restart_klipper_button.text() == "Restart Printer"
        assert "Press 'Restart Printer' to recover." in page.status_label.text()
        with qtbot.waitSignal(page.restart_klipper_clicked):
            page._on_restart_clicked()

    def test_mcu_connect_error_keeps_firmware_restart(self, feed, qtbot):
        feed.webhooks("error", _MCU_CONNECT_ERROR)
        page = feed.page
        assert page.restart_klipper_button.text() == "Firmware Restart"
        with qtbot.waitSignal(page.firmware_restart_clicked):
            page._on_restart_clicked()

    def test_shutdown_after_config_error_uses_firmware_restart(self, feed, qtbot):
        feed.webhooks("error", _CONFIG_ERROR)
        feed.webhooks("shutdown", "MCU 'mcu' shutdown: Timer too close")
        assert feed.page.restart_klipper_button.text() == "Firmware Restart"
        with qtbot.waitSignal(feed.page.firmware_restart_clicked):
            feed.page._on_restart_clicked()

    def test_repeated_error_holds_overlay_and_says_not_cleared(self, feed, qtbot):
        feed.webhooks("error", _CONFIG_ERROR)
        page = feed.page
        page._on_restart_clicked()
        feed.server_info("startup")
        with qtbot.assertNotEmitted(page.call_load_panel):
            feed.server_info("error")
        assert not page.manual_restart_pending
        assert page.owns_overlay  # other hiders must wait out the hold
        with qtbot.assertNotEmitted(page.call_load_panel):
            page.hide()
            page.show()
        feed.printer_info("error", _CONFIG_ERROR)  # reason lands one poll later
        assert page._NOT_CLEARED in page.status_label.text()
        with qtbot.waitSignal(page.call_load_panel, timeout=3000) as blocker:
            pass
        assert blocker.args == [False, "", False]

    def test_new_error_after_restart_is_not_flagged(self, feed):
        feed.webhooks("error", _CONFIG_ERROR)
        page = feed.page
        page._on_restart_clicked()
        feed.server_info("startup")
        feed.webhooks("error", _MCU_CONNECT_ERROR)
        assert page._NOT_CLEARED not in page.status_label.text()

    def test_protocol_error_hides_restart_and_asks_for_support(self, feed):
        feed.webhooks("error", _PROTOCOL_ERROR)
        page = feed.page
        assert page.restart_klipper_button.isHidden()
        assert page.status_label.text() == (
            "A printer error has occurred.\n" + page._FIRMWARE_OUTDATED_TEXT
        )

    def test_restart_shown_again_after_protocol_error_clears(self, feed):
        feed.webhooks("error", _PROTOCOL_ERROR)
        feed.webhooks("shutdown", "MCU 'mcu' shutdown: Timer too close")
        assert not feed.page.restart_klipper_button.isHidden()
        assert feed.page.restart_klipper_button.text() == "Firmware Restart"

    def test_link_drop_restores_restart_button(self, feed):
        feed.webhooks("error", _PROTOCOL_ERROR)
        feed.page.render("lost", "", "")
        assert not feed.page.restart_klipper_button.isHidden()

    def test_label_and_action_agree_when_restart_times_out(self, feed, qtbot):
        feed.webhooks("error", _CONFIG_ERROR)
        page = feed.page
        page._on_restart_clicked()
        feed.notify("disconnected")
        page._on_restart_30s_elapsed()
        assert page.restart_klipper_button.text() == "Restart Printer"
        with qtbot.waitSignal(page.restart_klipper_clicked):
            page._on_restart_clicked()
