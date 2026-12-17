"""Board inventory: `mcu_config/<name>.config` plus an optional `<name>.katapult.config`.

Each Klipper config opens with `# key: value` lines naming how the board is reached.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from mcu_preflight import read_kconfig

_META_RE = re.compile(r"^#\s*([a-z_]+):\s*(.+)")
# Globs and section names keep inner spaces; ids and addresses lose every space.
_TEXT_KEYS = frozenset(
    {"serial", "dfu_mem", "katapult_dfu_mem", "klipper_section", "linux"}
)
_ID_KEYS = frozenset(
    {
        "mcu_type",
        "bootsel",
        "dfu",
        "dfu_addr",
        "dfu_alt",
        "katapult_bootsel",
        "katapult_dfu",
    }
)
_VIDPID_KEYS = ("bootsel", "dfu", "katapult_bootsel", "katapult_dfu")
_VIDPID_RE = re.compile(r"^[0-9a-fA-F]{4}:[0-9a-fA-F]{4}$")


class InventoryError(Exception):
    """A board config is unusable as written."""


def parse_int(value: str | None) -> int | None:
    """Integer from a decimal or `0x` string; None when absent or malformed."""
    try:
        return None if value is None else int(value, 0)
    except ValueError:
        return None


def parse_metadata(text: str) -> dict[str, str]:
    """`# key: value` header lines, up to the first non-comment line."""
    meta: dict[str, str] = {}
    for line in text.splitlines():
        if not line.lstrip().startswith("#"):
            break
        match = _META_RE.match(line)
        if not match:
            continue
        key, value = match.groups()
        if key in _TEXT_KEYS:
            meta[key] = value.rstrip()
        elif key in _ID_KEYS:
            meta[key] = value.replace(" ", "")
    return meta


def _check_metadata(name: str, meta: dict[str, str]) -> None:
    for key in _VIDPID_KEYS:
        if key in meta and not _VIDPID_RE.match(meta[key]):
            raise InventoryError(f"{name}: {key} '{meta[key]}' is not vid:pid")
    for key in ("dfu_addr", "dfu_alt"):
        if key in meta and parse_int(meta[key]) is None:
            raise InventoryError(f"{name}: {key} '{meta[key]}' is not a number")


@dataclass(frozen=True)
class Board:
    """One board as configured; says nothing about whether it is connected."""

    name: str
    config: Path
    kconfig: dict[str, str]
    meta: dict[str, str]
    katapult_config: Path | None = None
    katapult_kconfig: dict[str, str] | None = None

    @property
    def mach(self) -> str:
        """`stm32`, `rp2040`, `linux`, or `other`."""
        if self.kconfig.get("CONFIG_MACH_STM32") == "y":
            return "stm32"
        if self.kconfig.get("CONFIG_MACH_RPXXXX") == "y":
            return "rp2040"
        if self.kconfig.get("CONFIG_MACH_LINUX") == "y":
            return "linux"
        return "other"

    @property
    def is_bridge(self) -> bool:
        """USB-to-CAN bridge: flashing it drops the bus every CAN node sits on."""
        return self.kconfig.get("CONFIG_USBCANBUS") == "y"

    @property
    def app_addr(self) -> int | None:
        """Flash address the Klipper image is linked at."""
        return parse_int(self.kconfig.get("CONFIG_FLASH_APPLICATION_ADDRESS"))

    @property
    def behind_bootloader(self) -> bool:
        """True when the app needs Katapult in front of it to boot."""
        if self.mach == "rp2040":
            return self.kconfig.get("CONFIG_RPXXXX_HAVE_BOOTLOADER") == "y"
        if self.mach == "stm32":
            boot = parse_int(self.kconfig.get("CONFIG_FLASH_BOOT_ADDRESS"))
            return (
                boot is not None and self.app_addr is not None and boot != self.app_addr
            )
        return False


def load_board(config: Path) -> Board:
    """Board from its Klipper config and the Katapult config beside it, if any."""
    name = config.name.removesuffix(".config")
    meta = parse_metadata(config.read_text())
    _check_metadata(name, meta)
    katapult = config.with_name(f"{name}.katapult.config")
    has_katapult = katapult.is_file()
    return Board(
        name=name,
        config=config,
        kconfig=read_kconfig(config),
        meta=meta,
        katapult_config=katapult if has_katapult else None,
        katapult_kconfig=read_kconfig(katapult) if has_katapult else None,
    )


def load_inventory(config_dir: Path) -> list[Board]:
    """Every board config in `config_dir`, sorted by name as the shell glob was."""
    boards = [
        load_board(path)
        for path in sorted(config_dir.glob("*.config"))
        if not path.name.startswith(".") and not path.name.endswith(".katapult.config")
    ]
    # Two configs on one section would mean two writes to the same chip.
    owner: dict[str, str] = {}
    for board in boards:
        section = board.meta.get("klipper_section", "").casefold()
        if section and section in owner:
            raise InventoryError(
                f"{board.name}: klipper_section '{section}' already used by "
                f"{owner[section]}"
            )
        owner[section] = board.name
    return boards
