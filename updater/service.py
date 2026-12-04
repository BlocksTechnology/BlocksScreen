from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import json
import logging
import math
import os
import secrets
import shutil
import tempfile
import time
from asyncio import Lock
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Protocol, TypeGuard

from updater.components import import_yaml, load_components
from updater.executor import (
    _GIT_SHA_RE,
    APT_NOT_RUN,
    APT_REFUSED,
    HOOK_TIMEOUT,
    PIP,
    SYSTEMCTL,
    UPDATER_SERVICE,
    _apt_get_fix_broken,
    _apt_restore_packages,
    _apt_snapshot_packages,
    _assert_https_remote,
    _resolve_component_pip,
    _run,
    apt_autoclean,
    apt_autoremove,
    apt_preflight,
    apt_update,
    apt_upgrade,
    check_apt_status,
    check_git_status,
    classify_apt_error,
    clear_boot_git_locks,
    disable_service,
    enable_service,
    clock_trusted,
    explain_fetch_error,
    free_disk_inodes,
    free_disk_mb,
    git_checkout,
    git_clone,
    git_commit_exists,
    git_config_origin_url,
    git_export_stash_backup,
    git_fetch,
    git_get_current_branch,
    git_get_hash,
    git_has_corruption,
    git_is_ancestor,
    git_is_network_error,
    git_partial_filter,
    git_pull,
    git_ref_hash,
    git_remote_reachable,
    git_repair,
    git_reset_to_hash,
    git_show_file,
    git_stash_backup,
    git_tree_has_path,
    git_untracked_paths,
    heal_dpkg,
    is_git_repo,
    is_service_active,
    klipper_printing,
    moonraker_refresh_repo,
    moonraker_repo_hashes,
    purge_pycache,
    reboot_required,
    reclaim_disk,
    repair_git_files,
    restart_service,
    restart_service_noblock,
    run_hook,
    service_unit_missing,
    verify_updater_importable,
    wait_for_http_ready,
    wait_for_service_active,
)
from updater.locking import (
    code_hash,
    code_hash_path,
    process_lock,
    restart_sentinel_path,
)
from updater.models import DEPLOY_FLAG as _DEPLOY_FLAG
from updater.models import DEPLOY_LIVE_STATES as _DEPLOY_LIVE_STATES
from updater.models import DEPLOY_PATH_UNIT as _DEPLOY_PATH_UNIT
from updater.models import DEPLOY_UNITS as _DEPLOY_UNITS
from updater.models import (
    APT_COOLING_DOWN,
    CLOCK_UNSYNCED,
    DISK_FULL,
    MIN_FREE_INODES,
    MIN_FREE_MB,
    ComponentConfig,
    ComponentStatus,
)

_STATE_PATH = Path.home() / ".cache" / "blockscreen" / "updater_state.json"
# name -> pre-update hash; present at boot = revert those repos.
_INFLIGHT_PATH = Path.home() / ".cache" / "blockscreen" / "updater_inflight.json"
# Present = fast recovery saturated (golden also looped).
_FAULT_MARKER_PATH = Path.home() / ".cache" / "blockscreen" / "selfheal_fault.json"
_HISTORY_PATH = Path.home() / ".cache" / "blockscreen" / "update_history.jsonl"
# Written by hooks/BlocksScreen.sh: pre-update BlocksScreen hash whose manifest is stale.
_FOLLOWUP_PATH = Path.home() / ".cache" / "blockscreen" / "updater_followup"
_APT_STATUS_CACHE = Path.home() / ".cache" / "blockscreen" / "apt_status_cache.json"
_HISTORY_MAX_BYTES = 1_000_000
_HISTORY_KEEP_LINES = 2000
_STATE_TMP = ".updater_state_"
_INFLIGHT_TMP = ".updater_inflight_"
# Older than any in-progress write; younger temps may belong to a live CLI run.
_STALE_TEMP_S = 600.0
_CORRUPT_KEEP_BYTES = 65536

# Failure backoff for network ops (apt and git fetch) so they can't storm-retry.
_APT_BACKOFF_BASE_S = 30.0
_APT_BACKOFF_MAX_S = 1800.0
_APT_PERMANENT_COOLDOWN_S = 3600.0
# apt-get update TTL on the poll, and the floor between forced refreshes.
_APT_LIST_TTL_S = 86_400.0
_APT_LIST_FORCE_TTL_S = 300.0
# apt-get update rewrites partial/ even when no index changed; installs leave it alone.
_APT_LISTS_PARTIAL = Path("/var/lib/apt/lists/partial")
_FETCH_BACKOFF_BASE_S = 30.0
_FETCH_BACKOFF_MAX_S = 900.0

_NRESTARTS_POLL_INTERVAL_S = 15.0
_NRESTARTS_WINDOW_S = 180.0
_NRESTARTS_THRESHOLD = 5


async def get_service_nrestarts(service: str = "BlocksScreen.service") -> int:
    """Read a systemd unit's NRestarts via `systemctl show` (0 if unavailable)."""
    ok, out = await _run(
        [SYSTEMCTL, "show", service, "-p", "NRestarts", "--value"], timeout=10.0
    )
    value = out.strip() if ok else ""
    return int(value) if value.isdigit() else 0


def _ensure_comp(state: dict, name: str) -> dict:
    """Return state[name] as a dict, replacing a corrupt non-dict entry in place."""
    comp = state.get(name)
    if not isinstance(comp, dict):
        comp = {}
        state[name] = comp
    return comp


def _is_sha(val: object) -> TypeGuard[str]:
    """True only for a syntactically valid git hash (guards corrupt/non-str state)."""
    return isinstance(val, str) and bool(_GIT_SHA_RE.match(val))


def _fast_attempt(comp_state: dict) -> int:
    """The persisted ladder rung, 0 when absent or corrupt."""
    raw = comp_state.get("fast_attempt", 0)
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else 0


def _is_json_obj(line: str) -> bool:
    """True for one intact JSON object line of the history log."""
    try:
        return isinstance(json.loads(line), dict)
    except ValueError:
        return False


def _move_untracked(src: Path, dst: Path, entries: list[str]) -> list[str]:
    """Rename each entry from src into dst unless dst already has it; return failures."""
    failed = []
    for rel in entries:
        target = dst / rel
        if os.path.lexists(target):
            continue
        try:
            (src / rel).rename(target)
        except OSError:
            failed.append(rel)
    return failed


def _apt_lists_refreshed_at() -> float:
    """Monotonic time of this boot's last apt-get update by any process, else -inf."""
    try:
        mtime = _APT_LISTS_PARTIAL.stat().st_mtime
    except OSError:
        return float("-inf")
    now_wall, now_mono = time.time(), time.monotonic()
    # Before this boot, or the clock stepped since (no RTC until NTP): refresh.
    if not now_wall - now_mono <= mtime <= now_wall:
        return float("-inf")
    return now_mono - (now_wall - mtime)


# Fraction of a breaker delay added as random jitter.
_BACKOFF_JITTER = 0.1


class _Backoff:
    """Per-dependency circuit breaker: skip work while cooling_down(); trip() on failure, reset() on success."""

    def __init__(self, base: float, cap: float, permanent: float = 0.0) -> None:
        """Configure the base, capped, and (optional) permanent-failure delays in seconds."""
        self._base = base
        self._cap = cap
        self._permanent = permanent
        self._until = 0.0
        self._delay = 0.0

    def cooling_down(self) -> bool:
        """Return True while the last failure's backoff window has not elapsed."""
        return time.monotonic() < self._until

    def remaining(self) -> float:
        """Seconds left in the current backoff window, 0 when closed."""
        return max(0.0, self._until - time.monotonic())

    def trip(self, *, permanent: bool = False) -> None:
        """Open the breaker: permanent = fixed cooldown, else capped exponential delay + jitter."""
        if permanent and self._permanent:
            delay = self._permanent
        else:
            self._delay = min(max(self._delay * 2, self._base), self._cap)
            delay = self._delay
        jitter = secrets.SystemRandom().uniform(0, delay * _BACKOFF_JITTER)
        self._until = time.monotonic() + delay + jitter

    def reset(self) -> None:
        """Close the breaker after a success."""
        self._until = 0.0
        self._delay = 0.0


# git's empty tree as provisioning prev_hash: diff hooks see all files as new.
_GIT_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

# No-block restart: restarting our own D-Bus client must not kill the batch.
_UI_SERVICE = "BlocksScreen.service"
_FIRE_AND_FORGET_SERVICES = frozenset({_UI_SERVICE})
_KLIPPER_SERVICE = "klipper.service"

_UI_COMPONENT = "BlocksScreen"
_HH_COMPONENT = "Happy-Hare"
# A requested daemon restart that has not happened by now is assumed lost.
_RESTART_PENDING_TTL_S = 600.0
# Absent at the target ref = abort: a Type=notify host without it crash-loops.
_UPDATER_MARKER = "updater/dbus_service.py"
# Every in-tree unit entry point; bs-tree-guard.sh keeps the same list (contract-tested).
_REQUIRED_TREE_PATHS = (
    _UPDATER_MARKER,
    "updater/__main__.py",
    "scripts/BlocksScreen-start.sh",
    "BlocksScreen/BlocksScreen.py",
    "scripts/bs-xorg-init.sh",
    "scripts/install-updater.sh",
)
# Healthy starts of one commit before it becomes golden (the rung-3 target).
_GOLDEN_BLESSES = 3
_BAD_COMMIT_NAME = "crashloop_bad_commit"
_REFUSE_BAD_COMMIT = (
    "refusing a release that crashed on this printer, waiting for a fix"
)
# Debounce plus margin so a new build can bless itself first.
_RECOVERY_SETTLE_S = 90.0
_OFFLINE_PROVISION_TRIES = 6  # ~30 min of 300s polls, for late Wi-Fi
_FOLLOWUP_TRIES = 3  # counted in the marker, so a crash or reboot mid-try still counts


class ProgressCallback(Protocol):
    def on_step(self, name: str, step: int, total: int) -> None:
        """Report a numbered progress step for a component."""
        ...

    def on_component_done(self, name: str, success: bool) -> None:
        """Report a component's final success or failure."""
        ...

    def on_error(self, name: str, reason: str) -> None:
        """Report a non-recoverable error for a component."""
        ...

    def on_rollback(self, name: str, success: bool) -> None:
        """Report a rollback attempt's outcome."""
        ...

    def on_recover(self, name: str, success: bool) -> None:
        """Report a recover attempt's outcome."""
        ...

    def on_committed(self, committed: bool) -> None:
        """Report an update crossing its commit point, and its end."""
        ...


class LoggingCallback:
    def __init__(self) -> None:
        """Create the logging progress callback."""
        self._log = logging.getLogger("updater")

    def on_step(self, name: str, step: int, total: int) -> None:
        """Log a progress step."""
        self._log.info("%s step %d/%d", name, step, total)

    def on_component_done(self, name: str, success: bool) -> None:
        """Log a component's success or failure."""
        if success:
            self._log.info("%s done(ok=True)", name)
        else:
            self._log.error("%s done(ok=False)", name)

    def on_error(self, name: str, reason: str) -> None:
        """Log a component error."""
        self._log.error("%s error: %s", name, reason)

    def on_rollback(self, name: str, success: bool) -> None:
        """Log a rollback outcome."""
        self._log.warning("%s rollback (ok=%s)", name, success)

    def on_recover(self, name: str, success: bool) -> None:
        """Log a recover outcome."""
        self._log.info("%s recover (ok=%s)", name, success)

    def on_committed(self, committed: bool) -> None:
        """Log the commit point."""
        self._log.info("update committed=%s", committed)


