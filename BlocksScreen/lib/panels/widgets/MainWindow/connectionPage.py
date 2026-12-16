"""Full-screen page shown while the printer is offline, starting or halted."""

import enum
import logging
import re
import typing

from lib.moonrakerComm import MoonWebSocket
from lib.utils.blocks_frame import BlocksCustomFrame
from lib.utils.icon_button import IconButton
from PyQt6 import QtCore, QtGui, QtWidgets

logger = logging.getLogger(__name__)


class ConnectionState(enum.StrEnum):
    """Screen shown by ConnectionPage."""

    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    WEBSOCKET_LOST = "websocket_lost"
    MOONRAKER_CONNECTED = "moonraker_connected"
    KLIPPER_STARTUP = "klipper_startup"
    KLIPPER_READY = "klipper_ready"
    KLIPPER_DISCONNECTED = "klipper_disconnected"
    KLIPPER_ERROR = "klipper_error"
    KLIPPER_SHUTDOWN = "klipper_shutdown"


class _RestartPhase(enum.Enum):
    """User-started restart behind the overlay."""

    IDLE = enum.auto()
    FIRMWARE = enum.auto()  # Escalates to a service restart at 30 s
    KLIPPER = enum.auto()


class ConnectionPage(QtWidgets.QFrame):
    """Connection and Klipper status screen with restart controls."""

    _FALLBACK_REASON: typing.Final[str] = "Press 'Firmware Restart' to recover."
    # Klipper's own "use RESTART" cue; FIRMWARE_RESTART cannot recover these errors.
    _HOST_RESTART_HINT: typing.Final[str] = '"RESTART"'
    _NOT_CLEARED: typing.Final[str] = "Restart did not clear the error."
    # Firmware/host mismatch (klippy.py, error_mcu.py): only a board reflash clears it
    _FIRMWARE_OUTDATED_KEYS: typing.Final[tuple[str, ...]] = (
        "mcu protocol error",
        "protocol error",
    )
    _FIRMWARE_OUTDATED_TEXT: typing.Final[str] = (
        "Controller board firmware is out of date.\nContact support@blockstec.com to update it."
    )
    _MIN_OVERLAY_MS: typing.Final[int] = 2000
    _MAX_RESTART_MS: typing.Final[int] = 120_000
    # Klipper states of a restart still in progress; "" = link down or not yet polled
    _RESTARTING_STATES: typing.Final[frozenset[str]] = frozenset(
        {"", "startup", "disconnected"}
    )

    _MESSAGES: typing.ClassVar[dict[ConnectionState, str]] = {
        ConnectionState.DISCONNECTED: "The printer is offline.\nReconnecting automatically…",
        ConnectionState.CONNECTING: "Connecting to the printer\nAttempting to reconnect",
        ConnectionState.WEBSOCKET_LOST: "Connection interrupted.\nAttempting to reconnect…",
        ConnectionState.MOONRAKER_CONNECTED: "Connection established.\nWaiting for the printer to initialise…",
        ConnectionState.KLIPPER_STARTUP: "The printer is starting up.\nPlease wait…",
        ConnectionState.KLIPPER_READY: "The printer is ready.",
        ConnectionState.KLIPPER_DISCONNECTED: "The printer is not responding.\nPress 'Restart Printer' to reconnect.",
        ConnectionState.KLIPPER_ERROR: "A printer error has occurred.\n{message}",
        ConnectionState.KLIPPER_SHUTDOWN: "The printer has shut down.\n{message}",
    }

    # Any stop before a host reboot (E button, M112, fault) leaves the MCU halted, not only the button
    _STILL_HALTED: typing.Final[str] = (
        "Controller board still halted\nfrom a previous stop.\n"
        "If the emergency button is pressed, release it,\n"
        "then press 'Firmware Restart' to recover."
    )

    _BUTTON_ESTOP_TEXT: typing.Final[str] = (
        "Emergency stop activated.\nRelease the emergency button, then\n"
        "press 'Firmware Restart' to recover."
    )
    # M112 and Moonraker emergency_stop are software stops: no button to release.
    _SOFTWARE_ESTOP_TEXT: typing.Final[str] = (
        "Emergency stop activated.\nPress 'Firmware Restart' to recover."
    )

    _REASON_MAP: typing.ClassVar[dict[str, str]] = {
        "m112 command": _SOFTWARE_ESTOP_TEXT,
        "printers emergency button pressed": _BUTTON_ESTOP_TEXT,
        "printer emergency button pressed": _BUTTON_ESTOP_TEXT,
        "webhooks request": _SOFTWARE_ESTOP_TEXT,
        "lost communication with mcu": "Lost communication with the MCU.",
        "timer too close": "MCU overload\nCommunication timing failure.\nPress 'Firmware Restart' to recover.",
        "adc out of range": "Temperature sensor fault.",
        "no next step": "Communication failure with the MCU.",
        "rescheduled timer in the past": "Motion rate exceeded\nReduce speed or acceleration.\nPress 'Firmware Restart' to recover.",
        "stepper too far in past": "Stepper timing failure\nReduce speed or acceleration.\nPress 'Firmware Restart' to recover.",
        "communication timeout during homing": "Communication timeout during homing.",
        "protocol error": _FIRMWARE_OUTDATED_TEXT,
        "config error": "Configuration error\nCheck printer.cfg.\nPress 'Firmware Restart' to recover.",
        "mcu error during connect": "Failed to connect to the MCU.",
        # Klipper error-state first lines (klippy/mcu.py, serialhdl.py, extras/error_mcu.py)
        "can not update mcu": _STILL_HALTED,
        "command request": "Emergency stop activated.",
        "unable to connect": "Cannot reach the controller board.\nCheck its power and USB cable, then\npress 'Firmware Restart'.",
        "failed automated reset of mcu": "The controller board did not reset.\nPower-cycle the printer.",
        "mcu protocol error": _FIRMWARE_OUTDATED_TEXT,
    }

    # A secondary MCU (toolhead, probe) sits on its own cable; name it
    _UNREACHABLE_BOARD_TEXT: typing.Final[str] = (
        "Cannot reach the '{name}' board.\nCheck its power and cable, then\n"
        "press 'Firmware Restart'."
    )

    _FIRMWARE_RESTART_STATES: typing.ClassVar[frozenset[ConnectionState]] = frozenset(
        {
            ConnectionState.KLIPPER_ERROR,
            ConnectionState.KLIPPER_SHUTDOWN,
        }
    )

    _SHUTDOWN_NOISE: typing.ClassVar[frozenset[str]] = frozenset(
        {"forced shutdown command", "forced shutdown", "shutdown", "none", ""}
    )

    _RESTART_LABELS: typing.ClassVar[dict[ConnectionState, str]] = {
        ConnectionState.KLIPPER_ERROR: "Firmware Restart",
        ConnectionState.KLIPPER_SHUTDOWN: "Firmware Restart",
    }

    _KLIPPY_STATE_MAP: typing.ClassVar[dict[str, ConnectionState]] = {
        "error": ConnectionState.KLIPPER_ERROR,
        "disconnected": ConnectionState.KLIPPER_DISCONNECTED,
        "shutdown": ConnectionState.KLIPPER_SHUTDOWN,
        "startup": ConnectionState.KLIPPER_STARTUP,
        "ready": ConnectionState.KLIPPER_READY,
    }

    _LINK_STATE_MAP: typing.ClassVar[dict[str, ConnectionState]] = {
        "connecting": ConnectionState.CONNECTING,
        "lost": ConnectionState.WEBSOCKET_LOST,
    }

    wifi_button_clicked: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        name="call_network_page"
    )
    reboot_clicked: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        name="reboot_clicked"
    )
    restart_klipper_clicked: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        name="restart_klipper_clicked"
    )
    firmware_restart_clicked: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        name="firmware_restart_clicked"
    )
    update_button_clicked: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        bool, name="show-update-page"
    )
    notification_button_clicked: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        name="notification_button_clicked"
    )
    call_load_panel: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        bool, str, bool, name="call-load-panel"
    )
    call_cancel_panel: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        bool, name="call-cancel-panel"
    )
    page_shown: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        name="connection-page-shown"
    )

    def __init__(self, parent: QtWidgets.QWidget, ws: MoonWebSocket, /) -> None:
        super().__init__(parent)
        self.ws = ws
        self._setup_ui()

        self._state: ConnectionState = ConnectionState.DISCONNECTED
        self.base_text: str = ""
        self.dot_count: int = 0
        self.conn_toggle: bool = True
        self._klippy_state: str = ""
        self._restart: _RestartPhase = _RestartPhase.IDLE
        # Klipper asked for RESTART, not FIRMWARE_RESTART
        self._host_restart: bool = False
        # No restart clears a firmware mismatch, so the restart button is hidden
        self._firmware_outdated: bool = False

        self.dot_timer = QtCore.QTimer(self)
        self.dot_timer.setInterval(1000)
        self.dot_timer.timeout.connect(self._add_dot)

        self._restart_10s_timer = QtCore.QTimer(self)
        self._restart_10s_timer.setSingleShot(True)
        self._restart_10s_timer.setInterval(10_000)
        self._restart_10s_timer.timeout.connect(self._on_restart_10s_elapsed)

        self._restart_30s_timer = QtCore.QTimer(self)
        self._restart_30s_timer.setSingleShot(True)
        self._restart_30s_timer.setInterval(30_000)
        self._restart_30s_timer.timeout.connect(self._on_restart_30s_elapsed)

        # Cap for a restart stuck in startup
        self._restart_cap_timer = QtCore.QTimer(self)
        self._restart_cap_timer.setSingleShot(True)
        self._restart_cap_timer.setInterval(self._MAX_RESTART_MS)
        self._restart_cap_timer.timeout.connect(self._finish_restart)
        self._link: str = ""
        self._last_render: tuple[str, str, str] = ("", "", "")

        # A repeated error returns in about 1 s; hold so the tap does not look ignored
        self._restart_clock = QtCore.QElapsedTimer()
        self._overlay_hold_timer = QtCore.QTimer(self)
        self._overlay_hold_timer.setSingleShot(True)
        self._overlay_hold_timer.timeout.connect(self._hide_load_panel)
        self._message: str = ""
        self._restart_from: str = ""

        self.restart_klipper_button.clicked.connect(self._on_restart_clicked)
        self.reboot_system_button.clicked.connect(self.reboot_clicked.emit)
        self.notification_button.clicked.connect(self.notification_button_clicked.emit)
        self.update_page_button.clicked.connect(self._on_update_page_clicked)
        self.wifi_button.clicked.connect(self.wifi_button_clicked.emit)

    @property
    def manual_restart_pending(self) -> bool:
        """True while a user-initiated restart (firmware or printer) is in flight."""
        return self._restart is not _RestartPhase.IDLE

    @property
    def owns_overlay(self) -> bool:
        """True while a restart or its minimum hold keeps the loading overlay up."""
        return self.manual_restart_pending or self._overlay_hold_timer.isActive()

    def _set_state(self, state: ConnectionState, context: str = "") -> None:
        """Update connection state and refresh the UI accordingly."""
        if state in self._FIRMWARE_RESTART_STATES and not context:
            context = ConnectionPage._FALLBACK_REASON
        message = self._MESSAGES[state].format(message=context)
        if state == ConnectionState.CONNECTING:
            # Attempts land every 3s off the 1s beat, restarting would desync the dots
            if not self.dot_timer.isActive():
                self.base_text = message
                self.dot_count = 0
                self._add_dot()
                self.dot_timer.start()
        else:
            self.dot_timer.stop()
            self.status_label.setText(message)
        self._state = state
        if state == ConnectionState.KLIPPER_READY:
            self._restart_from = ""
            self._stop_restart_overlay()
            self.hide()
            return
        if not self.isVisible() and self.conn_toggle:
            self.show()
        self._update_restart_label(state)

    def _end_restart(self) -> None:
        self._restart = _RestartPhase.IDLE
        self._restart_10s_timer.stop()
        self._restart_30s_timer.stop()
        self._restart_cap_timer.stop()

    def _restart_in_progress(self) -> bool:
        """True while Klipper is coming back up; a link still down frees the Reboot button."""
        return (
            self._link == "connected" and self._klippy_state in self._RESTARTING_STATES
        )

    def _finish_restart(self) -> None:
        """End a timed-out restart and redraw the current state."""
        logger.warning(
            "Restart timed out after %d s (Klipper %s)",
            self._restart_clock.elapsed() // 1000,
            self._klippy_state or "unknown",
        )
        self._stop_restart_overlay()
        self.render(*self._last_render)

    def _stop_restart_overlay(self) -> None:
        self._end_restart()
        self._hide_load_panel()

    def _hide_load_panel(self) -> None:
        self._overlay_hold_timer.stop()
        self.call_load_panel.emit(False, "", False)

    def _end_restart_on_failure(self) -> None:
        """End the restart; the overlay stays up until the minimum hold elapses."""
        logger.info("Restart ended with Klipper %s", self._klippy_state or "unknown")
        self._end_restart()
        remaining = self._MIN_OVERLAY_MS - self._restart_clock.elapsed()
        if remaining > 0:
            self._overlay_hold_timer.start(remaining)
        else:
            self._hide_load_panel()

    def _add_dot(self) -> None:
        self.dot_count = self.dot_count % 3 + 1
        self.status_label.setText(f"{self.base_text}{'.' * self.dot_count}")

    def _update_restart_label(self, state: ConnectionState) -> None:
        """Set restart_klipper_button label and visibility from the current state."""
        self.restart_klipper_button.setVisible(not self._firmware_outdated)
        self.restart_klipper_button.setText(
            "Restart Printer"
            if self._host_restart
            else self._RESTART_LABELS.get(state, "Restart Printer")
        )

    @staticmethod
    def _strip_shutdown_prefix(raw: str) -> str:
        return re.sub(
            r"^(?:Shutdown due to "
            r"|(?:Previous )?MCU '[^']*' (?:shutdown[:.]|error during config\s*:)\s*"
            r"|mcu '[^']*'\s*:\s*)",
            "",
            raw.split("\n")[0].strip(),
        )

    @staticmethod
    def _mcu_name(raw: str) -> str:
        """MCU name from Klipper's "mcu 'NAME': ..." prefix, or "" if absent."""
        match = re.match(r"\s*mcu '([^']*)'\s*:", raw, re.IGNORECASE)
        return match.group(1) if match else ""

    @staticmethod
    def _is_halted_before_start(raw: str) -> bool:
        # error_mcu.py "Previous" and mcu.py "during config": the MCU stopped before this Klipper run
        return bool(
            re.match(
                r"(?:Previous MCU '[^']*' shutdown|MCU '[^']*' error during config)\s*:",
                raw.lstrip(),
            )
        )

    @staticmethod
    def _clean_shutdown_context(raw: str) -> str:
        line = ConnectionPage._strip_shutdown_prefix(raw)
        lower = line.lower().replace("'", "").replace("’", "")
        if lower in ConnectionPage._SHUTDOWN_NOISE:
            return ""
        if lower.startswith("command request") and (
            ConnectionPage._is_halted_before_start(raw)
        ):
            return ConnectionPage._STILL_HALTED
        for key, display in ConnectionPage._REASON_MAP.items():
            if lower.startswith(key):
                name = ConnectionPage._mcu_name(raw)
                if key == "unable to connect" and name not in ("", "mcu"):
                    return ConnectionPage._UNREACHABLE_BOARD_TEXT.format(name=name)
                return display
        # capitalize() would lowercase pin and MCU names
        return line[:1].upper() + line[1:]

    @staticmethod
    def _build_reason(raw: str, button: str = "Firmware Restart") -> str:
        reason = ConnectionPage._clean_shutdown_context(raw)
        if not reason:
            return ConnectionPage._FALLBACK_REASON
        if "\n" in reason:
            return reason
        return f"{reason}\nPress '{button}' to recover."

    def _on_restart_clicked(self) -> None:
        is_firmware = (
            self._state in self._FIRMWARE_RESTART_STATES and not self._host_restart
        )
        self._restart = _RestartPhase.FIRMWARE if is_firmware else _RestartPhase.KLIPPER
        self._restart_from = (
            self._message if self._state in self._FIRMWARE_RESTART_STATES else ""
        )
        logger.info(
            "Operator pressed %s (Klipper %s)",
            "Firmware Restart" if is_firmware else "Restart Printer",
            self._klippy_state or "unknown",
        )
        self._restart_clock.start()
        self._overlay_hold_timer.stop()
        self.call_load_panel.emit(
            True,
            "Restarting firmware…" if is_firmware else "Restarting printer…",
            False,
        )
        self._restart_10s_timer.start()
        self._restart_30s_timer.start()
        self._restart_cap_timer.start()
        if is_firmware:
            self.firmware_restart_clicked.emit()
        else:
            self.restart_klipper_clicked.emit()

    def _on_restart_10s_elapsed(self) -> None:
        self.call_load_panel.emit(True, "Still restarting, please wait…", False)

    def _on_restart_30s_elapsed(self) -> None:
        # Escalating during startup would abort a start that is progressing
        if self._restart is _RestartPhase.FIRMWARE and self._klippy_state != "startup":
            logger.warning(
                "Firmware Restart not done after 30 s (Klipper %s); restarting Klipper",
                self._klippy_state or "unknown",
            )
            self._restart = _RestartPhase.KLIPPER
            self.call_load_panel.emit(True, "Restarting printer…", False)
            self.restart_klipper_clicked.emit()
            self._restart_10s_timer.start()
            self._restart_30s_timer.start()
            self._restart_cap_timer.start()
            return
        if self._restart_in_progress():
            return
        self._finish_restart()

    def _on_update_page_clicked(self) -> None:
        self.update_button_clicked.emit(True)

    @QtCore.pyqtSlot(bool, name="toggle_connection_page")
    def set_toggle(self, toggle: bool) -> None:
        """Enable or disable auto-show behaviour."""
        self.conn_toggle = toggle

    @QtCore.pyqtSlot(str, str, str, name="render")
    def render(self, link: str, state: str, message: str) -> None:
        """Show the KlippyStatus triple; the only Klipper/link input of this page."""
        prev, self._klippy_state = self._klippy_state, state
        self._link = link
        self._last_render = (link, state, message)
        if link != "connected":
            # Hold through a short link drop; the 30 s check ends the restart
            self._host_restart = False
            self._firmware_outdated = False
            self._set_state(
                self._LINK_STATE_MAP.get(link, ConnectionState.DISCONNECTED)
            )
            return
        mapped = self._KLIPPY_STATE_MAP.get(state, ConnectionState.MOONRAKER_CONNECTED)
        if state and state not in self._KLIPPY_STATE_MAP:
            logger.warning("Unknown Klipper state: %s", state)
        failed = mapped in self._FIRMWARE_RESTART_STATES
        # Only a new failure ends a restart
        if self.manual_restart_pending and failed and state != prev:
            self._end_restart_on_failure()
        if mapped == ConnectionState.KLIPPER_DISCONNECTED and (
            self.manual_restart_pending
            or (self._state == ConnectionState.KLIPPER_SHUTDOWN and state != prev)
        ):
            # Hold the screen on a disconnect mid-restart or after a shutdown (#220)
            return
        # Set only with the page state so the label and the action always agree
        self._host_restart = (
            mapped == ConnectionState.KLIPPER_ERROR
            and self._HOST_RESTART_HINT in message
        )
        self._firmware_outdated = (
            mapped == ConnectionState.KLIPPER_ERROR
            and self._strip_shutdown_prefix(message)
            .lower()
            .startswith(self._FIRMWARE_OUTDATED_KEYS)
        )
        button = "Restart Printer" if self._host_restart else "Firmware Restart"
        reason = self._build_reason(message, button) if failed else ""
        # The reason may arrive one printer.info poll after the state
        if (
            failed
            and message
            and self._restart_from
            and not self.manual_restart_pending
        ):
            if message == self._restart_from:
                reason = f"{self._NOT_CLEARED}\n{reason}"
            else:
                self._restart_from = ""
        if failed and message:
            self._message = message
        self._set_state(mapped, reason)

    def showEvent(self, a0: QtGui.QShowEvent | None) -> None:
        """Close overlays and announce the page."""
        if self.conn_toggle:
            if not self.owns_overlay:
                self.call_load_panel.emit(False, "", False)
            self.call_cancel_panel.emit(False)
        # Top-level popups (e.g. filament load) would stay above this child frame.
        self.page_shown.emit()
        super().showEvent(a0)

    def _setup_ui(self) -> None:
        self.setMinimumSize(QtCore.QSize(800, 480))
        self.setMaximumSize(QtCore.QSize(800, 480))
        self.setObjectName("ConnectionPage")
        self.setStyleSheet(
            "#ConnectionPage{background-image: url(:/background/media/1st_background.png);}"
        )
        self.button_frame = BlocksCustomFrame(parent=self)
        self.button_frame.setGeometry(QtCore.QRect(10, 365, 780, 140))
        self.button_frame.setMinimumSize(QtCore.QSize(780, 140))
        self.button_frame.setMaximumSize(QtCore.QSize(780, 160))
        self.button_frame.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.button_frame.setFrameShadow(QtWidgets.QFrame.Shadow.Plain)
        self.button_frame.setLineWidth(0)
        self.button_frame.setObjectName("button_frame")

        self.button_layout = QtWidgets.QHBoxLayout(self.button_frame)
        self.button_layout.setContentsMargins(0, 5, 0, 0)
        self.button_layout.setSpacing(0)
        self.button_layout.setObjectName("button_layout")

        _btn_policy = QtWidgets.QSizePolicy(
            QtWidgets.QSizePolicy.Policy.MinimumExpanding,
            QtWidgets.QSizePolicy.Policy.Fixed,
        )

        self.reboot_system_button = IconButton(parent=self.button_frame)
        self.reboot_system_button.setSizePolicy(_btn_policy)
        self.reboot_system_button.setMinimumSize(QtCore.QSize(115, 92))
        self.reboot_system_button.setMaximumSize(QtCore.QSize(115, 92))
        self.reboot_system_button.setCursor(
            QtGui.QCursor(QtCore.Qt.CursorShape.BlankCursor)
        )
        self.reboot_system_button.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.reboot_system_button.setContextMenuPolicy(
            QtCore.Qt.ContextMenuPolicy.NoContextMenu
        )
        self.reboot_system_button.setFlat(True)
        self.reboot_system_button.setProperty(
            "icon_pixmap", QtGui.QPixmap(":/system/media/btn_icons/reboot.svg")
        )
        self.reboot_system_button.setProperty("has_text", True)
        self.reboot_system_button.setProperty("text_formatting", "bottom")
        self.reboot_system_button.setText("Reboot")
        self.reboot_system_button.setObjectName("reboot_system_button")
        self.button_layout.addWidget(
            self.reboot_system_button,
            0,
            QtCore.Qt.AlignmentFlag.AlignHCenter | QtCore.Qt.AlignmentFlag.AlignTop,
        )

        self.restart_klipper_button = IconButton(parent=self.button_frame)
        self.restart_klipper_button.setSizePolicy(_btn_policy)
        self.restart_klipper_button.setMinimumSize(QtCore.QSize(115, 92))
        self.restart_klipper_button.setMaximumSize(QtCore.QSize(115, 92))
        self.restart_klipper_button.setCursor(
            QtGui.QCursor(QtCore.Qt.CursorShape.BlankCursor)
        )
        self.restart_klipper_button.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.restart_klipper_button.setContextMenuPolicy(
            QtCore.Qt.ContextMenuPolicy.NoContextMenu
        )
        self.restart_klipper_button.setFlat(True)
        self.restart_klipper_button.setProperty(
            "icon_pixmap", QtGui.QPixmap(":/system/media/btn_icons/restart_klipper.svg")
        )
        self.restart_klipper_button.setProperty("has_text", True)
        self.restart_klipper_button.setProperty("text_formatting", "bottom")
        self.restart_klipper_button.setText("Restart Printer")
        self.restart_klipper_button.setObjectName("restart_klipper_button")
        self.button_layout.addWidget(
            self.restart_klipper_button,
            0,
            QtCore.Qt.AlignmentFlag.AlignHCenter | QtCore.Qt.AlignmentFlag.AlignTop,
        )

        self.notification_button = IconButton(parent=self.button_frame)
        self.notification_button.setSizePolicy(_btn_policy)
        self.notification_button.setMinimumSize(QtCore.QSize(115, 92))
        self.notification_button.setMaximumSize(QtCore.QSize(115, 92))
        self.notification_button.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.notification_button.setFlat(True)
        self.notification_button.setProperty(
            "icon_pixmap", QtGui.QPixmap(":/ui/media/btn_icons/notification.svg")
        )
        self.notification_button.setProperty("has_text", True)
        self.notification_button.setProperty("text_formatting", "bottom")
        self.notification_button.setText("Notifications")
        self.notification_button.setObjectName("notification_button")
        self.button_layout.addWidget(
            self.notification_button,
            0,
            QtCore.Qt.AlignmentFlag.AlignHCenter | QtCore.Qt.AlignmentFlag.AlignTop,
        )

        self.update_page_button = IconButton(parent=self.button_frame)
        self.update_page_button.setSizePolicy(_btn_policy)
        self.update_page_button.setMinimumSize(QtCore.QSize(115, 92))
        self.update_page_button.setMaximumSize(QtCore.QSize(115, 92))
        self.update_page_button.setCursor(
            QtGui.QCursor(QtCore.Qt.CursorShape.BlankCursor)
        )
        self.update_page_button.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.update_page_button.setContextMenuPolicy(
            QtCore.Qt.ContextMenuPolicy.NoContextMenu
        )
        self.update_page_button.setFlat(True)
        self.update_page_button.setProperty(
            "icon_pixmap",
            QtGui.QPixmap(":/system/media/btn_icons/update-software-icon.svg"),
        )
        self.update_page_button.setProperty("has_text", True)
        self.update_page_button.setProperty("text_formatting", "bottom")
        self.update_page_button.setText("Updates")
        self.update_page_button.setObjectName("update_page_button")
        self.button_layout.addWidget(
            self.update_page_button,
            0,
            QtCore.Qt.AlignmentFlag.AlignHCenter | QtCore.Qt.AlignmentFlag.AlignTop,
        )

        self.wifi_button = IconButton(parent=self.button_frame)
        self.wifi_button.setSizePolicy(_btn_policy)
        self.wifi_button.setMinimumSize(QtCore.QSize(115, 92))
        self.wifi_button.setMaximumSize(QtCore.QSize(115, 92))
        self.wifi_button.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.wifi_button.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.NoContextMenu)
        self.wifi_button.setFlat(True)
        self.wifi_button.setProperty(
            "icon_pixmap", QtGui.QPixmap(":/network/media/btn_icons/wifi_config.svg")
        )
        self.wifi_button.setProperty("has_text", True)
        self.wifi_button.setProperty("text_formatting", "bottom")
        self.wifi_button.setProperty("class", "system_control_btn")
        self.wifi_button.setText("Wi-Fi Settings")
        self.wifi_button.setObjectName("wifi_button")
        self.button_layout.addWidget(
            self.wifi_button,
            0,
            QtCore.Qt.AlignmentFlag.AlignHCenter | QtCore.Qt.AlignmentFlag.AlignTop,
        )

        self.content_frame = QtWidgets.QFrame(parent=self)
        self.content_frame.setGeometry(QtCore.QRect(0, 0, 800, 365))
        self.content_frame.setMinimumSize(QtCore.QSize(800, 365))
        self.content_frame.setMaximumSize(QtCore.QSize(800, 365))
        self.content_frame.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.content_frame.setFrameShadow(QtWidgets.QFrame.Shadow.Raised)
        self.content_frame.setObjectName("content_frame")

        self.content_layout = QtWidgets.QVBoxLayout(self.content_frame)
        self.content_layout.setObjectName("content_layout")

        spacerItem = QtWidgets.QSpacerItem(
            775,
            70,
            QtWidgets.QSizePolicy.Policy.Minimum,
            QtWidgets.QSizePolicy.Policy.Minimum,
        )
        self.content_layout.addItem(spacerItem)

        self.status_label = QtWidgets.QLabel(parent=self.content_frame)
        self.status_label.setMaximumSize(QtCore.QSize(800, 380))
        _font = QtGui.QFont()
        _font.setFamily("Momcake")
        _font.setPointSize(17)

        self.status_label.setFont(_font)
        self.status_label.setStyleSheet("color:white")
        self.status_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(
            QtCore.Qt.TextInteractionFlag.NoTextInteraction
        )
        self.status_label.setObjectName("status_label")
        self.content_layout.addWidget(self.status_label)
