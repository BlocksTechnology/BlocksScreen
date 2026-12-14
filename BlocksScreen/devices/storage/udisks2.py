import asyncio
import functools
import logging
import os
import pathlib
import shutil
import typing
import unicodedata
from collections.abc import Coroutine

import sdbus
from helper_methods import USB_FALLBACK_NAME, USB_LABEL_PREFIX, USB_LINK_PREFIXES
from PyQt6 import QtCore, sip

from .device import Device
from .udisks2_dbus_async import (
    Interfaces,
    UDisks2AsyncManager,
    UDisks2BlockAsyncInterface,
    UDisks2DriveAsyncInterface,
    UDisks2FileSystemAsyncInterface,
    UDisks2PartitionAsyncInterface,
    UDisks2PartitionTableAsyncInterface,
)

UDisks2_service: str = "org.freedesktop.UDisks2"
UDisks2_obj_path: str = "org/freedesktop/UDisks2"
AlreadyMountedException = "org.freedesktop.UDisks2.Error.AlreadyMounted"
_STOP_WAIT_MS = 15000
# Detached monitors stay referenced until they finish, so sip never collects a live one.
_DETACHED: list[QtCore.QThread] = []


def validate_label(label: str, strict: bool = True, max_length: int = 100) -> str:
    """Sanitize a filesystem label; *strict* returns "" on any invalid input."""
    if not label:
        return ""
    if not label.strip():
        return ""
    if len(label.encode("utf-8")) > max_length:
        return "" if strict else label[:max_length]
    normalized_label = unicodedata.normalize("NFC", label)
    if any(ord(char) < 32 for char in normalized_label):
        if strict:
            return ""
        normalized_label = "".join(char for char in normalized_label if ord(char) >= 32)

    dangerous_chars = {
        "\0",
        "/",
        "\\",
        ";",
        "|",
        "&",
        "$",
        "`",
        "(",
        ")",
        "{",
        "}",
        "[",
        "]",
        "<",
        ">",
        '"',
        "'",
        "*",
        "?",
        "!",
    }
    clean_label = "".join(c for c in normalized_label if c not in dangerous_chars)
    if (
        ".." in clean_label
        or clean_label.startswith("/")
        or clean_label.startswith("\\")
    ):
        return (
            ""
            if strict
            else clean_label.replace("..", "").replace("/", "_").replace("\\", "_")
        )

    final_label = clean_label.strip(" .")[:max_length]
    return final_label if final_label else ""


def _on_task_done(
    task_stack: set[asyncio.Task[typing.Any]], task: asyncio.Task[typing.Any]
) -> None:
    """Drop the finished task and log its exception, if any."""
    task_stack.discard(task)
    if task.cancelled():
        logging.debug("Task %s was cancelled", task.get_name())
        return
    exc = task.exception()
    if exc is not None:
        logging.error("Caught exception in %s: %s", task.get_name(), exc, exc_info=exc)


def fire_n_forget(
    coro: Coroutine[typing.Any, typing.Any, typing.Any],
    name: str,
    task_stack: set[asyncio.Task[typing.Any]],
) -> asyncio.Task[typing.Any]:
    """Schedule coro as a task kept alive in task_stack until it finishes."""
    task: asyncio.Task[typing.Any] = asyncio.create_task(coro, name=name)
    task_stack.add(task)
    task.add_done_callback(functools.partial(_on_task_done, task_stack))
    return task


