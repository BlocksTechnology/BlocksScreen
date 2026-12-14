"""Client for the device-discoveryd daemon's Unix socket (DeviceDiscovery repo)."""

from .client import DeviceDiscoveryClient, default_socket_path, fetch_snapshot

__all__ = ["DeviceDiscoveryClient", "default_socket_path", "fetch_snapshot"]
