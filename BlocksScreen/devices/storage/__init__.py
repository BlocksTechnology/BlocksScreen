"""USB storage monitoring via UDisks2: automounts drives and links them into gcodes."""

from .usb_controller import USBManager

__version__ = "0.0.1"
__all__ = ["USBManager"]
