"""Update page widget - displays component status from the D-Bus updater daemon."""

import json
import logging
import re
import subprocess  # nosec B404
import typing
from types import MappingProxyType

from PyQt6 import QtCore, QtGui, QtWidgets

from lib.panels.widgets.Common.basePopup import BasePopup
from lib.panels.widgets.Common.loadWidget import LoadingOverlayWidget
from lib.utils.blocks_button import BlocksCustomButton
from lib.utils.blocks_Scrollbar import CustomScrollBar
from lib.utils.icon_button import IconButton
from updater.executor import SYSTEMCTL, git_is_network_error
from updater.models import (
    APT_COOLING_DOWN,
    DEPLOY_FLAG,
    DEPLOY_HOLD_CAP_S,
    DEPLOY_LIVE_STATES,
    DEPLOY_PATH_UNIT,
    CLOCK_UNSYNCED,
    DISK_FULL,
    DEPLOY_UNITS,
    PRINTER_BUSY,
    ComponentStatus,
)

_log = logging.getLogger(__name__)
ToastLevel = typing.Literal["success", "warning", "error"]
# Material green 800 / amber 600 / red 700: each text pairing passes WCAG AA (4.5:1).
_TOAST_COLORS: typing.Final[MappingProxyType[str, tuple[str, str]]] = MappingProxyType(
    {
        "success": ("#2e7d32", "#ffffff"),
        "warning": ("#ffb300", "#212121"),
        "error": ("#d32f2f", "#ffffff"),
    }
)
_DESCRIBE_SUFFIX = re.compile(r"-(\d+)-g[0-9a-f]+$")


def _compact_version(describe: str) -> str:
    """`v1.0.0-12-gabc1234` -> `v1.0.0+12`, so commits past one tag stay distinguishable."""
    return _DESCRIBE_SUFFIX.sub(r"+\1", describe)


# The updater's reason for refusing a crash-looped release; retrying cannot help.
_REFUSED_CRASHED = "refusing a release that crashed on this printer"


class PrinterState(typing.Protocol):
    """Printer state the update page gates on; lib.printer.Printer implements it."""

    @property
    def job_state(self) -> str:
        """Return print_stats.state while Klippy is ready, else ""."""
        ...  # pylint: disable=unnecessary-ellipsis

    def heater_target_above(self, celsius: float) -> bool:
        """Return True if a ready Klipper reports a heater target above *celsius*."""
        ...  # pylint: disable=unnecessary-ellipsis


