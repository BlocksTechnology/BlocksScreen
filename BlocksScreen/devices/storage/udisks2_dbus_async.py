# sdbus async interfaces and object manager for UDisks2.
# Hugo Costa hugo.santos.costa@gmail.com
import enum
import typing

import sdbus


class Interfaces(enum.Enum):
    Filesystem = "org.freedesktop.UDisks2.Filesystem"
    Drive = "org.freedesktop.UDisks2.Drive"
    Partition = "org.freedesktop.UDisks2.Partition"
    Block = "org.freedesktop.UDisks2.Block"
    PartitionTable = "org.freedesktop.UDisks2.PartitionTable"

    @classmethod
    def has_value(cls, value) -> bool:
        return value in (item.value for item in cls)


class UDisks2AsyncManager(sdbus.DbusObjectManagerInterfaceAsync):
    """Async D-Bus object manager for UDisks2."""

    def __init__(self) -> None:
        super().__init__()


class UDisks2PartitionTableAsyncInterface(
    sdbus.DbusInterfaceCommonAsync, interface_name=Interfaces.PartitionTable.value
):
    def __init__(self) -> None:
        super().__init__()

    @sdbus.dbus_property_async(property_signature="ao")
    def partitions(self) -> list[str]:
        """Object paths of the partitions in this table."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="s")
    def type(self) -> str:
        """Partition table type: 'dos', 'gpt', or '' if unknown."""
        raise NotImplementedError


class UDisks2PartitionAsyncInterface(
    sdbus.DbusInterfaceCommonAsync, interface_name=Interfaces.Partition.value
):
    def __init__(self) -> None:
        super().__init__()

    @sdbus.dbus_method_async(input_signature="s")
    async def set_type(self, type: str) -> None:
        """Set the partition type."""
        raise NotImplementedError

    @sdbus.dbus_method_async(input_signature="s")
    async def set_name(self, name: str) -> None:
        """Set the partition name."""
        raise NotImplementedError

    @sdbus.dbus_method_async(input_signature="a{sv}")
    async def delete(self, opts: dict[str, typing.Any]) -> None:
        """Delete the partition."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="u")
    def number(self) -> int:
        """Partition number in its table."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="s")
    def type(self) -> str:
        """Partition type: a hex code (0x83) for dos tables, a UUID for gpt."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="t")
    def flags(self) -> int:
        """Partition flags.

        dos: bit 7 bootable. gpt: bit 0 system, 2 legacy BIOS boot, 60 read-only,
        62 hidden, 63 no automount.
        """
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="t")
    def offset(self) -> int:
        """Partition offset in bytes."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="t")
    def size(self) -> int:
        """Partition size in bytes."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="s")
    def name(self) -> str:
        """Partition name."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="s")
    def uuid(self) -> str:
        """Partition UUID."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="o")
    def table(self) -> str:
        """Object path of the partition table holding this partition."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="b")
    def is_container(self) -> bool:
        """Whether the partition contains others, such as a dos extended partition."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="b")
    def is_contained(self) -> bool:
        """Whether the partition is inside another partition."""
        raise NotImplementedError


class UDisks2FileSystemAsyncInterface(
    sdbus.DbusInterfaceCommonAsync, interface_name=Interfaces.Filesystem.value
):
    def __init__(self) -> None:
        super().__init__()

    @sdbus.dbus_method_async(input_signature="a{sv}", result_signature="s")
    async def mount(self, opts) -> str:
        """Mount the filesystem and return the mount path."""
        raise NotImplementedError

    @sdbus.dbus_method_async(input_signature="a{sv}")
    async def unmount(self, opts) -> None:
        """Unmount the filesystem; options include force (type b)."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="t")
    def size(self) -> int:
        """Filesystem size in bytes."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="ayy")
    def mount_points(self) -> list[bytes]:
        """Mount points of the filesystem; empty when not mounted."""
        raise NotImplementedError


