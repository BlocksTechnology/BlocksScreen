"""Types shared by detection and planning: how a board was seen."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class Iface(StrEnum):
    """How a detected board is reached."""

    CAN = "can"
    USB = "usb"
    DFU = "dfu"
    BOOTSEL = "bootsel"
    LINUX = "linux"


@dataclass(frozen=True)
class Detection:
    """A board seen on one interface; `device` is the endpoint a write goes through."""

    name: str
    iface: Iface
    device: str
    version: str = ""
    in_katapult: bool = False  # seen waiting in Katapult, running no app


def in_rom(det: Detection) -> bool:
    """A board sitting in its ROM bootloader runs no firmware, whatever was last reported."""
    return det.iface in (Iface.DFU, Iface.BOOTSEL)


def in_bootloader(det: Detection) -> bool:
    """Running no app: in ROM or waiting in Katapult."""
    return det.in_katapult or in_rom(det)
