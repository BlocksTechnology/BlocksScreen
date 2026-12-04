"""D-Bus interface definition and progress callback for the updater daemon."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path

import sdbus

from updater.executor import klipper_printing
from updater.locking import process_lock
from updater.models import DEPLOY_HOLD_CAP_S as _DEPLOY_HOLD_CAP_S
from updater.models import PRINTER_BUSY, ComponentStatus
from updater.service import UpdateService

_log = logging.getLogger(__name__)
_STATUS_PATH = Path("/run/blockscreen/updater_status.json")
_FETCH_RETRY_INTERVAL_S = 300.0
_RECONCILE_RETRY_S = 5.0
_BOOT_DELAY_S = 3.0
# Past this uptime a start is a deploy or crash restart: nothing left to settle.
_BOOT_WINDOW_S = 120.0
_SHUTDOWN_DRAIN_S = 60.0  # < systemd's 90s stop timeout
_DEPLOY_POLL_S = 1.0
# Moonraker answers 503 while printing, updating or before its first refresh.
_MOONRAKER_SYNC_RETRY_S = 60.0
# A print can refuse it for hours; the next periodic check is up to a day away.
_MOONRAKER_SYNC_RETRY_MAX_S = 600.0
_FORWARD_HEAL_BASE_S = 1800.0
_FORWARD_HEAL_JITTER_S = 300
_OWED_REVERT_BASE_S = 60.0
_OWED_REVERT_MAX_S = 3600.0
_UI_COMPONENT = "BlocksScreen"


def _boot_delay_s() -> float:
    """Startup settle delay, only while the system itself is still booting."""
    if time.clock_gettime(time.CLOCK_BOOTTIME) < _BOOT_WINDOW_S:
        return _BOOT_DELAY_S
    return 0.0


class DbusProgressCallback:
    """Forward ProgressCallback events to D-Bus signals (decouples UpdateService"""

    def __init__(self, iface: UpdaterInterface) -> None:
        """Bind the callback to the D-Bus interface whose signals it emits."""
        self._iface = iface

    def on_step(self, name: str, step: int, total: int) -> None:
        """Emit step_complete and write the current step to the status file."""
        self._iface.step_complete.emit((name, step, total))
        try:
            _STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = _STATUS_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps({"name": name, "step": step, "total": total}))
            tmp.replace(_STATUS_PATH)
        except OSError as e:
            _log.debug("status write failed: %s", e)

    def on_component_done(self, name: str, success: bool) -> None:
        """Emit the component_done signal."""
        self._iface.component_done.emit((name, success))

    def on_error(self, name: str, reason: str) -> None:
        """Emit the error signal."""
        self._iface.error.emit((name, reason))

    def on_rollback(self, name: str, success: bool) -> None:
        """Emit the rollback signal."""
        self._iface.rollback.emit((name, success))

    def on_recover(self, name: str, success: bool) -> None:
        """Emit the recover_done signal."""
        self._iface.recover_done.emit((name, success))

    def on_committed(self, committed: bool) -> None:
        """Emit the committed_changed signal."""
        self._iface.committed_changed.emit((committed,))


class UpdaterInterface(
    sdbus.DbusInterfaceCommonAsync,
    interface_name="com.blockscreen.Updater",
):
    """D-Bus contract shared by server and client proxy: signals declared once,"""

    @sdbus.dbus_signal_async("sii")
    def step_complete(self) -> tuple[str, int, int]:
        """Emitted after each numbered update step: (name, step, total)."""
        raise NotImplementedError

    @sdbus.dbus_signal_async("sb")
    def component_done(self) -> tuple[str, bool]:
        """Emitted when a component update finishes: (name, success)."""
        raise NotImplementedError

    @sdbus.dbus_signal_async("ss")
    def error(self) -> tuple[str, str]:
        """Emitted on a non-recoverable error: (name, reason)."""
        raise NotImplementedError

    @sdbus.dbus_signal_async("sb")
    def rollback(self) -> tuple[str, bool]:
        """Emitted after a rollback attempt: (name, success)."""
        raise NotImplementedError

    @sdbus.dbus_signal_async("sb")
    def recover_done(self) -> tuple[str, bool]:
        """Emitted after a recover() call completes: (name, success)."""
        raise NotImplementedError

    @sdbus.dbus_signal_async("s")
    def recover_started(self) -> tuple[str]:
        """Emitted right before busy goes True for a recover() call: (name,)."""
        raise NotImplementedError

    @sdbus.dbus_signal_async("s")
    def status_ready(self) -> tuple[str]:
        """Emitted with a JSON-encoded dict[str, ComponentStatus] payload."""
        raise NotImplementedError

    @sdbus.dbus_signal_async("b")
    def busy_changed(self) -> tuple[bool]:
        """Emitted on True↔False transition only (state-machine guard)."""
        raise NotImplementedError

    @sdbus.dbus_signal_async("b")
    def provisioning_changed(self) -> tuple[bool]:
        """Emitted on True↔False transition while a missing component is being installed."""
        raise NotImplementedError

    @sdbus.dbus_signal_async("b")
    def committed_changed(self) -> tuple[bool]:
        """Emitted when an update commits (True) and when it ends (False): cancel is then ignored."""
        raise NotImplementedError

    def __init__(self) -> None:
        """Start idle: busy rises only once a reachable install actually begins."""
        super().__init__()
        self._svc = UpdateService(callback=DbusProgressCallback(self))
        self._busy: bool = False
        self._provisioning: bool = False
        self._recovering: str = ""
        self._provisioned: bool = False
        self._followed_up: bool = False
        # Keeps busy up from boot or deploy end until _followup_pass has run or deferred.
        self._followup_hold: bool = False
        # request_status waits for the boot pass, so a client never sees pre-install status.
        self._boot_pass_done: bool = False
        self._deploy_hold: asyncio.Task | None = None
        # Flag stamp that already used up the cap: never hold for it again.
        self._capped_flag: int | None = None
        self._background_tasks: set[asyncio.Task] = set()
        self._closing: bool = False
        self._status_check_in_progress: bool = False
        self._status_pending: bool = False
        self._followup_running: bool = False
        self._invalid_requests: int = 0
        self._moonraker_sync: asyncio.Task | None = None
        # Held by a Moonraker refresh (it runs git fetch) and by our own git work.
        self._git_guard = asyncio.Lock()
        self._reconcile_task = self._spawn(
            self._boot_reconcile(), name="boot_reconcile"
        )
        self._spawn(self._svc.heal_dpkg_at_boot(), name="boot_dpkg_heal")
        self._spawn(self._svc.background_prime_nrestarts(), name="boot_prime_nrestarts")
        self._spawn(self._periodic_status_check(), name="periodic_status_check")
        self._spawn(self._svc.supervise_ui(), name="supervise_ui")
        self._spawn(self._forward_heal_loop(), name="forward_heal")
        self._spawn(self._owed_revert_loop(), name="owed_revert")
        # install-updater restarts us before its run ends: resume the hold.
        # Silent: not exported yet, clients read it via get_busy on connect.
        if self._svc.deploy_pending():
            self._busy = True
            self._deploy_hold = self._spawn(self._hold_for_deploy(), name="deploy_hold")
        # Same for the follow-up the update left: the status fetch runs before its pass.
        if self._svc.followup_pending():
            self._busy = True
            self._followup_hold = True
            self._spawn(self._release_hold_if_printing(), name="followup_hold_print")

    @property
    def yaml_broken(self) -> bool:
        """True when PyYAML was broken as the components loaded."""
        return self._svc.yaml_broken

    def _spawn(self, coro, *, name: str | None = None) -> asyncio.Task:
        """Create a task and hold a strong reference so GC cannot cancel it."""
        task = asyncio.get_running_loop().create_task(coro, name=name)
        self._background_tasks.add(task)
        task.add_done_callback(self._task_done)
        if self._closing:
            task.cancel()
        return task

    async def shutdown(self) -> None:
        """Cancel background tasks, including late spawns, before the loop closes."""
        self._closing = True
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _SHUTDOWN_DRAIN_S
        while pending := [t for t in self._background_tasks if not t.done()]:
            if (remaining := deadline - loop.time()) <= 0:
                _log.warning(
                    "shutdown: %d task(s) still running after %.0fs; "
                    "boot heal reverts any in-flight update",
                    len(pending),
                    _SHUTDOWN_DRAIN_S,
                )
                return
            for task in pending:
                task.cancel()
            # gather would wait out shielded rollbacks
            await asyncio.wait(pending, timeout=remaining)

    async def _boot_reconcile(self) -> None:
        """Run the boot heal; retry in the background while the lock is held."""
        if not await self._svc.reconcile():
            # The start script takes this lock on every UI start; a cold boot races it.
            _log.info("reconcile: another updater holds the lock - deferring boot heal")
            self._spawn(self._retry_reconcile(), name="boot_reconcile_retry")

    async def _retry_reconcile(self) -> None:
        """Poll until the lock frees and the deferred boot heal has run."""
        while True:
            await asyncio.sleep(_RECONCILE_RETRY_S)
            if await self._svc.reconcile():
                _log.info("reconcile: deferred boot heal done")
                return

    def _task_done(self, task: asyncio.Task) -> None:
        """Drop the task ref and log its exception now, not at some later GC."""
        self._background_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            _log.error("task %r failed", task.get_name(), exc_info=exc)

    def _provision_busy(self, busy: bool) -> None:
        self._set_provisioning(busy)
        self._set_busy(busy)

    def _set_provisioning(self, provisioning: bool) -> None:
        if provisioning != self._provisioning:
            self._provisioning = provisioning
            self.provisioning_changed.emit((provisioning,))

    def _set_busy(self, busy: bool) -> None:
        """Busy stays up while install-updater.sh runs out-of-band, so the UI keeps its overlay."""
        if not busy and self._hold_wanted():
            if self._deploy_hold is None:
                self._deploy_hold = self._spawn(
                    self._hold_for_deploy(), name="deploy_hold"
                )
            busy = True
        self._emit_busy(busy or self._followup_hold)

    def _end_followup_hold(self) -> None:
        """Drop the follow-up hold; busy falls unless a deploy hold still owns it."""
        if self._followup_hold:
            self._followup_hold = False
            self._set_busy(False)

    async def _release_hold_if_printing(self) -> None:
        """A marker that outlived a mid-print daemon restart must not cover the print."""
        # A silent Klippy counts as printing: an overlay over a live print hides Pause.
        if await klipper_printing(unanswered=True) and not self._followup_running:
            _log.info(
                "followup hold: printer busy - releasing until the follow-up runs"
            )
            self._end_followup_hold()

    def _emit_busy(self, busy: bool) -> None:
        """Emit busy_changed only on state transitions to avoid redundant signals."""
        if busy != self._busy:
            self._busy = busy
            _log.info("busy_changed -> %s", busy)
            self.busy_changed.emit((busy,))
            if not busy:
                self._schedule_moonraker_sync()

    def _schedule_moonraker_sync(self) -> None:
        """Start a Moonraker resync unless one is already pending."""
        if self._closing or (self._moonraker_sync and not self._moonraker_sync.done()):
            return
        self._moonraker_sync = self._spawn(
            self._moonraker_sync_loop(), name="moonraker_sync"
        )

    async def _moonraker_sync_loop(self) -> None:
        """Resync Moonraker's repo state, retrying while it refuses or is down."""
        delay = _MOONRAKER_SYNC_RETRY_S
        while True:
            # Sleep first: the restarted BlocksScreen-start.sh waits only 20 s for the lock.
            await asyncio.sleep(delay)
            delay = min(delay * 2, _MOONRAKER_SYNC_RETRY_MAX_S)
            if self._busy:
                continue
            async with self._git_guard:
                # An update may have started while this waited for the guard.
                if self._busy:
                    continue
                with process_lock() as acquired:
                    if acquired and await self._svc.sync_moonraker():
                        return

    def _hold_wanted(self) -> bool:
        """A deploy flag is set and has not already used up the hold cap."""
        return (
            self._svc.deploy_pending()
            and self._svc.deploy_flag_stamp() != self._capped_flag
        )

    async def _hold_for_deploy(self) -> None:
        """Hold busy while install-updater runs; release on exit, dead units, a print or the cap."""
        _log.info("deploy flag set - holding busy until install-updater finishes")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _DEPLOY_HOLD_CAP_S
        try:
            while await self._svc.deploy_running():
                if loop.time() >= deadline:
                    _log.warning(
                        "install-updater still running after %.0fs - releasing busy",
                        _DEPLOY_HOLD_CAP_S,
                    )
                    self._capped_flag = self._svc.deploy_flag_stamp()
                    break
                # install-updater waits the print out; an overlay over it would hide Pause.
                if await klipper_printing():
                    _log.info("deploy waits for the print - releasing busy")
                    self._capped_flag = self._svc.deploy_flag_stamp()
                    break
                await asyncio.sleep(_DEPLOY_POLL_S)
        finally:
            self._deploy_hold = None
        # A provisioning pass that started under the hold still owns busy.
        if not self._provisioning:
            # Hand busy straight to the follow-up the update left, no gap between them.
            if self._provisioned and not self._followed_up:
                self._followup_hold = (
                    self._followup_hold or self._svc.followup_pending()
                )
            if not self._followup_hold:
                self._emit_busy(busy=False)
            # The follow-up skipped while the hold owned busy: run it now, not at the next poll.
            if self._provisioned and not self._followed_up:
                self._spawn(self._followup_pass(), name="followup_after_deploy")

    def _validate_component_name(self, name: str) -> bool:
        """SEC: verify component exists to prevent abuse on unknown names."""
        is_valid = self._svc.has_component(name)
        if not is_valid:
            self._invalid_requests += 1
            if self._invalid_requests > 10:
                _log.warning(
                    "excessive invalid component requests (%d), "
                    "possible fuzzing attack",
                    self._invalid_requests,
                )
        else:
            self._invalid_requests = 0
        return is_valid

    async def _emit_status(self, force: bool = False) -> None:
        """Run check_status() and emit status_ready; emits error status per component on failure."""
        if self._status_check_in_progress:
            _log.debug("_emit_status: already in progress, queueing retry")
            self._status_pending = True
            return
        self._status_check_in_progress = True
        try:
            # Its git fetch would race a Moonraker refresh fetch on the ref locks.
            async with self._git_guard:
                status = await self._svc.check_status(force=force)
        except Exception as exc:  # noqa: BLE001
            _log.error("check_status failed: %s", exc)
            status = {
                name: ComponentStatus(
                    name=name,
                    kind=kind,
                    error=f"status check failed: {exc}",
                )
                for name, kind in self._svc.component_stubs()
            }
        finally:
            self._status_check_in_progress = False
            if self._status_pending:
                self._status_pending = False
                self._spawn(self._emit_status(), name="pending_status")
        payload = {name: s.to_wire() for name, s in status.items()}
        _log.info("emitting status_ready with %d components", len(payload))
        try:
            json_payload = json.dumps(payload)
        except (TypeError, ValueError) as e:
            _log.error("failed to serialize status JSON: %s", e)
            json_payload = json.dumps(
                {
                    name: {"name": name, "kind": "unknown", "error": str(e)}
                    for name in payload
                }
            )
        self.status_ready.emit((json_payload,))

    async def _periodic_status_check(self) -> None:
        """Provision once; emit status per poll, sooner on fetch failure or deferral."""
        await asyncio.sleep(_boot_delay_s())
        while True:
            try:
                if not self._provisioned:
                    await asyncio.wait({self._reconcile_task})
                    deferred = await self._svc.provision_missing(self._provision_busy)
                    self._provisioned = not deferred
                    _log.info("provisioning pass done (deferred=%s)", deferred)
            except Exception as exc:  # noqa: BLE001
                _log.error("provisioning pass failed: %s", exc)
            # Emitted even after a failed pass: request_status stays silent until then.
            self._boot_pass_done = True
            try:
                await self._emit_status()
            except Exception as exc:  # noqa: BLE001
                _log.error("periodic_check failed: %s", exc)
            await self._followup_pass()
            # Also catches repos moved while we were down or by a CLI run.
            self._schedule_moonraker_sync()
            interval = self._svc.poll_interval
            retry_in = self._svc.fetch_retry_in()
            if retry_in is not None:
                # Track the 30 s doubling fetch breaker: a boot before DHCP recovers in ~30 s.
                interval = min(_FETCH_RETRY_INTERVAL_S, interval, retry_in + 1.0)
                _log.info("fetch failures pending - re-polling in %.0fs", interval)
            elif not self._provisioned or not self._followed_up:
                interval = min(_FETCH_RETRY_INTERVAL_S, interval)
                _log.info(
                    "provisioning/followup deferred - re-polling in %.0fs", interval
                )
            await asyncio.sleep(interval)

    async def _followup_pass(self) -> None:
        """After provisioning, apply manifest changes the previous daemon could not see."""
        # A second pass (periodic vs followup_after_deploy) must not end the running one's hold.
        if self._followup_running:
            return
        if (
            not self._provisioned
            or self._followed_up
            or (self._busy and not self._followup_hold)
        ):
            self._end_followup_hold()
            return
        self._followup_running = True
        try:
            retry, ran = await self._svc.run_followup(self._set_busy)
            if ran:
                await self._emit_status()
        except Exception as exc:  # noqa: BLE001
            _log.error("followup pass failed: %s", exc, exc_info=True)
            retry, ran = False, False
        finally:
            self._followup_running = False
            self._end_followup_hold()
        self._followed_up = not retry
        # A failed try that will retry sweeps apt once the follow-up settles.
        if not ran or retry:
            return
        # The restart that led here skipped the Update's background apt sweep.
        if not self._svc.daemon_restart_pending:
            self._spawn(
                self._svc.background_apt_upgrade(), name="background_apt_upgrade"
            )

    @sdbus.dbus_method_async(result_signature="b")
    async def update_all(self) -> bool:
        """D-Bus method: fire-and-forget; reply is sent immediately, update runs as a task."""
        if self._busy:
            return False
        self._set_busy(busy=True)
        self._spawn(self._run_update_all(), name="update_all")
        return True

    @sdbus.dbus_method_async(input_signature="s", result_signature="b")
    async def update_component(self, name: str) -> bool:
        """D-Bus method: fire-and-forget; reply is sent immediately, update runs as a task."""
        if self._busy:
            return False
        if not self._validate_component_name(name):
            _log.warning("update_component called with unknown component %r", name)
            return False
        self._set_busy(busy=True)
        self._spawn(self._run_update_component(name), name=f"update_{name}")
        return True

    @sdbus.dbus_method_async(input_signature="sb", result_signature="b")
    async def recover(self, name: str, hard: bool) -> bool:
        """D-Bus method: fire-and-forget; reply is sent immediately, recover runs as a task."""
        if self._busy:
            return False
        if not self._validate_component_name(name):
            _log.warning("recover called with unknown component %r", name)
            return False
        self._recovering = name
        self.recover_started.emit((name,))
        self._set_busy(busy=True)
        self._spawn(self._run_recover(name, hard), name=f"recover_{name}")
        return True

    @sdbus.dbus_method_async(input_signature="ss", result_signature="b")
    async def bless_healthy(self, name: str, hash_val: str) -> bool:
        """D-Bus method: bless a component as healthy (known-good)."""
        if not self._validate_component_name(name):
            _log.warning("bless_healthy called with unknown component %r", name)
            return False
        return await self._svc.bless_healthy(name, hash_val)

    async def _run_with_lock(
        self,
        work: Callable[[], Awaitable[object]],
        label: str,
        target: str,
        quiet: bool = False,
    ) -> bool:
        """Run work() under the cross-process lock, then clear busy; True if the lock was held."""
        ran = False
        try:
            # A Moonraker refresh in flight fetches these repos: let it finish.
            async with self._git_guard:
                with process_lock() as acquired:
                    if not acquired:
                        _log.warning("%s: a CLI run holds the lock; skipping", label)
                        # Background passes retry later; only a press needs the toast.
                        if not quiet:
                            self.error.emit((target, "another update is running"))
                        return False
                    # The UI checks too, but a print can start while its popup is open.
                    # Fail closed: a Klippy too loaded to answer may be mid-print.
                    if await klipper_printing(unanswered=True):
                        _log.warning(
                            "%s: printer busy or not answering; skipping", label
                        )
                        self.error.emit((target, PRINTER_BUSY))
                        return False
                    ran = True
                    await self._svc.reconcile_if_pending()
                    await work()
        except Exception as exc:  # noqa: BLE001
            _log.error("_run_%s failed: %s", label, exc, exc_info=True)
        finally:
            # a running install owns busy
            if ran or not self._provisioning:
                self._set_busy(busy=False)
        return ran

    async def _forward_heal_loop(self) -> None:
        """While the UI ladder is in fallback, re-check its branch and update onto a fix."""
        while True:
            await asyncio.sleep(
                _FORWARD_HEAL_BASE_S + secrets.randbelow(_FORWARD_HEAL_JITTER_S + 1)
            )
            try:
                await self._forward_heal_pass()
            except Exception as exc:  # noqa: BLE001
                _log.debug("forward heal pass failed: %s", exc)

    async def _forward_heal_pass(self) -> None:
        """One heal attempt, holding busy and the locks exactly like a press."""
        if self._busy or self._provisioning:
            return
        # Serialise the fetch with Moonraker refreshes of the same repo.
        async with self._git_guard:
            tip = await self._svc.forward_heal_target()
        if not tip or self._busy or self._provisioning:
            return
        self._set_busy(busy=True)
        await self._run_with_lock(
            partial(self._svc.forward_heal, tip),
            "forward_heal",
            _UI_COMPONENT,
            quiet=True,
        )

    async def _owed_revert_loop(self) -> None:
        """Retry a revert a failed rollback left owed, backing off while it keeps failing."""
        delay = _OWED_REVERT_BASE_S
        while True:
            await asyncio.sleep(delay)
            try:
                owed = await self._owed_revert_pass()
            except Exception as exc:  # noqa: BLE001
                _log.error("owed revert pass failed: %s", exc, exc_info=True)
                owed = True
            delay = min(delay * 2, _OWED_REVERT_MAX_S) if owed else _OWED_REVERT_BASE_S

    async def _owed_revert_pass(self) -> bool:
        """One retry under busy and the git guard; True if it ran and the revert is still owed."""
        if not self._svc.revert_owed():
            return False
        # A live update leaves the marker too; only busy + the process lock keep us off it.
        # Checked before busy: an overlay over a live print hides Pause.
        if self._busy or self._provisioning or await klipper_printing(unanswered=True):
            return False
        # An update may have started during the await; its busy flag is not ours to clear.
        if self._busy or self._provisioning:
            return False
        self._set_busy(busy=True)
        try:
            async with self._git_guard:
                return await self._svc.retry_owed_revert()
        finally:
            self._set_busy(busy=False)

    async def _run_update_all(self) -> None:
        """Update dirty components; no background apt if a restart may SIGKILL dpkg."""
        ran = await self._run_with_lock(
            self._update_all_locked, "update_all", "updater"
        )
        if ran and self._svc.daemon_restart_pending:
            _log.info("background apt upgrade skipped: daemon restart pending")
        elif ran:
            self._spawn(
                self._svc.background_apt_upgrade(), name="background_apt_upgrade"
            )

    async def _update_all_locked(self) -> None:
        """Update dirty components and errored git repos (update self-heals those)."""
        statuses = await self._svc.check_status()
        dirty = {name for name, s in statuses.items() if s.needs_update}
        if dirty:
            await self._svc.update_all(dirty)
        else:
            _log.info("update_all: no dirty components found")

    async def _run_update_component(self, name: str) -> None:
        """Run a single-component update under the process lock; always clears busy."""
        await self._run_with_lock(
            partial(self._svc.update_component, name), "update_component", name
        )

    async def _run_recover(self, name: str, hard: bool) -> None:
        """Run a recover under the process lock; always clears busy."""
        try:
            await self._run_with_lock(
                partial(self._svc.recover, name, hard), "recover", name
            )
        finally:
            self._recovering = ""

    @sdbus.dbus_method_async()
    async def request_status(self) -> None:
        """D-Bus method: reply immediately, status arrives via status_ready signal."""
        _log.info("request_status called")
        if not self._boot_pass_done:
            _log.info("request_status: boot pass pending, its status follows")
            return
        self._spawn(self._emit_status(force=True), name="request_status")

    @sdbus.dbus_method_async(result_signature="b")
    async def get_busy(self) -> bool:
        """D-Bus method: return current busy state so reconnecting clients can sync."""
        return self._busy

    @sdbus.dbus_method_async(result_signature="b")
    async def get_provisioning(self) -> bool:
        """D-Bus method: True while a missing component is being installed."""
        return self._provisioning

    @sdbus.dbus_method_async(result_signature="s")
    async def get_recovering(self) -> str:
        """D-Bus method: name of the component being repaired, empty when none."""
        return self._recovering

    @sdbus.dbus_method_async(result_signature="b")
    async def get_committed(self) -> bool:
        """D-Bus method: True once the running update is committed and can no longer be cancelled."""
        return self._svc.update_committed

    @sdbus.dbus_method_async()
    async def cancel(self) -> None:
        """D-Bus method: cancel the task, then wait (not re-cancel) for its rollback."""
        if self._provisioning:
            _log.info("cancel() ignored: component install in progress")
            return
        if self._svc.update_committed:
            _log.info("cancel() ignored: update committed, finishing restarts")
            return
        cancelled_tasks: list[asyncio.Task] = []
        for task in list(self._background_tasks):
            name = task.get_name()
            if name.startswith(("update_", "recover_")):
                task.cancel()
                cancelled_tasks.append(task)
                _log.info("cancelled task %r", name)
        if cancelled_tasks:
            _done, pending = await asyncio.wait(cancelled_tasks, timeout=150.0)
            if pending:
                _log.error(
                    "cancel() cleanup timed out after 150s; %d task(s) still running",
                    len(pending),
                )
        self._set_busy(busy=False)
        if not cancelled_tasks:
            _log.info("cancel() called but no active operation task found")


UpdaterDbusService = UpdaterInterface