class UpdatePage(QtWidgets.QWidget):
    request_update: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        str, name="request-update"
    )
    request_status: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        name="request-status"
    )
    request_cancel: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        name="request-cancel"
    )
    update_available: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        bool, name="update-available"
    )
    call_load_panel: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        bool, str, bool, name="call-load-panel"
    )
    disable_popups: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        bool, name="disable-popups"
    )
    request_reboot: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        name="request-reboot"
    )
    reboot_needed: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        name="reboot-needed"
    )

    _STEP_LABELS: typing.ClassVar[MappingProxyType[int, str]] = MappingProxyType(
        {
            1: "fetching",
            2: "pulling",
            3: "installing deps",
            4: "restarting",
        }
    )

    _PROVISION_STEP_LABELS: typing.ClassVar[MappingProxyType[int, str]] = (
        MappingProxyType(
            {1: "cloning", 2: "installing deps", 3: "setting up", 4: "starting"}
        )
    )

    _APT_STEP_LABELS: typing.ClassVar[MappingProxyType[int, str]] = MappingProxyType(
        {1: "updating packages", 2: "upgrading packages"}
    )

    REBOOT_NOTE: typing.Final[str] = "Reboot the printer to finish the update"
    # Same states the daemon's klipper_printing() and bs_wait_moonraker_idle wait on.
    _PRINT_ACTIVE: typing.ClassVar[frozenset[str]] = frozenset({"printing", "paused"})
    # "" = Klipper not ready: nothing can print, so updating is allowed (Moonraker rule)
    _IDLE_STATES: typing.ClassVar[frozenset[str]] = frozenset(
        {"standby", "complete", "cancelled", "error", ""}
    )

    def __init__(self, printer: PrinterState) -> None:
        super().__init__()
        self._printer = printer
        self._chevron_right: QtGui.QPixmap = QtGui.QPixmap()
        self._chevron_down: QtGui.QPixmap = QtGui.QPixmap()
        self._setup_ui()
        self._statuses: dict[str, ComponentStatus] = {}
        self._font_cache: dict[int, QtGui.QFont] = {}
        self._chevron_btn: IconButton | None = None
        self._details_widget: QtWidgets.QWidget | None = None
        self.update_all_btn.clicked.connect(self.on_update_all_clicked)
        self.reboot_btn.clicked.connect(self._on_reboot_clicked)
        self.update_back_btn.clicked.connect(self._request_status_debounced)
        self._status_debounce: QtCore.QTimer = QtCore.QTimer(self)
        self._status_debounce.setSingleShot(True)
        self._status_debounce.timeout.connect(self.request_status.emit)
        self.reload_btn.clicked.connect(self._request_status_debounced)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_StyledBackground, True)
        self._busy: bool = False
        self._reboot_announced: bool = False
        self._update_avail: bool = False
        self._post_update_status_pending: bool = False
        self._overlay_shown: bool = False
        self._restart_pending: bool = False
        self._provisioning: bool = False
        self._committed: bool = False
        self._recovering: str = ""
        self._elapsed_time_seconds: int = 0
        self._elapsed_timer: QtCore.QTimer = QtCore.QTimer(self)
        self._elapsed_timer.setSingleShot(False)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._update_elapsed_time)
        self._busy_timeout_timer: QtCore.QTimer = QtCore.QTimer(self)
        self._busy_timeout_timer.setSingleShot(True)
        self._busy_timeout_timer.setInterval(400_000)  # 400s > 360s watchdog
        self._busy_timeout_timer.timeout.connect(self._on_busy_timeout)
        # Reusable: a stale singleShot from update N would close update N+1's overlay.
        self._restart_grace_timer: QtCore.QTimer = QtCore.QTimer(self)
        self._restart_grace_timer.setSingleShot(True)
        self._restart_grace_timer.setInterval(15000)
        self._restart_grace_timer.timeout.connect(self._dismiss_after_restart_grace)
        self._stale_overlay_timer: QtCore.QTimer = QtCore.QTimer(self)
        self._stale_overlay_timer.setSingleShot(True)
        self._stale_overlay_timer.setInterval(60000)
        self._stale_overlay_timer.timeout.connect(self._dismiss_stale_overlay)
        # Pre-hold daemons (Release-2.0) report busy=False while install-updater still runs.
        self._deploy_hold: bool = False
        self._capped_deploy: int | None = None
        self._deploy_poll_timer: QtCore.QTimer = QtCore.QTimer(self)
        self._deploy_poll_timer.setInterval(1000)
        self._deploy_poll_timer.timeout.connect(self._poll_deploy_flag)
        self._deploy_cap_timer: QtCore.QTimer = QtCore.QTimer(self)
        self._deploy_cap_timer.setSingleShot(True)
        self._deploy_cap_timer.setInterval(int(DEPLOY_HOLD_CAP_S * 1000))
        self._deploy_cap_timer.timeout.connect(self._on_deploy_cap)
        self._confirm_popup: BasePopup | None = None
        self._disk_full_popup: BasePopup | None = None
        self.show_loading(True)

    def _request_status_debounced(self) -> None:
        self._status_debounce.start(500)

    @QtCore.pyqtSlot(str, str, name="on-job-state-changed")
    def on_job_state_changed(self, _previous: str, _current: str) -> None:
        """Re-check the reboot prompt once the job state changes."""
        self._announce_reboot()

    def _announce_reboot(self) -> None:
        """Emit reboot_needed once per start, when no print runs (Update button rule)."""
        if (
            self._reboot_announced
            or self._busy
            or self._printer.job_state not in self._IDLE_STATES
            or not any(s.reboot_required for s in self._statuses.values())
        ):
            return
        self._reboot_announced = True
        self.reboot_needed.emit()

    def _update_elapsed_time(self) -> None:
        """Update and display elapsed time counter."""
        self._elapsed_time_seconds += 1
        minutes = self._elapsed_time_seconds // 60
        seconds = self._elapsed_time_seconds % 60
        self._elapsed_time_label.setText(f"{minutes:02d}:{seconds:02d}")

    def _on_busy_timeout(self) -> None:
        """Force-dismiss overlay if update takes longer than 400s (safety net)."""
        if self._busy:
            _log.warning("busy timeout: force-dismissing overlay after 400s")
            self._busy = False
            self._overlay_shown = False
            self.show_loading(False)
            self.call_load_panel.emit(False, "", False)
            self._show_toast(
                "The update is still running.\nTap refresh to check its progress.",
                level="warning",
            )

    def showEvent(self, a0: QtGui.QShowEvent | None) -> None:
        """Rebuild cards and request a fresh status poll each time the page becomes visible."""
        self.build_cards()
        self._post_update_status_pending = True
        self._request_status_debounced()
        return super().showEvent(a0)

    def resizeEvent(self, a0: QtGui.QResizeEvent | None) -> None:
        """Position elapsed time label and cancel button within the load widget area."""
        if self._loadwidget.isVisible():
            load_widget_height = self._loadwidget.height()
            load_widget_width = self._loadwidget.width()
            elapsed_y = int(load_widget_height * 0.65)
            elapsed_x = (load_widget_width - 200) // 2
            self._elapsed_time_label.setGeometry(elapsed_x, elapsed_y, 200, 40)
            progress_y = int(load_widget_height * 0.72)
            progress_x = (load_widget_width - 200) // 2
            self._progress_label.setGeometry(progress_x, progress_y, 200, 30)
            cancel_y = int(load_widget_height * 0.81)
            cancel_x = (load_widget_width - 280) // 2
            self._cancel_btn.setGeometry(cancel_x, cancel_y, 280, 60)
        return super().resizeEvent(a0)

    def _needs_update(self, status: ComponentStatus) -> bool:
        """Mirror the daemon's dirty set: errored git repos count, apt errors don't."""
        return bool(
            status.commits_behind
            or status.packages_upgradable > 0
            or status.has_local_changes
            or status.branch_mismatch
            or status.needs_install
            or (
                status.error is not None
                and status.kind != "apt"
                and not self._unreachable(status)
            )
        )

    @staticmethod
    def _unreachable(status: ComponentStatus) -> bool:
        """Fetch failed on the network: the daemon refuses it as offline, so no update."""
        error = status.error or ""
        return not error.startswith(CLOCK_UNSYNCED) and git_is_network_error(error)

    def _version_string(self, status: ComponentStatus) -> str:
        if status.error:
            if status.error.startswith(CLOCK_UNSYNCED):
                return "clock not synchronized"
            if self._unreachable(status):
                return "server unreachable"
            return "status error"
        if status.kind in ("system", "apt"):
            return "updates available"
        current = _compact_version(status.current_version) or status.current_hash[:8]
        return f"{current} → {_compact_version(status.remote_version) or 'unknown'}"

    def _make_white_label(
        self,
        text: str,
        size: int,
        align: QtCore.Qt.AlignmentFlag = (
            QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft
        ),
    ) -> QtWidgets.QLabel:
        label = QtWidgets.QLabel(text, self)
        if size not in self._font_cache:
            self._font_cache[size] = QtGui.QFont(self._font_family, size)
        label.setFont(self._font_cache[size])
        label.setStyleSheet("color: #FFFFFF;")
        label.setAlignment(align)
        return label

    def _status_color(self, status: ComponentStatus) -> str:
        return "#ffd54f" if status.has_local_changes else "#ef5350"

    def build_cards(self) -> None:
        """Tear down and rebuild component cards from the current ``_statuses`` snapshot."""
        self._chevron_btn = None
        self._details_widget = None
        while self._cards_layout.count():
            item = self._cards_layout.takeAt(0)
            if item is not None:
                widget = item.widget()
                if widget is not None:
                    widget.deleteLater()

        updatable = {n: s for n, s in self._statuses.items() if self._needs_update(s)}
        errored = {
            n: s
            for n, s in self._statuses.items()
            if s.error and not self._needs_update(s)
        }
        self._update_avail = bool(updatable)
        self.update_all_btn.setVisible(self._update_avail)
        reboot_needed = any(s.reboot_required for s in self._statuses.values())
        self.reboot_btn.hide()

        if not updatable:
            if not self._statuses:
                text = "No update information available\nTap refresh to retry"
            elif errored and all(self._unreachable(s) for s in errored.values()):
                text = "Update server unreachable\nCheck the network and tap refresh"
            elif errored:
                text = (
                    f"Could not check {len(errored)} "
                    f"component{'s' if len(errored) != 1 else ''} for updates\n"
                    "Tap refresh to try again"
                )
            elif reboot_needed:
                text = self.REBOOT_NOTE
            else:
                text = "All systems up to date"
            if reboot_needed:
                if errored:
                    # Keep the reboot note visible next to the error
                    text += f"\n{self.REBOOT_NOTE}"
                self.reboot_btn.show()
            label = self._make_white_label(
                text,
                22,
                QtCore.Qt.AlignmentFlag.AlignCenter,
            )
            label.setStyleSheet("color: rgba(255, 255, 255, 160);")
            self._cards_layout.addStretch(1)
            self._cards_layout.addWidget(
                label, alignment=QtCore.Qt.AlignmentFlag.AlignCenter
            )
            self._cards_layout.addStretch(1)
            return

        self._cards_layout.addWidget(self._make_summary_row(updatable))
        self._details_widget = self._make_details_widget({**updatable, **errored})
        self._details_widget.setVisible(False)
        self._cards_layout.addWidget(self._details_widget)
        if reboot_needed:
            # Keep the reboot note visible next to the pending update
            note = self._make_white_label(
                self.REBOOT_NOTE,
                18,
                QtCore.Qt.AlignmentFlag.AlignCenter,
            )
            note.setStyleSheet("color: rgba(255, 255, 255, 160);")
            self._cards_layout.addWidget(
                note, alignment=QtCore.Qt.AlignmentFlag.AlignCenter
            )
            self.reboot_btn.show()
        self._cards_layout.addStretch(1)

    def _make_summary_row(
        self, updatable: dict[str, ComponentStatus]
    ) -> QtWidgets.QFrame:
        card = QtWidgets.QFrame()
        card.setFixedHeight(68)
        card.setLayoutDirection(QtCore.Qt.LayoutDirection.LeftToRight)
        card.setObjectName("updateCard")
        card.setStyleSheet(
            "QFrame#updateCard {"
            " background: qlineargradient(x1:0, y1:0, x2:1, y2:0,"
            " stop:0 rgba(255,255,255,0.13), stop:1 rgba(255,255,255,0.04));"
            " border: 1px solid rgba(255,255,255,0.22); border-radius: 10px; }"
        )
        row = QtWidgets.QHBoxLayout(card)
        row.setContentsMargins(16, 0, 16, 0)
        row.setSpacing(12)
        row.addWidget(self._make_white_label("BlocksScreen", 22), 1)
        n = len(updatable)
        row.addWidget(
            self._make_white_label(
                f"{n} update{'s' if n != 1 else ''}",
                16,
                QtCore.Qt.AlignmentFlag.AlignRight
                | QtCore.Qt.AlignmentFlag.AlignVCenter,
            ),
            0,
        )
        self._chevron_btn = IconButton(card)
        self._chevron_btn.setFixedSize(50, 50)
        self._chevron_btn.setFlat(True)
        self._chevron_btn.setPixmap(self._chevron_right)
        self._chevron_btn.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self._chevron_btn.clicked.connect(self._toggle_details)
        row.addWidget(self._chevron_btn)
        return card

    def _make_details_widget(
        self, updatable: dict[str, ComponentStatus]
    ) -> QtWidgets.QWidget:
        container = QtWidgets.QWidget()
        container.setLayoutDirection(QtCore.Qt.LayoutDirection.LeftToRight)
        container.setStyleSheet("background: transparent;")
        vbox = QtWidgets.QVBoxLayout(container)
        vbox.setContentsMargins(8, 4, 8, 4)
        vbox.setSpacing(4)
        for name, status in updatable.items():
            if status.kind == "system":
                continue
            row_w = QtWidgets.QWidget()
            row_w.setLayoutDirection(QtCore.Qt.LayoutDirection.LeftToRight)
            row_w.setFixedHeight(36)
            row = QtWidgets.QHBoxLayout(row_w)
            row.setContentsMargins(12, 0, 8, 0)
            row.setSpacing(10)
            dot = QtWidgets.QLabel(row_w)
            dot.setFixedSize(10, 10)
            dot.setStyleSheet(
                f"background: {self._status_color(status)}; border-radius: 5px;"
            )
            row.addWidget(dot, 0, QtCore.Qt.AlignmentFlag.AlignVCenter)
            row.addWidget(self._make_white_label(name.title(), 13), 1)
            row.addWidget(
                self._make_white_label(
                    self._version_string(status),
                    11,
                    QtCore.Qt.AlignmentFlag.AlignRight
                    | QtCore.Qt.AlignmentFlag.AlignVCenter,
                ),
                0,
            )
            vbox.addWidget(row_w)
        return container

    @QtCore.pyqtSlot(name="toggle-details")
    def _toggle_details(self) -> None:
        if self._details_widget is None or self._chevron_btn is None:
            return
        visible = not self._details_widget.isVisible()
        self._details_widget.setVisible(visible)
        self._chevron_btn.setPixmap(
            self._chevron_down if visible else self._chevron_right
        )

    def handle_status_ready(self, json_str: str) -> None:
        """Parse statuses per entry so one bad entry can't blank the list; refresh."""
        self.update_all_btn.setEnabled(True)
        _log.debug("handle_status_ready: busy=%s", self._busy)
        try:
            data: dict[str, dict] = json.loads(json_str)
        except (json.JSONDecodeError, TypeError) as exc:
            _log.error("handle_status_ready: bad payload '%s'", exc)
            _log.debug(json_str)
            self._show_toast("Could not check for updates. Tap refresh to try again.")
            return
        self._statuses = {}
        for name, fields in data.items():
            try:
                self._statuses[name] = ComponentStatus.from_wire(fields)
            except (TypeError, ValueError) as exc:
                _log.error("handle_status_ready: skipping %r - %s", name, exc)
                self._statuses[name] = ComponentStatus(
                    name=name, kind="unknown", error="malformed status"
                )
        _update_avail = any(self._needs_update(s) for s in self._statuses.values())
        self._update_avail = _update_avail
        if not self._busy:
            self.show_loading(False)
            if self.hold_for_deploy():
                _log.debug("status_ready: skipping loadscreen dismiss (deploy running)")
            elif self._post_update_status_pending and not self._restart_pending:
                _log.debug("status_ready: emitting call_load_panel(False)")
                self.call_load_panel.emit(False, "", False)
                self._post_update_status_pending = False
                self._overlay_shown = False
        else:
            _log.debug("status_ready: skipping loadscreen dismiss (busy=True)")
        self.build_cards()
        self.update_available.emit(_update_avail)
        self._announce_reboot()

    def handle_busy_changed(self, busy: bool) -> None:
        """Show loading overlay while an update is in progress; poll for fresh status when done."""
        _log.info("handle_busy_changed: %s", busy)
        self._busy = busy
        self.show_loading(busy)
        if busy:
            if self._provisioning:
                self._show_provisioning_overlay()
            elif not self._overlay_shown:
                # Busy this UI did not start: it restarted mid-update, block it too.
                self._overlay_shown = True
                self.call_load_panel.emit(True, self._busy_label(), False)
            self._restart_pending = False
            self._restart_grace_timer.stop()
            self._stale_overlay_timer.stop()
            self._elapsed_time_seconds = 0
            self._elapsed_timer.start()
            self._busy_timeout_timer.start()
            self._elapsed_time_label.show()
            self._progress_label.setText("")
            self._progress_label.show()
            # The daemon ignores cancel() while installing a component or once committed.
            self._cancel_btn.setVisible(not (self._provisioning or self._committed))
        else:
            self._provisioning = False
            # Also clears a commit whose False signal a daemon restart never sent.
            self._committed = False
            self._recovering = ""
            self._elapsed_timer.stop()
            self._busy_timeout_timer.stop()
            self._elapsed_time_label.hide()
            self._progress_label.hide()
            self._cancel_btn.hide()
            self.update_all_btn.setEnabled(True)
            if self.hold_for_deploy():
                _log.debug("busy=False: install-updater still running, overlay held")
            elif self._restart_pending:
                # Keep the overlay up: SIGTERM is imminent, MainWindow would flash.
                self._restart_grace_timer.start()
            elif self._overlay_shown:
                # Hold the overlay until fresh status lands, else stale cards flash.
                self._post_update_status_pending = True
                self._stale_overlay_timer.start()
            self._request_status_debounced()

    def handle_provisioning_changed(self, provisioning: bool) -> None:
        """Daemon-declared: the current busy period installs a missing component."""
        self._provisioning = provisioning
        if provisioning and self._busy:
            self._cancel_btn.hide()
            self._show_provisioning_overlay()
        elif self._busy:
            # Still busy after the clone: the daemon holds it for install-updater.
            self._show_finishing_overlay()

    def handle_committed_changed(self, committed: bool) -> None:
        """Daemon-declared: past the commit point cancel is ignored, so hide the button."""
        self._committed = committed
        if committed:
            self._cancel_btn.hide()
        elif self._busy and not self._provisioning:
            self._cancel_btn.show()

    def handle_recover_started(self, name: str) -> None:
        """Daemon-declared: the coming busy period repairs a component, not an update."""
        self._recovering = name
        # recover_started and busy_changed reach Qt from separate listeners in any order.
        if self._busy and not self._provisioning:
            self._overlay_shown = True
            self.call_load_panel.emit(True, self._busy_label(), False)

    def _busy_label(self) -> str:
        return f"Repairing {self._recovering}..." if self._recovering else "Updating..."

    def _show_provisioning_overlay(self) -> None:
        self._overlay_shown = True
        self.call_load_panel.emit(True, "Installing a required component...", False)

    def _show_finishing_overlay(self) -> None:
        self._overlay_shown = True
        self.call_load_panel.emit(
            True,
            "Finishing the update...\nThis can take a few minutes. Keep the printer on.",
            False,
        )

    @QtCore.pyqtSlot(name="handle-daemon-restarting")
    def handle_daemon_restarting(self) -> None:
        """Daemon left mid-busy to restart: keep the overlay until the new one reports."""
        self._cancel_btn.hide()
        self._show_finishing_overlay()

    @staticmethod
    def _deploy_stamp() -> int | None:
        """Flag mtime while a deploy is pending; same test as the daemon's deploy_pending()."""
        if not DEPLOY_PATH_UNIT.exists():
            return None
        try:
            return DEPLOY_FLAG.stat().st_mtime_ns
        except OSError:
            return None

    @staticmethod
    def _deploy_units_live() -> bool:
        """Same unit test as the daemon's deploy_running(): a dead path unit never clears the flag."""
        try:
            out = subprocess.run(  # nosec B603
                [SYSTEMCTL, "show", *DEPLOY_UNITS, "-p", "ActiveState", "--value"],
                capture_output=True,
                text=True,
                timeout=3,
                check=True,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            # Unknown state falls back to the flag, like the daemon; the cap still bounds it.
            return True
        return not DEPLOY_LIVE_STATES.isdisjoint(out.split())

    def hold_for_deploy(self) -> bool:
        """Lock the screen while install-updater runs, whatever the daemon says about busy."""
        if self._deploy_hold:
            self._show_finishing_overlay()
            return True
        stamp = self._deploy_stamp()
        if self._busy or stamp is None or stamp == self._capped_deploy:
            return False
        if self._printer.job_state in self._PRINT_ACTIVE:
            self._release_deploy_for_print(stamp)
            return False
        if not self._deploy_units_live():
            _log.warning("deploy flag set but its units are dead - not holding")
            self._capped_deploy = stamp
            return False
        _log.info(
            "deploy flag set - holding the overlay until install-updater finishes"
        )
        self._deploy_hold = True
        self._stale_overlay_timer.stop()
        self._deploy_poll_timer.start()
        self._deploy_cap_timer.start()
        self._show_finishing_overlay()
        return True

    def _poll_deploy_flag(self) -> None:
        stamp = self._deploy_stamp()
        if stamp is None:
            _log.info("deploy flag cleared - waiting for the restarted updater")
            self._end_deploy_hold()
        elif self._printer.job_state in self._PRINT_ACTIVE:
            self._release_deploy_for_print(stamp)

    def _release_deploy_for_print(self, stamp: int) -> None:
        """install-updater waits the print out; an overlay over it would hide Pause."""
        _log.info("deploy waits for the print - releasing the overlay")
        self._capped_deploy = stamp
        self._show_toast("Finishing update after the print", level="success")
        if not self._deploy_hold:
            return
        self._deploy_hold = False
        self._deploy_poll_timer.stop()
        self._deploy_cap_timer.stop()
        if not self._busy:
            self._overlay_shown = False
            self.call_load_panel.emit(False, "", False)

    def _on_deploy_cap(self) -> None:
        _log.warning(
            "install-updater still running after %.0fs - releasing the overlay",
            DEPLOY_HOLD_CAP_S,
        )
        self._capped_deploy = self._deploy_stamp()
        self._end_deploy_hold()

    def _end_deploy_hold(self) -> None:
        """install-updater restarts the daemon last: ride that restart on the grace timer."""
        self._deploy_hold = False
        self._deploy_poll_timer.stop()
        self._deploy_cap_timer.stop()
        if not self._busy:
            self._restart_pending = True
            self._restart_grace_timer.start()

    def _dismiss_stale_overlay(self) -> None:
        """Drop the overlay if the post-update status never arrived."""
        if self._overlay_shown and not self._busy:
            self._overlay_shown = False
            self._post_update_status_pending = False
            self.call_load_panel.emit(False, "", False)

    def _dismiss_after_restart_grace(self) -> None:
        """Drop the overlay if the expected UI restart never came."""
        if self._restart_pending and not self._busy:
            self._restart_pending = False
            self._overlay_shown = False
            self.call_load_panel.emit(False, "", False)

    @QtCore.pyqtSlot(name="on-update-all-clicked")
    def on_update_all_clicked(self) -> None:
        """Confirm an update unless a print or a heater target blocks it."""
        if self._idle_or_toast(
            "Updates are not available during a print. Try again when it ends."
        ):
            self._show_update_confirm()

    @QtCore.pyqtSlot(name="on-reboot-clicked")
    def _on_reboot_clicked(self) -> None:
        """Confirm the reboot a core package update needs, unless the printer is busy."""
        if self._idle_or_toast(
            "Reboot is not available during a print. Try again when it ends."
        ):
            self._show_confirm(
                "Reboot the printer now to finish the update?",
                "Reboot",
                self.request_reboot.emit,
            )

    def _idle_or_toast(self, during_print: str) -> bool:
        """True if no print runs and no heater target is set; otherwise toast why not."""
        if self._printer.job_state not in self._IDLE_STATES:
            self._show_toast(during_print, level="warning")
            return False
        if self._printer.heater_target_above(40.0):
            self._show_toast(
                "A heater is on. Turn the heaters off, then try again.", level="warning"
            )
            return False
        return True

    def _show_update_confirm(self) -> None:
        """Show the update confirm dialog."""
        self._show_confirm(
            "The update takes a few minutes and restarts the printer.\n"
            "Do not turn off the printer.",
            "Update",
            self._do_update,
        )

    def _show_confirm(
        self, message: str, confirm_text: str, on_accept: typing.Callable[[], None]
    ) -> None:
        """Open a confirm dialog; delete the previous one, which outlives close()."""
        if self._confirm_popup is not None:
            self._confirm_popup.deleteLater()
        popup = BasePopup(self, floating=True)
        popup.set_message(message)
        popup.confirm_button_text(confirm_text)
        popup.cancel_button_text("Cancel")
        popup.accepted.connect(on_accept)
        self._confirm_popup = popup
        popup.open()

    @QtCore.pyqtSlot(name="on-cancel-clicked")
    def _on_cancel_clicked(self) -> None:
        """Emit cancel signal when user clicks cancel button."""
        _log.info("Cancel button clicked")
        self.request_cancel.emit()

    @QtCore.pyqtSlot(name="do-update")
    def _do_update(self) -> None:
        self._overlay_shown = True
        self.request_update.emit("")
        self.call_load_panel.emit(True, "Updating...", False)

    @QtCore.pyqtSlot(str, int, int, name="handle-step-complete")
    def handle_step_complete(self, name: str, step: int, total: int) -> None:
        """Forward step progress to the load panel overlay with a human-readable label."""
        status = self._statuses.get(name)
        if status and status.kind == "apt":
            label = self._APT_STEP_LABELS.get(step, "working")
        elif self._provisioning:
            label = self._PROVISION_STEP_LABELS.get(step, "working")
        else:
            label = self._STEP_LABELS.get(step, "working")
        _log.info("step_complete: %s %d/%d (%s)", name, step, total, label)
        # Progress = daemon liveness; push the force-dismiss deadline out.
        if self._busy_timeout_timer.isActive():
            self._busy_timeout_timer.start()
        self._overlay_shown = True
        # Latched: a later step of another component must not clear it.
        self._restart_pending |= name == "BlocksScreen" and step == total
        overlay_msg = (
            f"Installing {name}: {label}" if self._provisioning else f"{name}: {label}"
        )
        self._progress_label.setText(f"Step {step}/{total}")
        self.call_load_panel.emit(True, overlay_msg, False)

    def _show_toast(self, message: str, *, level: ToastLevel = "error") -> None:
        """Show a timed toast coloured by level: success, warning or error."""
        background, text = _TOAST_COLORS[level]
        self._toast.setStyleSheet(
            f"background: {background}; color: {text}; padding: 4px 12px;"
            " border-radius: 8px;"
        )
        self._toast.setText(message)
        self._toast.show()
        self._toast.raise_()
        self._toast_timer.start()

    def handle_error_occurred(self, name: str, reason: str) -> None:
        """Show a toast with the error reason and prompt the user to refresh."""
        if reason == PRINTER_BUSY:
            self._show_toast(
                "Printer is busy or not responding. Try again later.", level="warning"
            )
            return
        if reason.startswith(DISK_FULL):
            self._show_disk_full(reason)
            return
        if reason.startswith(APT_COOLING_DOWN):
            wait = reason.partition(":")[2].strip()
            self._show_toast(
                "System updates paused after a failure. "
                + (f"Try again in {wait}." if wait else "Try again later."),
                level="warning",
            )
            return
        _log.warning("update error: %s: %s", name, reason)
        self._show_toast(
            self._error_text(name, reason),
            level="warning"
            if reason == "cancelled" or reason.startswith(_REFUSED_CRASHED)
            else "error",
        )

    @staticmethod
    def _error_text(name: str, reason: str) -> str:
        """Plain-language toast for a daemon failure reason; the raw reason stays in the log."""
        if reason.startswith(CLOCK_UNSYNCED):
            return (
                "The printer clock is not set. Connect to the internet and try again."
            )
        if reason == "cancelled":
            return f"{name} update cancelled."
        if reason.startswith(_REFUSED_CRASHED):
            return (
                f"{name}: this release crashed on this printer. "
                "Waiting for a fixed release."
            )
        if reason.startswith("network") or git_is_network_error(reason):
            return (
                f"{name}: no connection to the update server. "
                "Check the network and try again."
            )
        return (
            f"{name} could not be updated. Try again, or contact support@blockstec.com."
        )

    def _show_disk_full(self, reason: str) -> None:
        """Open one popup that stays until tapped; the daemon sends it once per component."""
        if self._disk_full_popup is not None and self._disk_full_popup.isVisible():
            return
        if self._disk_full_popup is not None:
            self._disk_full_popup.deleteLater()
        detail = reason.partition(":")[2].strip().replace(" needed", " required")
        popup = BasePopup(self, floating=True)
        popup.set_message(
            "Not enough storage to update.\n"
            + (f"{detail}.\n" if detail else "")
            + "Delete print files and try again."
        )
        popup.confirm_button_text("OK")
        popup.cancel_button.hide()
        self._disk_full_popup = popup
        popup.open()

    def handle_update_rejected(self) -> None:
        """Daemon refused the request (already busy): drop the optimistic overlay and toast."""
        self._busy = False
        self._overlay_shown = False
        self.show_loading(False)
        self.call_load_panel.emit(False, "", False)
        self._show_toast("Another update is already in progress.", level="warning")

    def handle_rollback_done(self, name: str, success: bool) -> None:
        """Show a success or failure toast after an automatic rollback completes."""
        self._show_toast(
            f"{name} update failed; the previous version was restored."
            if success
            else f"{name} could not be restored. Contact support@blockstec.com.",
            level="warning" if success else "error",
        )

    def handle_recover_done(self, name: str, success: bool) -> None:
        """Show a success or failure toast after a manual recovery action completes."""
        self._recovering = ""
        self._show_toast(
            f"{name} repaired."
            if success
            else f"{name} could not be repaired. Contact support@blockstec.com.",
            level="success" if success else "error",
        )

    @QtCore.pyqtSlot(name="handle-daemon-unavailable")
    def handle_daemon_unavailable(self) -> None:
        """Show critical error when D-Bus daemon is unreachable."""
        self._busy = False
        self._busy_timeout_timer.stop()
        self._elapsed_timer.stop()
        self._elapsed_time_label.hide()
        self._progress_label.hide()
        self._cancel_btn.hide()
        self.show_loading(False)
        self._show_toast("Update service not responding. Retrying...")
        self.update_all_btn.setEnabled(False)
        self.reload_btn.setEnabled(True)
        # MainWindow just dropped the overlay; re-lock if this exit is the deploy's restart.
        if not self.hold_for_deploy() and self._restart_pending:
            self._restart_grace_timer.start()
            self._show_finishing_overlay()

    def show_loading(self, loading: bool = False) -> None:
        """Toggle between the spinner overlay and the scrollable component list."""
        self.setUpdatesEnabled(False)
        self._loadwidget.setVisible(loading)
        self._scroll_area.setVisible(not loading)
        self.update_all_btn.setVisible(not loading and self._update_avail)
        self.setUpdatesEnabled(True)
        self.disable_popups.emit(loading)

    def _setup_ui(self) -> None:
        bold_id = QtGui.QFontDatabase.addApplicationFont(
            ":/font/media/fonts for text/Momcake-Bold.ttf"
        )
        self._font_family = QtGui.QFontDatabase.applicationFontFamilies(bold_id)[0]
        thin_id = QtGui.QFontDatabase.addApplicationFont(
            ":/font/media/fonts for text/Momcake-Thin.ttf"
        )
        thin_families = QtGui.QFontDatabase.applicationFontFamilies(thin_id)
        _title_family = thin_families[0] if thin_families else ""

        self.setObjectName("updatePage")
        self.setStyleSheet(
            "#updatePage { background-image: url(:/background/media/1st_background.png); }"
        )
        self.setMinimumSize(QtCore.QSize(600, 360))
        sp = QtWidgets.QSizePolicy(
            QtWidgets.QSizePolicy.Policy.MinimumExpanding,
            QtWidgets.QSizePolicy.Policy.MinimumExpanding,
        )
        sp.setHorizontalStretch(1)
        sp.setVerticalStretch(1)
        self.setSizePolicy(sp)

        content = QtWidgets.QVBoxLayout(self)
        content.setContentsMargins(15, 15, 15, 15)

        header = QtWidgets.QHBoxLayout()
        header.setAlignment(QtCore.Qt.AlignmentFlag.AlignTop)

        self.update_back_btn = IconButton(self)
        self.update_back_btn.setFixedSize(QtCore.QSize(66, 66))
        self.update_back_btn.setFlat(True)
        self.update_back_btn.setPixmap(QtGui.QPixmap(":/ui/media/btn_icons/back.svg"))
        header.addWidget(self.update_back_btn)

        title = QtWidgets.QLabel("Update Manager", self)
        _title_font = QtGui.QFont(_title_family, 24)
        title.setFont(_title_font)
        title.setMinimumSize(QtCore.QSize(100, 60))
        title.setMaximumSize(QtCore.QSize(16777215, 60))
        title.setSizePolicy(
            QtWidgets.QSizePolicy(
                QtWidgets.QSizePolicy.Policy.Expanding,
                QtWidgets.QSizePolicy.Policy.Preferred,
            )
        )
        pal = title.palette()
        pal.setColor(pal.ColorRole.WindowText, QtGui.QColor("#FFFFFF"))
        title.setPalette(pal)
        title.setLayoutDirection(QtCore.Qt.LayoutDirection.RightToLeft)
        title.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        header.addWidget(title)

        self.reload_btn = IconButton(self)
        self.reload_btn.setFixedSize(QtCore.QSize(66, 66))
        self.reload_btn.setFlat(True)
        self.reload_btn.setPixmap(QtGui.QPixmap(":/ui/media/btn_icons/refresh.svg"))
        header.addWidget(self.reload_btn)

        content.addLayout(header, 0)

        self._scroll_area = QtWidgets.QScrollArea(self)
        self._scroll_area.setWidgetResizable(True)
        self._scroll_area.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self._scroll_area.setHorizontalScrollBarPolicy(
            QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._scroll_area.setStyleSheet("background: transparent;")
        self._scroll_area.setVerticalScrollBar(CustomScrollBar())
        QtWidgets.QScroller.grabGesture(
            self._scroll_area.viewport(),
            QtWidgets.QScroller.ScrollerGestureType.TouchGesture,
        )

        self._scroll_content = QtWidgets.QWidget()
        self._scroll_content.setStyleSheet("background: transparent;")
        self._cards_layout = QtWidgets.QVBoxLayout(self._scroll_content)
        self._cards_layout.setContentsMargins(8, 8, 8, 8)
        self._cards_layout.setSpacing(8)
        self._cards_layout.setAlignment(QtCore.Qt.AlignmentFlag.AlignTop)
        self._scroll_area.setWidget(self._scroll_content)
        content.addWidget(self._scroll_area, 1)

        self._loadwidget = LoadingOverlayWidget(
            self, LoadingOverlayWidget.AnimationGIF.DEFAULT
        )
        content.addWidget(self._loadwidget, 1)

        self._elapsed_time_label = QtWidgets.QLabel("00:00", self._loadwidget)
        self._elapsed_time_label.setStyleSheet(
            "color: rgba(255, 255, 255, 200); background: transparent;"
        )
        self._elapsed_time_label.setFont(QtGui.QFont(self._font_family, 16))
        self._elapsed_time_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self._elapsed_time_label.setFixedWidth(100)
        self._elapsed_time_label.hide()

        self._progress_label = QtWidgets.QLabel("", self._loadwidget)
        self._progress_label.setStyleSheet(
            "color: rgba(255, 255, 255, 180); background: transparent;"
        )
        self._progress_label.setFont(QtGui.QFont(self._font_family, 12))
        self._progress_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self._progress_label.setWordWrap(True)
        self._progress_label.hide()

        self._cancel_btn = BlocksCustomButton(self._loadwidget)
        self._cancel_btn.setMinimumSize(QtCore.QSize(240, 60))
        self._cancel_btn.setMaximumSize(QtCore.QSize(320, 60))
        self._cancel_btn.setFont(QtGui.QFont(self._font_family, 18))
        self._cancel_btn.setText("Cancel")
        self._cancel_btn.clicked.connect(self._on_cancel_clicked)
        self._cancel_btn.hide()

        self.update_all_btn = BlocksCustomButton(self)
        self.update_all_btn.setMinimumSize(QtCore.QSize(240, 70))
        self.update_all_btn.setMaximumSize(QtCore.QSize(360, 70))
        self.update_all_btn.setFont(QtGui.QFont(self._font_family, 22))
        self.update_all_btn.setText("Update")
        self.update_all_btn.setPixmap(
            QtGui.QPixmap(":/system/media/btn_icons/update-software-icon.svg")
        )
        content.addWidget(self.update_all_btn, 0, QtCore.Qt.AlignmentFlag.AlignCenter)
        self.update_all_btn.hide()

        self.reboot_btn = BlocksCustomButton(self)
        self.reboot_btn.setMinimumSize(QtCore.QSize(240, 70))
        self.reboot_btn.setMaximumSize(QtCore.QSize(360, 70))
        self.reboot_btn.setFont(QtGui.QFont(self._font_family, 22))
        self.reboot_btn.setText("Reboot")
        self.reboot_btn.setPixmap(QtGui.QPixmap(":/system/media/btn_icons/reboot.svg"))
        content.addWidget(self.reboot_btn, 0, QtCore.Qt.AlignmentFlag.AlignCenter)
        self.reboot_btn.hide()

        self._toast = QtWidgets.QLabel(self)
        self._toast.setWordWrap(True)
        self._toast.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self._toast.setFont(QtGui.QFont(self._font_family, 13))
        self._toast.setFixedHeight(46)
        self._toast.hide()
        content.addWidget(self._toast, 0)
        self._toast_timer = QtCore.QTimer(self)
        self._toast_timer.setSingleShot(True)
        self._toast_timer.setInterval(12000)
        self._toast_timer.timeout.connect(self._toast.hide)

        _arrow = QtGui.QPixmap(":/arrow_icons/media/btn_icons/arrow_right.svg")
        self._chevron_right: QtGui.QPixmap = _arrow
        self._chevron_down: QtGui.QPixmap = _arrow.transformed(
            QtGui.QTransform().rotate(90),
            QtCore.Qt.TransformationMode.SmoothTransformation,
        )
