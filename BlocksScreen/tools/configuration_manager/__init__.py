"""Tools that configure a Blocks machine automatically."""

from .configurator import ConfigManager
from .device_configurator import DeviceConfigManager
from .device_watcher import DeviceConfigWatcher

__version__ = "0.0.1"
__all__ = ["ConfigManager", "DeviceConfigManager", "DeviceConfigWatcher"]
