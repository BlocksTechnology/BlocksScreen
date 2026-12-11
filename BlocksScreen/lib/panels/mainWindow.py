import logging
import os
import typing
from collections import deque
from datetime import datetime

import events
from configfile import BlocksScreenConfig, get_configparser
from devices.amu import AMUManager
from devices.storage import USBManager
from lib.files import Files
from lib.klipper_message_filter import (
    CONSOLE_ECHO_PREFIX,
    MessageSource,
    Severity,
    macro_error_text,
    match_message,
)
from lib.klippy_status import KlippyStatus
from lib.machine import MachineControl
from lib.moonrakerComm import MoonWebSocket
from lib.network import WifiIconKey
from lib.panels.controlTab import ControlTab
from lib.panels.filamentTab import FilamentTab
from lib.panels.networkWindow import NetworkControlWindow, PixmapCache
from lib.panels.printTab import PrintTab
from lib.panels.utilitiesTab import UtilitiesTab
from lib.panels.widgets.Common.basePopup import BasePopup
from lib.panels.widgets.Common.loadWidget import LoadingOverlayWidget
from lib.panels.widgets.MainWindow.cancelPage import CancelPage
from lib.panels.widgets.MainWindow.connectionPage import ConnectionPage
from lib.panels.widgets.MainWindow.notificationPage import NotificationPage
from lib.panels.widgets.MainWindow.updatePage import UpdatePage
from lib.printer import Printer
from lib.ui.resources.background_resources_rc import *
from lib.ui.resources.font_rc import *
from lib.ui.resources.graphic_resources_rc import *
from lib.ui.resources.icon_resources_rc import *
from lib.ui.resources.main_menu_resources_rc import *
from lib.ui.resources.top_bar_resources_rc import *
from lib.updater_worker import UpdaterWorker
from lib.utils.blocks_tabwidget import NotificationQTabWidget
from lib.utils.display_button import DisplayButton
from lib.utils.icon_button import IconButton
from logger import CrashHandler
from PyQt6 import QtCore, QtGui, QtWidgets
from screensaver import ScreenSaver
from updater.models import read_fault_marker

_logger = logging.getLogger(__name__)


def api_handler(func):
    """Decorator for methods that handle api responses"""

    def wrapper(*args, **kwargs):
        """Decorator for api_handler"""
        try:
            result = func(*args, **kwargs)
            return result
        except Exception as e:
            _logger.error("Caught Exception in %s : %s ", func.__name__, e)
            raise

    return wrapper


class HeaderWifiIconProvider:
    """Resolves WifiIconKey integer values to cached QPixmaps for the header bar."""

    _WIFI_PATHS: dict[tuple[int, bool], str] = {
        (
            b,
            p,
        ): f":/network/media/btn_icons/network/{b}bar_wifi{'_protected' if p else ''}.svg"
        for b in range(5)
        for p in (False, True)
    }
    _ETHERNET_PATH = ":/network/media/btn_icons/network/ethernet_connected.svg"
    _HOTSPOT_PATH = ":/network/media/btn_icons/hotspot.svg"

    @classmethod
    def get_pixmap(cls, icon_key: int) -> QtGui.QPixmap:
        """Resolve an icon key to a QPixmap (cached via PixmapCache)."""
        key = WifiIconKey(icon_key)
        if key is WifiIconKey.ETHERNET:
            return PixmapCache.get(cls._ETHERNET_PATH)
        if key is WifiIconKey.HOTSPOT:
            return PixmapCache.get(cls._HOTSPOT_PATH)
        path = cls._WIFI_PATHS.get(
            (key.bars, key.is_protected), cls._WIFI_PATHS[(0, False)]
        )
        return PixmapCache.get(path)


