from .udisks2_dbus_async import (
    UDisks2BlockAsyncInterface,
    UDisks2DriveAsyncInterface,
    UDisks2PartitionAsyncInterface,
    UDisks2FileSystemAsyncInterface,
    UDisks2PartitionTableAsyncInterface,
)


class Device:
    def __init__(
        self,
        path: str,
        DriveInterface: UDisks2DriveAsyncInterface,
        symlink_path: str,
    ) -> None:
        self.path: str = path
        self.symlink_path: str = symlink_path
        self.driver_interface: UDisks2DriveAsyncInterface = DriveInterface
        self.partitions: dict[str, UDisks2PartitionAsyncInterface] = {}
        self.raw_block: dict[str, UDisks2BlockAsyncInterface] = {}
        self.logical_blocks: dict[str, UDisks2BlockAsyncInterface] = {}
        self.file_systems: dict[str, UDisks2FileSystemAsyncInterface] = {}
        self.partition_tables: dict[str, UDisks2PartitionTableAsyncInterface] = {}
        self.symlinks: list[str] = []

    def get_logical_blocks(self) -> dict[str, UDisks2BlockAsyncInterface]:
        """Return the device's logical blocks."""
        return self.logical_blocks

    def get_driver(self) -> UDisks2DriveAsyncInterface | None:
        """Return the drive interface, or None."""
        if not self.driver_interface:
            return None
        return self.driver_interface

    def update_file_system(
        self, path: str, data: UDisks2FileSystemAsyncInterface
    ) -> None:
        """Add or update a filesystem of this device."""
        self.file_systems.update({path: data})

    def update_raw_block(self, path: str, block: UDisks2BlockAsyncInterface) -> None:
        """Add or update a raw block of this device."""
        self.raw_block.update({path: block})

    def update_logical_blocks(
        self, path: str, block: UDisks2BlockAsyncInterface
    ) -> None:
        """Add or update a logical block of this device."""
        self.logical_blocks.update({path: block})

    def update_part_table(
        self, path: str, part: UDisks2PartitionTableAsyncInterface
    ) -> None:
        """Add or update a partition table of this device."""
        self.partition_tables.update({path: part})

    def update_partitions(
        self, path: str, block: UDisks2PartitionAsyncInterface
    ) -> None:
        """Add or update a partition of this device."""
        self.partitions.update({path: block})

    def kill(self) -> None:
        """Delete the device and forget it; used after an unsafe removal."""
        self.delete()

    def delete(self) -> None:
        """Clean up and delete this device."""
        del self.driver_interface
        self.partitions.clear()
        self.raw_block.clear()
        self.file_systems.clear()
        self.partition_tables.clear()
        self.symlinks.clear()