class UDisks2BlockAsyncInterface(
    sdbus.DbusInterfaceCommonAsync, interface_name=Interfaces.Block.value
):
    def __init__(self) -> None:
        super().__init__()

    @sdbus.dbus_property_async(property_signature="s")
    def hint_name(self) -> str:
        """Name to present the device by, if not blank."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="b")
    def hint_system(self) -> bool:
        """Whether this is a system device, needing extra permissions to access."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="b")
    def hint_ignore(self) -> bool:
        """Whether the device should be hidden from users."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="ay")
    def device(self) -> list[int] | bytes:
        """Special device file of the block device."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="t")
    def device_number(self) -> int:
        """Device dev_t of the block device."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="s")
    def id(self) -> str:
        """Unique persistent device identifier, or blank."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="s")
    def id_label(self) -> str:
        """Filesystem label, or blank if none or unknown."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="s")
    def id_UUID(self) -> str:
        """Filesystem UUID; its format depends on the data on the device."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="s")
    def id_usage(self) -> str:
        """Probed signature: filesystem, crypto, raid, other, or blank if none."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="s")
    def id_type(self) -> str:
        """Probe detail for IdUsage, such as vfat, crypto_LUKS, LVM2_member or swap."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="ayy")
    def symlinks(self) -> list[bytes]:
        """Symlinks in /dev pointing to the device."""
        raise NotImplementedError

    @sdbus.dbus_method_async(input_signature="a{sv}")
    async def rescan(self, opts: dict[str, typing.Any]) -> None:
        """Ask the kernel to rescan the device and update its state."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="o")
    def drive(self) -> str:
        """Object path of the drive this block belongs to, or '/' if none."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="a(sa{sv})")
    def configuration(self) -> list[typing.Any]:
        """Configuration entries as (type, details) pairs, such as fstab or crypttab."""
        raise NotImplementedError


class UDisks2DriveAsyncInterface(
    sdbus.DbusInterfaceCommonAsync, interface_name=Interfaces.Drive.value
):
    def __init__(self) -> None:
        super().__init__()

    @sdbus.dbus_property_async(property_signature="s")
    def revision(self) -> str:
        """Firmware revision, or blank if unknown."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="s")
    def WWN(self) -> str:
        """World Wide Name of the drive, or blank if unknown."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="a{sv}")
    def configuration(self) -> dict[str, typing.Any]:
        """Configuration directives applied when the drive connects."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="b")
    def can_power_off(self) -> bool:
        """Whether the drive can be safely removed or powered off."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="s")
    def model(self) -> str:
        """Drive model name, or blank if unknown."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="s")
    def connection_bus(self) -> str:
        """Physical connection bus, such as 'usb', 'sdio' or 'ieee1394'."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="s")
    def serial(self) -> str:
        """Serial number, or blank if unknown."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="b")
    def ejectable(self) -> bool:
        """Whether the media can be ejected; only a guess."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="b")
    def removable(self) -> bool:
        """Whether the drive or its media is removable by the user; only a guess."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="t")
    def time_detected(self) -> int:
        """Time the drive was first detected."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="b")
    def media_available(self) -> bool:
        """Whether media is available; always True if no media change is detected."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="b")
    def media_changed_detected(self) -> bool:
        """Whether media changes are detected."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="s")
    def media(self) -> str:
        """Kind of media, or blank if unknown."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="b")
    def media_removable(self) -> bool:
        """Whether the media can be removed from the drive."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="s")
    def id(self) -> str:
        """Unique persistent drive identifier, or blank."""
        raise NotImplementedError

    @sdbus.dbus_property_async(property_signature="s")
    def vendor(self) -> str:
        """Drive vendor name, or blank if unknown."""
        raise NotImplementedError

    @sdbus.dbus_method_async(input_signature="a{sv}")
    async def eject(self, opts: dict[str, typing.Any]) -> None:
        """Eject the media from the drive."""

        raise NotImplementedError