class UpdateService:
    """Async service that orchestrates component status checks and updates."""

    _FETCH_TTL: float = 300.0
    _PREFLIGHT_FRESH_S: float = 30.0

    def __init__(self, callback: ProgressCallback | None = None) -> None:
        """Load components and initialize locks, caches, and self-heal tracking."""
        # Checked before loading: a missing PyYAML is not cached, so a later re-check could pass with 0 components.
        self.yaml_broken = import_yaml() is None
        self._components, self.poll_interval = load_components()
        self._git_lock = Lock()
        self._state_lock = Lock()
        self._apt_lock = Lock()
        self._callback = callback
        self._last_status_time: float = 0.0
        self._fetch_times: dict[str, float] = {}
        self._component_pip_cache: dict[str, str] = {}
        self._apt_backoff = _Backoff(
            _APT_BACKOFF_BASE_S, _APT_BACKOFF_MAX_S, _APT_PERMANENT_COOLDOWN_S
        )
        # -inf: monotonic() may start near 0 on a fresh boot, faking a recent refresh.
        self._apt_list_time: float = float("-inf")
        self._fetch_backoff: dict[str, _Backoff] = {}
        # Last fetch error per repo, re-reported while its breaker skips the fetch.
        self._fetch_errors: dict[str, str] = {}
        # Last network fetch failure per repo: (monotonic time it ended, error).
        self._fetch_failures: dict[str, tuple[float, str]] = {}
        # Per repo, the HEAD Moonraker last failed to record (no upstream, offline).
        self._moonraker_unreadable: dict[str, str] = {}
        self._state_path = _STATE_PATH
        self._inflight_path = _INFLIGHT_PATH
        self._history_path = _HISTORY_PATH
        self._fault_marker_path = _FAULT_MARKER_PATH
        self._followup_path = _FOLLOWUP_PATH
        self._log = logging.getLogger("updater")
        self._nrestarts_samples: dict[str, list[tuple[float, int]]] = {}
        self._restart_pending_until = 0.0
        self._reconciled = False
        self._offline_provision_tries = 0
        self._offline_followup_tries = 0
        self._restarted_services: set[str] = set()
        self._committed = False
        self._forward_healing = False

    @property
    def update_committed(self) -> bool:
        """True from an update's commit until it ends; nobody can stop it, the restart timeouts bound it."""
        return self._committed

    def _set_committed(self, committed: bool) -> None:
        if committed != self._committed:
            self._committed = committed
            self._cb("on_committed", committed)

    @property
    def daemon_restart_pending(self) -> bool:
        """True while this daemon is about to be stopped, so no apt child gets SIGKILLed with it."""
        return time.monotonic() < self._restart_pending_until

    def _mark_restart_pending(self) -> None:
        self._restart_pending_until = time.monotonic() + _RESTART_PENDING_TTL_S

    def has_component(self, name: str) -> bool:
        """Return True if a component with the given name is registered."""
        return any(c.name == name for c in self._components)

    def _klipper_service(self) -> str:
        """restart_klipper target: the klipper component's service, else the default."""
        comp = next((c for c in self._components if c.name == "klipper"), None)
        return comp.service if comp and comp.service else _KLIPPER_SERVICE

    def component_stubs(self) -> list[tuple[str, str]]:
        """Return (name, kind) pairs for all registered components."""
        return [(c.name, c.kind) for c in self._components]

    async def _refresh_apt_lists(self, force: bool, printing: bool) -> None:
        """Run apt-get update: the upgradable count reads local lists and is stale without it."""
        now = time.monotonic()
        ttl = _APT_LIST_FORCE_TTL_S if force else _APT_LIST_TTL_S
        last = self._apt_list_time
        # Each Update restarts this daemon; trust a fresh outside refresh, never an old one.
        seen = _apt_lists_refreshed_at()
        if now - seen < _APT_LIST_FORCE_TTL_S:
            last = max(last, seen)
        # A held lock = an update is running, and it refreshes the lists itself.
        if (
            printing
            or (now - last) < ttl
            or self._apt_backoff.cooling_down()
            or self._apt_lock.locked()
        ):
            return
        if await self._apt_disk_low("apt list refresh"):
            return
        # Stamp attempts, not successes: an offline box must not retry every refresh.
        self._apt_list_time = now
        async with self._apt_lock:
            ok, err = await apt_update()
        if not ok:
            self._log.warning("apt list refresh failed: %s", err)

    def _record_fetch_result(self, name: str, now: float, error: str | None) -> None:
        """Stamp a fetch success (closing the breaker) or trip the breaker on failure."""
        if error is None:
            self._fetch_times[name] = now
            self._fetch_backoff.pop(name, None)
            self._fetch_errors.pop(name, None)
            self._fetch_failures.pop(name, None)
            return
        network = git_is_network_error(error)
        if network:
            self._fetch_failures[name] = (time.monotonic(), error)
        if network and not error.startswith(CLOCK_UNSYNCED):
            # Offline is not an update: never re-report it while the breaker skips.
            self._fetch_errors.pop(name, None)
        else:
            self._fetch_errors[name] = error
        self._fetch_backoff.setdefault(
            name, _Backoff(_FETCH_BACKOFF_BASE_S, _FETCH_BACKOFF_MAX_S)
        ).trip()

    def fetch_retry_in(self) -> float | None:
        """Seconds until the soonest wave of failing git fetches may retry; None when none is failing."""
        if not self._fetch_backoff:
            return None
        waits = [b.remaining() for b in self._fetch_backoff.values()]
        # Breakers tripped in one poll differ only by jitter: one re-poll for the whole wave.
        wave = min(waits) * (1 + _BACKOFF_JITTER) + 1.0
        return max(w for w in waits if w <= wave)

    async def sync_moonraker(self) -> bool:
        """Make Moonraker re-read repos whose HEAD moved; False = retry later."""
        # Moonraker restores repo state from its DB and re-reads git only every
        # refresh_interval (git_deploy.initialize), so our updates look like "behind".
        recorded = await moonraker_repo_hashes()
        if recorded is None:
            return False
        for c in self._components:
            if c.kind != "git" or c.name not in recorded:
                continue
            head = await git_get_hash(c.path)
            if (
                not head
                or head == recorded[c.name]
                or self._moonraker_unreadable.get(c.name) == head
            ):
                continue
            now = await moonraker_refresh_repo(c.name)
            if now is None:
                # Refused or down: the other repos would fail the same way.
                return False
            if now == head:
                self._log.info(
                    "Moonraker refreshed %s: %s -> %s",
                    c.name,
                    recorded[c.name][:8],
                    head[:8],
                )
            else:
                # Retrying cannot help until HEAD moves again.
                self._moonraker_unreadable[c.name] = head
                self._log.warning(
                    "Moonraker cannot read %s at %s (recorded %s)",
                    c.name,
                    head[:8],
                    now[:8],
                )
        return True

    async def check_status(self, force: bool = False) -> dict[str, ComponentStatus]:
        """Concurrently check status of all components."""
        results: dict[str, ComponentStatus] = {}
        printing = await klipper_printing()
        # Checked once per refresh, and only while a clock error is carried.
        clock_fixed = (
            any(e.startswith(CLOCK_UNSYNCED) for e in self._fetch_errors.values())
            and await clock_trusted()
        )

        async def _check_one(c: ComponentConfig) -> None:
            """Fetch and record one component's status into the results dict."""
            if c.kind == "apt":
                await self._refresh_apt_lists(force, printing)
                status = await check_apt_status(
                    cache_ttl_seconds=0 if force else 86_400, exclude=c.apt_exclude
                )
                # An unsynced clock skews boot time and re-flags an upgrade from before it.
                if await asyncio.to_thread(reboot_required) and await clock_trusted():
                    status = dataclasses.replace(status, reboot_required=True)
            elif c.path is None or not c.path.exists():
                if c.install_if_missing and c.url:
                    results[c.name] = ComponentStatus(name=c.name, needs_install=True)
                return
            else:
                now = time.monotonic()
                async with self._git_lock:
                    if clock_fixed and self._fetch_errors.get(c.name, "").startswith(
                        CLOCK_UNSYNCED
                    ):
                        # Healed: fetch now, not after the backoff, so the update shows.
                        self._fetch_errors.pop(c.name)
                        self._fetch_backoff.pop(c.name, None)
                        self._fetch_times.pop(c.name, None)
                    last = self._fetch_times.get(c.name, float("-inf"))
                    breaker = self._fetch_backoff.get(c.name)
                    skip_fetch = printing or (
                        not force
                        and (
                            (now - last) < self._FETCH_TTL
                            or (breaker is not None and breaker.cooling_down())
                        )
                    )
                # Repair here, not in the status preflight, so a fix gets a history entry.
                await self._repair_git_files(c)
                status = await check_git_status(
                    c.name, c.path, c.branch, c.version, skip_fetch
                )
                async with self._git_lock:
                    if not skip_fetch:
                        self._record_fetch_result(c.name, now, status.error)
                    elif not status.needs_update and c.name in self._fetch_errors:
                        # Else a press during the cooldown sees "no dirty" and never heals it.
                        status = dataclasses.replace(
                            status, error=self._fetch_errors[c.name]
                        )
            results[c.name] = status

        gathered = await asyncio.gather(
            *[_check_one(c) for c in self._components], return_exceptions=True
        )
        for res in gathered:
            if isinstance(res, BaseException) and not isinstance(
                res, asyncio.CancelledError
            ):
                self._log.error("check_status component raised: %s", res, exc_info=res)
        async with self._git_lock:
            self._last_status_time = time.monotonic()
        return results

    async def update_component(self, name: str) -> bool:
        """Update a single component by name."""
        component = next((c for c in self._components if c.name == name), None)
        if component is None:
            self._log.error("update_component: unknown component %r", name)
            return self._cb_error_done(name, "unknown component")
        if not await self._ensure_disk_space([component]):
            return False
        if component.kind == "apt":
            return await self._run_apt_update(component)
        return await self._run_git_update(component)

    async def update_all(self, names: set[str] | None = None) -> bool:
        """Update components: apt independently, existing git as one phased batch."""
        components = (
            self._components
            if names is None
            else [c for c in self._components if c.name in names]
        )
        if not await self._ensure_disk_space(components):
            return False
        sorted_components = sorted(components, key=lambda c: c.order)
        started = time.monotonic()
        offline = await self._preflight_fetch(sorted_components)

        apt, batch = self._build_apt_and_batch_lists(sorted_components)
        ok = await self._filter_offline_batch(batch, offline)
        ok = await self._filter_nonrepo_batch(batch) and ok
        ok = await self._filter_dead_branch_batch(batch) and ok
        if names is not None:
            await self._drop_current_batch(batch, started)
        provision = self._build_provision_list(sorted_components)
        return await self._run_update_phases(apt, batch, provision) and ok

    def _build_apt_and_batch_lists(
        self, sorted_components: list[ComponentConfig]
    ) -> tuple[list[ComponentConfig], list[ComponentConfig]]:
        """Partition sorted components into (apt, existing-git-repo batch)."""
        apt = [c for c in sorted_components if c.kind == "apt"]
        batch = [
            c
            for c in sorted_components
            if c.kind == "git" and c.path is not None and c.path.exists()
        ]
        return apt, batch

    def _build_provision_list(
        self, sorted_components: list[ComponentConfig]
    ) -> list[ComponentConfig]:
        """Git components with no local path (incl. just-quarantined) safe to auto-clone."""
        return [
            c
            for c in sorted_components
            if c.kind == "git"
            and (c.path is None or not c.path.exists())
            and c.install_if_missing
            and c.url
        ]

    async def _run_update_phases(
        self,
        apt: list[ComponentConfig],
        batch: list[ComponentConfig],
        provision: list[ComponentConfig],
    ) -> bool:
        """Run apt, provisioning, then the git batch (its UI restart must come last)."""
        ok = True
        self._restarted_services.clear()
        for c in apt:
            ok = await self._run_apt_update(c) and ok
        # apt can eat the margin checked up front; refuse git work before it starts.
        if apt and not await self._ensure_disk_space(provision + batch):
            return False
        # Provision hooks leave these to the batch, which restarts each one once.
        pending = sorted(
            {
                c.service
                for c in batch
                if c.service and c.service not in _FIRE_AND_FORGET_SERVICES
            }
        )
        provisioned = False
        for c in provision:
            done = await self._provision_component(c, " ".join(pending))
            provisioned = provisioned or done
            ok = ok and done
        if batch and not await self._run_git_batch(batch):
            ok = False
        # Only Moonraker loads provisioned code (HH mmu_server) on a deferred restart.
        if (
            provisioned
            and "moonraker.service" in pending
            and "moonraker.service" not in self._restarted_services
        ):
            self._log.warning(
                "provision deferred the moonraker.service restart to a batch that "
                "never ran it: it loads on Moonraker's next restart"
            )
        return ok

    async def _ensure_disk_space(self, components: list[ComponentConfig]) -> bool:
        """Reclaim caches when space or inodes are short; refuse with DISK_FULL if still short."""
        free_mb = await asyncio.to_thread(free_disk_mb)
        inodes = await asyncio.to_thread(free_disk_inodes)
        if free_mb >= MIN_FREE_MB and inodes >= MIN_FREE_INODES:
            return True
        self._log.warning(
            "update: %.0f MB, %.0f inodes free, reclaiming caches", free_mb, inodes
        )
        free_mb = await reclaim_disk()
        inodes = await asyncio.to_thread(free_disk_inodes)
        if free_mb >= MIN_FREE_MB and inodes >= MIN_FREE_INODES:
            return True
        msg = (
            f"{DISK_FULL}: {free_mb:.0f} MB free, {MIN_FREE_MB} MB needed"
            if free_mb < MIN_FREE_MB
            else f"{DISK_FULL}: {inodes:.0f} file slots free, {MIN_FREE_INODES} needed"
        )
        self._log.error("update refused: %s", msg)
        for c in components:
            self._cb_error_done(c.name, msg)
        return False

    async def _filter_offline_batch(
        self, batch: list[ComponentConfig], offline: dict[str, str]
    ) -> bool:
        """Drop offline components from the batch, erroring each individually."""
        ok = True
        for c in [c for c in batch if c.name in offline]:
            batch.remove(c)
            reason = "network error during pre-flight fetch"
            if offline[c.name].startswith(CLOCK_UNSYNCED):
                reason = CLOCK_UNSYNCED
            ok = self._cb_error_done(c.name, reason)
        return ok

    async def _drop_current_batch(
        self, batch: list[ComponentConfig], since: float
    ) -> None:
        """Drop freshly fetched repos with nothing to apply, reporting them done."""
        async with self._git_lock:
            fresh = [
                c
                for c in batch
                if since - self._fetch_times.get(c.name, float("-inf"))
                < self._PREFLIGHT_FRESH_S
            ]
        statuses = await asyncio.gather(
            *(
                check_git_status(c.name, c.path, c.branch, c.version, skip_fetch=True)
                for c in fresh
            )
        )
        for c, status in zip(fresh, statuses, strict=True):
            if status.needs_update:
                continue
            batch.remove(c)
            self._log.info("%s: up to date after the pre-flight fetch", c.name)
            self._cb("on_component_done", c.name, True)

    async def _filter_nonrepo_batch(self, batch: list[ComponentConfig]) -> bool:
        """Drop non-git-repo dirs, quarantining installable ones for a fresh clone."""
        ok = True
        for c in [c for c in batch if not is_git_repo(c.path)]:
            batch.remove(c)
            if c.install_if_missing and c.url and await self._quarantine_nonrepo(c):
                continue
            self._log.error("%s: %s is not a git repository - skipping", c.name, c.path)
            ok = self._cb_error_done(
                c.name, "not a git repository - reinstall required"
            )
        return ok

    async def _filter_dead_branch_batch(self, batch: list[ComponentConfig]) -> bool:
        """Drop components whose effective upstream ref (configured or current) is gone."""
        ok = True
        for c in batch.copy():
            branch = c.branch
            if not branch and c.path is not None:
                branch = await git_get_current_branch(c.path)
            if branch and not await git_ref_hash(c.path, f"origin/{branch}"):
                batch.remove(c)
                self._log.error(
                    "%s: origin/%s does not resolve (deleted upstream?) - skipping",
                    c.name,
                    branch,
                )
                ok = self._cb_error_done(
                    c.name, f"branch origin/{branch} not found - fix components.yaml"
                )
        return ok

    def _missing_provisions(self) -> list[ComponentConfig]:
        """install_if_missing components whose directory is absent."""
        return [
            c
            for c in self._components
            if c.install_if_missing
            and c.url
            and (c.path is None or not c.path.exists())
        ]

    async def _unattended_provisions(self) -> tuple[list[ComponentConfig], bool]:
        """Missing components to install unprompted, and whether an offline one should retry."""
        state = await asyncio.to_thread(self._read_state)
        probe: list[ComponentConfig] = []
        for c in self._missing_provisions():
            comp = state.get(c.name)
            if isinstance(comp, dict) and comp.get("provision_failed"):
                self._log.info("%s: last install failed - waiting for Update", c.name)
            else:
                probe.append(c)
        # Concurrent: offline, each probe runs to its 15 s timeout.
        reachable = await asyncio.gather(
            *(git_remote_reachable(c.url or "") for c in probe)
        )
        todo: list[ComponentConfig] = []
        offline = False
        for c, ok in zip(probe, reachable, strict=True):
            if ok:
                todo.append(c)
            else:
                # Offline devices must never sit behind the install overlay.
                self._log.info("%s: remote unreachable - not installing", c.name)
                offline = True
        if offline:
            self._offline_provision_tries += 1
            if self._offline_provision_tries >= _OFFLINE_PROVISION_TRIES:
                self._log.info(
                    "remote still unreachable after %d tries - waiting for Update",
                    self._offline_provision_tries,
                )
                offline = False
        return todo, offline

    async def _set_provision_failed(self, name: str, failed: bool) -> None:
        """Persist the install outcome; a failure stops unattended retries."""

        def mutate(state: dict) -> None:
            comp = _ensure_comp(state, name)
            if failed:
                comp["provision_failed"] = True
            else:
                comp.pop("provision_failed", None)

        await self._mutate_state(mutate)

    async def provision_missing(
        self, on_busy: Callable[[bool], None] | None = None
    ) -> bool:
        """Clone absent install_if_missing components; True to retry (lock, offline, printing)."""
        if self._missing_provisions() and await klipper_printing():
            self._log.info("provision_missing: printer is printing, deferring")
            return True
        missing, retry = await self._unattended_provisions()
        if not missing:
            return retry
        with process_lock() as acquired:
            if not acquired:
                self._log.info("provision_missing: update in progress, deferring")
                return True
            await self.reconcile_if_pending()
            if on_busy:
                on_busy(True)
            try:
                for c in missing:
                    if c.path is None or not c.path.exists():  # recheck under lock
                        await self._provision_component(c)
            finally:
                if on_busy:
                    on_busy(False)
        return retry

    async def run_followup(
        self, on_busy: Callable[[bool], None] | None = None
    ) -> tuple[bool, bool]:
        """Apply manifest entries changed by the last BlocksScreen update; (retry, ran)."""
        base, tries = await asyncio.to_thread(self._read_followup)
        if not base:
            return False, False
        if await klipper_printing() or await self.deploy_running():
            self._log.info("followup: printing or deploy running, deferring")
            return True, False
        with process_lock() as acquired:
            if not acquired:
                self._log.info("followup: update in progress, deferring")
                return True, False
            # Busy before the network checks below, so an Update press is refused, not raced.
            if on_busy:
                on_busy(True)
            try:
                await self.reconcile_if_pending()
                dirty = await self._followup_targets(base)
                if dirty and not await self._followup_reachable(dirty):
                    self._offline_followup_tries += 1
                    if self._offline_followup_tries < _OFFLINE_PROVISION_TRIES:
                        return True, False
                    # Still shown dirty, so a later Update applies it.
                    self._log.info("followup: still offline, leaving it to Update")
                    dirty = set()
                if dirty and tries >= _FOLLOWUP_TRIES:
                    self._log.warning(
                        "followup: %d tries failed, leaving %s to Update",
                        tries,
                        sorted(dirty),
                    )
                    dirty = set()
                # Bounded, not one-shot: the try is recorded before it runs.
                recorded = bool(dirty) and await asyncio.to_thread(
                    self._write_followup, base, tries + 1
                )
                if not recorded:
                    await asyncio.to_thread(self._clear_followup)
                if not dirty:
                    return False, False
                self._log.info(
                    "followup: applying %s (try %d/%d)",
                    sorted(dirty),
                    tries + 1,
                    _FOLLOWUP_TRIES,
                )
                if not await self.update_all(dirty):
                    # An unrecorded try may not be retried: its count never advances.
                    if recorded and tries + 1 < _FOLLOWUP_TRIES:
                        self._log.warning("followup: update failed, retrying next poll")
                        return True, True
                    self._log.warning("followup: update failed, leaving it to Update")
                await asyncio.to_thread(self._clear_followup)
            finally:
                if on_busy:
                    on_busy(False)
        return False, True

    async def _followup_targets(self, base: str) -> set[str]:
        """Dirty components whose manifest entry differs from the one at base."""
        ui = next((c for c in self._components if c.name == _UI_COMPONENT), None)
        text = await git_show_file(
            ui.path if ui else None, base, "updater/components.yaml"
        )
        if not text:
            self._log.warning("followup: no manifest at %s, dropping", base[:8])
            return set()
        old = {c.name: c for c in load_components(text)[0]}
        # BlocksScreen itself already updated: re-running it could loop.
        changed = {
            c.name
            for c in self._components
            if c.name != _UI_COMPONENT and old.get(c.name) != c
        }
        statuses = await self.check_status()
        dirty = {n for n in changed if n in statuses and statuses[n].needs_update}
        self._log.info("followup: changed=%s dirty=%s", sorted(changed), sorted(dirty))
        return dirty

    async def _followup_reachable(self, names: set[str]) -> bool:
        """True when every target's remote answers."""
        for c in self._components:
            if c.name in names and c.url and not await git_remote_reachable(c.url):
                self._log.info("followup: %s unreachable, deferring", c.name)
                return False
        return True

    def _read_followup(self) -> tuple[str, int]:
        """The follow-up (base hash, tries so far); empty base when absent or malformed."""
        try:
            fields = self._followup_path.read_text().split()
        except OSError:
            return "", 0
        # The hook writes the hash alone; _write_followup appends the try count.
        if fields and _GIT_SHA_RE.match(fields[0]):
            if len(fields) == 1:
                return fields[0], 0
            if len(fields) == 2 and fields[1].isdigit():
                return fields[0], int(fields[1])
        # A power cut can empty a marker whose write was never synced: the batch base survives it.
        if not fields:
            prev = self._read_state().get(_UI_COMPONENT, {}).get("prev_hash")
            if _is_sha(prev):
                self._log.warning("followup: empty marker, using base %s", prev[:8])
                return prev, 0
        self._clear_followup()
        return "", 0

    def _write_followup(self, base: str, tries: int) -> bool:
        """Record a try in the marker; False when it cannot be written."""
        # Atomic: a power cut mid-write must not leave a truncated, dropped marker.
        tmp = self._followup_path.with_name(self._followup_path.name + ".tmp")
        try:
            tmp.write_text(f"{base}\n{tries}\n")
            tmp.replace(self._followup_path)
        except OSError:
            with contextlib.suppress(OSError):
                tmp.unlink()
            self._log.warning("followup: cannot record try, running it once")
            return False
        return True

    def _clear_followup(self) -> None:
        """Remove the follow-up marker."""
        with contextlib.suppress(OSError):
            self._followup_path.unlink()

    async def _preflight_fetch(
        self, sorted_components: list[ComponentConfig]
    ) -> dict[str, str]:
        """Fetch every git component up-front; return the offline ones with their error."""
        # Non-repos excluded: their fetch failure does not mean offline.
        targets = [
            c
            for c in sorted_components
            if c.kind == "git" and c.path is not None and is_git_repo(c.path)
        ]
        errors = await asyncio.gather(*(self._preflight_fetch_one(c) for c in targets))
        offline = {
            c.name: err
            for c, err in zip(targets, errors, strict=True)
            if err is not None
        }
        if offline:
            self._log.error(
                "update_all: pre-flight fetch failed for %s - continuing without them",
                sorted(offline),
            )
        return offline

    async def _preflight_fetch_one(self, c: ComponentConfig) -> str | None:
        """Fetch one repo unless just fetched; return its offline error, else None."""
        now = time.monotonic()
        async with self._git_lock:
            last_ok = self._fetch_times.get(c.name, float("-inf"))
            failed_at, failed_err = self._fetch_failures.get(
                c.name, (float("-inf"), "")
            )
        if now - last_ok < self._PREFLIGHT_FRESH_S:
            return None
        if now - failed_at < self._PREFLIGHT_FRESH_S:
            return failed_err
        ok, err = await git_fetch(c.path)
        if ok:
            async with self._git_lock:
                self._record_fetch_result(c.name, now, None)
            return None
        if await git_has_corruption(c.path, hint=err):
            return None
        return await explain_fetch_error(err)

    async def _prepare_git_batch_hashes(
        self, batch: list[ComponentConfig]
    ) -> tuple[list[ComponentConfig], dict[str, str], bool]:
        """Snapshot each component's prev_hash; drop (error) those with an empty hash."""
        prev: dict[str, str] = {}
        alive: list[ComponentConfig] = []
        for c in batch:
            ph = await git_get_hash(c.path)
            if ph == "":
                self._log.error("%s: prev_hash empty - skipping", c.name)
                self._cb_error_done(c.name, "prev_hash empty")
                continue
            prev[c.name] = ph
            alive.append(c)
        failed = len(alive) != len(batch)
        return alive, prev, failed

    async def _persist_batch_rollback(self, prev: dict[str, str]) -> bool:
        """Persist per-component prev_hash + the inflight marker under the state lock."""
        async with self._state_lock:
            state = await asyncio.to_thread(self._read_state)
            for name, ph in prev.items():
                # Merge, not replace: keeps the self-heal anchors (last_good/golden).
                _ensure_comp(state, name)["prev_hash"] = ph
            if not await asyncio.to_thread(self._write_state, state):
                return False
            if not await asyncio.to_thread(self._write_inflight, prev.copy()):
                return False
        return True

    async def _security_check_batch(
        self, alive: list[ComponentConfig], prev: dict[str, str]
    ) -> tuple[list[ComponentConfig], bool]:
        """Assert an https remote per component, dropping any that fail SEC-4."""
        checked: list[ComponentConfig] = []
        failed = False
        for c in alive:
            sec_ok, reason = await _assert_https_remote(c.path)
            if not sec_ok:
                self._log.error("%s: SEC-4 remote check failed: %s", c.name, reason)
                self._cb_error_done(c.name, "insecure remote")
                failed = True
                continue
            self._history("update_start", c.name, prev_hash=prev[c.name][:12])
            checked.append(c)
        return checked, failed

    async def _batch_stage_phase(
        self,
        alive: list[ComponentConfig],
        prev: dict[str, str],
        touched: list[ComponentConfig],
        pending_revert: dict[str, str],
    ) -> bool:
        """Stage each repo to its target ref, dropping the ones that fail."""
        self._log.info("git batch: stage phase (%d repo(s))", len(alive))
        failed = False
        for c in alive.copy():
            self._cb("on_step", c.name, 1, 4)
            touched.append(c)  # mark before staging so a partial stage is reverted
            ok, reason = await self._stage_component(c)
            if not ok:
                failed = True
                await self._drop_component(
                    c, reason, alive, prev, touched, pending_revert
                )
        return failed

    async def _batch_deps_phase(
        self,
        alive: list[ComponentConfig],
        prev: dict[str, str],
        touched: list[ComponentConfig],
        pending_revert: dict[str, str],
    ) -> bool:
        """Install each survivor's deps, dropping the ones whose install fails."""
        self._log.info("git batch: deps phase")
        failed = False
        for c in alive.copy():
            self._cb("on_step", c.name, 2, 4)
            deps_ok, deps_err = await self._install_dependencies(c)
            if not deps_ok:
                self._log.warning("%s: deps failed: %s", c.name, deps_err)
                failed = True
                await self._drop_component(
                    c, "deps", alive, prev, touched, pending_revert
                )
        return failed

    async def _batch_hook_phase(
        self,
        alive: list[ComponentConfig],
        prev: dict[str, str],
        touched: list[ComponentConfig],
        pending_revert: dict[str, str],
    ) -> tuple[dict[str, str], bool]:
        """Run each survivor's post-update hook, dropping the ones whose hook fails."""
        self._log.info("git batch: hook phase")
        new_hashes: dict[str, str] = {}
        failed = False
        for c in alive.copy():
            self._cb("on_step", c.name, 3, 4)
            new_hashes[c.name] = await git_get_hash(c.path)
            self._log.info(
                "git batch hook: %s %s -> %s",
                c.name,
                prev[c.name][:8],
                new_hashes[c.name][:8],
            )
            hook_ok, hook_err = await self._ping_while(
                run_hook(
                    c.name,
                    c.path,
                    new_hashes[c.name],
                    prev[c.name],
                    timeout=HOOK_TIMEOUT,
                    # Hooks leave these to the verified restart phase.
                    extra_env={
                        "BS_UPDATER_PENDING_RESTARTS": " ".join(
                            sorted({a.service for a in alive if a.service})
                        )
                    },
                ),
                c.name,
                3,
                4,
            )
            if not hook_ok:
                self._log.error("%s: hook failed: %s", c.name, hook_err)
                failed = True
                await self._drop_component(
                    c, "hook", alive, prev, touched, pending_revert
                )
        return new_hashes, failed

    async def _batch_restart_services(
        self,
        alive: list[ComponentConfig],
        prev: dict[str, str],
        touched: list[ComponentConfig],
        restarted: list[str],
        pending_revert: dict[str, str],
        seen: set[str],
    ) -> tuple[bool, list[ComponentConfig]]:
        """Restart each component's own service once; revert its members on failure."""
        failed = False
        ui_components: list[ComponentConfig] = []
        for c in alive.copy():
            if c not in alive or not c.service or c.service in seen:
                continue
            seen.add(c.service)
            if c.service in _FIRE_AND_FORGET_SERVICES:
                self._log.info(
                    "git batch: deferring self/UI service %s to fire-and-forget",
                    c.service,
                )
                ui_components.append(c)
                continue
            self._cb("on_step", c.name, 4, 4)
            restarted.append(c.service)
            self._log.info("git batch: restarting %s (verified)", c.service)
            if await self._restart_one(c.service, c.health_url):
                continue
            failed = True
            for m in [m for m in alive if m.service == c.service]:
                await self._drop_component(
                    m, "restart", alive, prev, touched, pending_revert
                )
            if not await self._restart_one(c.service):
                self._log.error("%s did not recover after revert", c.service)
            restarted.remove(c.service)
        return failed, ui_components

    async def _batch_restart_klipper_bounce(
        self,
        alive: list[ComponentConfig],
        prev: dict[str, str],
        touched: list[ComponentConfig],
        restarted: list[str],
        pending_revert: dict[str, str],
        seen: set[str],
    ) -> bool:
        """Bounce klipper once for restart_klipper components, reverting them on failure."""
        klipper_svc = self._klipper_service()
        requesters = [
            c for c in alive if c.restart_klipper and c.service != klipper_svc
        ]
        if not requesters or klipper_svc in seen:
            return False
        seen.add(klipper_svc)
        restarted.append(klipper_svc)
        self._log.info("git batch: restarting %s (restart_klipper)", klipper_svc)
        if await self._restart_one(klipper_svc):
            return False
        failed = True
        for m in requesters:
            await self._drop_component(
                m, "restart", alive, prev, touched, pending_revert
            )
            # Revert-restart its service unless a surviving component shares it.
            shared = any(o.service == m.service for o in alive)
            if m.service and m.service in restarted and not shared:
                if not await self._restart_one(m.service):
                    self._log.error("%s did not recover after revert", m.service)
                restarted.remove(m.service)
        restarted.remove(klipper_svc)
        if not await self._restart_one(klipper_svc):
            self._log.error("%s did not recover after revert", klipper_svc)
        return failed

    async def _batch_restart_phase(
        self,
        alive: list[ComponentConfig],
        prev: dict[str, str],
        touched: list[ComponentConfig],
        restarted: list[str],
        pending_revert: dict[str, str],
    ) -> tuple[bool, list[ComponentConfig]]:
        """Restart each unique service once, reverting all components behind a failed one."""
        self._log.info("git batch: restart phase")
        seen: set[str] = set()
        svc_failed, ui_components = await self._batch_restart_services(
            alive, prev, touched, restarted, pending_revert, seen
        )
        klipper_failed = await self._batch_restart_klipper_bounce(
            alive, prev, touched, restarted, pending_revert, seen
        )
        return svc_failed or klipper_failed, ui_components

    async def _finalize_git_batch(
        self,
        alive: list[ComponentConfig],
        batch: list[ComponentConfig],
        pending_revert: dict[str, str],
        ui_components: list[ComponentConfig],
    ) -> None:
        """Settle the inflight marker and fire-and-forget the UI restarts for survivors."""
        # Shrink the marker before any restart: survivors stand from here on.
        await self._settle_inflight(pending_revert)
        self._log.info(
            "git batch complete: %d/%d component(s) updated",
            len(alive),
            len(batch),
        )
        ui_services: set[str] = set()
        for c in ui_components:
            if c not in alive:
                continue
            self._cb("on_step", c.name, 4, 4)
            if c.service:
                ui_services.add(c.service)
        if any(c.restart_ui for c in alive):
            if _UI_SERVICE not in ui_services:
                self._cb("on_step", _UI_COMPONENT, 4, 4)  # UI holds its overlay
            ui_services.add(_UI_SERVICE)
        for svc in ui_services:
            self._log.info("git batch: fire-and-forget restart of %s (no wait)", svc)
            await restart_service_noblock(svc)
        await self._apply_deferred_restart()

    async def _git_batch_preflight(
        self, batch: list[ComponentConfig]
    ) -> tuple[list[ComponentConfig], dict[str, str], bool] | None:
        """Snapshot hashes, persist the rollback point, SEC-check remotes. None = abort."""
        alive, prev, failed = await self._prepare_git_batch_hashes(batch)
        if not alive:
            return None
        if not await self._persist_batch_rollback(prev):
            for c in alive:
                self._cb_error_done(c.name, "failed to persist rollback point")
            return None
        alive, sec_failed = await self._security_check_batch(alive, prev)
        failed = failed or sec_failed
        if not alive:
            await asyncio.to_thread(self._clear_inflight)
            return None
        return alive, prev, failed

    async def _run_batch_phases(
        self,
        alive: list[ComponentConfig],
        prev: dict[str, str],
        touched: list[ComponentConfig],
        restarted: list[str],
        pending_revert: dict[str, str],
        failed: bool,
    ) -> tuple[dict[str, str], list[ComponentConfig], bool]:
        """Run stage->deps->hook->restart, pruning alive in place; return (new_hashes, ui_components, failed)."""
        stage_failed = await self._batch_stage_phase(
            alive, prev, touched, pending_revert
        )
        deps_failed = await self._batch_deps_phase(alive, prev, touched, pending_revert)
        new_hashes, hook_failed = await self._batch_hook_phase(
            alive, prev, touched, pending_revert
        )
        restart_failed, ui_components = await self._batch_restart_phase(
            alive, prev, touched, restarted, pending_revert
        )
        failed = failed or stage_failed or deps_failed or hook_failed or restart_failed
        return new_hashes, ui_components, failed

    async def _run_git_batch(self, batch: list[ComponentConfig]) -> bool:
        """Apply existing git components with per-component failure isolation."""
        pre = await self._git_batch_preflight(batch)
        if pre is None:
            return False
        alive, prev, failed = pre

        self._log.info(
            "git batch start: %d component(s): %s",
            len(alive),
            ", ".join(f"{c.name}->{c.service or '-'}" for c in alive),
        )
        touched: list[ComponentConfig] = []
        restarted: list[str] = []
        # Failed reverts stay in the inflight marker for the boot reconcile.
        pending_revert: dict[str, str] = {}
        try:
            # Phases prune alive in place, so an abort never re-reports a dropped repo.
            new_hashes, ui_components, failed = await self._run_batch_phases(
                alive, prev, touched, restarted, pending_revert, failed
            )
            if not alive:
                await self._settle_inflight(pending_revert)
                return False
            # Persist success BEFORE UI restart: a committed update is never reverted.
            for c in alive:
                self._history(
                    "update_success", c.name, new_hash=new_hashes[c.name][:12]
                )
                self._cb("on_component_done", c.name, True)
            # Durable now; the self-restart's CancelledError must never revert.
            self._set_committed(True)
            await self._finalize_git_batch(alive, batch, pending_revert, ui_components)
            return not failed
        except asyncio.CancelledError:
            if self._committed:
                raise
            self._log.warning("git batch cancelled - aborting")
            await self._shielded(
                self._abort_batch(
                    alive, prev, touched, restarted, "cancelled", pending_revert
                ),
                "git batch cancel-abort",
            )
            raise
        except Exception:  # noqa: BLE001
            if self._committed:
                self._log.error("post-commit error (update stands)", exc_info=True)
                return True
            self._log.error("git batch unexpected error", exc_info=True)
            await self._abort_batch(
                alive, prev, touched, restarted, "unexpected_error", pending_revert
            )
            return False
        finally:
            self._set_committed(False)

    async def _safe_revert(self, component: ComponentConfig, prev_hash: str) -> bool:
        """Reset one repo, containing a raise so it cannot skip the rest of the recovery."""
        try:
            ok, _ = await git_reset_to_hash(component.path, prev_hash)
        except Exception:  # noqa: BLE001
            self._log.error("%s: revert raised", component.name, exc_info=True)
            return False
        return ok

    async def _safe_restart(self, service: str, health_url: str | None = None) -> bool:
        """Restart one service, containing a raise so it cannot skip the rest of the recovery."""
        try:
            return await self._restart_one(service, health_url)
        except Exception:  # noqa: BLE001
            self._log.error("%s: restart raised", service, exc_info=True)
            return False

    async def _abort_batch(
        self,
        batch: list[ComponentConfig],
        prev: dict[str, str],
        touched: list[ComponentConfig],
        restarted: list[str],
        reason: str,
        pending_revert: dict[str, str] | None = None,
    ) -> None:
        """Revert touched repos, re-restart bounced services, report all failed."""
        self._log.warning(
            "aborting batch (reason=%s): reverting %d repo(s)", reason, len(touched)
        )
        pending = dict(pending_revert or {})
        for c in touched:
            if not await self._safe_revert(c, prev[c.name]):
                pending[c.name] = prev[c.name]
                self._log.error(
                    "abort: %s reset to %s failed", c.name, prev[c.name][:12]
                )
        await self._settle_inflight(pending)
        revert_ok = not pending
        restart_ok = True
        for service in restarted:
            if not await self._safe_restart(service):
                restart_ok = False
                self._log.error("abort: %s did not recover after revert", service)
        rollback_ok = revert_ok and restart_ok
        for c in batch:
            self._history(
                "rollback",
                c.name,
                reason=reason,
                reverted_to=prev[c.name][:12],
                ok=rollback_ok,
            )
            self._cb("on_error", c.name, reason)
            self._cb("on_rollback", c.name, rollback_ok)
            self._cb("on_component_done", c.name, False)

    async def _drop_component(
        self,
        component: ComponentConfig,
        reason: str,
        alive: list[ComponentConfig],
        prev: dict[str, str],
        touched: list[ComponentConfig],
        pending_revert: dict[str, str],
    ) -> None:
        """Revert and report one failed component, then prune it from the batch."""
        prev_hash = prev[component.name]
        self._log.warning(
            "%s: dropped from batch (reason=%s), reverting to %s",
            component.name,
            reason,
            prev_hash[:8],
        )
        ok = await self._safe_revert(component, prev_hash)
        if not ok:
            self._log.error("%s: revert to %s failed", component.name, prev_hash[:12])
            pending_revert[component.name] = prev_hash
        self._history(
            "rollback", component.name, reason=reason, reverted_to=prev_hash[:12], ok=ok
        )
        self._cb("on_error", component.name, reason)
        self._cb("on_rollback", component.name, ok)
        self._cb("on_component_done", component.name, False)
        # No await since the revert: a cancel cannot leave it reported yet still listed.
        alive.remove(component)
        touched.remove(component)

    async def _settle_inflight(self, pending_revert: dict[str, str]) -> None:
        """Shrink the in-flight marker to repos whose revert still needs a boot retry."""
        if pending_revert:
            await asyncio.to_thread(self._write_inflight, pending_revert.copy())
        else:
            await asyncio.to_thread(self._clear_inflight)

    async def _apply_deferred_restart(self) -> None:
        """Apply a daemon restart/reinstall hook deferred during this batch."""
        try:
            sentinel = restart_sentinel_path()
            reason = await asyncio.to_thread(self._read_clear_sentinel, sentinel)
            if not reason:
                return
            if reason == "install":
                self._log.info(
                    "deferred: install files changed, touching deploy flag "
                    "(install-updater runs out-of-band)"
                )
                await asyncio.to_thread(self._touch_deploy_flag)
                self._mark_restart_pending()
                return
            comp = next(
                (c for c in self._components if c.service in _FIRE_AND_FORGET_SERVICES),
                None,
            )
            path = comp.path if comp else None
            if not await verify_updater_importable(path):
                self._log.error(
                    "deferred: new updater code failed import self-test, keeping "
                    "current daemon; new code adopts on next reboot"
                )
                return
            self._log.info(
                "deferred: updater code changed, clean self-restart of %s",
                UPDATER_SERVICE,
            )
            ok, err = await restart_service_noblock(UPDATER_SERVICE)
            if ok:
                self._mark_restart_pending()
            else:
                self._log.error("daemon restart request failed: %s", err)
        except Exception:  # noqa: BLE001
            self._log.error("deferred restart handling failed", exc_info=True)

    @staticmethod
    def _read_clear_sentinel(sentinel: Path) -> str:
        """Read+remove the restart sentinel, returning the highest-severity reason."""
        try:
            content = sentinel.read_text()
        except OSError:
            return ""
        with contextlib.suppress(OSError):
            sentinel.unlink()
        words = set(content.split())
        if "install" in words:
            return "install"
        if "code" in words:
            return "code"
        return ""

    def _touch_deploy_flag(self) -> None:
        """Create the deploy flag watched by BlocksScreen-deploy.path."""
        _DEPLOY_FLAG.parent.mkdir(parents=True, exist_ok=True)
        if _DEPLOY_FLAG.is_symlink():
            _DEPLOY_FLAG.unlink()
        _DEPLOY_FLAG.touch()
        self._fsync_dir(_DEPLOY_FLAG.parent)

    @staticmethod
    def deploy_pending() -> bool:
        """True while install-updater.sh is queued or running; its ExecStopPost clears the flag."""
        # Without the path unit nothing ever clears the flag (bs-deploy-check.sh test).
        return _DEPLOY_FLAG.exists() and _DEPLOY_PATH_UNIT.exists()

    @staticmethod
    def deploy_flag_stamp() -> int | None:
        """The deploy flag's mtime in ns, identifying one queued run; None when unset."""
        try:
            return _DEPLOY_FLAG.stat().st_mtime_ns
        except OSError:
            return None

    def followup_pending(self) -> bool:
        """True while the last BlocksScreen update left a follow-up marker."""
        return self._followup_path.exists()

    async def deploy_running(self) -> bool:
        """True while the flag is set and the path unit is armed or install-updater runs."""
        if not self.deploy_pending():
            return False
        ok, out = await _run(
            [SYSTEMCTL, "show", *_DEPLOY_UNITS, "-p", "ActiveState", "--value"],
            timeout=10.0,
        )
        # Unknown state falls back to the flag; the hold cap still bounds it.
        return not ok or not _DEPLOY_LIVE_STATES.isdisjoint(out.split())

    async def recover(self, name: str, hard: bool = False) -> bool:
        """Reset a component to its last known-good hash."""
        component = next((c for c in self._components if c.name == name), None)
        if component is None:
            self._log.error("component %s not found", name)
            self._cb("on_recover", name, False)
            return False
        prev_hash = self._read_state().get(name, {}).get("prev_hash")
        if prev_hash is None:
            self._cb("on_recover", name, False)
            self._log.error("failed to get prev_hash for %s", name)
            return False
        if not _is_sha(prev_hash):
            self._log.error("recover: invalid prev_hash format for %s", name)
            self._cb("on_recover", name, False)
            return False
        if await self._tree_unfit(component, prev_hash, "recover"):
            self._cb("on_recover", name, False)
            return False
        ok, err = await git_reset_to_hash(component.path, prev_hash)
        if not ok:
            self._log.error(err)
            self._cb("on_recover", name, False)
            return False
        async with self._git_lock:
            self._fetch_times.pop(name, None)
        if name == _UI_COMPONENT:
            # The operator overrides the crash-loop verdict, which a config fault can cause.
            await asyncio.to_thread(self._forget_bad_commit)
        if hard and component.service:
            restart_ok, restart_err = await restart_service(component.service)
            if restart_ok:
                # restart may lie (kill fallback); confirm the unit is active.
                restart_ok = await wait_for_service_active(
                    component.service, timeout=90.0
                )
            if not restart_ok:
                self._log.error("hard recover restart failed: %s", restart_err)
            ok = restart_ok
        self._cb("on_recover", name, ok)
        return ok

    async def bless_healthy(self, name: str, hash_val: str) -> bool:
        """Mark a component healthy (known-good) after a debounce; snapshots baseline."""
        component = next((c for c in self._components if c.name == name), None)
        if component is None:
            self._log.error("bless_healthy: component %s not found", name)
            return False
        if not hash_val:
            hash_val = await git_get_hash(component.path)
        if not _GIT_SHA_RE.match(hash_val):
            self._log.error("bless_healthy: invalid hash format for %s", name)
            return False
        nrestarts_baseline = await get_service_nrestarts(_UI_SERVICE)
        ok = await self._mutate_state(
            functools.partial(self._apply_bless, name, hash_val, nrestarts_baseline)
        )
        if ok:
            self._nrestarts_samples[name] = []
            await asyncio.to_thread(self._clear_fault_marker)
            await asyncio.to_thread(self._forget_bad_commit, hash_val)
            self._log.info(
                "bless_healthy: %s blessed to %s (baseline=%d)",
                name,
                hash_val[:8],
                nrestarts_baseline,
            )
        return ok

    @staticmethod
    def _apply_bless(name: str, hash_val: str, baseline: int, state: dict) -> None:
        """Set last_good, advance golden after repeated healthy starts, reset the ladder."""
        comp = _ensure_comp(state, name)
        prev = comp.get("bless_count")
        prev_baseline = comp.get("nrestarts_baseline")
        # systemd auto-restarted the UI since the last bless: it crashed, so the streak restarts.
        # NRestarts restarts at 0 each boot, so a lower nonzero count is a crash too.
        crashed = isinstance(prev_baseline, int) and 0 < baseline != prev_baseline
        if (
            not isinstance(prev, int)
            or isinstance(prev, bool)
            or crashed
            or comp.get("last_good") != hash_val
        ):
            prev = 0
        count = min(prev + 1, _GOLDEN_BLESSES)
        comp["last_good"] = hash_val
        comp["bless_count"] = count
        if not _is_sha(comp.get("golden")) or count >= _GOLDEN_BLESSES:
            comp["golden"] = hash_val
        comp["fast_attempt"] = 0
        comp["nrestarts_baseline"] = baseline
        comp.pop("last_failed_remote", None)

    def _check_crash_loop(self, name: str, nrestarts: int) -> bool:
        """Return True if NRestarts rose by >= 5 within the trailing 180s window."""
        if name not in self._nrestarts_samples:
            self._nrestarts_samples[name] = []
        samples = self._nrestarts_samples[name]
        now = time.monotonic()
        window_start = now - _NRESTARTS_WINDOW_S
        for ts, nr in samples:
            if ts >= window_start:
                delta = nrestarts - nr
                if delta >= _NRESTARTS_THRESHOLD:
                    self._log.warning(
                        "crash-loop detected: %s delta=%d in 180s window", name, delta
                    )
                    return True
                break
        samples.append((now, nrestarts))
        samples[:] = [(ts, nr) for ts, nr in samples if ts >= window_start]
        return False

    def _prime_nrestarts_sample_ring(self) -> None:
        """Initialize sample ring from persisted baseline on daemon start."""
        state = self._read_state()
        for name, comp_state in state.items():
            baseline = comp_state.get("nrestarts_baseline", 0)
            if (
                isinstance(baseline, int)
                and baseline > 0
                and name not in self._nrestarts_samples
            ):
                self._nrestarts_samples[name] = [(time.monotonic(), baseline)]

    async def background_prime_nrestarts(self) -> None:
        """Background task: prime NRestarts sample ring on startup."""
        await asyncio.sleep(0.5)
        await asyncio.to_thread(self._prime_nrestarts_sample_ring)
        self._log.info("NRestarts sample ring primed")

    async def run_recovery_rung(self, name: str, attempt: int) -> bool:
        """Execute one rung of the recovery ladder for a component."""
        component = next((c for c in self._components if c.name == name), None)
        if component is None:
            self._log.error("run_recovery_rung: component %s not found", name)
            return False
        attempt = min(max(attempt, 1), 3)
        # Persist the counter on entry so a skipped/failed rung still escalates next time.
        await self._mutate_state(
            lambda s: _ensure_comp(s, name).update(fast_attempt=attempt)
        )
        comp_state = (await asyncio.to_thread(self._read_state)).get(name, {})
        if attempt == 1:
            return await self._recovery_rung1(component, name, comp_state)
        if attempt == 2:
            return await self._recovery_rung2(component, name)
        return await self._recovery_rung3(component, name, comp_state)

    async def _recovery_rung1(
        self, component: ComponentConfig, name: str, comp_state: dict
    ) -> bool:
        """Recovery rung 1: reset to the stored last_good sha and restart the UI."""
        last_good = comp_state.get("last_good")
        if _is_sha(last_good):
            if await self._tree_unfit(component, last_good, "recovery rung 1"):
                return False
            self._log.info("recovery rung 1: reset to last_good %s", last_good[:8])
            if component.path:
                async with self._git_lock:
                    ok, _ = await git_reset_to_hash(component.path, last_good)
                if not ok:
                    self._log.error("reset to last_good failed")
                    return False
            ok = await self._restart_ui_service()
            if ok:
                self._history(
                    "recovery_rung1", name, ok=True, reverted_to=last_good[:12]
                )
            return ok
        self._log.warning("recovery rung 1: no valid last_good, skipping")
        return False

    async def _recovery_rung2(self, component: ComponentConfig, name: str) -> bool:
        """Recovery rung 2: fetch + reset to the component's own remote tip (guarded)."""
        if not component.path or component.version:
            # A pin is the configured target; leaving it is an Update, not a heal.
            self._log.warning("recovery rung 2: no path or version pinned, skipping")
            return False
        ref = await self._stage_remote_ref(component)
        self._log.info("recovery rung 2: fetch %s and reset", ref)
        async with self._git_lock:
            ok_fetch, _ = await git_fetch(component.path)
            if not ok_fetch:
                self._log.warning("recovery rung 2: fetch failed (offline?)")
                return False
            tip = await git_ref_hash(component.path, ref)
            if not tip:
                self._log.warning("recovery rung 2: %s unresolved", ref)
                return False
            if await self._heal_tip_refused(component, ref, tip, "recovery rung 2"):
                return False
            ok_reset, _ = await git_reset_to_hash(component.path, tip)
        if not ok_reset:
            self._log.error("reset to %s failed", ref)
            return False
        # Persist the tip before restart so an unbootable tip is never retried.
        await self._mutate_state(
            lambda s: _ensure_comp(s, name).update(last_failed_remote=tip)
        )
        ok = await self._restart_ui_service()
        if ok:
            self._history("recovery_rung2", name, ok=True, reverted_to=tip[:12])
        return ok

    async def _recovery_rung3(
        self, component: ComponentConfig, name: str, comp_state: dict
    ) -> bool:
        """Recovery rung 3: reset to the stored golden sha and restart the UI."""
        golden = comp_state.get("golden")
        if _is_sha(golden):
            if await self._tree_unfit(component, golden, "recovery rung 3"):
                return False
            self._log.info("recovery rung 3: reset to golden %s", golden[:8])
            if component.path:
                async with self._git_lock:
                    ok, _ = await git_reset_to_hash(component.path, golden)
                if not ok:
                    self._log.error("reset to golden failed")
                    return False
            ok = await self._restart_ui_service()
            if ok:
                self._history("recovery_rung3", name, ok=True, reverted_to=golden[:12])
            return ok
        self._log.warning("recovery rung 3: no valid golden, skipping")
        return False

    async def _restart_ui_service(self) -> bool:
        """Restart the BlocksScreen UI service; return True if successful."""
        restart_ok, restart_err = await restart_service(_UI_SERVICE)
        if restart_ok:
            restart_ok = await wait_for_service_active(_UI_SERVICE, timeout=90.0)
        if not restart_ok:
            self._log.error("restart_ui_service failed: %s", restart_err)
        return restart_ok

    def _rebaseline_samples(self, name: str, nrestarts: int) -> None:
        """Reset the detection ring so only crashes AFTER a rung count toward the next."""
        self._nrestarts_samples[name] = [(time.monotonic(), nrestarts)]

    async def supervise_ui(self) -> None:
        """Poll the UI service NRestarts and drive the recovery ladder on a crash-loop."""
        while True:
            await asyncio.sleep(_NRESTARTS_POLL_INTERVAL_S)
            try:
                nrestarts = await get_service_nrestarts(_UI_SERVICE)
                if self._check_crash_loop(_UI_COMPONENT, nrestarts):
                    await self._handle_crash_loop(nrestarts)
            except Exception:  # noqa: BLE001
                self._log.error("supervise_ui pass failed", exc_info=True)

    async def _handle_crash_loop(self, nrestarts: int) -> None:
        """Run one recovery rung for the UI, or saturate if the ladder is exhausted."""
        # The forward-heal update owns the tree and its rollback.
        if self._forward_healing or await self._disk_blocks_recovery():
            self._rebaseline_samples(_UI_COMPONENT, nrestarts)
            return
        comp_state = (await asyncio.to_thread(self._read_state)).get(_UI_COMPONENT, {})
        attempt = _fast_attempt(comp_state) + 1
        component = next((c for c in self._components if c.name == _UI_COMPONENT), None)
        head = await git_get_hash(component.path if component else None)
        blessed = _is_sha(head) and head in (
            comp_state.get("last_good"),
            comp_state.get("golden"),
        )
        if attempt == 1:
            await self._record_bad_commit(comp_state)
        # A blessed HEAD that loops is not a code regression; moving the tree cannot fix it (BUG-25).
        if attempt > 3 or (attempt >= 2 and blessed):
            await self._saturate(head)
            self._rebaseline_samples(_UI_COMPONENT, nrestarts)
            return
        self._log.warning("self-heal: crash-loop -> recovery attempt %d", attempt)
        ok = await self.run_recovery_rung(_UI_COMPONENT, attempt)
        self._cb("on_recover", _UI_COMPONENT, ok)
        post = await get_service_nrestarts(_UI_SERVICE)
        self._rebaseline_samples(_UI_COMPONENT, post)
        await asyncio.sleep(_RECOVERY_SETTLE_S)

    async def _saturate(self, head: str) -> None:
        """Stop moving the tree; keep forward heal eligible and flag the fault once per HEAD."""
        await self._mutate_state(
            lambda s: _ensure_comp(s, _UI_COMPONENT).update(fast_attempt=3)
        )
        if await asyncio.to_thread(self._read_fault_sha) == head:
            return
        self._log.error("self-heal: fast recovery saturated at %s", head[:8] or "?")
        self._history("recovery_saturated", _UI_COMPONENT, ok=False, sha=head[:12])
        await asyncio.to_thread(
            self._write_fault_marker, "fast recovery saturated", head
        )

    async def _disk_blocks_recovery(self) -> bool:
        """Rung 0: drop UI bytecode and reclaim caches; True while the disk is too full to reset."""
        component = next((c for c in self._components if c.name == _UI_COMPONENT), None)
        # Same filesystem BlocksScreen-start.sh measures.
        tree = component.path if component is not None else None
        if tree:
            for sub in ("BlocksScreen", "updater"):
                n = await asyncio.to_thread(purge_pycache, tree / sub)
                if n:
                    self._log.info("self-heal: purged %d __pycache__ under %s", n, sub)
        if await asyncio.to_thread(free_disk_mb, tree) >= MIN_FREE_MB:
            return False
        free_mb = await reclaim_disk(tree)
        if free_mb >= MIN_FREE_MB:
            return False
        # A reset would truncate the tree; a bad commit loops until space is freed.
        self._log.error(
            "self-heal: %.0f MB free - skipping git recovery until space is freed",
            free_mb,
        )
        self._history("recovery_disk_full", _UI_COMPONENT, ok=False)
        return True

    async def _heal_tip_refused(
        self, component: ComponentConfig, ref: str, tip: str, label: str
    ) -> bool:
        """True if a heal must not land on tip: crash-looped here, unfit tree, or not ahead of last_good (HEAD if unset)."""
        if component.name != _UI_COMPONENT:
            return False
        if tip == await asyncio.to_thread(self._read_bad_commit):
            self._log.warning(
                "%s: %s tip %s crash-looped here, skipping", label, ref, tip[:8]
            )
            return True
        if await self._tree_unfit(component, tip, label):
            return True
        state = await asyncio.to_thread(self._read_state)
        base = state.get(_UI_COMPONENT, {}).get("last_good")
        if not _is_sha(base):
            # Never blessed (fresh install): HEAD is the floor instead.
            base = await git_get_hash(component.path)
        # Fast-forward only: a force-pushed or rewound remote must not pull the box back.
        if (
            not _is_sha(base)
            or tip == base
            or not await git_is_ancestor(component.path, base, tip)
        ):
            self._log.error(
                "%s: %s tip %s is not ahead of %s, skipping",
                label,
                ref,
                tip[:8],
                base[:8],
            )
            return True
        return False

    async def _tree_unfit(
        self, component: ComponentConfig, target: str, label: str
    ) -> str:
        """Why the tree must not move to target ('' if it may): unknown commit or a unit entry missing."""
        reason = ""
        if not await git_commit_exists(component.path, target):
            reason = "commit not in the local repo"
        elif component.name == _UI_COMPONENT:
            for repo_path in _REQUIRED_TREE_PATHS:
                if not await git_tree_has_path(component.path, target, repo_path):
                    reason = f"lacks {repo_path}"
                    break
        if reason:
            self._log.error("%s: %s %s, refusing", label, target[:12], reason)
        return reason

    async def forward_heal_target(self) -> str:
        """New UI tip to update onto while the ladder is in fallback, or '' if none is safe."""
        comp_state = (await asyncio.to_thread(self._read_state)).get(_UI_COMPONENT, {})
        if _fast_attempt(comp_state) < 2:
            return ""
        component = next((c for c in self._components if c.name == _UI_COMPONENT), None)
        if component is None or not component.path or component.version:
            return ""
        # Fail closed: a silent Klippy may be mid-print.
        if await klipper_printing(unanswered=True):
            return ""
        ref = await self._stage_remote_ref(component)
        async with self._git_lock:
            ok_fetch, _ = await git_fetch(component.path)
            if not ok_fetch:
                return ""
            tip = await git_ref_hash(component.path, ref)
        if not tip or tip == comp_state.get("last_failed_remote"):
            return ""
        if await self._heal_tip_refused(component, ref, tip, "forward-heal"):
            return ""
        return tip

    async def forward_heal(self, tip: str) -> bool:
        """Update the UI like a press would, so deps, hooks and rollback all run."""
        comp_state = (await asyncio.to_thread(self._read_state)).get(_UI_COMPONENT, {})
        if _fast_attempt(comp_state) < 2:
            return False
        self._log.info("forward-heal: new tip %s, updating", tip[:8])
        self._forward_healing = True
        try:
            ok = await self.update_component(_UI_COMPONENT)
        finally:
            self._forward_healing = False
        if ok:
            # The tree moved, so start.sh must stop pacing it as unmovable.
            await asyncio.to_thread(self._clear_fault_marker)
        await self._mutate_state(functools.partial(self._apply_forward_heal, tip, ok))
        self._rebaseline_samples(
            _UI_COMPONENT, await get_service_nrestarts(_UI_SERVICE)
        )
        self._history("forward_heal", _UI_COMPONENT, ok=ok, target=tip[:12])
        return ok

    @staticmethod
    def _apply_forward_heal(tip: str, ok: bool, state: dict) -> None:
        """Record a tip that landed so it is never retried; a failed fetch or deps install retries."""
        if ok:
            comp = _ensure_comp(state, _UI_COMPONENT)
            comp["last_failed_remote"] = tip
            comp["fast_attempt"] = 0

    @property
    def _bad_commit_path(self) -> Path:
        """Shared with BlocksScreen-start.sh, which keeps it next to the state file."""
        return self._state_path.with_name(_BAD_COMMIT_NAME)

    def _read_bad_commit(self) -> str:
        """Sha of the UI commit that last crash-looped on this printer, or ''."""
        try:
            val = self._bad_commit_path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return ""
        return val if _is_sha(val) else ""

    async def _record_bad_commit(self, comp_state: dict) -> None:
        """Remember a never-blessed crash-looping UI HEAD so Update refuses it (BUG-20)."""
        component = next((c for c in self._components if c.name == _UI_COMPONENT), None)
        if component is None or not component.path:
            return
        head = await git_get_hash(component.path)
        if not _is_sha(head) or head in (
            comp_state.get("last_good"),
            comp_state.get("golden"),
        ):
            return
        if await asyncio.to_thread(
            self._atomic_write, self._bad_commit_path, head + "\n", _STATE_TMP
        ):
            self._log.warning(
                "self-heal: %s crash-looped, Update will refuse it", head[:8]
            )
            self._history("crashloop_bad", _UI_COMPONENT, bad=head[:12])

    def _forget_bad_commit(self, hash_val: str | None = None) -> None:
        """Drop the marker if it names hash_val (blessed), or always when None (Recover)."""
        if hash_val is None or self._read_bad_commit() == hash_val:
            with contextlib.suppress(OSError):
                self._bad_commit_path.unlink()

    def _write_fault_marker(self, reason: str, sha: str) -> None:
        """Record that fast recovery saturated; the start script and UI read it."""
        text = json.dumps({"reason": reason, "sha": sha, "ts": time.time()})
        if not self._atomic_write(self._fault_marker_path, text, _STATE_TMP):
            self._log.warning("failed to write self-heal fault marker")

    def _read_fault_sha(self) -> str | None:
        """HEAD the fault marker names, '' for a legacy marker, None when absent or unreadable."""
        try:
            data = json.loads(self._fault_marker_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        sha = data.get("sha", "") if isinstance(data, dict) else None
        return sha if isinstance(sha, str) else None

    def _clear_fault_marker(self) -> None:
        """Clear the saturation fault marker after a successful bless."""
        try:
            self._fault_marker_path.unlink(missing_ok=True)
        except OSError:
            self._log.warning("failed to clear self-heal fault marker")

    async def reconcile(self) -> bool:
        """Heal repos a power cut left damaged mid-update; False if the lock is busy."""
        if self._reconciled:
            return True
        with process_lock() as acquired:
            if not acquired:
                return False
            await self.reconcile_if_pending()
            await self._apply_deferred_restart()
        return True

    def revert_owed(self) -> bool:
        """True while the in-flight marker exists post-boot: owed revert or any live update."""
        return self._reconciled and self._inflight_path.exists()

    async def retry_owed_revert(self) -> bool:
        """Retry a revert a failed rollback left owed; True while one is still owed."""
        if not self.revert_owed():
            return False
        with process_lock() as acquired:
            # A CLI batch holds the lock and owns its live marker.
            if not acquired or await klipper_printing(unanswered=True):
                return True
            if await asyncio.to_thread(self._inflight_is_spent):
                self._clear_inflight()
                return False
            # The UI started on the mixed tree, unlike at boot where it waits on us.
            reverted = await self._revert_inflight(include_ui=True)
            await self._restart_reverted(reverted)
            await asyncio.to_thread(self._flag_stale_daemon)
            await self._apply_deferred_restart()
        return self._inflight_path.exists()

    async def reconcile_if_pending(self) -> None:
        """Run the boot heal once per process; caller must hold the process lock."""
        if self._reconciled:
            return
        # Set first: a crashing heal must not wedge every later update behind it.
        self._reconciled = True
        await self._reconcile_locked()

    async def _revert_inflight(self, *, include_ui: bool = False) -> set[str]:
        """Revert power-cut batches; return the services now running undone code."""
        inflight = await asyncio.to_thread(self._read_inflight)
        if not inflight:
            return set()
        self._log.warning(
            "reconcile: in-flight marker present - reverting %d interrupted repo(s)",
            len(inflight),
        )
        by_name = {c.name: c for c in self._components}
        unresolved: dict[str, str] = {}
        reverted: set[str] = set()
        for name, prev_hash in inflight.items():
            comp = by_name.get(name)
            if comp is None or comp.path is None or not comp.path.exists():
                continue
            if not _GIT_SHA_RE.match(prev_hash):
                self._log.error("reconcile: %s in-flight prev_hash invalid", name)
                continue
            async with self._git_lock:
                # A repaired ref may point at prev_hash over a half-written tree.
                repaired = await self._repair_git_files(comp)
                if not repaired and await git_get_hash(comp.path) == prev_hash:
                    continue
                rok, _ = await git_reset_to_hash(comp.path, prev_hash)
                self._history("boot_rollback", name, ok=rok, reverted_to=prev_hash[:12])
                self._log.warning(
                    "reconcile: %s reverted in-flight update to %s (ok=%s)",
                    name,
                    prev_hash[:8],
                    rok,
                )
                if not rok:
                    unresolved[name] = prev_hash
                    continue
                # The UI waits on our lock at start, the rest boots unordered with us.
                if comp.service and (
                    include_ui or comp.service not in _FIRE_AND_FORGET_SERVICES
                ):
                    reverted.add(comp.service)
                if comp.restart_klipper:
                    reverted.add(self._klipper_service())
        if unresolved:
            await asyncio.to_thread(self._write_inflight, unresolved)
        else:
            await asyncio.to_thread(self._clear_inflight)
        return reverted

    async def _restart_reverted(self, services: set[str]) -> None:
        """Queue restarts for services that may have started on code a boot revert undid."""
        if not services:
            return
        if await klipper_printing():
            self._log.warning(
                "reconcile: printing - %s keep the reverted code until next restart",
                ", ".join(sorted(services)),
            )
            return
        # --no-block: systemd runs the restart and its Restart= retries, so the lock
        # (and the UI start waiting on it) is not held through slow service starts.
        for service in sorted(services):
            ok, err = await restart_service_noblock(service)
            if ok:
                self._log.info(
                    "reconcile: queued restart of %s on reverted code", service
                )
            else:
                self._log.warning("reconcile: restart %s failed: %s", service, err)

    async def _boot_repair_component(self, c: ComponentConfig) -> bool:
        """Repair one git component with an unreadable HEAD at boot; True if recloned."""
        if c.path is None:
            return False
        async with self._git_lock:
            if cleared := await asyncio.to_thread(clear_boot_git_locks, c.path):
                self._history("repair", c.name, detail="+".join(cleared))
            if await git_get_hash(c.path) != "":
                return False
            self._log.warning("reconcile: %s HEAD unreadable - repairing", c.name)
            # Offline first: a garbage HEAD or packed-refs needs no network.
            if await self._repair_git_files(c) and await git_get_hash(c.path) != "":
                return False
            ok, msg = await git_repair(c.path, c.branch)
            if ok and await git_get_hash(c.path) != "":
                self._history("boot_repair", c.name, detail=msg[:80])
                return False
            if await self._reclone_component(c) and await git_get_hash(c.path):
                self._history("boot_reclone", c.name)
                return True
            comp_state = (await asyncio.to_thread(self._read_state)).get(c.name, {})
            prev = comp_state.get("prev_hash")
            if prev and _GIT_SHA_RE.match(prev):
                rok, _ = await git_reset_to_hash(c.path, prev)
                self._history("boot_reset", c.name, ok=rok, reverted_to=prev[:12])
                self._log.warning(
                    "reconcile: %s reset to %s (ok=%s)", c.name, prev[:8], rok
                )
            else:
                self._log.error(
                    "reconcile: %s unrepairable, no recorded prev_hash", c.name
                )
            return False

    async def _boot_reclone_hook(self, c: ComponentConfig, pending: set[str]) -> None:
        """Best-effort post-reclone hook to rebuild in-repo artifacts (e.g. Spoolman .venv)."""
        if c.path is None:
            return
        try:
            new_hash = await git_get_hash(c.path)
            # A daemon restart can land mid-print; hooks then skip service restarts.
            printing = "1" if await klipper_printing() else ""
            hook_ok, hook_err = await run_hook(
                c.name,
                c.path,
                new_hash,
                _GIT_EMPTY_TREE,
                timeout=HOOK_TIMEOUT,
                extra_env={
                    "BS_UPDATER_PRINTING": printing,
                    "BS_UPDATER_PENDING_RESTARTS": " ".join(sorted(pending)),
                },
            )
            if not hook_ok:
                self._log.warning("%s: post-reclone hook failed: %s", c.name, hook_err)
        except Exception:  # noqa: BLE001
            self._log.warning("%s: post-reclone hook raised", c.name, exc_info=True)

    async def _heal_mmu_server_link(self, pending: set[str]) -> None:
        """Rerun the Happy-Hare hook when Moonraker's mmu_server link is missing or stale."""
        hh = next((c for c in self._components if c.name == _HH_COMPONENT), None)
        if hh is None or hh.path is None:
            return
        src = hh.path / "components" / "mmu_server.py"
        components = hh.path.parent / "moonraker" / "moonraker" / "components"
        if not src.is_file() or not components.is_dir():
            return
        dst = components / "mmu_server.py"
        if dst.is_symlink() and dst.readlink() == src:
            return
        # The hook only runs on an HH change, so a run made without it never relinks.
        self._log.warning("reconcile: %s not linked to %s, rerunning hook", dst, src)
        await self._boot_reclone_hook(hh, pending)

    async def _reconcile_locked(self) -> None:
        """Boot heal under the lock: revert, repair, reclone hooks, sanitize, then restart."""
        reverted = await self._revert_inflight()
        self._log.info("reconcile: boot-checking git components for damage")
        recloned: list[ComponentConfig] = []
        for c in self._components:
            if c.kind != "git" or c.path is None or not c.path.exists():
                continue
            if await self._boot_repair_component(c):
                recloned.append(c)
        for c in recloned:
            await self._boot_reclone_hook(c, reverted)
        await self._heal_mmu_server_link(reverted)
        await self._reconcile_self_heal_state()
        # Last, so one restart covers the revert and any reclone hook that defers to it.
        await self._restart_reverted(reverted)
        await asyncio.to_thread(self._flag_stale_daemon)

    def _flag_stale_daemon(self) -> None:
        """Defer a self-restart when the heal changed the updater code this daemon loaded."""
        try:
            loaded = code_hash_path().read_text().strip()
        except (OSError, UnicodeDecodeError):
            return
        if not loaded or code_hash() == loaded:
            return
        self._log.warning("reconcile: updater code changed on disk, restarting daemon")
        sentinel = restart_sentinel_path()
        try:
            sentinel.parent.mkdir(parents=True, exist_ok=True)
            with sentinel.open("a") as f:
                f.write("code\n")
        except OSError as exc:
            self._log.warning("reconcile: could not flag daemon restart: %s", exc)

    async def _reconcile_self_heal_state(self) -> None:
        """Validate self-heal state fields; drop corrupt hashes, clamp counter."""
        async with self._state_lock:
            await asyncio.to_thread(self._sweep_stale_temps)
            raw = await asyncio.to_thread(self._read_state_file)
            state = {k: v for k, v in raw.items() if isinstance(v, dict)}
            changed = len(state) != len(raw)
            if changed:
                self._log.warning(
                    "reconcile: dropping non-dict entries %s",
                    sorted(raw.keys() - state.keys()),
                )
            for name, comp_state in state.items():
                for field in ("last_good", "golden", "last_failed_remote"):
                    if field in comp_state:
                        val = comp_state[field]
                        if not isinstance(val, str) or not _GIT_SHA_RE.match(val):
                            self._log.warning(
                                "reconcile: %s %s corrupt/invalid - dropping",
                                name,
                                field,
                            )
                            del comp_state[field]
                            changed = True
                if "fast_attempt" in comp_state:
                    val = comp_state["fast_attempt"]
                    if isinstance(val, bool) or not isinstance(val, int):
                        self._log.warning(
                            "reconcile: %s fast_attempt not an int - dropping", name
                        )
                        del comp_state["fast_attempt"]
                        changed = True
                    else:
                        clamped = min(max(val, 0), 3)
                        if clamped != val:
                            self._log.info(
                                "reconcile: %s fast_attempt clamped %d -> %d",
                                name,
                                val,
                                clamped,
                            )
                            comp_state["fast_attempt"] = clamped
                            changed = True
            if changed:
                await asyncio.to_thread(self._write_state, state)

    async def _rollback(
        self,
        component: ComponentConfig,
        prev_hash: str,
        reason: str,
        also_restart: tuple[str, ...] = (),
    ) -> None:
        """Reset one component, restart every service that loaded it, then report."""
        self._log.warning(
            "%s: rolling back to %s (reason=%s)", component.name, prev_hash[:8], reason
        )
        ok = await self._safe_revert(component, prev_hash)
        if ok:
            await asyncio.to_thread(self._clear_inflight)
        else:
            self._log.warning("rollback: revert failed - keeping in-flight marker")
        if component.service and not await self._safe_restart(
            component.service, component.health_url
        ):
            ok = False
        for service in also_restart:
            if not await self._safe_restart(service):
                self._log.error("%s did not recover after revert", service)
                ok = False
        self._history(
            "rollback", component.name, reason=reason, reverted_to=prev_hash[:12], ok=ok
        )
        self._cb("on_error", component.name, reason)
        self._cb("on_rollback", component.name, ok)
        self._cb("on_component_done", component.name, False)

    async def _install_dependencies(
        self, component: ComponentConfig
    ) -> tuple[bool, str]:
        """Install requirements.txt with cached pip path lookup to avoid redundant filesystem checks."""
        if component.path is None:
            return (False, "path not found")
        cache_key = str(component.path)
        if cache_key not in self._component_pip_cache:
            self._component_pip_cache[cache_key] = _resolve_component_pip(
                component.path
            )
        pip_path = self._component_pip_cache[cache_key]

        if pip_path == PIP:
            # No venv: PEP 668 blocks system pip; the component's installer owns deps.
            self._log.info(
                "%s: no component venv - skipping dep install", component.name
            )
            return (True, "no venv - deps managed externally")
        req = component.path / "requirements.txt"
        if not req.exists():
            return (True, "no requirements.txt")
        mode = req.stat().st_mode & 0o777
        if mode & 0o002:
            # Group-writable is fine: the blocksscreen group is trusted.
            return (False, "world-writable permissions")

        await _run([pip_path, "install", "--upgrade", "pip", "--quiet"], timeout=120.0)
        cmd = [pip_path, "install", "-r", str(req), "--quiet"]
        # One aarch64 source build (no wheel) can exceed 120s on a Pi.
        ok, out = await _run(cmd, timeout=600.0)
        if ok or out.startswith("timed out"):
            return ok, out
        # A power cut can leave a truncated wheel in the cache that fails every install.
        self._log.warning(
            "%s: pip install failed, retrying without cache", component.name
        )
        return await _run([*cmd, "--no-cache-dir"], timeout=600.0)

    async def _ping_while(
        self, coro, name: str, step: int, total: int, interval: float = 60.0
    ):
        """Await coro, re-emitting on_step every `interval` seconds."""
        task = asyncio.ensure_future(coro)
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=interval)
                if done:
                    return task.result()
                self._cb("on_step", name, step, total)
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    async def _shielded(self, coro, label: str) -> None:
        """Run cleanup to completion, surviving repeated cancels of the caller."""
        task = asyncio.ensure_future(coro)
        while True:
            try:
                await asyncio.shield(task)
                return
            except asyncio.CancelledError:
                if task.done():
                    return
                self._log.warning(
                    "%s: cleanup still running, ignoring repeat cancel", label
                )
            except Exception:  # noqa: BLE001
                self._log.error("%s failed", label, exc_info=True)
                return

    def _cb_error_done(self, name: str, reason: str) -> bool:
        """Emit on_error and on_component_done(False); return False."""
        self._cb("on_error", name, reason)
        self._cb("on_component_done", name, False)
        return False

    async def _repair_git_files(self, component: ComponentConfig) -> list[str]:
        """Offline git metadata repair with a history entry when something was fixed."""
        fixed = await asyncio.to_thread(
            repair_git_files, component.path, component.branch
        )
        if fixed:
            self._history("repair", component.name, detail="+".join(fixed))
        return fixed

    async def _repair_or_reclone(self, component: ComponentConfig, hint: str) -> bool:
        """Repair a corrupt repo, else reclone it; True if it is usable again."""
        if component.path is None:
            return False
        # Repair can drop a stash whose pack was corrupt; save the patch while it reads.
        await self._export_stash_backup(component)
        rok, rmsg = await git_repair(component.path, component.branch, hint=hint)
        if not rok and rmsg.startswith(DISK_FULL):
            # A reclone needs the same room, so it would only fill the card.
            self._log.error("%s: repair refused: %s", component.name, rmsg)
            return False
        if not rok:
            self._log.warning("%s: repair failed (%s), recloning", component.name, rmsg)
            if not await self._reclone_component(component):
                return False
            rmsg = "recloned"
        self._history("repair", component.name, detail=rmsg[:80])
        return True

    async def _git_op_with_repair(
        self,
        component: ComponentConfig,
        op: Callable[[], Awaitable[tuple[bool, str]]],
    ) -> tuple[bool, str]:
        """Run a git op; on object corruption repair or reclone once, then retry."""
        ok, err = await op()
        if ok or not await git_has_corruption(component.path, hint=err):
            return (ok, err)
        self._log.warning("%s: corrupt repo mid-update, repairing", component.name)
        if not await self._repair_or_reclone(component, err):
            return (ok, err)
        return await op()

    def _history(self, event: str, name: str, **fields: object) -> None:
        """Append one event to the persistent update-history log (OBS-1)."""
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "event": event,
            "component": name,
        } | fields
        try:
            self._history_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._heal_history_tail()
            with self._history_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
            self._trim_history()
        except OSError as exc:
            self._log.warning("update history write failed: %s", exc)

    def _heal_history_tail(self) -> None:
        """Drop a partial or NUL-filled last line left by a power cut (BUG-7)."""
        with (
            contextlib.suppress(FileNotFoundError),
            self._history_path.open("rb+") as f,
        ):
            if f.seek(0, os.SEEK_END) == 0:
                return
            f.seek(-1, os.SEEK_END)
            if f.read(1) == b"\n":
                return
            f.seek(0)
            f.truncate(f.read().rfind(b"\n") + 1)

    def _trim_history(self) -> None:
        """Cap the on-SD history so a years-running device cannot fill the card."""
        if self._history_path.stat().st_size <= _HISTORY_MAX_BYTES:
            return
        text = self._history_path.read_text(encoding="utf-8", errors="replace")
        # Power-cut NUL runs and torn lines are dropped, not carried into the trimmed log.
        kept = [
            ln for ln in text.splitlines()[-_HISTORY_KEEP_LINES:] if _is_json_obj(ln)
        ]
        tmp = self._history_path.with_name(self._history_path.name + ".tmp")
        tmp.write_text("".join(ln + "\n" for ln in kept), encoding="utf-8")
        tmp.replace(self._history_path)

    def _quarantine_sync(self, path: Path) -> Path | None:
        """Rename a non-repo dir aside (same fs, instant, reversible); None on failure."""
        dest = path.with_name(
            f"{path.name}.pre-updater-{time.strftime('%Y%m%d-%H%M%S')}"
        )
        try:
            os.rename(path, dest)
        except OSError as exc:
            self._log.error("quarantine of %s failed: %s", path, exc)
            return None
        self._component_pip_cache.pop(str(path), None)
        return dest

    async def _quarantine_nonrepo(self, component: ComponentConfig) -> bool:
        """Move an install_if_missing component's non-repo dir aside for a fresh clone."""
        if component.path is None:
            return False
        dest = await asyncio.to_thread(self._quarantine_sync, component.path)
        if dest is None:
            return False
        self._history("quarantine_nonrepo", component.name, moved_to=dest.name)
        self._log.warning(
            "%s: non-repo dir quarantined to %s; provisioning fresh clone",
            component.name,
            dest,
        )
        return True

    async def _remove_clone(self, component: ComponentConfig) -> None:
        """Delete a freshly-cloned tree (the path did not exist before provisioning)."""
        if component.path is not None:
            await asyncio.to_thread(shutil.rmtree, component.path, ignore_errors=True)

    async def _undo_provision(self, component: ComponentConfig, hooked: bool) -> None:
        """Drop the clone, first disabling a hook-enabled unit (else it crash-loops)."""
        if hooked and component.service:
            ok, err = await disable_service(component.service)
            if not ok:
                self._log.error(
                    "%s: could not disable %s (%s); unit stays enabled",
                    component.name,
                    component.service,
                    err,
                )
        await self._remove_clone(component)

    async def _fail_provision(
        self, component: ComponentConfig, reason: str, hooked: bool = False
    ) -> bool:
        """Undo the partial install, log, and report failure."""
        await self._undo_provision(component, hooked)
        await self._set_provision_failed(component.name, True)
        self._history("install_failed", component.name, reason=reason)
        self._log.warning(
            "%s: provision failed (%s), partial clone removed", component.name, reason
        )
        return self._cb_error_done(component.name, reason)

    async def _provision_restart_service(
        self, component: ComponentConfig
    ) -> str | None:
        """Restart+health-check+enable the provisioned service; fail reason or None."""
        if not component.service:
            return None
        if await service_unit_missing(component.service):
            self._log.info(
                "%s: %s not installed yet, setup deferred to install-updater",
                component.name,
                component.service,
            )
            return None
        if await is_service_active(component.service):
            # The hook already started it (enable --now): a restart would start it twice.
            ok = await self._await_health(component.service, component.health_url)
        else:
            ok = await self._restart_one(component.service, component.health_url)
        if not ok:
            return "restart"
        # Enable only after a clean start (no boot-looping failed unit).
        en_ok, en_err = await enable_service(component.service)
        if not en_ok:
            self._log.warning(
                "%s: enable failed (runs now, may not persist): %s",
                component.name,
                en_err,
            )
        return None

    async def _provision_component(
        self, component: ComponentConfig, pending_restarts: str = ""
    ) -> bool:
        """Clone and set up a missing opted-in component."""
        if not component.url:
            return self._cb_error_done(component.name, "no clone url")
        self._log.info("%s: provisioning via clone %s", component.name, component.url)
        self._history("install_start", component.name, url=component.url)
        hooked = False
        try:
            self._cb("on_step", component.name, 1, 4)
            ok, err = await git_clone(component.url, component.path, component.branch)
            if not ok:
                self._log.error("%s: clone failed: %s", component.name, err)
                return await self._fail_provision(component, "clone")

            if component.version:
                ok, err = await git_reset_to_hash(component.path, component.version)
                if not ok:
                    self._log.error("%s: pin failed: %s", component.name, err)
                    return await self._fail_provision(component, "version")

            self._cb("on_step", component.name, 2, 4)
            new_hash = await git_get_hash(component.path)
            deps_ok, deps_err = await self._install_dependencies(component)
            if not deps_ok:
                self._log.warning("%s: provision deps: %s", component.name, deps_err)
                return await self._fail_provision(component, "deps")

            self._cb("on_step", component.name, 3, 4)
            hooked = True
            hook_ok, hook_err = await self._ping_while(
                run_hook(
                    component.name,
                    component.path,
                    new_hash,
                    _GIT_EMPTY_TREE,
                    timeout=HOOK_TIMEOUT,
                    extra_env={"BS_UPDATER_PENDING_RESTARTS": pending_restarts},
                ),
                component.name,
                3,
                4,
            )
            if not hook_ok:
                self._log.error("%s: provision hook: %s", component.name, hook_err)
                return await self._fail_provision(component, "hook", hooked)

            self._cb("on_step", component.name, 4, 4)
            reason = await self._provision_restart_service(component)
            if reason:
                return await self._fail_provision(component, reason, hooked)

            await self._set_provision_failed(component.name, False)
            self._history("install_success", component.name, new_hash=new_hash[:12])
            self._cb("on_component_done", component.name, True)
            # Provisioning runs after any git batch, so a setup the hook deferred
            # to the sentinel is applied here rather than by the batch.
            await self._apply_deferred_restart()
            return True
        except asyncio.CancelledError:
            self._log.warning(
                "%s: provision cancelled, removing partial clone", component.name
            )
            await self._shielded(
                self._undo_provision(component, hooked),
                f"{component.name} provision-cleanup",
            )
            raise
        except Exception:  # noqa: BLE001
            self._log.error(
                "%s: unexpected error during provision", component.name, exc_info=True
            )
            return await self._fail_provision(component, "unexpected_error", hooked)

    async def _reclone_into_tmp(self, component: ComponentConfig, tmp: Path) -> bool:
        """Clone (+ optional version pin) into a temp dir; rmtree + False on failure."""
        if not component.url:
            return False
        self._log.warning("%s: recloning from %s", component.name, component.url)
        # Keep a partial clone partial: a full reclone may not fit the SD card.
        filter_spec = await git_partial_filter(component.path)
        ok, err = await git_clone(component.url, tmp, component.branch, filter_spec)
        if not ok:
            await asyncio.to_thread(shutil.rmtree, tmp, ignore_errors=True)
            self._log.error("%s: reclone clone failed: %s", component.name, err)
            return False
        if component.version:
            vok, verr = await git_reset_to_hash(tmp, component.version)
            if not vok:
                await asyncio.to_thread(shutil.rmtree, tmp, ignore_errors=True)
                self._log.error("%s: reclone pin failed: %s", component.name, verr)
                return False
        return True

    async def _reclone_swap(
        self, component: ComponentConfig, path: Path, tmp: Path, old: Path
    ) -> bool:
        """Atomically swap the fresh tmp clone into place; restore + False on failure."""
        try:
            # move old aside first: renaming onto a nonempty dir is ENOTEMPTY
            if path.exists():
                await asyncio.to_thread(os.rename, path, old)
            await asyncio.to_thread(os.rename, tmp, path)
        except OSError as exc:
            if not path.exists() and old.exists():
                with contextlib.suppress(OSError):
                    await asyncio.to_thread(os.rename, old, path)
            await asyncio.to_thread(shutil.rmtree, tmp, ignore_errors=True)
            self._log.error("%s: reclone swap failed: %s", component.name, exc)
            return False
        if old.exists():
            await self._carry_untracked(component, old, path)
        await asyncio.to_thread(shutil.rmtree, old, ignore_errors=True)
        return True

    async def _carry_untracked(
        self, component: ComponentConfig, old: Path, path: Path
    ) -> None:
        """Carry untracked files (.config, venvs, symlinks) into the fresh tree."""
        entries = None
        # The fresh index is used as the old one may be the corrupt part.
        with contextlib.suppress(OSError):
            entries = await git_untracked_paths(old, path / ".git")
        if entries is None:
            self._log.warning(
                "%s: untracked files not listable, dropped", component.name
            )
            return
        failed = await asyncio.to_thread(_move_untracked, old, path, entries)
        if failed:
            self._log.warning("%s: untracked files lost: %s", component.name, failed)

    @staticmethod
    async def _export_stash_backup(component: ComponentConfig) -> None:
        """Save the newest updater backup stash as a patch next to the updater state."""
        if component.path is None:
            return
        with contextlib.suppress(OSError):
            await git_export_stash_backup(
                component.path, _STATE_PATH.parent / f"{component.name}-backup.patch"
            )

    async def _reclone_component(self, component: ComponentConfig) -> bool:
        """Reclone an unrepairable repo: fresh clone to a temp dir, then atomic swap."""
        if not component.url or component.path is None:
            return False
        path = component.path
        tmp = path.parent / f".{path.name}.reclone-tmp"
        old = path.parent / f".{path.name}.reclone-old"
        for stale in (tmp, old):
            await asyncio.to_thread(shutil.rmtree, stale, ignore_errors=True)
        source = await self._reclone_source(component)
        if not await self._reclone_into_tmp(source, tmp):
            return False
        # The swap deletes the old .git and the updater backup stash in it.
        await self._export_stash_backup(component)
        if not await self._reclone_swap(component, path, tmp, old):
            return False
        self._component_pip_cache.pop(str(path), None)
        self._history("reclone", component.name, url=source.url)
        self._log.warning("%s: recloned successfully", component.name)
        return True

    @staticmethod
    async def _reclone_source(component: ComponentConfig) -> ComponentConfig:
        """Re-point a reclone at the repo's own https origin so it keeps its fork."""
        path = component.path
        if path is None or not is_git_repo(path):
            return component
        # Read the file itself: get-url on a broken .git returns a parent repo's origin.
        origin = await git_config_origin_url(path)
        if not origin.startswith("https://"):
            return component
        return dataclasses.replace(component, url=origin)

    @staticmethod
    async def _stage_remote_ref(component: ComponentConfig) -> str:
        """The remote-tracking ref a hard reset lands on (branch, else current, else HEAD)."""
        if component.branch:
            return f"origin/{component.branch}"
        cur = await git_get_current_branch(component.path) if component.path else ""
        return f"origin/{cur}" if cur else "origin/HEAD"

    async def _stage_fetch_gate(
        self, component: ComponentConfig
    ) -> tuple[bool, str] | None:
        """Fetch-gate (30s) + fetch, fsck-repair on corruption. None=proceed, tuple=abort."""
        if component.path is None:
            return (False, "path not found")
        async with self._git_lock:
            # Gate on last *successful* fetch: errored repos always re-fetch here.
            last_fetch = self._fetch_times.pop(component.name, 0.0)
        elapsed = time.monotonic() - last_fetch if last_fetch else float("inf")

        if elapsed >= 30:
            ok, error = await git_fetch(component.path)
            if not ok:
                self._log.error("%s: fetch failed: %s", component.name, error)
                # connectivity-only fsck can miss it; pass the fetch error as hint.
                if not await git_has_corruption(component.path, hint=error):
                    if (await explain_fetch_error(error)).startswith(CLOCK_UNSYNCED):
                        return (False, CLOCK_UNSYNCED)
                    return (False, "network")
                self._log.warning("%s: corrupt repo, repairing", component.name)
                if not await self._repair_or_reclone(component, error):
                    return (False, "corrupt")
        return None

    async def _stage_guard_target(
        self, component: ComponentConfig, ref: str, tip: str
    ) -> tuple[bool, str] | None:
        """Pre-checkout guards: dead upstream branch + updater-marker brick guard."""
        if component.branch and not tip:
            self._log.error("%s: upstream branch %s not found", component.name, ref)
            return (False, f"branch {ref} not found - fix components.yaml")

        if component.name == _UI_COMPONENT:
            target = component.version or tip
            if not target or await self._tree_unfit(component, target, "update"):
                return (False, "refusing downgrade past updater")
            if target == await asyncio.to_thread(self._read_bad_commit):
                self._log.error(
                    "%s: target %s crash-looped here, refusing", component.name, target
                )
                return (False, _REFUSE_BAD_COMMIT)
        return None

    async def _stage_apply_ref(
        self, component: ComponentConfig, tip: str
    ) -> tuple[bool, str]:
        """Checkout target branch, then hard-reset to the guarded tip / version-pin / soft-pull."""
        if component.path is None:
            return (False, "path not found")
        hard = component.reset_mode == "hard"
        if hard:
            # checkout -f and reset --hard both discard tracked edits: keep them as a stash.
            await git_stash_backup(component.path)
        if component.branch:
            ok, err = await self._git_op_with_repair(
                component,
                functools.partial(
                    git_checkout, component.path, component.branch, force=hard
                ),
            )
            if not ok:
                self._log.error("%s: git_checkout failed: %s", component.name, err)
                return (False, "branch")

        if hard:
            ok, err = (
                await self._git_op_with_repair(
                    component, functools.partial(git_reset_to_hash, component.path, tip)
                )
                if tip
                else (False, "remote tip unresolved")
            )
            if not ok:
                self._log.error(
                    "%s: pre-update hard reset failed: %s", component.name, err
                )
                return (False, "reset")

        if component.version:
            ok, err = await self._git_op_with_repair(
                component,
                functools.partial(git_reset_to_hash, component.path, component.version),
            )
            if not ok:
                self._log.error("%s: version pin failed: %s", component.name, err)
                return (False, "version")
        elif component.reset_mode != "hard":
            ok, err = await git_pull(component.path)
            if not ok:
                self._log.error("%s: git_pull failed: %s", component.name, err)
                return (False, "conflict")
        return (True, "")

    async def _stage_component(self, component: ComponentConfig) -> tuple[bool, str]:
        """Bring the working tree to its target ref: fetch-gate + reset/checkout/pull."""
        gate = await self._stage_fetch_gate(component)
        if gate is not None:
            return gate
        # Resolve once: check_status fetches outside _git_lock and may move the ref.
        ref = await self._stage_remote_ref(component)
        tip = await git_ref_hash(component.path, ref)
        guard = await self._stage_guard_target(component, ref, tip)
        if guard is not None:
            return guard
        return await self._stage_apply_ref(component, tip)

    async def _await_health(self, service: str, health_url: str | None) -> bool:
        """Verify an already-running service answers its health URL."""
        if health_url and not await wait_for_http_ready(health_url, service=service):
            self._log.error("%s active but health check failed", service)
            return False
        self._log.info("%s already active, restart skipped", service)
        return True

    async def _restart_one(self, service: str, health_url: str | None = None) -> bool:
        """Restart a service and verify it came active (kill-fallback aware)."""
        self._log.info("restarting %s and waiting for active", service)
        self._restarted_services.add(service)
        ok, err = await restart_service(service)
        if not ok:
            if await service_unit_missing(service):
                # Cloned but not set up yet (first-time setup failed or is still
                # pending): reverting code cannot fix a missing unit, and aborting
                # would block every other component in the batch.
                self._log.warning(
                    "%s is not installed, skipping restart until its setup runs",
                    service,
                )
                return True
            self._log.error("restart %s failed: %s", service, err)
            return False
        if not await wait_for_service_active(service, timeout=90.0):
            self._log.error("%s did not become active after restart", service)
            return False
        if health_url and not await wait_for_http_ready(health_url, service=service):
            self._log.error("%s active but health check failed", service)
            return False
        self._log.info("%s active after restart", service)
        return True

    async def _preflight_git_update(self, component: ComponentConfig) -> bool | None:
        """Validate path/repo; return None to proceed or a bool to short-circuit."""
        if component.path is None:
            return self._cb_error_done(component.name, "path not found")
        if not component.path.exists():
            if component.install_if_missing and component.url:
                return await self._provision_component(component)
            return self._cb_error_done(component.name, "path not found")
        if not is_git_repo(component.path):
            if (
                component.install_if_missing
                and component.url
                and await self._quarantine_nonrepo(component)
            ):
                return await self._provision_component(component)
            self._log.error(
                "%s: %s is not a git repository", component.name, component.path
            )
            return self._cb_error_done(
                component.name, "not a git repository - reinstall required"
            )
        await self._repair_git_files(component)
        return None

    async def _prepare_rollback_point(
        self, component: ComponentConfig
    ) -> tuple[bool, str]:
        """Persist prev_hash rollback point + inflight marker, then verify https remote."""
        prev_hash = await git_get_hash(component.path)
        if prev_hash == "":
            self._log.error("prev_hash is empty")
            return self._cb_error_done(component.name, "prev_hash empty"), ""
        async with self._state_lock:
            state = await asyncio.to_thread(self._read_state)
            # Merge, not replace: keeps the self-heal anchors (last_good/golden).
            _ensure_comp(state, component.name)["prev_hash"] = prev_hash
            if not await asyncio.to_thread(self._write_state, state):
                return (
                    self._cb_error_done(
                        component.name, "failed to persist rollback point"
                    ),
                    "",
                )
            if not await asyncio.to_thread(
                self._write_inflight, {component.name: prev_hash}
            ):
                return (
                    self._cb_error_done(
                        component.name, "failed to write in-flight marker"
                    ),
                    "",
                )
        ok, reason = await _assert_https_remote(component.path)
        if not ok:
            self._log.error("SEC-4 remote check failed: %s", reason)
            await asyncio.to_thread(self._clear_inflight)
            return self._cb_error_done(component.name, "insecure remote"), ""
        self._history("update_start", component.name, prev_hash=prev_hash[:12])
        return True, prev_hash

    async def _run_git_phases(
        self, component: ComponentConfig, prev_hash: str
    ) -> tuple[bool, str]:
        """Run stage->deps->hook->restart; rollback + return (False, '') on any failure."""
        self._cb("on_step", component.name, 1, 4)
        stage_ok, stage_reason = await self._stage_component(component)
        if not stage_ok:
            # Pre-checkout failures leave the tree untouched: no revert, no restart.
            if (
                stage_reason in ("network", "corrupt", CLOCK_UNSYNCED)
                or "not found" in stage_reason
                or "refusing" in stage_reason
            ):
                await asyncio.to_thread(self._clear_inflight)
                # Pairs the update_start entry: the tree was never touched.
                self._history("update_aborted", component.name, reason=stage_reason)
                return self._cb_error_done(component.name, stage_reason), ""
            await self._rollback(component, prev_hash, stage_reason)
            return False, ""

        self._cb("on_step", component.name, 2, 4)
        deps_ok, deps_err = await self._install_dependencies(component)
        if not deps_ok:
            self._log.warning("dependencies error: %s", deps_err)
            await self._rollback(component, prev_hash, "deps")
            return False, ""

        self._cb("on_step", component.name, 3, 4)
        new_hash = await git_get_hash(component.path)
        hook_ok, hook_err = await self._ping_while(
            run_hook(
                component.name,
                component.path,
                new_hash,
                prev_hash,
                timeout=HOOK_TIMEOUT,
            ),
            component.name,
            3,
            4,
        )
        if not hook_ok:
            self._log.error("hook failed for %s: %s", component.name, hook_err)
            await self._rollback(component, prev_hash, "hook")
            return False, ""

        self._cb("on_step", component.name, 4, 4)
        fire_and_forget = component.service in _FIRE_AND_FORGET_SERVICES
        if (
            component.service
            and not fire_and_forget
            and not await self._restart_one(component.service, component.health_url)
        ):
            await self._rollback(component, prev_hash, "restart")
            return False, ""
        klipper_svc = self._klipper_service()
        if (
            component.restart_klipper
            and component.service != klipper_svc
            and not await self._restart_one(klipper_svc)
        ):
            # Klipper loaded the new code too; restart it before the rollback is reported.
            await self._rollback(component, prev_hash, "restart", (klipper_svc,))
            return False, ""
        return True, new_hash

    async def _fire_and_forget_restart(self, component: ComponentConfig) -> None:
        """Post-commit: kick self/UI/klipper-config restart without waiting."""
        fire_and_forget = component.service in _FIRE_AND_FORGET_SERVICES
        if fire_and_forget and component.service:
            self._log.info(
                "%s updated; fire-and-forget restart of %s (no wait)",
                component.name,
                component.service,
            )
            await restart_service_noblock(component.service)
        elif component.restart_ui:
            self._log.info(
                "%s updated (restart_ui); fire-and-forget restart of %s",
                component.name,
                _UI_SERVICE,
            )
            self._cb("on_step", _UI_COMPONENT, 4, 4)  # UI holds its overlay
            await restart_service_noblock(_UI_SERVICE)

    async def _run_git_update(self, component: ComponentConfig) -> bool:
        """Update a single existing git component, rolling back on any failure."""
        short = await self._preflight_git_update(component)
        if short is not None:
            return short
        ok, prev_hash = await self._prepare_rollback_point(component)
        if not ok:
            return False

        try:
            phases_ok, new_hash = await self._run_git_phases(component, prev_hash)
            if not phases_ok:
                return False
            self._history("update_success", component.name, new_hash=new_hash[:12])
            self._cb("on_component_done", component.name, True)
            self._set_committed(True)
            await asyncio.to_thread(self._clear_inflight)
            await self._fire_and_forget_restart(component)
            await self._apply_deferred_restart()
            return True
        except asyncio.CancelledError:
            if self._committed:
                raise
            self._log.warning(
                "%s: update cancelled mid-flight, rolling back to %s",
                component.name,
                prev_hash[:8],
            )
            await self._shielded(
                self._rollback(component, prev_hash, "cancelled"),
                f"{component.name} cancel-rollback",
            )
            raise
        except Exception as exc:  # noqa: BLE001
            if self._committed:
                self._log.error(
                    "%s: post-commit error (update stands)",
                    component.name,
                    exc_info=True,
                )
                return True
            self._log.error(
                "%s: unexpected error during update: %s",
                component.name,
                exc,
                exc_info=True,
            )
            try:
                await self._rollback(component, prev_hash, "unexpected_error")
            except Exception:  # noqa: BLE001
                self._log.error(
                    "%s: rollback after unexpected error failed",
                    component.name,
                    exc_info=True,
                )
            return False
        finally:
            self._set_committed(False)

    def _apt_failed(self, err: str) -> None:
        """Open the apt breaker, classifying the failure as permanent or transient."""
        kind = classify_apt_error(err)
        if kind == "busy":
            self._log.info("apt busy (lock held by another apt); no cooldown")
            return
        self._apt_backoff.trip(permanent=kind == "permanent")

    async def _run_apt_update(self, component: ComponentConfig) -> bool:
        """Refresh + upgrade apt packages under the apt lock (system component update path)."""
        async with self._apt_lock:
            ok = await self._run_apt_update_locked(component, _APT_STATUS_CACHE)
        self._history("apt_upgrade", component.name, ok=ok)
        return ok

    async def _run_apt_update_locked(
        self, component: ComponentConfig, _apt_cache: Path
    ) -> bool:
        """apt refresh, upgrade, and autoremove under the apt lock with snapshot rollback."""
        try:
            if self._apt_backoff.cooling_down():
                wait_min = max(1, math.ceil(self._apt_backoff.remaining() / 60))
                self._log.info(
                    "apt cooling down after a failure: %d min left", wait_min
                )
                return self._cb_error_done(
                    component.name, f"{APT_COOLING_DOWN}: {wait_min} min"
                )
            ok, err = await apt_update()
            if not ok:
                self._log.error("apt_update failed: %s", err)
                self._apt_failed(err)
                _apt_cache.unlink(missing_ok=True)
                return self._cb_error_done(component.name, "network")
            self._apt_list_time = time.monotonic()
            self._cb("on_step", component.name, 1, 2)

            # Before the snapshot: restoring it must keep the kernel holds.
            ok, err = await apt_preflight()
            if not ok:
                self._log.error("apt preflight failed: %s", err)
                self._apt_failed(err)
                _apt_cache.unlink(missing_ok=True)
                return self._cb_error_done(component.name, "upgrade")

            snapshot_ok, snapshot_path = await _apt_snapshot_packages()
            if snapshot_ok:
                self._log.debug("apt package snapshot created: %s", snapshot_path)
            else:
                self._log.warning("apt snapshot failed, continuing without rollback")

            ok, err = await apt_upgrade(exclude=component.apt_exclude)
            if not ok:
                self._log.error("apt_upgrade failed: %s", err)
                self._apt_failed(err)
                _apt_cache.unlink(missing_ok=True)
                # A lock refusal installed nothing, so there is nothing to repair.
                if (
                    err.startswith((APT_REFUSED, APT_NOT_RUN))
                    or classify_apt_error(err) == "busy"
                ):
                    return self._cb_error_done(component.name, "upgrade")
                rollback_ok, rollback_err = await _apt_get_fix_broken()
                if rollback_ok:
                    self._log.info("apt-get -f install succeeded; state may be fixed")
                else:
                    self._log.error("apt-get -f install also failed: %s", rollback_err)
                if snapshot_path:
                    self._log.warning(
                        "attempting package restore from %s", snapshot_path
                    )
                    restore_ok, restore_err = await _apt_restore_packages(snapshot_path)
                    if restore_ok:
                        self._log.info("package restore succeeded")
                    else:
                        self._log.error(
                            "package restore failed %s, manual intervention needed",
                            restore_err,
                        )
                return self._cb_error_done(component.name, "upgrade")
            self._cb("on_step", component.name, 2, 2)

            await self._apt_cleanup()

            self._cb("on_component_done", component.name, True)
            _apt_cache.unlink(missing_ok=True)
            self._apt_backoff.reset()
            return True
        except asyncio.CancelledError:
            self._log.warning("%s: apt update cancelled", component.name)
            # May have SIGKILLed dpkg; repair the package db before reporting.
            await self._shielded(
                _apt_get_fix_broken(), f"{component.name} apt cancel-repair"
            )
            self._cb("on_error", component.name, "cancelled")
            self._cb("on_component_done", component.name, False)
            raise

    def _load_json_object(self, path: Path) -> dict:
        """JSON object at path; empty when missing, a corrupt file is kept as evidence first."""
        try:
            raw = path.read_bytes()
        except OSError:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if isinstance(data, dict):
            return data
        self._keep_corrupt_copy(path, raw)
        return {}

    def _keep_corrupt_copy(self, path: Path, raw: bytes) -> None:
        """Copy a corrupt file to <name>.corrupt and warn, once per distinct content."""
        kept = raw[:_CORRUPT_KEEP_BYTES]
        dest = path.with_name(path.name + ".corrupt")
        with contextlib.suppress(OSError):
            if dest.read_bytes() == kept:
                return
        self._log.warning(
            "%s corrupt (%d bytes) - using defaults, copy kept in %s",
            path.name,
            len(raw),
            dest.name,
        )
        with contextlib.suppress(OSError):
            dest.write_bytes(kept)

    def _read_state_file(self) -> dict:
        """Raw state map; empty on a missing, corrupt or non-object file."""
        return self._load_json_object(self._state_path)

    def _read_state(self) -> dict:
        """Name -> component-state dicts; boot reconcile persists dropping the rest."""
        return {k: v for k, v in self._read_state_file().items() if isinstance(v, dict)}

    def _read_inflight(self) -> dict[str, str]:
        """Return the in-flight batch marker as a name->prev_hash dict."""
        data = self._load_json_object(self._inflight_path)
        return {k: v for k, v in data.items() if isinstance(k, str) and _is_sha(v)}

    def _inflight_is_spent(self) -> bool:
        """True if the marker parses as a JSON object but holds no valid entry."""
        try:
            data = json.loads(self._inflight_path.read_bytes())
        except (OSError, ValueError):
            return False
        return isinstance(data, dict) and not self._read_inflight()

    def _write_inflight(self, mapping: dict[str, str]) -> bool:
        """Atomically record the in-flight batch's name->prev_hash map (fsync'd)."""
        if self._atomic_write(self._inflight_path, json.dumps(mapping), _INFLIGHT_TMP):
            return True
        self._log.error("Failed to write in-flight marker")
        return False

    def _clear_inflight(self) -> None:
        """Remove the in-flight marker; the batch reached a terminal outcome."""
        try:
            self._inflight_path.unlink(missing_ok=True)
            self._fsync_dir(self._inflight_path.parent)
        except OSError:
            self._log.warning("Failed to clear in-flight marker")

    def _write_state(self, data: dict) -> bool:
        """Atomically write the self-heal state file (temp, fsync, replace)."""
        if self._atomic_write(self._state_path, json.dumps(data, indent=2), _STATE_TMP):
            return True
        self._log.error("Failed to write state file")
        return False

    def _atomic_write(self, path: Path, text: str, prefix: str) -> bool:
        """Write text via an fsync'd temp and rename; a failed write leaves no temp."""
        temp_path: Path | None = None
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", dir=path.parent, delete=False, prefix=prefix
            ) as f:
                temp_path = Path(f.name)
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            temp_path.chmod(0o600)
            temp_path.replace(path)
        except OSError:
            if temp_path is not None:
                with contextlib.suppress(OSError):
                    temp_path.unlink(missing_ok=True)
            return False
        self._fsync_dir(path.parent)
        return True

    def _sweep_stale_temps(self) -> None:
        """Remove state temps a power cut or kill left mid-write (OBS-15)."""
        cutoff = time.time() - _STALE_TEMP_S
        for parent, prefix in (
            (self._state_path.parent, _STATE_TMP),
            (self._inflight_path.parent, _INFLIGHT_TMP),
        ):
            with contextlib.suppress(OSError):
                for tmp in parent.glob(prefix + "*"):
                    with contextlib.suppress(OSError):
                        if tmp.stat().st_mtime < cutoff:
                            tmp.unlink()
                            self._log.info("removed stale temp %s", tmp.name)

    async def _mutate_state(self, mutate: Callable[[dict], None]) -> bool:
        """Atomically read-modify-write the state file under the state lock."""
        async with self._state_lock:
            state = await asyncio.to_thread(self._read_state)
            mutate(state)
            return await asyncio.to_thread(self._write_state, state)

    @staticmethod
    def _fsync_dir(path: Path) -> None:
        """fsync a directory so a contained rename survives power loss."""
        with contextlib.suppress(OSError):
            fd = os.open(path, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    async def _apt_disk_low(self, what: str) -> bool:
        """True below MIN_FREE_MB: apt lists would eat the last free MB Klipper logs need."""
        free_mb = await asyncio.to_thread(free_disk_mb)
        if free_mb >= MIN_FREE_MB:
            return False
        self._log.info("%s skipped: %.0f MB free", what, free_mb)
        return True

    async def background_apt_upgrade(self) -> None:
        """Run apt update + upgrade + autoremove silently after every Update click."""
        async with self._apt_lock:
            listed, cooling = self._apt_list_time, self._apt_backoff.cooling_down()
            await self._background_apt_upgrade_locked()
            failed = not cooling and self._apt_backoff.cooling_down()
            # Skips (cooldown, printing, low disk) neither refresh the lists nor trip.
            if failed or self._apt_list_time != listed:
                self._history("apt_sweep", "system", ok=not failed)

    async def _background_apt_upgrade_locked(self) -> None:
        """Silent apt update, upgrade, and autoremove honoring the apt excludes."""
        if self._apt_backoff.cooling_down():
            self._log.debug("apt cooling down; skipping background upgrade")
            return
        if await klipper_printing():
            self._log.info("background apt upgrade skipped: printer is printing")
            return
        if await self._apt_disk_low("background apt upgrade"):
            return
        self._log.info("background apt upgrade: starting")
        ok, err = await apt_update()
        if not ok:
            self._log.warning("background apt-get update failed: %s", err)
            self._apt_failed(err)
            return
        self._apt_list_time = time.monotonic()
        ok, err = await apt_preflight()
        if not ok:
            self._log.warning("background apt preflight failed: %s", err)
            self._apt_failed(err)
            return
        # A silent kernel/firmware bump is exactly the brick the excludes prevent.
        exclude = tuple(
            pat for c in self._components if c.kind == "apt" for pat in c.apt_exclude
        )
        ok, err = await apt_upgrade(exclude=exclude)
        if not ok:
            self._log.warning("background apt upgrade failed: %s", err)
            self._apt_failed(err)
            return
        self._apt_backoff.reset()
        # The sweep upgraded: drop the count cache or the UI keeps showing pending.
        _APT_STATUS_CACHE.unlink(missing_ok=True)
        self._log.info("background apt upgrade: packages done")
        await self._apt_cleanup()

    async def _apt_cleanup(self) -> None:
        """Autoremove orphans and autoclean stale .debs after an upgrade; both non-fatal."""
        for what, step in (
            ("autoremove", apt_autoremove),
            ("autoclean", apt_autoclean),
        ):
            ok, err = await step()
            if not ok:
                self._log.warning("apt %s failed (non-fatal): %s", what, err)

    async def heal_dpkg_at_boot(self) -> None:
        """Finish a dpkg run a power cut interrupted, so the next upgrade is not refused."""
        async with self._apt_lock:
            if await klipper_printing():
                self._log.info("boot dpkg heal skipped: printer is printing")
                return
            ok, out = await heal_dpkg()
            if not ok:
                self._log.error("boot dpkg heal failed: %s", out)

    def _cb(self, method: str, *args: object) -> None:
        """Dispatch a callback method; log and continue on any exception."""
        if self._callback is not None:
            try:
                getattr(self._callback, method)(*args)
            except Exception:  # noqa: BLE001
                self._log.error("callback %s raised", method, exc_info=True)