class MainWindow(QtWidgets.QMainWindow):
    """GUI MainWindow, handles most of the app logic"""

    HEATER_OFF_SETTLE_MS = 2000

    bo_ws_startup = QtCore.pyqtSignal(name="bo_start_websocket_connection")
    printer_state_signal = QtCore.pyqtSignal(str, name="printer_state")
    query_object_list = QtCore.pyqtSignal(list, name="query_object_list")
    printer_object_report_signal = QtCore.pyqtSignal(
        list, name="handle_report_received"
    )
    gcode_response = QtCore.pyqtSignal(list, name="gcode_response")
    handle_error_response = QtCore.pyqtSignal(list, name="handle_error_response")
    call_network_panel = QtCore.pyqtSignal(name="call-network-panel")
    call_notification_panel = QtCore.pyqtSignal(name="call-notification-panel")
    call_update_panel = QtCore.pyqtSignal(name="call-update-panel")
    on_update_message: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        dict, name="on-update-message"
    )
    run_gcode_signal: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        str, name="run_gcode"
    )
    show_notifications: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        str, str, int, bool, name="show-notifications"
    )
    in_case_error = QtCore.pyqtSignal(name="in-case-error")

    call_load_panel = QtCore.pyqtSignal(bool, str, bool, name="call-load-panel")
    device_config_accepted: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        list, name="device-config-accepted"
    )
    device_config_declined: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        list, name="device-config-declined"
    )

    def __init__(self):
        """Set up UI, instantiate subsystems, and wire all inter-component signals."""
        super().__init__()
        self.config: BlocksScreenConfig = get_configparser()
        self._setup_ui()
        self.screensaver = ScreenSaver(self)
        self._popup_toggle: bool = False
        self._update_in_progress: bool = False
        self._post_update_reconnect: bool = False
        # Latest loadscreen request made before this window was first shown.
        self._early_loadscreen: tuple[bool, str] | None = None
        self._reconnect_retries: int = 0
        self._reconnect_timer = QtCore.QTimer(self)
        self._reconnect_timer.setSingleShot(False)
        self._reconnect_timer.setInterval(15_000)
        self._reconnect_timer.timeout.connect(self._on_reconnect_timer)
        self._klippy_ready: bool = False
        self._klippy_state: str | None = None
        self._klippy_settled_state: str | None = None
        self._klipper_auto_restart_pending: bool = False
        self._klipper_restart_timeout = QtCore.QTimer(self)
        self._klipper_restart_timeout.setSingleShot(True)
        self._klipper_restart_timeout.setInterval(30_000)
        self._klipper_restart_timeout.timeout.connect(self._on_klipper_restart_timeout)
        # Outlasts a RESTART's socket gap and klipper.service RestartSec=10
        self._klipper_disconnect_grace = QtCore.QTimer(self)
        self._klipper_disconnect_grace.setSingleShot(True)
        self._klipper_disconnect_grace.setInterval(15_000)
        self._klipper_disconnect_grace.timeout.connect(self._auto_restart_klipper)

        self.ws = MoonWebSocket(self)
        self.amu_manager: AMUManager = AMUManager(ws=self.ws, parent=self)
        self.notiPage = NotificationPage(self)
        self.mc = MachineControl(self)
        usb_config = self.config.get_section("usb_manager", fallback=None)
        gdir = usb_config.get("gcodes_dir", default=None) if usb_config else None
        self.file_data = Files(self, self.ws, gcodes_dir=gdir)
        # Files resolves the gcodes dir once; USB links and thumbnails share it
        self.usb_manager: USBManager = USBManager(
            parent=self, gcodes_dir=self.file_data.gcode_path
        )
        self.index_stack = deque(maxlen=4)
        self.printer = Printer(self, self.ws)
        bs_config = self.config.get_section("blockscreen", fallback=None)
        if bs_config:
            self.printer.force_true_zero_offset = bs_config.getboolean(
                "true_zero_probe", default=False
            )
        self.conn_window = ConnectionPage(self, self.ws)
        self.klippy_status = KlippyStatus(self.ws, self)
        self.klippy_status.changed.connect(self.conn_window.render)
        self.printer.webhooks_update.connect(self.klippy_status.on_webhooks)
        self.update_page = UpdatePage()
        self.printer.print_stats_update[str, str].connect(
            self.update_page.set_printing_state
        )
        self.printer.extruder_update.connect(self.update_page.set_heater_target)
        self.printer.heater_bed_update.connect(self.update_page.set_heater_target)
        self.updater_worker = UpdaterWorker()
        self._bless_armed = False
        self.update_page.hide()
        self.conn_window.call_cancel_panel.connect(self.handle_cancel_print)
        self.printPanel = PrintTab(
            self.printTab, self.file_data, self.ws, self.printer, self.amu_manager
        )
        self.printPanel.notify.connect(self.notiPage.new_notication)
        self.usb_manager.usb_mounted.connect(
            self.printPanel.filesPage_widget.on_usb_added
        )
        # usb_unmounted only; also wiring hardware_removed refreshes twice.
        self.usb_manager.usb_unmounted.connect(
            self.printPanel.filesPage_widget.on_usb_removed
        )
        self.usb_manager.usb_unmounted.connect(self.printPanel.on_usb_removed)
        if not os.environ.get("BLOCKSCREEN_DEV"):
            QtWidgets.QApplication.setOverrideCursor(QtCore.Qt.CursorShape.BlankCursor)
        self.filamentPanel = FilamentTab(
            self.filamentTab, self.printer, self.ws, self.config, self.amu_manager
        )
        self.controlPanel = ControlTab(self.controlTab, self.ws, self.printer)
        self.utilitiesPanel = UtilitiesTab(self.utilitiesTab, self.ws, self.printer)

        self.networkPanel = NetworkControlWindow(self)
        self.bo_ws_startup.connect(slot=self.bo_start_websocket_connection)
        self.ws.connected_signal.connect(self._arm_health_bless)
        self.ws.connected_signal.connect(self._try_device_config_restart)
        self.ws.klippy_state_signal.connect(self._on_klippy_state)
        self.printPanel.request_back.connect(slot=self.global_back)
        self.printPanel.on_cancel_print.connect(slot=self.on_cancel_print)
        self.in_case_error.connect(self.printPanel.in_case_error)
        self.in_case_error.connect(self.filamentPanel.in_case_error)
        self.conn_window.page_shown.connect(self.filamentPanel.hide_load_popup)

        self.show_notifications.connect(self.notiPage.new_notication)

        self.printPanel.request_change_page.connect(slot=self.global_change_page)
        self.printPanel.request_forget_pages.connect(self.forget_pages)
        self.filamentPanel.request_back.connect(slot=self.global_back)
        self.filamentPanel.request_change_page.connect(slot=self.global_change_page)
        self.controlPanel.request_back_button.connect(slot=self.global_back)
        self.controlPanel.request_change_page.connect(slot=self.global_change_page)
        self.utilitiesPanel.request_back.connect(slot=self.global_back)
        self.utilitiesPanel.request_change_page.connect(slot=self.global_change_page)
        self.utilitiesPanel.update_available.connect(self.on_update_available)
        self.notification_btn.clicked.connect(self.notiPage.show_notification_panel)
        self.notiPage.has_new_notification.connect(
            self.notification_btn.setShowNotification
        )
        self.notiPage.has_new_notification.connect(
            self.conn_window.notification_button.setShowNotification
        )
        self.extruder_temp_display.clicked.connect(
            lambda: self.global_change_page(
                self.main_content_widget.indexOf(self.controlTab),
                self.controlPanel.indexOf(self.controlPanel.temperature_page),
            )
        )
        self.bed_temp_display.clicked.connect(
            lambda: self.global_change_page(
                self.main_content_widget.indexOf(self.controlTab),
                self.controlPanel.indexOf(self.controlPanel.temperature_page),
            )
        )
        self.filament_type_icon.clicked.connect(
            lambda: self.global_change_page(
                self.main_content_widget.indexOf(self.filamentTab),
                2,
            )
        )
        self.conn_window.firmware_restart_clicked.connect(
            slot=self.mc.restart_klipper_mcu_service
        )
        self.conn_window.firmware_restart_clicked.connect(
            slot=self.ws.api.firmware_restart
        )
        self.conn_window.restart_klipper_clicked.connect(
            slot=self.mc.restart_klipper_service
        )
        self.conn_window.reboot_clicked.connect(slot=self.mc.machine_restart)

        self.printer_object_report_signal.connect(
            self.printer.on_object_report_received
        )
        self.gcode_response.connect(self.printer.gcode_response)
        self.query_object_list.connect(self.printer.on_object_list)
        self.query_object_list.connect(self.utilitiesPanel.on_object_list)
        self.printer.extruder_update.connect(self.on_extruder_update)
        self.printer.heater_bed_update.connect(self.on_heater_bed_update)
        self.printer.extruder_update.connect(self._track_heater)
        self.printer.heater_bed_update.connect(self._track_heater)
        self.printer.sensor_update.connect(self.on_temp_sensor_update)
        self.printer.object_updated.connect(self.amu_manager.on_object_updated)
        self.amu_manager.run_gcode_signal.connect(self.ws.api.run_gcode)
        self.ws.klippy_state_signal.connect(self.amu_manager.on_klippy_state)
        self.ws.server_components_signal.connect(self.amu_manager.on_server_components)
        self.amu_manager.show_notification.connect(self.show_notifications)
        self.amu_manager.retract_notification.connect(
            self.notiPage.retract_notification
        )
        self.run_gcode_signal.connect(self.ws.api.run_gcode)

        self.main_content_widget.currentChanged.connect(slot=self.reset_tab_indexes)
        # Only the user closes the update page; Klipper-ready page jumps must not.
        self.main_content_widget.tabBarClicked.connect(self.update_page.hide)
        self.call_network_panel.connect(self.networkPanel.show_network_panel)
        self.call_notification_panel.connect(self.notiPage.show_notification_panel)
        self.networkPanel.update_wifi_icon.connect(self.change_wifi_icon)
        self.conn_window.wifi_button_clicked.connect(self.call_network_panel.emit)
        self.conn_window.notification_button_clicked.connect(
            self.call_notification_panel.emit
        )
        self.wifi_button.clicked.connect(self.call_network_panel.emit)
        self.handle_error_response.connect(
            self.controlPanel.probe_helper_page.handle_error_response
        )
        self.controlPanel.probe_helper_page.show_notifications.connect(
            self._on_probe_notification
        )
        self.controlPanel.disable_popups.connect(self.popup_toggle)
        self.updater_worker.status_ready.connect(self.update_page.handle_status_ready)
        self.updater_worker.busy_changed.connect(self.update_page.handle_busy_changed)
        self.updater_worker.provisioning_changed.connect(
            self.update_page.handle_provisioning_changed
        )
        self.updater_worker.status_ready.connect(self.amu_manager.on_updater_status)
        self.updater_worker.daemon_unavailable.connect(
            self.amu_manager.on_updater_unavailable
        )
        self.updater_worker.busy_changed.connect(self.amu_manager.on_updater_busy)
        self.updater_worker.provisioning_changed.connect(
            self.amu_manager.on_updater_provisioning
        )
        self.updater_worker.committed_changed.connect(
            self.update_page.handle_committed_changed
        )
        self.updater_worker.daemon_unavailable.connect(self.on_updater_unavailable)
        self.updater_worker.daemon_unavailable.connect(
            self.update_page.handle_daemon_unavailable
        )
        self.updater_worker.daemon_restarting.connect(
            self.update_page.handle_daemon_restarting
        )
        self.controlPanel.lock_ui.connect(self.set_ui_lock)
        self.updater_worker.request_reconnect.connect(self._on_post_update_reconnect)
        self.updater_worker.proxy_connected.connect(
            self.update_page._request_status_debounced
        )
        self.ws.connected_signal.connect(self._on_moonraker_connected_post_update)
        self.update_page.request_update.connect(self.updater_worker.trigger_update)
        self.update_page.request_status.connect(self.updater_worker.trigger_status)
        self.update_page.request_cancel.connect(self.updater_worker.trigger_cancel)
        self.update_page.request_reboot.connect(self.mc.machine_restart)
        self.update_page.reboot_needed.connect(self.on_reboot_needed)
        self.update_page.update_available.connect(self.on_update_available)
        self.update_page.call_load_panel.connect(self.show_loadscreen)
        self.update_page.disable_popups.connect(self.popup_toggle)
        self.update_page.update_back_btn.clicked.connect(self.update_page.hide)
        self.updater_worker.step_complete.connect(self.update_page.handle_step_complete)
        self.updater_worker.error_occurred.connect(
            self.update_page.handle_error_occurred
        )
        self.updater_worker.update_rejected.connect(
            self.update_page.handle_update_rejected
        )
        self.updater_worker.rollback_done.connect(self.update_page.handle_rollback_done)
        self.updater_worker.recover_started.connect(
            self.update_page.handle_recover_started
        )
        self.updater_worker.recover_done.connect(self.update_page.handle_recover_done)
        self.utilitiesPanel.show_update_page.connect(self.show_update_page)
        self.conn_window.update_button_clicked.connect(self.show_update_page)
        self.extruder_temp_display.display_format = "upper_downer"
        self.bed_temp_display.display_format = "upper_downer"

        self.controlPanel.call_load_panel.connect(self.show_loadscreen)
        self.filamentPanel.call_load_panel.connect(self.show_loadscreen)
        self.printPanel.call_load_panel.connect(self.show_loadscreen)
        self.utilitiesPanel.call_load_panel.connect(self.show_loadscreen)
        self.conn_window.call_load_panel.connect(self.show_loadscreen)

        self.filamentPanel.request_change_tab.connect(self.global_change_tab)
        self.printPanel.request_change_tab.connect(self.global_change_tab)

        self.loadscreen = BasePopup(self, floating=False, dialog=False)
        self.loadwidget = LoadingOverlayWidget(
            self, LoadingOverlayWidget.AnimationGIF.DEFAULT
        )
        self.loadscreen.add_widget(self.loadwidget)
        self.controlPanel.toggle_conn_page.connect(self.conn_window.set_toggle)
        self.cancelpage = CancelPage(self)
        self.cancelpage.request_file_info.connect(self.file_data.on_request_fileinfo)
        self.cancelpage.run_gcode.connect(self.ws.api.run_gcode)
        self.printer.print_stats_update[str, str].connect(
            self.cancelpage.on_print_stats_update
        )
        self.printer.print_stats_update[str, dict].connect(
            self.cancelpage.on_print_stats_update
        )
        self.printer.print_stats_update[str, float].connect(
            self.cancelpage.on_print_stats_update
        )
        self.file_data.fileinfo.connect(self.cancelpage._show_screen_thumbnail)
        # Reprint takes the fresh-print path: same unloaded check and full reset.
        self.cancelpage.reprint_start.connect(self.printPanel.start_print)
        self.printPanel.call_cancel_panel.connect(self.handle_cancel_print)
        self.printer.display_update.connect(self._handle_display_status)

        # Source of truth for job activity; keeps print tab off the main page mid-job.
        self._print_state = "standby"
        self._print_state_known = False
        self.printer.print_stats_update[str, str].connect(self._track_print_state)

        self.print_status = "idle"
        # Plugged-in devices whose printer.cfg template waits for the user's
        # OK (the question waits for the end of a running print), and the
        # ones the open popup is asking about.
        self._pending_device_confirm: list[str] = []
        self._device_confirm_names: list[str] = []
        self._device_config_popup: BasePopup | None = None
        # printer.cfg changed for a device; Klipper must restart to load it.
        self._device_restart_pending = False
        # Killing Klippy while a heater pin is driven trips the MCU's max_duration shutdown.
        self._heater_levels: dict[tuple[str, str], float] = {}
        # Restart waits until the print-finished screen closes.
        self._finish_screen_hold = False
        # hideEvent also fires when an ancestor hides; nothing hides MainWindow at runtime.
        self.cancelpage.hidden.connect(self._release_finish_screen_hold)
        # Reprint sends SDCARD_RESET_FILE first; its standby must not restart Klipper under the new job.
        self._reprint_hold = QtCore.QTimer(self)
        self._reprint_hold.setSingleShot(True)
        # Upper bound for the reprint to reach "printing"; a refused start must not hold forever.
        self._reprint_hold.setInterval(30_000)
        self._reprint_hold.timeout.connect(self._try_device_config_restart)
        self.cancelpage.reprint_start.connect(self._on_reprint_requested)
        # Shut down since the change: the operator's Firmware Restart re-reads printer.cfg.
        self._config_reload_on_ready = False
        self.chamber_temp_display.hide()

        if self.config.has_section("server"):
            self.bo_ws_startup.emit()
        self.reset_tab_indexes()
        self.conn_window.show()
        self.update_page.hold_for_deploy()
        # Last: Qt drops signals emitted before their slots are connected
        self.updater_worker.start()

    def showEvent(self, a0: QtGui.QShowEvent | None) -> None:
        """Apply a loadscreen request that arrived before the window was shown."""
        super().showEvent(a0)
        if self._early_loadscreen is not None:
            # The show event precedes the native map, so wait for the next loop pass.
            QtCore.QTimer.singleShot(0, self._flush_early_loadscreen)

    def _flush_early_loadscreen(self) -> None:
        """Show or hide the loadscreen as the last pre-show request asked."""
        if self._early_loadscreen is None:
            return
        show, msg = self._early_loadscreen
        self._early_loadscreen = None
        self._apply_loadscreen(show, msg)

    def _apply_loadscreen(self, show: bool, msg: str) -> None:
        """Set the loadscreen message and visibility."""
        self.loadwidget.set_status_message(msg)
        if show:
            self.loadscreen.show()
        else:
            self.loadscreen.hide()

    @QtCore.pyqtSlot(str, str, name="handleDisplayUpdate")
    @QtCore.pyqtSlot(str, float, name="handleDisplayUpdate")
    def _handle_display_status(self, name, value: str | float) -> None:
        if isinstance(value, str):
            if value == "" or value.isspace():
                return
            self.show_notifications.emit("M117", str(value), Severity.INFO.value, True)

    @QtCore.pyqtSlot(bool, name="show-cancel-page")
    def handle_cancel_print(self, show: bool = True):
        """Slot for displaying update Panel"""
        if not show:
            self.cancelpage.hide()
            return
        # Set before the deferred show: _track_print_state runs next.
        self._finish_screen_hold = True
        # Defer so a concurrent E-stop (klippy shutdown) is seen before we decide.
        QtCore.QTimer.singleShot(0, self._show_cancel_page_if_operational)

    def _show_cancel_page_if_operational(self) -> None:
        # E-stop/shutdown aborts the print with an error too; the connection page handles that, not the cancel page.
        if not self._klippy_ready:
            self._release_finish_screen_hold()
            return
        self.cancelpage.setGeometry(0, 0, self.width(), self.height())
        self.cancelpage.raise_()
        self.cancelpage.updateGeometry()
        self.cancelpage.repaint()
        self.cancelpage.show()

    @QtCore.pyqtSlot(bool, str, bool, name="show-load-page")
    def show_loadscreen(
        self, show: bool = True, msg: str = "", force: bool = False
    ) -> None:
        """Show or hide the loading overlay, guarded by the calling panel's visibility."""
        _sender = self.sender()
        if not force:
            if _sender is self.update_page:
                self._update_in_progress = show
                if not show:
                    # A boot-sync restart deferred by the update has no other retry.
                    QtCore.QTimer.singleShot(0, self._try_device_config_restart)
            elif _sender is self.conn_window and not show:
                QtCore.QTimer.singleShot(0, self._retry_device_restart_after_manual)
            if not show and (
                self._post_update_reconnect
                or self._update_in_progress
                or self._klipper_auto_restart_pending
            ):
                return
            # Only the connection page may hide its restart overlay
            if (
                not show
                and self.conn_window.owns_overlay
                and _sender is not self.conn_window
            ):
                return

            if _sender == self.filamentPanel:
                if not self.filamentPanel.isVisible():
                    return
            if _sender == self.controlPanel:
                if not self.controlPanel.isVisible():
                    return
            if _sender == self.printPanel:
                if not self.printPanel.isVisible():
                    return
            if _sender == self.utilitiesPanel:
                if not self.utilitiesPanel.isVisible():
                    return

        if not self.isVisible():
            # No window manager on the device: a popup mapped first stays under us.
            self._early_loadscreen = (show, msg)
            return
        self._early_loadscreen = None
        self._apply_loadscreen(show, msg)

    @QtCore.pyqtSlot(bool, name="show-update-page")
    def show_update_page(self, fullscreen: bool):
        """Slot for displaying update Panel"""
        if not fullscreen:
            self.update_page.setParent(self.main_content_widget)
            current_index = self.main_content_widget.currentIndex()
            tab_rect = self.main_content_widget.tabBar().tabRect(current_index)
            width = tab_rect.width()
            _parent_size = self.update_page.parent().size()
            self.update_page.setGeometry(
                width, 0, _parent_size.width() - width, _parent_size.height()
            )
        else:
            self.update_page.setParent(self)
            self.update_page.setGeometry(0, 0, self.width(), self.height())

        self.update_page.raise_()
        self.update_page.updateGeometry()
        self.update_page.repaint()
        self.update_page.show()

    @QtCore.pyqtSlot(str, name="on-klippy-state")
    def _on_klippy_state(self, state: str) -> None:
        self._klippy_ready = state == "ready"
        self._klippy_state = state
        was_ready = self._klippy_settled_state == "ready"
        if state in ("ready", "shutdown", "error"):
            self._klippy_settled_state = state
        if state != "ready":
            # print_stats is re-reported once Klipper is ready again.
            self._print_state_known = False
            self._heater_levels.clear()
        if state == "disconnected":
            self._klipper_disconnect_grace.start()
        else:
            self._klipper_disconnect_grace.stop()
        if state == "shutdown":
            self._config_reload_on_ready = self._device_restart_pending
        elif state in ("ready", "error") and self._config_reload_on_ready:
            self._config_reload_on_ready = False
            # Every route back to ready (FIRMWARE_RESTART, RESTART, service restart) re-reads printer.cfg.
            if state == "ready" and self._device_restart_pending:
                _logger.info("Firmware Restart loaded the new device config")
                self._device_restart_pending = False
        if state == "shutdown":
            # Reconnects re-report an old shutdown; only ready -> shutdown is an E-stop.
            if self._update_in_progress and was_ready:
                _logger.warning("Klipper E-stop detected, cancelling active update")
                self.updater_worker.trigger_cancel()
        elif state == "ready" and self._klipper_auto_restart_pending:
            _logger.info("Klipper back online after auto-restart")
            self._klipper_auto_restart_pending = False
            self._klipper_restart_timeout.stop()
            if not self._post_update_reconnect:
                self.loadscreen.hide()
        self._try_device_config_restart()
        self._prompt_device_confirmation()

    @QtCore.pyqtSlot(name="auto-restart-klipper")
    def _auto_restart_klipper(self) -> None:
        """Restart the klipper service once it stays disconnected past the grace."""
        if self.conn_window.manual_restart_pending:
            # Re-arm so recovery still runs if the manual restart gives up
            self._klipper_disconnect_grace.start()
            return
        if (
            self._klipper_auto_restart_pending
            or self._update_in_progress
            or not self.ws.connected
        ):
            return
        _logger.info("Klipper disconnected — auto-restarting service")
        self._begin_klipper_restart()
        self.ws.api.restart_service("klipper")

    def _begin_klipper_restart(self) -> None:
        """Mark a Klipper restart in flight so "disconnected" won't restart it again"""
        self._klipper_auto_restart_pending = True
        self.loadwidget.set_status_message("Restarting Klipper...")
        self.loadscreen.show()
        self._klipper_restart_timeout.start()

    @QtCore.pyqtSlot(name="arm-health-bless")
    def _arm_health_bless(self) -> None:
        """On first moonraker connect, arm a one-shot to bless this build as healthy."""
        if self._bless_armed:
            return
        self._bless_armed = True
        QtCore.QTimer.singleShot(60_000, self._emit_health_bless)

    @QtCore.pyqtSlot(name="emit-health-bless")
    def _emit_health_bless(self) -> None:
        """Bless the running build if moonraker is still reachable after the debounce."""
        if not getattr(self.ws, "connected", False):
            _logger.info("health bless skipped: moonraker not connected")
            return
        if CrashHandler.bless_withheld():
            _logger.warning("health bless skipped: run degraded by repeated faults")
            return
        _logger.info("health bless: marking current build as known-good")
        self.updater_worker.trigger_bless()

    @QtCore.pyqtSlot(name="on-reboot-needed")
    def on_reboot_needed(self) -> None:
        """Notify the user and open the update page when a reboot is needed."""
        self.show_notifications.emit(
            "updater",
            UpdatePage.REBOOT_NOTE,
            Severity.WARNING.value,
            False,
        )
        # Open above the connection page, which covers the tabs
        self.show_update_page(self.conn_window.isVisible())

    def notify_selfheal_fault(self) -> None:
        """Tell the user once per start that automatic recovery gave up on this build."""
        marker = read_fault_marker()
        if marker is None:
            return
        _logger.warning("self-heal fault marker present: %s", marker)
        self.show_notifications.emit(
            "updater",
            self._selfheal_fault_text(marker),
            Severity.WARNING.value,
            False,
        )

    @staticmethod
    def _selfheal_fault_text(marker: dict[str, str | float | None]) -> str:
        """User-facing notice; the raw reason stays in the log."""
        details = []
        sha = marker.get("sha")
        if isinstance(sha, str) and sha:
            details.append(f"build {sha[:8]}")
        ts = marker.get("ts")
        if isinstance(ts, float):
            try:
                details.append(datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M"))
            except (OverflowError, OSError, ValueError):
                pass  # unreadable time: notice still useful without it
        when = f" ({', '.join(details)})" if details else ""
        return (
            f"The screen kept restarting and automatic recovery stopped{when}. "
            "It is running now; if it happens again, contact support@blockstec.com."
        )

    @QtCore.pyqtSlot(name="on-klipper-restart-timeout")
    def _on_klipper_restart_timeout(self) -> None:
        _logger.warning(
            "Klipper auto-restart timed out after 30 s — showing connection page"
        )
        self._klipper_auto_restart_pending = False
        self.loadscreen.hide()

    @QtCore.pyqtSlot(name="on-cancel-print")
    def on_cancel_print(self):
        """Slot for cancel print signal"""
        self.enable_tab_bar()
        try:
            self.extruder_temp_display.clicked.disconnect()
            self.bed_temp_display.clicked.disconnect()
        except TypeError:
            pass
        self.extruder_temp_display.clicked.connect(
            lambda: self.global_change_page(
                self.main_content_widget.indexOf(self.controlTab),
                self.controlPanel.indexOf(self.controlPanel.temperature_page),
            )
        )
        self.bed_temp_display.clicked.connect(
            lambda: self.global_change_page(
                self.main_content_widget.indexOf(self.controlTab),
                self.controlPanel.indexOf(self.controlPanel.temperature_page),
            )
        )

    @QtCore.pyqtSlot(name="on-updater-unavailable")
    def on_updater_unavailable(self) -> None:
        """Handle updater daemon going offline: dismiss loading overlay and hide update page."""
        _logger.warning(
            "updater daemon unavailable: clearing flags (update_in_progress=%s, post_update_reconnect=%s)",
            self._update_in_progress,
            self._post_update_reconnect,
        )
        self._post_update_reconnect = False
        self._update_in_progress = False
        self._reconnect_timer.stop()
        # update_page.handle_daemon_unavailable (connected to the same signal)
        # resets the page; routing through handle_busy_changed here would issue
        # a status request that fails and re-emits daemon_unavailable — a storm.
        self.show_loadscreen(False, "")

    @QtCore.pyqtSlot(name="on-post-update-reconnect")
    def _on_post_update_reconnect(self) -> None:
        """Called when an update finishes: hold the loading screen and retry Moonraker until it's up."""
        _logger.debug(
            "_on_post_update_reconnect: ws.connected=%s update_in_progress=%s",
            self.ws.connected,
            self._update_in_progress,
        )
        if self.ws.connected:
            # Moonraker never restarted — overlay will be dismissed by handle_status_ready
            # once the post-update status refresh completes (via _post_update_status_pending).
            return
        self._post_update_reconnect = True
        self._reconnect_retries = 0
        self.loadwidget.set_status_message("Reconnecting...")
        self.ws.retry_wb_conn()
        self._reconnect_timer.start()

    _MAX_RECONNECT_RETRIES: int = 10  # 10 × 15 s = 2.5 min before giving up

    @QtCore.pyqtSlot(name="on-reconnect-timer")
    def _on_reconnect_timer(self) -> None:
        if not self._post_update_reconnect:
            self._reconnect_timer.stop()
            return
        if self.ws.connected:
            _logger.debug("post-update: Moonraker reconnected, hiding loadscreen")
            self._post_update_reconnect = False
            self._update_in_progress = False
            self._reconnect_retries = 0
            self._reconnect_timer.stop()
            self.loadscreen.hide()
            return
        self._reconnect_retries += 1
        if self._reconnect_retries >= self._MAX_RECONNECT_RETRIES:
            _logger.warning(
                "post-update reconnect gave up after %d retries",
                self._reconnect_retries,
            )
            self._post_update_reconnect = False
            self._update_in_progress = False
            self._reconnect_timer.stop()
            self.loadscreen.hide()
            return
        _logger.info(
            "post-update reconnect retry %d/%d",
            self._reconnect_retries,
            self._MAX_RECONNECT_RETRIES,
        )
        self.ws.retry_wb_conn()

    @QtCore.pyqtSlot(name="on-moonraker-connected-post-update")
    def _on_moonraker_connected_post_update(self) -> None:
        if self._post_update_reconnect:
            _logger.info("Moonraker reconnected after update, hiding loading screen")
            self._post_update_reconnect = False
            self._update_in_progress = False
            self._reconnect_retries = 0
            self._reconnect_timer.stop()
            self.loadscreen.hide()

    @QtCore.pyqtSlot(bool, name="update-available")
    def on_update_available(self, state: bool = False):
        """Signal render for red dot on utilities tab icon and Update button"""
        self.main_content_widget.setNotification(3, state)
        self.utilitiesPanel.up_update_btn.setShowNotification(state)
        self.repaint()

    def enable_tab_bar(self) -> bool:
        """Enables the tab bar

            `This method is only used when a print job is ongoing, so the printTab is never disabled`

        Returns:
            bool: True if the TabBar was disabled
        """

        self.main_content_widget.setTabEnabled(
            self.main_content_widget.indexOf(self.controlTab), True
        )
        self.main_content_widget.setTabEnabled(
            self.main_content_widget.indexOf(self.utilitiesTab), True
        )
        return all(
            [
                not self.main_content_widget.isTabEnabled(
                    self.main_content_widget.indexOf(self.controlTab)
                ),
                not self.main_content_widget.isTabEnabled(
                    self.main_content_widget.indexOf(self.utilitiesTab)
                ),
            ]
        )

    def disable_tab_bar(self) -> bool:
        """Disables the tab bar so to not change the tab.

        `This method is only used when a print job is ongoing, so the printTab is never disabled`


        ---

        Returns:
            boolean: True if the TabBar was disabled
        """
        self.main_content_widget.setTabEnabled(
            self.main_content_widget.indexOf(self.controlTab), False
        )
        self.main_content_widget.setTabEnabled(
            self.main_content_widget.indexOf(self.utilitiesTab), False
        )
        return all(
            [
                not self.main_content_widget.isTabEnabled(
                    self.main_content_widget.indexOf(self.controlTab)
                ),
                not self.main_content_widget.isTabEnabled(
                    self.main_content_widget.indexOf(self.utilitiesTab)
                ),
            ]
        )

    @QtCore.pyqtSlot(list, name="on-device-config-confirmation-required")
    def on_device_confirmation_required(self, profiles: list) -> None:
        """Ask whether printer.cfg should be configured for newly plugged-in devices.

        Nothing is written until the user confirms (device_config_accepted).
        The question waits while a job is running or popups are disabled.
        """
        _logger.info("Device configuration prompt requested for %s", profiles)
        for name in profiles:
            if (
                name not in self._pending_device_confirm
                and name not in self._device_confirm_names
            ):
                self._pending_device_confirm.append(name)
        self._prompt_device_confirmation()

    def _device_prompt_blocked(self) -> str:
        """Why the device prompt has to wait ('' when it can be shown)."""
        if self._is_job_active() or self.print_status == "printing":
            return "a job is running"
        if self._popup_toggle:
            return "popups are disabled"
        if self._update_in_progress:
            return "an update is running"
        return ""

    def _prompt_device_confirmation(self) -> None:
        if not self._pending_device_confirm:
            return
        reason = self._device_prompt_blocked()
        if reason:
            _logger.info(
                "Device configuration prompt for %s deferred: %s",
                self._pending_device_confirm,
                reason,
            )
            return
        try:
            self._show_device_confirmation()
        except Exception:  # noqa: BLE001  # pylint: disable=broad-except
            # Optional prompt: never let it take the screen down.
            _logger.exception("Could not show the device configuration prompt")

    def _show_device_confirmation(self) -> None:
        self._device_confirm_names.extend(self._pending_device_confirm)
        self._pending_device_confirm = []
        if self._device_config_popup is None:
            self._device_config_popup = BasePopup(self, floating=True)
            self._device_config_popup.accepted.connect(self._on_device_config_accept)
            self._device_config_popup.rejected.connect(self._on_device_config_decline)
        devices = ", ".join(n.upper() for n in self._device_confirm_names)
        restart = (
            "and restart Klipper when the\nprint-finished screen is closed?"
            if self._finish_screen_hold
            else "and restart Klipper?"
        )
        self._device_config_popup.set_message(
            f"New device detected: {devices}\n"
            f"Update the printer configuration for it\n{restart}"
        )
        self._device_config_popup.confirm_button_text("Configure")
        self._device_config_popup.cancel_button_text("Not now")
        if not self._device_config_popup.isVisible():
            self._device_config_popup.open()
        _logger.info("Device configuration prompt shown for %s", devices)

    @QtCore.pyqtSlot(name="on-device-config-accept")
    def _on_device_config_accept(self) -> None:
        names, self._device_confirm_names = self._device_confirm_names, []
        if names:
            self.device_config_accepted.emit(names)

    @QtCore.pyqtSlot(name="on-device-config-decline")
    def _on_device_config_decline(self) -> None:
        names, self._device_confirm_names = self._device_confirm_names, []
        if names:
            self.device_config_declined.emit(names)

    @QtCore.pyqtSlot(list, name="on-device-config-changed")
    def on_device_config_changed(self, profiles: list) -> None:
        """printer.cfg was updated for plugged-in devices: restart Klipper."""
        _logger.info("printer.cfg updated for %s", ", ".join(profiles))
        self.request_klipper_restart()

    def request_klipper_restart(self) -> None:
        """Restart Klipper as soon as it is safe (never during a job)."""
        self._device_restart_pending = True
        self._config_reload_on_ready = self._klippy_state == "shutdown"
        self._try_device_config_restart()

    def _device_restart_blocked(self) -> str:
        """Why the Klipper restart has to wait ('' when it can go ahead)."""
        if self._klippy_state is None:
            return "Klipper state not known yet"
        if self._klippy_state == "ready" and not self._print_state_known:
            return "print state not known yet"
        if self._is_job_active() or self.print_status == "printing":
            return "a job is running"
        if self._heater_on():
            return "a heater is on"
        if self._config_reload_on_ready:
            # A service restart cannot clear an MCU shutdown, and E-stops never auto-recover.
            return "Klipper is shut down, waiting for the operator's Firmware Restart"
        if self._finish_screen_hold:
            return "the print-finished screen is open"
        if self._reprint_hold.isActive():
            return "a reprint is starting"
        if self._update_in_progress:
            return "an update is running"
        if self._klipper_auto_restart_pending:
            return "a Klipper restart is already in progress"
        if self.conn_window.manual_restart_pending:
            return "a restart from the connection page is in progress"
        return ""

    def _heater_on(self) -> bool:
        return any(level > 0 for level in self._heater_levels.values())

    @QtCore.pyqtSlot(str, str, float, name="track-heater")
    def _track_heater(self, name: str, field: str, value: float) -> None:
        """Record heater target and power; a held Klipper restart retries once all are off."""
        if field not in ("target", "power"):
            return
        was_on = self._heater_on()
        self._heater_levels[(name, field)] = value
        if was_on and not self._heater_on():
            # Klipper reports power 0 before the MCU has applied it; let it land first.
            QtCore.QTimer.singleShot(
                self.HEATER_OFF_SETTLE_MS, self._try_device_config_restart
            )

    @QtCore.pyqtSlot(name="retry-device-restart-after-manual")
    def _retry_device_restart_after_manual(self) -> None:
        """Retry a device restart deferred by a manual restart."""
        # server.info reports ready after notify_klippy_ready; _on_klippy_state retries then
        if self.klippy_status.state == "ready" and self._klippy_state != "ready":
            return
        self._try_device_config_restart()

    @QtCore.pyqtSlot(name="try-device-config-restart")
    def _try_device_config_restart(self) -> None:
        if not self._device_restart_pending:
            return
        reason = self._device_restart_blocked()
        if reason:
            _logger.info("Klipper restart for new device config deferred: %s", reason)
            return
        # A service restart (not FIRMWARE_RESTART) works whatever state
        # Klippy is in, including when the old config kept it from starting.
        if not self.ws.api.restart_service("klipper"):
            _logger.warning(
                "Klipper restart for new device config deferred: "
                "Moonraker not connected"
            )
            return
        _logger.info("Restarting Klipper to load the new device config")
        self._device_restart_pending = False
        self._begin_klipper_restart()

    def _release_finish_screen_hold(self) -> None:
        """The finished screen closed or never opened: let a held Klipper restart run."""
        if self._finish_screen_hold:
            self._finish_screen_hold = False
            self._try_device_config_restart()

    @QtCore.pyqtSlot(str, name="on-reprint-requested")
    def _on_reprint_requested(self, _filename: str) -> None:
        """Hold a pending Klipper restart until the reprint reports printing."""
        self._reprint_hold.start()

    @QtCore.pyqtSlot(bool, name="toggle-popups")
    def popup_toggle(self, toggle: bool) -> None:
        """Toggles app popups"""
        self._popup_toggle = toggle
        if not toggle:
            self._prompt_device_confirmation()

    @QtCore.pyqtSlot(bool, name="set-ui-lock")
    def set_ui_lock(self, locked: bool) -> None:
        """Lock or unlock navigation during calibration.

        Disables all tabs except controlTab (where calibration lives), so the
        user cannot navigate away mid-calibration.
        """
        for tab in (
            self.printTab,
            self.filamentTab,
            self.utilitiesTab,
        ):
            self.main_content_widget.setTabEnabled(
                self.main_content_widget.indexOf(tab), not locked
            )

    @QtCore.pyqtSlot(str, str, name="track_print_state")
    def _track_print_state(self, field: str, value: str) -> None:
        """Track ``print_stats.state`` as the source of truth for job activity."""
        if field == "state":
            self._print_state = value
            self._print_state_known = True
            if value == "printing":
                self._reprint_hold.stop()
            if not self._is_job_active():
                self._try_device_config_restart()
                self._prompt_device_confirmation()

    def _is_job_active(self) -> bool:
        """True while a job occupies the printer; paused included so runout pauses hold the page."""
        return self._print_state in ("printing", "paused")

    def _print_tab_index(self) -> int:
        """Tab index of the print tab in the main content widget."""
        return self.main_content_widget.indexOf(self.printTab)

    def _job_status_index(self) -> int:
        """Panel index of the job-status page inside the print tab."""
        return self.printPanel.indexOf(self.printPanel.jobStatusPage_widget)

    def _main_print_index(self) -> int:
        """Panel index of the main print page inside the print tab."""
        return self.printPanel.indexOf(self.printPanel.print_page)

    def _guard_print_panel(self, tab_index: int, panel_index: int) -> int:
        """Redirect the main print page to job status while a job is active."""
        if (
            tab_index == self._print_tab_index()
            and panel_index == self._main_print_index()
            and self._is_job_active()
        ):
            return self._job_status_index()
        return panel_index

    def reset_tab_indexes(self):
        """
        Used to grantee all tabs reset to their
        first page once the user leaves the tab
        """
        self.filamentPanel.setCurrentIndex(0)

        if self._is_job_active():
            self.printPanel.setCurrentIndex(self._job_status_index())
            return
        self.printPanel.setCurrentIndex(0)
        self.controlPanel.setCurrentIndex(0)
        self.utilitiesPanel.setCurrentIndex(0)
        self.networkPanel.setCurrentIndex(0)

    def current_panel_index(self) -> int:
        """Helper function to get the index of the current page in the current tab

        Returns:
            int: The index os the page
        """
        match self.main_content_widget.currentIndex():
            case 0:
                return self.printPanel.currentIndex()
            case 1:
                return self.filamentPanel.currentIndex()
            case 2:
                return self.controlPanel.currentIndex()
            case 3:
                return self.utilitiesPanel.currentIndex()
        return -1

    def set_current_panel_index(self, panel_index: int) -> None:
        """Helper function to set the index of the current page in the current tab

        Args:
            panel_index (int): The index of the page we want to go to
        """
        match self.main_content_widget.currentIndex():
            case 0:
                self.printPanel.setCurrentIndex(panel_index)
            case 1:
                self.filamentPanel.setCurrentIndex(panel_index)
            case 2:
                self.controlPanel.setCurrentIndex(panel_index)
            case 3:
                self.utilitiesPanel.setCurrentIndex(panel_index)

    @QtCore.pyqtSlot(int)
    def change_wifi_icon(self, icon_key: int) -> None:
        """Change the icon of the netowrk by a key enum match

        Args:
            icon_key (int): WifiIconKey mapping for the current network state
        """
        self.wifi_button.setPixmap(HeaderWifiIconProvider.get_pixmap(icon_key))

    @QtCore.pyqtSlot(int, int, name="request-change-page")
    def global_change_page(self, tab_index: int, panel_index: int) -> None:
        """Changes panels pages globally

        Args:
            tab_index (int): The tab index of the panel
            panel_index (int): The index of the panel page
        """
        if not isinstance(tab_index, int):
            _logger.debug(
                "Tab index argument expected type int, got %s", str(type(tab_index))
            )
        if not isinstance(panel_index, int):
            _logger.debug(
                "Panel page index expected type int, %s", str(type(panel_index))
            )

        self.show_loadscreen(False)
        panel_index = self._guard_print_panel(tab_index, panel_index)
        current_page = [
            self.main_content_widget.currentIndex(),
            self.current_panel_index(),
        ]
        requested_page = [tab_index, panel_index]
        if requested_page == current_page:
            _logger.debug("User is already on the requested page")
            return
        self.index_stack.append(current_page)
        self.main_content_widget.setCurrentIndex(tab_index)
        self.set_current_panel_index(panel_index)
        _logger.debug(
            f"Requested page change -> Tab index : {requested_page[0]} | panel index : {requested_page[1]}",
        )

    def global_change_tab(self, tab_index: int) -> None:
        """Changes the current tab while keeping the current panel page index if possible

        Args:
            tab_index (int): The index of the tab to change to
        """
        if not isinstance(tab_index, int):
            _logger.debug(
                "Tab index argument expected type int, got %s", str(type(tab_index))
            )
            return
        self.main_content_widget.setCurrentIndex(tab_index)
        _logger.debug(
            f"Requested tab change -> Tab index : {tab_index}",
        )

    @QtCore.pyqtSlot(name="request-back")
    def global_back(self) -> None:
        """Requests to go back a page globally"""
        if not bool(self.index_stack):
            _logger.debug("Index stack is empty, cannot go back any further")
            return
        _tab, _panel = self.index_stack[-1]
        _panel = self._guard_print_panel(_tab, _panel)
        self.main_content_widget.setCurrentIndex(_tab)
        self.set_current_panel_index(_panel)
        self.index_stack.pop()  # Remove the last position.
        _logger.debug("Successfully went back a page.")

    @QtCore.pyqtSlot(int, list, name="forget-pages")
    def forget_pages(self, tab_index: int, panels: list[int]) -> None:
        """Drop back-history entries of pages whose content is gone."""
        kept: list[list[int]] = []
        for entry in self.index_stack:
            gone = entry[0] == tab_index and entry[1] in panels
            if not gone and (not kept or kept[-1] != entry):  # no Back to the same page
                kept.append(entry)
        self.index_stack.clear()
        self.index_stack.extend(kept)

    @QtCore.pyqtSlot(name="bo-start-websocket-connection")
    def bo_start_websocket_connection(self) -> None:
        """Starts the Websocket connection with moonraker"""
        self.ws.start()
        self.ws.try_connection()

    def messageReceivedEvent(self, event: events.WebSocketMessageReceived) -> None:
        """Dispatch a websocket message to the handler for its method's route."""
        _method = event.method
        _data = event.data
        _metadata = event.metadata
        if not _method:
            return
        if _method.startswith("notify_klippy_"):
            route = "notify_klippy"
        elif not _data:
            return
        else:
            route = _method.split(".")[0]
        method_handle = f"_handle_{route}_message"
        if hasattr(self, method_handle):
            obj = getattr(self, method_handle)
            if callable(obj):
                obj(_method, _data, _metadata)

    @api_handler
    def _handle_server_message(self, method, data, metadata) -> None:
        """Route file-related WebSocket messages to the Files subsystem."""
        if "file" in method:
            file_data_event = events.ReceivedFileData(data, method, metadata)
            try:
                QtWidgets.QApplication.postEvent(self.file_data, file_data_event)
            except Exception as e:
                _logger.error(
                    (
                        "Error posting event for file related information",
                        "received from websocket | error message received: %s",
                    ),
                    str(e),
                )

    @api_handler
    def _handle_machine_message(self, method, data, metadata) -> None:
        """Route machine-state WebSocket messages to the update signal."""
        if "ok" in data:
            return
        if "update" in method:
            # Same behaviour as the old ("status" or "refresh"), which never matched refresh
            if "status" in method:
                self.on_update_message.emit(dict(data))

    @api_handler
    def _handle_notify_update_response_message(self, method, data, metadata) -> None:
        """Handle update response messages"""
        self.on_update_message.emit(
            dict(dict(data.get("params", {})[0]))
        )  # Also necessary, notify klippy can also signal update complete

    @api_handler
    def _handle_notify_update_refreshed_message(self, method, data, metadata) -> None:
        """Handle update refreshed messages"""
        self.on_update_message.emit(dict(data.get("params", {})[0]))

    @api_handler
    def _handle_printer_message(self, method, data, metadata) -> None:
        """Handle Printer messages"""
        if "print" in method:
            if "start" in method and "ok" in data:
                self.printer_state_signal.emit("printing")
            elif "pause" in method and "ok" in data:
                self.printer_state_signal.emit("paused")
            elif "resume" in method and "ok" in data:
                self.printer_state_signal.emit("printing")
            elif "cancel" in method and "ok" in data:
                self.printer_state_signal.emit("canceled")
        if "objects" in method:
            if "list" in method:
                _object_list: list = data["objects"]
                self.query_object_list[list].emit(_object_list)
            if "subscribe" in method:
                _objects_response_list = [data["status"], data["eventtime"]]
                self.printer_object_report_signal[list].emit(_objects_response_list)
            if "query" in method:
                if isinstance(data["status"], dict):
                    _object_report_list = [data["status"], data["eventtime"]]
                    self.printer_object_report_signal[list].emit(_object_report_list)

    @api_handler
    def _handle_notify_klippy_message(self, method, data, metadata) -> None:
        """Route notify_klippy_* to KlippyStatus (KlipperScreen notification_handler)."""
        state = method.removeprefix("notify_klippy_")
        try:
            self.klippy_status.on_klippy_notify(state)
        except Exception:
            # Raised out of a Qt event override, PyQt6 aborts the whole app.
            _logger.exception("KlippyStatus failed on notify_klippy_%s", state)

    @api_handler
    def _handle_notify_filelist_changed_message(self, method, data, metadata) -> None:
        """Handle websocket file list messages"""
        self.file_data.handle_filelist_changed(data)

    @api_handler
    def _handle_notify_service_state_changed_message(
        self, method, data, metadata
    ) -> None:
        """Notify only when a service fails; routine start/stop transitions are noise."""
        entry = data.get("params")
        if not entry or self._popup_toggle:
            return
        # Mainsail stores these silently and KlipperScreen ignores them: every boot and restart emits several.
        for service_name, service_info in entry[0].items():
            if service_info.get("active_state") == "failed":
                self.show_notifications.emit(
                    "mainwindow",
                    f"{service_name} service failed",
                    Severity.WARNING.value,
                    False,
                )

    def _emit_filtered_notification(
        self,
        source: MessageSource,
        text: str,
        *,
        source_id: str = "mainwindow",
        fallback: bool,
        show_popup: bool,
    ) -> bool:
        rule = match_message(source, text)

        if rule is not None:
            if rule.severity == Severity.IGNORE:
                return True
            if rule.severity == Severity.ERROR:
                self._clear_overlay_for_error()

            self.show_notifications.emit(
                source_id, rule.full_display, rule.severity.value, show_popup
            )
            return True

        elif fallback:
            self.show_notifications.emit(
                source_id, text, Severity.ERROR.value, show_popup
            )
            self._clear_overlay_for_error()
            return True
        return False

    def _clear_overlay_for_error(self) -> None:
        """Drop the loading overlay for an error unless an update or restart holds it."""
        if not (
            self._update_in_progress
            or self._post_update_reconnect
            or self.conn_window.owns_overlay
        ):
            self.show_loadscreen(False, "", True)
        self.in_case_error.emit()

    @QtCore.pyqtSlot(str, str, int, bool)
    def _on_probe_notification(
        self, _source: str, text: str, _severity: int, show_popup: bool
    ) -> None:
        if not self._emit_filtered_notification(
            MessageSource.GCODE_ERROR,
            text,
            source_id="probe_helper",
            fallback=False,
            show_popup=show_popup,
        ):
            self._emit_filtered_notification(
                MessageSource.MOONRAKER_ERROR,
                text,
                source_id="probe_helper",
                fallback=True,
                show_popup=show_popup,
            )

    @api_handler
    def _handle_notify_gcode_response_message(self, method, data, metadata) -> None:
        """Handle websocket gcode responses messages"""
        _gcode_response = data.get("params", [])
        self.gcode_response[list].emit(_gcode_response)
        if _gcode_response:
            if self._popup_toggle:
                return
            parts = str(_gcode_response[0]).split(" ", maxsplit=1)
            if len(parts) != 2:
                return
            _gcode_msg_type, _message = parts

            if _gcode_msg_type in ["SCREEN", "echo:"]:
                self.show_notifications.emit(
                    _gcode_msg_type, _message, Severity.INFO.value, True
                )
                return
            elif _gcode_msg_type == "LOAD":
                self.show_loadscreen(True, _message, False)
                return

            elif _gcode_msg_type == "!!":
                if _message.startswith(CONSOLE_ECHO_PREFIX):
                    return  # PrintTab showed it already; the echo is for other clients
                source = MessageSource.GCODE_ERROR
                _message = macro_error_text(_message)

            else:
                return

            self._emit_filtered_notification(
                source,
                _message,
                fallback=True,
                show_popup=True,
            )

    @api_handler
    def _handle_error_message(self, method, data, metadata) -> None:
        """Handle error messages from Moonraker API."""
        self.handle_error_response[list].emit([data, metadata])
        if self._popup_toggle:
            return

        if not self._klippy_ready:
            return

        text = data.get("message", str(data)) if isinstance(data, dict) else str(data)
        lower_text = text.lower()

        if "metadata" in lower_text:
            self.file_data.handle_metadata_error(text)
            return

        if "file" in lower_text and "does not exist" in lower_text:
            return

        if "does not exist" in lower_text:
            self.printPanel.filesPage_widget.on_directory_error()

        # A refused API print start carries the full "Error evaluating ..." text.
        shown = macro_error_text(text)
        if not self._emit_filtered_notification(
            MessageSource.MOONRAKER_ERROR, shown, fallback=False, show_popup=True
        ):
            self._emit_filtered_notification(
                MessageSource.GCODE_ERROR, shown, fallback=True, show_popup=True
            )
        _logger.error(text)

    @api_handler
    def _handle_notify_cpu_throttled_message(self, method, data, metadata) -> None:
        """Handle websocket cpu throttled messages"""
        if self._popup_toggle:
            return
        try:
            flags = {
                "Under-Voltage Detected": 1 << 0,
                "Frequency Capped": 1 << 1,
                "Currently Throttled": 1 << 2,
                "Temperature Limit Active": 1 << 3,
            }
            _bits = data.get("bits", None)
            if not _bits:
                self.show_notifications.emit(
                    "mainwindow", "Cpu throttled unknown reason", 2, True
                )
                return
            _active_flags = [name for name, mask in flags.items() if _bits & mask]
            for flag in _active_flags:
                self._emit_filtered_notification(
                    MessageSource.CPU_THROTTLE, flag, fallback=True, show_popup=True
                )
        except Exception:
            logging.debug("Error emitting notification for cpu throttled notification.")
            return

    @api_handler
    def _handle_notify_status_update_message(self, method, data, metadata) -> None:
        """Handle websocket printer objects status update messages"""
        _object_report = data["params"]
        self.printer_object_report_signal[list].emit(_object_report)

    @QtCore.pyqtSlot(str, str, float, name="on-extruder-update")
    def on_extruder_update(
        self, extruder_name: str, field: str, new_value: float
    ) -> None:
        """Handles extruder printer object updates"""
        if extruder_name == "extruder":
            if field == "temperature":
                self.extruder_temp_display.setText(f"{new_value:.0f}")
            elif field == "target":
                self.extruder_temp_display.secondary_text = (
                    f"{round(int(new_value)):.0f}°C"
                )

    @QtCore.pyqtSlot(str, str, float, name="on-heater-bed-update")
    def on_heater_bed_update(self, name: str, field: str, new_value: float) -> None:
        """Handles heater_bed printer object updates"""
        if field == "temperature":
            self.bed_temp_display.setText(f"{new_value:.0f}")
        elif field == "target":
            self.bed_temp_display.secondary_text = f"{round(int(new_value)):.0f}°C"

    @QtCore.pyqtSlot(str, str, float, name="sensor_update")
    def on_temp_sensor_update(self, name: str, field: str, value: float) -> None:
        """Handles Chamber temperature if a sensor with that name exists"""
        if name == "Chamber":
            if self.chamber_temp_display.isHidden():
                self.chamber_temp_display.show()
            if field == "temperature":
                self.chamber_temp_display.setText(f"{round(int(value)):.0f}°C")
            elif field == "humidity":
                self.chamber_temp_display.setSecondaryText(f"{round(int(value)):.0f}%")

    @QtCore.pyqtSlot(str, name="set-header-filament-type")
    def set_header_filament_type(self, type: str):
        """Sets header filament text label"""
        self.filament_type_icon.setText(f"{type}")
        self.filament_type_icon.update()

    @QtCore.pyqtSlot(str, name="set-header-nozzle-diameter")
    def set_header_nozzle_diameter(self, diam: str):
        """Sets header nozzle diameter text label"""
        self.nozzle_size_icon.setText(f"{diam}mm")
        self.nozzle_size_icon.update()

    def closeEvent(self, a0: QtGui.QCloseEvent | None) -> None:
        """Handles GUI closing"""
        try:
            self.networkPanel.close()
            self.usb_manager.close()
            self.updater_worker.shutdown()
        except Exception as e:
            _logger.warning("Error shutting down: %s", e)
        self.ws.wb_disconnect()
        if a0 is None:
            return
        QtWidgets.QMainWindow.closeEvent(self, a0)
        super().closeEvent(a0)

    def event(self, event: QtCore.QEvent) -> bool:
        """Receives PyQt Events, reimplemented method from the QEvent class"""
        if event.type() == events.WebSocketMessageReceived.type():
            if isinstance(event, events.WebSocketMessageReceived):
                self.messageReceivedEvent(event)
                return True
            return False
        if event.type() == events.PrintStart.type():
            self.print_status = "printing"
            self.disable_tab_bar()
            try:
                self.extruder_temp_display.clicked.disconnect()
                self.bed_temp_display.clicked.disconnect()
            except TypeError:
                pass
            self.extruder_temp_display.clicked.connect(
                lambda: self.global_change_page(
                    self.main_content_widget.indexOf(self.printTab),
                    self.printPanel.indexOf(self.printPanel.tune_page),
                )
            )
            self.bed_temp_display.clicked.connect(
                lambda: self.global_change_page(
                    self.main_content_widget.indexOf(self.printTab),
                    self.printPanel.indexOf(self.printPanel.tune_page),
                )
            )
            return False

        if event.type() in (
            events.PrintError.type(),
            events.PrintComplete.type(),
            events.PrintCancelled.type(),
        ):
            self.print_status = "idle"
            QtCore.QTimer.singleShot(0, self._prompt_device_confirmation)
            QtCore.QTimer.singleShot(0, self._try_device_config_restart)
            if event.type() == events.PrintCancelled.type():
                self.handle_cancel_print()
            self.enable_tab_bar()
            try:
                self.extruder_temp_display.clicked.disconnect()
                self.bed_temp_display.clicked.disconnect()
            except TypeError:
                pass
            self.extruder_temp_display.clicked.connect(
                lambda: self.global_change_page(
                    self.main_content_widget.indexOf(self.controlTab),
                    self.controlPanel.indexOf(self.controlPanel.temperature_page),
                )
            )
            self.bed_temp_display.clicked.connect(
                lambda: self.global_change_page(
                    self.main_content_widget.indexOf(self.controlTab),
                    self.controlPanel.indexOf(self.controlPanel.temperature_page),
                )
            )
            return False
        return super().event(event)

    def sizeHint(self) -> QtCore.QSize:
        """Sets default size for the widget"""
        self.adjustSize()
        return QtCore.QSize(800, 480)

    def _setup_ui(self) -> None:
        """Build the main window chrome: header bar, tab widget, and tab pages."""
        self._setup_window()
        self._setup_tabs()
        self._setup_header()
        self.setCentralWidget(self.main_widget)

    def _setup_window(self) -> None:
        self.setObjectName("MainWindow")
        self.resize(800, 480)
        self.setMinimumSize(QtCore.QSize(800, 480))
        self.setMaximumSize(QtCore.QSize(1024, 600))
        palette = QtGui.QPalette()
        brush = QtGui.QBrush(QtGui.QColor(120, 120, 120))
        brush.setStyle(QtCore.Qt.BrushStyle.SolidPattern)
        palette.setBrush(
            QtGui.QPalette.ColorGroup.Disabled,
            QtGui.QPalette.ColorRole.ButtonText,
            brush,
        )
        self.setPalette(palette)
        self.setCursor(QtGui.QCursor(QtCore.Qt.CursorShape.BlankCursor))
        self.setTabletTracking(True)
        self.setLayoutDirection(QtCore.Qt.LayoutDirection.LeftToRight)
        self.setAnimated(False)

        self.main_widget = QtWidgets.QWidget(parent=self)
        self.main_widget.setObjectName("main_widget")
        self.main_widget.setMinimumSize(QtCore.QSize(800, 480))
        self.main_widget.setMaximumSize(QtCore.QSize(1024, 600))
        self.main_widget.setCursor(QtGui.QCursor(QtCore.Qt.CursorShape.BlankCursor))
        self.main_widget.setLayoutDirection(QtCore.Qt.LayoutDirection.LeftToRight)
        self.main_widget.setStyleSheet(
            "#main_widget{background-image: url(:/background/media/1st_background.png);}"
        )

    def _setup_tabs(self) -> None:
        self.main_content_widget = NotificationQTabWidget(parent=self.main_widget)
        self.main_content_widget.setObjectName("main_content_widget")
        self.main_content_widget.setGeometry(QtCore.QRect(0, 60, 800, 420))
        self.main_content_widget.setMinimumSize(QtCore.QSize(800, 400))
        self.main_content_widget.setMaximumSize(QtCore.QSize(1024, 720))
        self.main_content_widget.setLayoutDirection(
            QtCore.Qt.LayoutDirection.RightToLeft
        )
        self.main_content_widget.setStyleSheet(
            "#main_content_widget{\n"
            "background-image: url(:/background/media/1st_background.png);\n"
            "}\n"
            "QTabBar::tab{\n"
            "    min-width: 80px;\n"
            "    max-width: 80px;\n"
            "    min-height: 100px;\n"
            "    max-height: 100px;\n"
            "    background: transparent;\n"
            "}\n"
        )
        self.main_content_widget.setTabPosition(QtWidgets.QTabWidget.TabPosition.West)
        self.main_content_widget.setTabShape(QtWidgets.QTabWidget.TabShape.Rounded)
        self.main_content_widget.setIconSize(QtCore.QSize(60, 60))
        self.main_content_widget.setElideMode(QtCore.Qt.TextElideMode.ElideLeft)
        self.main_content_widget.setUsesScrollButtons(False)
        self.main_content_widget.setDocumentMode(True)
        self.main_content_widget.setTabsClosable(False)
        self.main_content_widget.setMovable(False)

        self.printTab = self._make_tab(
            "printTab",
            ":/icons/media/main_menu/ICON_home.png",
            ":/icons/media/main_menu/ICON_home_pressed.png",
            ":/icons/media/main_menu/ICON_home_blocked.png",
        )
        self.filamentTab = self._make_tab(
            "filamentTab",
            ":/icons/media/main_menu/ICON_filament.png",
            ":/icons/media/main_menu/ICON_filament_pressed.png",
            ":/icons/media/main_menu/ICON_filamente_blocked.png",
        )
        self.controlTab = self._make_tab(
            "controlTab",
            ":/icons/media/main_menu/ICON_control.png",
            ":/icons/media/main_menu/ICON_control_pressed.png",
            ":/icons/media/main_menu/ICON_control_blocked.png",
        )
        self.utilitiesTab = self._make_tab(
            "utilitiesTab",
            ":/icons/media/main_menu/ICON_utilities.png",
            ":/icons/media/main_menu/ICON_utilities_pressed.png",
            ":/icons/media/main_menu/ICON_utilities_blocked.png",
        )
        self.main_content_widget.setCurrentIndex(0)

    def _make_tab(
        self, name: str, normal: str, pressed: str, blocked: str
    ) -> QtWidgets.QWidget:
        tab = QtWidgets.QWidget()
        tab.setObjectName(name)
        tab.setMinimumSize(QtCore.QSize(720, 420))
        tab.setMaximumSize(QtCore.QSize(1024, 720))
        icon = QtGui.QIcon()
        icon.addPixmap(
            QtGui.QPixmap(normal),
            QtGui.QIcon.Mode.Normal,
            QtGui.QIcon.State.Off,
        )
        icon.addPixmap(
            QtGui.QPixmap(pressed),
            QtGui.QIcon.Mode.Normal,
            QtGui.QIcon.State.On,
        )
        icon.addPixmap(
            QtGui.QPixmap(blocked),
            QtGui.QIcon.Mode.Disabled,
            QtGui.QIcon.State.On,
        )
        self.main_content_widget.addTab(tab, icon, "")
        return tab

    def _setup_header(self) -> None:
        self.main_header_layout = QtWidgets.QFrame(parent=self.main_widget)
        self.main_header_layout.setObjectName("main_header_layout")
        self.main_header_layout.setGeometry(QtCore.QRect(0, 0, 800, 60))
        self.main_header_layout.setMinimumSize(QtCore.QSize(800, 60))
        self.main_header_layout.setMaximumSize(QtCore.QSize(1024, 80))
        font = QtGui.QFont()
        font.setStyleStrategy(QtGui.QFont.StyleStrategy.PreferAntialias)
        self.main_header_layout.setFont(font)
        self.main_header_layout.setLayoutDirection(
            QtCore.Qt.LayoutDirection.LeftToRight
        )
        self.main_header_layout.setStyleSheet(
            "QWidget {\n"
            "    background-color: rgb(50,50,50);\n"
            "    color:rgb(255,255,255);\n"
            "    border-color : rgb(60,60,60);\n"
            "    selection-background-color: rgb(60,60,60);\n"
            "    gridline-color:rgb(60,60,60);\n"
            "    selection-color:rgb(60,60,60);\n"
            "}\n"
            "\n"
            "#main_header_layout{\n"
            "    background-color: rgb(50,50,50);\n"
            "    border: none; \n"
            "    border-color : rgb(60,60,60);\n"
            "    selection-background-color: rgb(60,60,60);\n"
            "    gridline-color:rgb(60,60,60);\n"
            "    selection-color:rgb(60,60,60);\n"
            "}\n"
            "\n"
            "QFrame > *{\n"
            "    background-color: rgb(50, 50, 50);\n"
            "    selection-background-color: rgb(60, 60, 60);\n"
            "    gridline-color: rgb(60, 60, 60);\n"
            "    color: rgb(255, 255, 255); \n"
            "    selection-color: rgb(60, 60, 60);\n"
            "    border-bottom-color: rgb(60, 60, 60);\n"
            "}\n"
            "\n"
            "QPushButton:pressed{\n"
            "    border: none;\n"
            "    background: transparent;\n"
            "}"
        )
        self.header_main_layout = QtWidgets.QHBoxLayout(self.main_header_layout)
        self.header_main_layout.setObjectName("header_main_layout")
        self.header_main_layout.setSizeConstraint(
            QtWidgets.QLayout.SizeConstraint.SetMinimumSize
        )
        self.header_main_layout.setContentsMargins(5, 0, 5, 0)
        self.header_main_layout.setSpacing(10)

        self.notification_btn = IconButton(parent=self.main_header_layout)
        self.notification_btn.setMinimumSize(QtCore.QSize(60, 60))
        self.notification_btn.setMaximumSize(QtCore.QSize(60, 60))
        self.notification_btn.setIconSize(QtCore.QSize(60, 60))
        self.notification_btn.setProperty(
            "icon_pixmap", QtGui.QPixmap(":/ui/media/btn_icons/notification.svg")
        )
        self.notification_btn.setProperty("button_type", "icon_text")
        self.header_main_layout.addWidget(
            self.notification_btn, 0, QtCore.Qt.AlignmentFlag.AlignHCenter
        )

        self.extruder_temp_display = self._make_temp_display(
            "extruder", ":/extruder_related/media/btn_icons/nozzle_topbar.svg"
        )
        self.extruder_temp_display.setProperty("button_type", "secondary_display")
        self.extruder_temp_display.setProperty("name", "extruder_temperature_display")

        self.bed_temp_display = self._make_temp_display(
            "bed", ":/temperature_related/media/btn_icons/temperature_plate.svg"
        )
        self.bed_temp_display.setProperty("button_type", "secondary_display")

        self.chamber_temp_display = self._make_temp_display(
            "chamber", ":/top_bar_icons/media/topbar/chamber_temp_topbar.svg"
        )
        self.chamber_temp_display.setProperty(
            "secondary_pixmap",
            QtGui.QPixmap(":/temperature_related/media/btn_icons/humidity.svg"),
        )
        self.chamber_temp_display.setProperty("display_format", "dual")
        self.chamber_temp_display.setProperty("button_type", "display_secondary")

        self.filament_type_icon = self._make_header_icon(
            "PLA", ":/filament_related/media/btn_icons/load_filament.svg"
        )
        self.nozzle_size_icon = self._make_header_icon(
            "0.4mm", ":/temperature_related/media/btn_icons/standart_temperature.svg"
        )

        self.wifi_button = IconButton(parent=self.main_header_layout)
        self.wifi_button.setMinimumSize(QtCore.QSize(60, 60))
        self.wifi_button.setMaximumSize(QtCore.QSize(60, 60))
        self.wifi_button.setIconSize(QtCore.QSize(16, 16))
        self.wifi_button.setProperty(
            "icon_pixmap",
            QtGui.QPixmap(":/network/media/btn_icons/network/3bar_wifi.svg"),
        )
        self.wifi_button.setProperty("button_type", "icon")
        self.header_main_layout.addWidget(
            self.wifi_button,
            0,
            QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignTop,
        )
        self.header_main_layout.setStretch(1, 1)
        self.header_main_layout.setStretch(2, 1)
        self.header_main_layout.setStretch(3, 1)

    def _make_temp_display(self, text: str, icon: str) -> DisplayButton:
        display = DisplayButton(parent=self.main_header_layout)
        display.setMinimumSize(QtCore.QSize(140, 60))
        display.setMaximumSize(QtCore.QSize(160, 60))
        display.setProperty("icon_pixmap", QtGui.QPixmap(icon))
        display.setText(text)
        self.header_main_layout.addWidget(
            display, 0, QtCore.Qt.AlignmentFlag.AlignHCenter
        )
        return display

    def _make_header_icon(self, text: str, icon: str) -> IconButton:
        btn = IconButton(parent=self.main_header_layout)
        btn.setMinimumSize(QtCore.QSize(60, 60))
        btn.setMaximumSize(QtCore.QSize(60, 60))
        btn.setProperty("icon_pixmap", QtGui.QPixmap(icon))
        btn.setProperty("button_type", "icon_text")
        btn.setText(text)
        self.header_main_layout.addWidget(btn, 0, QtCore.Qt.AlignmentFlag.AlignHCenter)
        return btn
