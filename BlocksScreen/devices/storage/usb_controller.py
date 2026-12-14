import logging
import typing
import pathlib
from PyQt6 import QtCore

from .udisks2 import UDisksDBusAsync
from lib.panels.widgets.Common.bannerPopup import BannerPopup


class USBManager(QtCore.QObject):
    usb_add: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        str, dict, name="usb-add"
    )
    usb_rem: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        str, str, name="usb-rem"
    )
    usb_hardware_detected: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        str, name="hardware-detected"
    )
    usb_hardware_removed: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        str, name="hardware-removed"
    )
    usb_monitor_started: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        name="usb-monitor-started"
    )
    usb_monitor_finished: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        name="usb-monitor-finished"
    )
    usb_mounted: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        str, str, name="device-mounted"
    )

    usb_unmounted: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        str, name="device-unmounted"
    )

    _RESTART_DELAY_MS: typing.ClassVar[int] = 2000
    _MAX_RESTART_DELAY_MS: typing.ClassVar[int] = 60_000

    def __init__(
        self, parent: QtCore.QObject, gcodes_dir: str | pathlib.Path | None
    ) -> None:
        super().__init__(parent)

        self.gcodes_dir: pathlib.Path = (
            pathlib.Path(gcodes_dir).expanduser()
            if gcodes_dir
            else pathlib.Path.home() / "printer_data" / "gcodes"
        )

        if not self.gcodes_dir.is_dir():
            logging.info("Provided gcodes directory does not exist.")

        self.udisks: UDisksDBusAsync = UDisksDBusAsync(
            parent=self, gcodes_dir=self.gcodes_dir
        )
        self.banner = BannerPopup()
        self._closing: bool = False
        # Delayed so a failing system D-Bus doesn't restart the monitor in a tight loop
        self._restart_timer = QtCore.QTimer(self)
        self._restart_timer.setSingleShot(True)
        self._restart_timer.setInterval(self._RESTART_DELAY_MS)
        self._restart_timer.timeout.connect(self._restart_monitor)
        self._restart_delay_ms: int = self._RESTART_DELAY_MS
        self._run_clock = QtCore.QElapsedTimer()
        self.udisks.hardware_detected.connect(self.handle_new_hardware)
        self.udisks.hardware_detected.connect(self.usb_hardware_detected)
        self.udisks.hardware_removed.connect(self.handle_rem_hardware)
        self.udisks.hardware_removed.connect(self.usb_hardware_removed)
        self.udisks.device_added.connect(self.handle_new_device)
        self.udisks.device_added.connect(self.usb_add)
        self.udisks.device_removed.connect(self.handle_rem_device)
        self.udisks.device_removed.connect(self.usb_rem)
        self.udisks.device_mounted.connect(self.handle_mounted_device)
        self.udisks.device_mounted.connect(self.usb_mounted)
        self.udisks.device_unmounted.connect(self.handle_unmounted_device)
        self.udisks.device_unmounted.connect(self.usb_unmounted)
        self.udisks.started.connect(self.usb_monitor_started)
        self.udisks.finished.connect(self.usb_monitor_finished)
        self.udisks.finished.connect(self._handle_monitor_finished)
        self._start_monitor()

    def close(self) -> None:
        """Close the USB monitor."""
        # A queued `finished` must not restart the thread deleteLater destroys (qFatal).
        self._closing = True
        self._restart_timer.stop()
        self.udisks.close()
        self.deleteLater()

    @QtCore.pyqtSlot(name="monitor-finished")
    def _handle_monitor_finished(self) -> None:
        """Schedule a monitor restart whenever it stops, unless the manager is closing."""
        if self._closing:
            return
        # Back off while D-Bus keeps failing; a run that stayed up resets the delay.
        if self._run_clock.elapsed() >= self._MAX_RESTART_DELAY_MS:
            self._restart_delay_ms = self._RESTART_DELAY_MS
        self._restart_timer.start(self._restart_delay_ms)
        self._restart_delay_ms = min(
            self._restart_delay_ms * 2, self._MAX_RESTART_DELAY_MS
        )

    @QtCore.pyqtSlot(name="restart-monitor")
    def _restart_monitor(self) -> None:
        """Start the monitor thread again, unless the manager closed meanwhile."""
        if not self._closing:
            self._start_monitor()

    def _start_monitor(self) -> None:
        """Start the monitor thread and time its run for the restart backoff."""
        self._run_clock.start()
        self.udisks.start(self.udisks.Priority.InheritPriority)

    @QtCore.pyqtSlot(str, str, name="device-mounted")
    def handle_mounted_device(self, path, symlink) -> None:
        """Handle a mounted device."""
        pass

    @QtCore.pyqtSlot(str, name="device-unmounted")
    def handle_unmounted_device(self, path) -> None:
        pass

    @QtCore.pyqtSlot(str, dict, name="device-added")
    def handle_new_device(self, path, interface) -> None:
        """Handle a new device."""
        pass

    @QtCore.pyqtSlot(str, name="device-removed")
    def handle_rem_device(self, path) -> None:
        """Handle a removed device."""
        pass

    @QtCore.pyqtSlot(str, name="hardware_detected")
    def handle_new_hardware(self, path: str) -> None:
        """Handle new USB hardware."""
        self.banner.new_message(self.banner.MessageType.CONNECT)

    @QtCore.pyqtSlot(str, name="hardware_removed")
    def handle_rem_hardware(self, path: str) -> None:
        """Handle removed USB hardware."""
        self.banner.new_message(self.banner.MessageType.DISCONNECT)
