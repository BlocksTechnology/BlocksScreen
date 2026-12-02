from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from pathlib import Path

# Shared with the UI process: imports nothing beyond the stdlib.
# oneshot has no start timeout: bounds a hung install-updater (first DeviceDiscovery build takes minutes).
DEPLOY_HOLD_CAP_S = 900.0
# Watched by BlocksScreen-deploy.path: install-updater.sh runs in its own cgroup.
DEPLOY_FLAG = Path.home() / ".config" / "blockscreen" / ".run-install-updater"
DEPLOY_PATH_UNIT = Path("/etc/systemd/system/BlocksScreen-deploy.path")
DEPLOY_UNITS = ("BlocksScreen-deploy.path", "BlocksScreen-deploy.service")
# A failed/stopped path unit never fires, so its stale flag is not a running deploy.
DEPLOY_LIVE_STATES = frozenset({"active", "activating", "deactivating", "reloading"})
# error() reason for a run refused while Klipper is printing or not answering.
PRINTER_BUSY = "printer is busy"
# error() prefix for a system update refused while the apt breaker is open.
APT_COOLING_DOWN = "apt cooling down"
# Error prefix for a TLS failure while the clock is unverified.
CLOCK_UNSYNCED = "system clock not synchronized"
# Error prefix for an update refused because reclaiming caches left too little space.
DISK_FULL = "disk full"
# Below this an update or a recovery reset could truncate files mid-write.
MIN_FREE_MB = 200


@dataclass
class ComponentConfig:
    """One components.yaml entry; restart_ui/restart_klipper add that restart."""

    name: str
    kind: str
    path: Path | None = None
    service: str | None = None
    reset_mode: str = "hard"
    order: int = 50
    branch: str | None = None
    version: str | None = None
    apt_exclude: tuple[str, ...] = ()
    url: str | None = None
    install_if_missing: bool = False
    restart_ui: bool = False
    restart_klipper: bool = False
    health_url: str | None = None


# Added after field UIs that reject unknown keys shipped: omitted while falsy.
_OPTIONAL_WIRE_FIELDS = ("reboot_required",)


@dataclass(frozen=True)
class ComponentStatus:
    """Point-in-time update status of one component."""

    name: str
    kind: str = "git"
    commits_behind: int = 0
    current_hash: str = ""
    current_version: str = ""
    remote_version: str = ""
    remote_url: str = ""
    packages_upgradable: int = 0
    error: str | None = None
    has_local_changes: bool = False
    needs_install: bool = False
    branch_mismatch: bool = False
    current_branch: str = ""
    # apt only: a core package changed since boot and runs on old code until reboot.
    reboot_required: bool = False

    @classmethod
    def from_wire(cls, data: dict) -> ComponentStatus:
        """Build from a status_ready entry, ignoring fields a newer daemon added."""
        return cls(**{f.name: data[f.name] for f in fields(cls) if f.name in data})

    def to_wire(self) -> dict:
        """Status_ready entry; fields an older UI rejects are sent only when set."""
        wire = asdict(self)
        for name in _OPTIONAL_WIRE_FIELDS:
            if not wire[name]:
                del wire[name]
        return wire

    @property
    def needs_update(self) -> bool:
        """Dirty for update_all: errored git repos count (update self-heals them), apt errors don't."""
        return bool(
            self.commits_behind
            or self.packages_upgradable > 0
            or self.has_local_changes
            or self.needs_install
            or self.branch_mismatch
            or (self.error is not None and self.kind != "apt")
        )