class UDisksDBusAsync(QtCore.QThread):
    hardware_detected: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        str, name="hardware-detected"
    )
    device_added: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        str, dict, name="device-added"
    )
    device_removed: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        str, str, name="device-removed"
    )  # device path
    hardware_removed: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        str, name="hardware-removed"
    )  # device path
    device_mounted: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        str, str, name="device-mounted"
    )  # device path, new symlink path
    device_unmounted: typing.ClassVar[QtCore.pyqtSignal] = QtCore.pyqtSignal(
        str, name="device-unmounted"
    )

    def __init__(self, parent: QtCore.QObject, gcodes_dir: str | pathlib.Path) -> None:
        super().__init__(parent)
        self.task_stack: set[asyncio.Task[typing.Any]] = set()
        self.gcodes_path: pathlib.Path = pathlib.Path(gcodes_dir)
        # Opened per run: sd-bus binds a connection to the first event loop using it.
        self.system_bus: sdbus.SdBus | None = None
        self.obj_manager: UDisks2AsyncManager | None = None
        self._active: bool = False
        self._closing: bool = False
        self.loop: asyncio.AbstractEventLoop | None = None
        self.controlled_devs: dict[str, Device] = {}
        self.stop_event: asyncio.Event = asyncio.Event()
        self.listener_running: bool = False
        self._cleanup_broken_symlinks()
        self._cleanup_legacy_dir()

    @property
    def active(self) -> bool:
        return self._active

    def run(self) -> None:
        """Start UDisks2 USB monitoring.

        close() cancels the listener tasks, so run_until_complete returns normally.
        """
        self.stop_event.clear()
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self._active = True
        try:
            self._open_bus()
            self.loop.run_until_complete(self.monitor_dbus())
        except sdbus.SdBusBaseError as err:
            logging.error("UDisks2 monitor could not open the system bus: %s", err)
        except asyncio.CancelledError as err:
            logging.info("UDisks2 monitor cancelled: %s", err)
        except RuntimeError as err:
            if self.stop_event.is_set():
                logging.debug("UDisks2 monitor stopped during shutdown: %s", err)
            else:
                logging.warning("UDisks2 monitor unexpected RuntimeError: %s", err)
        except Exception:
            # Escaping QThread.run() aborts the app; USBManager restarts the run.
            logging.exception("UDisks2 monitor failed")
        finally:
            self._drain_loop()
            self._release_devices()
            self._close_bus()
            self._active = False

    def _open_bus(self) -> None:
        """Open this run's system bus connection and UDisks2 object manager proxy."""
        self.system_bus = sdbus.sd_bus_open_system()
        sdbus.set_default_bus(self.system_bus)
        self.obj_manager = UDisks2AsyncManager.new_proxy(
            service_name="org.freedesktop.UDisks2",
            object_path="/org/freedesktop/UDisks2",
            bus=self.system_bus,
        )

    def _close_bus(self) -> None:
        """Close this run's bus connection so a restart never leaves one open."""
        bus, self.system_bus = self.system_bus, None
        self.obj_manager = None
        if bus is None:
            return
        try:
            bus.close()
        except Exception as e:
            # An exception escaping QThread.run() is a qFatal in PyQt6.
            logging.debug("UDisks2 bus close encountered: %s", e)

    def _release_devices(self) -> None:
        """Drop every tracked device; restore_tracked rebuilds them on the next start."""
        try:
            while self.controlled_devs:
                _, dev = self.controlled_devs.popitem()
                dev.delete()
        except Exception as e:
            # An exception escaping QThread.run() is a qFatal in PyQt6.
            logging.debug("UDisks2 device release encountered: %s", e)

    def _cancel_tasks(self) -> None:
        """Cancel every tracked task. Scheduled onto the loop thread."""
        for task in list(self.task_stack):
            _ = task.cancel()

    def _drain_loop(self) -> None:
        """Cancel any stragglers and close the loop so nothing stays pending."""
        if self.loop is None:
            return
        try:
            pending = asyncio.all_tasks(self.loop)
            for task in pending:
                _ = task.cancel()
            if pending:
                self.loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
            self.loop.run_until_complete(self.loop.shutdown_asyncgens())
        except Exception as e:
            logging.debug("UDisks2 loop drain encountered: %s", e)
        finally:
            self.loop.close()

    def close(self) -> None:
        """Stop the monitor thread and tear the event loop down cleanly.

        Never ``terminate``: it can kill the thread while it holds the GIL and hang the app.
        """
        try:
            in_thread = QtCore.QThread.currentThread() is self
            if not in_thread:
                # Covers a stop before the loop runs; monitor_dbus checks it.
                self._closing = True
            loop = self.loop
            if loop is not None and loop.is_running():
                self.stop_event.set()
                loop.call_soon_threadsafe(self._cancel_tasks)
            if in_thread:
                # In-thread call from monitor_dbus: run() finishes the teardown.
                return
            if self.isRunning() and not self.wait(_STOP_WAIT_MS):
                self._detach()
                return
            self.deleteLater()
        except Exception as e:
            logging.error(
                "Caught exception while trying to close Udisks2 monitor: %s", e
            )

    def _detach(self) -> None:
        """Orphan a monitor that will not stop, since deleting a running QThread aborts."""
        logging.warning(
            "UDisks2 monitor did not stop in %d s; detached, USB monitoring stays"
            " down until BlocksScreen restarts",
            _STOP_WAIT_MS // 1000,
        )
        _DETACHED[:] = [t for t in _DETACHED if not t.isFinished()]
        self.setParent(None)
        sip.transferto(self, None)
        _DETACHED.append(self)

    async def monitor_dbus(self) -> None:
        """Listen to UDisks2 add, remove and change signals; symlink new drives."""
        if self._closing:
            return
        tasks: dict[str, Coroutine[typing.Any, typing.Any, typing.Any]] = {
            "add": self._add_interface_listener(),
            "rem": self._rem_interface_listener(),
            "prop": self._properties_changed_listener(),
        }
        _ = fire_n_forget(
            coro=self.restore_tracked(),
            name="Main-Restore-Discovery",
            task_stack=self.task_stack,
        )
        managed_tasks: list[asyncio.Task[typing.Any]] = []
        for name, coro in tasks.items():
            t = asyncio.create_task(coro, name=name)
            self.task_stack.add(t)
            t.add_done_callback(self.task_stack.discard)
            managed_tasks.append(t)
        try:
            await asyncio.gather(*managed_tasks)
        except asyncio.CancelledError as e:
            for task in self.task_stack:
                _ = task.cancel()
            logging.info("UDisks2 Monitor stopped: %s", e)
            self._active = False
        except sdbus.SdBusBaseError as e:
            logging.error("Caught generic fatal Sdbus exception: %s", e, exc_info=True)
            self.close()
        except Exception as e:
            logging.error("Caught exception UDisks2 listeners failed: %s", e)
            self._active = False

    async def restore_tracked(self) -> None:
        """Restore tracking of the mass storage devices already present."""
        info = await self.obj_manager.get_managed_objects()
        for path, interfaces in info.items():
            fire_n_forget(
                coro=self._handle_new_device(path, interfaces),
                name=f"Restore-Discovery-{path}",
                task_stack=self.task_stack,
            )

    async def _add_interface_listener(self) -> None:
        """Track a new UDisks2 interface and symlink it into the gcodes directory."""
        async for path, interfaces in self.obj_manager.interfaces_added:
            fire_n_forget(
                self._handle_new_device(path, interfaces),
                name=f"UDisks-Discovery-{path}",
                task_stack=self.task_stack,
            )

    async def _handle_new_device(self, path: str, interfaces) -> None:
        """Track a new device, from interfaces_added or from get_managed_objects."""
        try:
            if Interfaces.Drive.value in interfaces:
                ddev: UDisks2DriveAsyncInterface = UDisks2DriveAsyncInterface.new_proxy(
                    service_name=UDisks2_service,
                    object_path=path,
                    bus=self.system_bus,
                )
                hwbus: str = await ddev.connection_bus
                logging.debug(
                    "New Hardware device recognized type: %s \n  path: %s",
                    hwbus,
                    path,
                )
                media_removable, ejectable, con_bus = await asyncio.gather(
                    ddev.media_removable, ddev.ejectable, ddev.connection_bus
                )
                if not (media_removable and ejectable and con_bus == "usb"):
                    # Only removable USB storage media
                    return
                device: Device = Device(
                    path, DriveInterface=ddev, symlink_path=self.gcodes_path.as_posix()
                )
                self.controlled_devs.update({path: device})
                self.hardware_detected[str].emit(path)
            if Interfaces.Block.value in interfaces:
                bdev: UDisks2BlockAsyncInterface = UDisks2BlockAsyncInterface.new_proxy(
                    service_name=UDisks2_service,
                    object_path=path,
                    bus=self.system_bus,
                )
                drv_path: str = await bdev.drive
                hint_sys, hint_ignore = await asyncio.gather(
                    bdev.hint_system, bdev.hint_ignore
                )
                dev_name = await bdev.hint_name or await bdev.id_label
                if hint_sys or hint_ignore:
                    # Ignore devices flagged as system or hidden.
                    return
                if drv_path in self.controlled_devs:
                    dev: Device = self.controlled_devs[drv_path]
                    if all(
                        phase in interfaces
                        for phase in (
                            Interfaces.PartitionTable.value,
                            Interfaces.Block.value,
                        )
                    ):
                        devpt: UDisks2PartitionTableAsyncInterface = (
                            UDisks2PartitionTableAsyncInterface.new_proxy(
                                service_name=UDisks2_service,
                                object_path=path,
                                bus=self.system_bus,
                            )
                        )
                        dev.update_raw_block(path, bdev)
                        dev.update_part_table(path, devpt)
                    if Interfaces.Filesystem.value in interfaces:
                        devfs: UDisks2FileSystemAsyncInterface = (
                            UDisks2FileSystemAsyncInterface.new_proxy(
                                service_name=UDisks2_service,
                                object_path=path,
                                bus=self.system_bus,
                            )
                        )
                        dev.update_file_system(path, devfs)
                        self.device_added.emit(path, interfaces)
                        _label = dev_name or ""
                        self.mount(dev, _label)
                    if Interfaces.Partition.value in interfaces:
                        devpart: UDisks2PartitionAsyncInterface = (
                            UDisks2PartitionAsyncInterface.new_proxy(
                                service_name=UDisks2_service,
                                object_path=path,
                                bus=self.system_bus,
                            )
                        )
                        dev.update_partitions(path, devpart)
                    dev.update_logical_blocks(path, bdev)
        except sdbus.dbus_exceptions.DbusUnknownMethodError as e:
            logging.error(
                "Caught exception on device inserted unknown method: %s",
                e,
                exc_info=True,
            )
        except sdbus.dbus_exceptions.DbusUnknownInterfaceError as e:
            logging.error(
                "Caught exception on device inserted unknown interface: %s",
                e,
                exc_info=True,
            )
        except Exception as e:
            logging.error(
                "Caught fatal exception during discovery process %s: %s",
                path,
                e,
                exc_info=True,
            )

    async def _properties_changed_listener(self) -> None:
        """Update tracked objects on a UDisks2 properties_changed signal."""
        async for (
            path,
            changed_properties,
            invalid_properties,
        ) in self.obj_manager.properties_changed:
            pass

    async def _rem_interface_listener(self) -> None:
        """Untrack a removed device and clean up what it left behind."""
        async for path, interfaces in self.obj_manager.interfaces_removed:
            try:
                if Interfaces.Drive.value in interfaces:
                    if path in self.controlled_devs:
                        device: Device = self.controlled_devs.pop(path)
                        device.kill()
                        del device
                        # Reap first: a refresh now would still list the link.
                        self._cleanup_broken_symlinks()
                        self.hardware_removed[str].emit(path)
                        continue
                self._cleanup_broken_symlinks()
            except sdbus.dbus_exceptions.DbusUnknownMethodError as e:
                logging.error(
                    "Caught exception on device removed unknown method: %s",
                    e,
                    exc_info=True,
                )
            except sdbus.dbus_exceptions.DbusUnknownInterfaceError as e:
                logging.error(
                    "Caught exception on device removed unknown interface %s",
                    e,
                    exc_info=True,
                )
            except Exception as e:
                logging.error(
                    "Caught fatal exception on removed device: %s, %s",
                    path,
                    e,
                    exc_info=True,
                )

    def mount(self, device: Device, label: str = ""):
        """Mount the device's filesystems."""
        for path, filesystem in device.file_systems.items():
            _ = fire_n_forget(
                coro=self._mount_filesystem(filesystem, label, path),
                name=f"Mount-filesystem-{path}",
                task_stack=self.task_stack,
            )

    def _announce_mount(self, dev_path: str, symlink: str) -> str:
        """Announce a new USB folder to the files view."""
        if symlink:
            self.device_mounted[str, str].emit(dev_path, symlink)
        return symlink

    async def _mount_filesystem(
        self,
        filesystem: UDisks2FileSystemAsyncInterface,
        label: str = "",
        dev_path: str = "",
    ) -> str:
        val_label: str = validate_label(label)
        try:
            opts: dict[str, tuple[str, typing.Any]] = {
                "auto.no_user_interactions": ("b", True),
                "fstype": ("s", "auto"),
                "as-user": ("s", os.environ.get("USER")),
                "options": ("s", "rw,relatime,sync"),
            }
            mnt_path: str = await filesystem.mount(opts)
            return self._announce_mount(
                dev_path,
                self.add_symlink(
                    path=mnt_path,
                    label=val_label,
                    dst_path=self.gcodes_path.as_posix(),
                ),
            )
        except sdbus.SdBusUnmappedMessageError as e:
            if AlreadyMountedException in e.args[0]:
                logging.debug(
                    "Device filesystem already mounted on %s, verifying gcodes symlink",
                    str(e.args[1]),
                )
                mount_points: list[bytes] = await filesystem.mount_points
                if not mount_points:
                    return ""
                mpoint: str = mount_points[0].decode("utf-8").strip("\x00")
                if not os.path.exists(mpoint):
                    return ""
                return self._announce_mount(
                    dev_path,
                    self.add_symlink(
                        path=mpoint,
                        dst_path=self.gcodes_path.as_posix(),
                        label=val_label,
                    ),
                )
        except Exception as e:
            logging.error(
                "Caught exception while mounting file system %s : %s",
                filesystem,
                e,
                exc_info=True,
            )
        return ""

    def add_symlink(
        self,
        path: str,
        dst_path: str,
        label: str = "",
        _index: int = 0,
        _validated: bool = False,
    ) -> str:
        """Create a symlink to *path* in *dst_path*; an existing link to it is reused.

        Unlabelled drives become "USB DRIVE", then "USB DRIVE [1-254]".
        Labels and directories must already be sanitized.
        """
        if not _validated and label:
            label = validate_label(label, strict=True)
            label = USB_LABEL_PREFIX + label
        fallback = USB_FALLBACK_NAME if _index == 0 else f"{USB_FALLBACK_NAME} {_index}"
        dstb = pathlib.Path(dst_path).joinpath(label if label else fallback)
        try:
            if not os.path.islink(dstb):
                os.symlink(src=path, dst=dstb)
                return dstb.as_posix() if os.path.exists(dstb) else ""
            if os.path.islink(dstb):
                if dstb.resolve().as_posix() == pathlib.Path(path).as_posix():
                    return dstb.as_posix()
            if not label:
                _index += 1
                if _index == 255:
                    return ""
                return self.add_symlink(path, dst_path, label, _index, _validated=True)
            if self.rem_symlink(path=dstb.as_posix()):
                return self.add_symlink(path, dst_path, label, _validated=True)
        except PermissionError:
            logging.error(
                "Caught fatal exception no permissions, unable to create symlink on specified path"
            )
        except OSError as e:
            logging.error("Caught fatal exception OSERROR %s", e)
        return ""

    def rem_symlink(self, path: str | pathlib.Path) -> bool:
        """Remove only symlinks in *path* we may remove."""
        resolved_path = pathlib.Path(path)
        resolved_gcodes_path = pathlib.Path(self.gcodes_path).as_posix()
        try:
            _ = resolved_path.relative_to(resolved_gcodes_path)
        except ValueError:
            logging.error("Path transversal attempt in rem_symlink: %s", path)
            return False

        if not os.path.islink(resolved_path):
            logging.error("Provided path %s is NOT a symlink, refusing to delete", path)
            return False
        try:
            os.remove(resolved_path)
            return True
        except (PermissionError, OSError):
            logging.error("Caught fatal exception failed to remove symlink %s", path)
        return False

    def _cleanup_symlinks(self) -> None:
        """Remove all USB symlinks in gcodes; devices lose track of their links."""
        for dir in self.gcodes_path.rglob("*"):
            if os.path.islink(dir):
                _ = self.rem_symlink(dir.as_posix())

    def _is_symlink_live(self, link: pathlib.Path) -> bool:
        """Live only while the target is still a mountpoint."""
        if not os.path.exists(link):
            return False
        # Never reap links we did not create.
        if not link.name.startswith(USB_LINK_PREFIXES):
            return True
        return os.path.ismount(os.path.realpath(link))

    def _cleanup_broken_symlinks(self) -> None:
        """Remove dead USB symlinks and announce each removal."""
        for dir in self.gcodes_path.rglob("*"):
            if not os.path.islink(dir) or self._is_symlink_live(dir):
                continue
            if self.rem_symlink(dir):
                self.device_unmounted[str].emit(dir.as_posix())

    def _cleanup_legacy_dir(self) -> None:
        """Remove the legacy USB directory that held every USB symlink."""
        try:
            legacy_dir = self.gcodes_path.joinpath("USB")
            if legacy_dir.is_dir() and not (
                legacy_dir.is_symlink() or legacy_dir.is_file()
            ):
                shutil.rmtree(legacy_dir)
        except Exception:
            logging.debug("Failed to remove legacy dir")
            return
