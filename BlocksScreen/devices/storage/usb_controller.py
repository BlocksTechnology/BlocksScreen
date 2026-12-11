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

    def __init__(self, parent: QtCore.QObject, gcodes_dir: str | None) -> None:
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
        self.udisks.start(self.udisks.Priority.InheritPriority)

    def close(self) -> None:
        """Close usb monitoring tool"""
        # A queued `finished` must not restart the thread deleteLater destroys (qFatal).
        self._closing = True
        self.udisks.close()
        self.deleteLater()

    @QtCore.pyqtSlot(name="monitor-finished")
    def _handle_monitor_finished(self) -> None:
        """Restart the monitor thread whenever it stops, unless the manager is closing."""
        if not self._closing:
            self.udisks.start(self.udisks.Priority.InheritPriority)

    @QtCore.pyqtSlot(str, str, name="device-mounted")
    def handle_mounted_device(self, path, symlink) -> None:
        """Handle new mounted device"""
        pass

    @QtCore.pyqtSlot(str, name="device-unmounted")
    def handle_unmounted_device(self, path) -> None:
        pass

    @QtCore.pyqtSlot(str, dict, name="device-added")
    def handle_new_device(self, path, interface) -> None:
        """Handle new device"""
        pass

    @QtCore.pyqtSlot(str, name="device-removed")
    def handle_rem_device(self, path) -> None:
        """Handle device removed"""
        pass

    @QtCore.pyqtSlot(str, name="hardware_detected")
    def handle_new_hardware(self, path: str) -> None:
        """Handle new usb device hardware"""
        self.banner.new_message(self.banner.MessageType.CONNECT)

    @QtCore.pyqtSlot(str, name="hardware_removed")
    def handle_rem_hardware(self, path: str) -> None:
        """Handle usb device hardware removed"""
        self.banner.new_message(self.banner.MessageType.DISCONNECT)
