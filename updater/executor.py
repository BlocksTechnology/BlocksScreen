from __future__ import annotations

import asyncio
import contextlib
import ctypes
import functools
import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from updater.components import _KERNEL_FIRMWARE_EXCLUDES
from updater.locking import restart_sentinel_path
from updater.models import CLOCK_UNSYNCED, DISK_FULL, MIN_FREE_MB, ComponentStatus

logger = logging.getLogger(__name__)

UPDATER_SERVICE = "BlocksScreen-updater.service"

# Spoolman's uv sync runs for minutes; a timeout aborts the hook.
HOOK_TIMEOUT = 600.0

GIT = "/usr/bin/git"
PIP = "/usr/bin/pip3"
APT = "/usr/bin/apt"
APT_GET = "/usr/bin/apt-get"
APT_MARK = "/usr/bin/apt-mark"
SUDO = "/usr/bin/sudo"
SYSTEMCTL = "/usr/bin/systemctl"
DPKG = "/usr/bin/dpkg"
DPKG_QUERY = "/usr/bin/dpkg-query"
# Root-owned fixed-argv apt wrapper (owns the -o opts); installed pre-restart.
APT_HELPER = Path("/usr/local/sbin/bs-apt-helper")
# Error prefixes for an upgrade that installed nothing, so repair and rollback are skipped.
APT_REFUSED = "refused: "  # a guard tripped; retrying cannot help
APT_NOT_RUN = "not run: "  # simulate or download failed; may clear on retry
# Uncapped dpkg steps log this often, so a hung one shows in the journal.
_UNCAPPED_LOG_S = 600.0
# Fleet stays on bookworm; third-party repos may use any codename (e.g. "stable").
_DEBIAN_CODENAMES = frozenset(
    {"stretch", "buster", "bullseye", "trixie", "forky", "duke", "sid"}
)
_APT_LISTS = Path("/var/lib/apt/lists")
# Non-empty after dpkg was killed mid-run; apt refuses to run until configure -a.
_DPKG_UPDATES = Path("/var/lib/dpkg/updates")
KLIPPY_SOCK = Path("~/printer_data/comms/klippy.sock").expanduser()
# print_stats states that count as a running print; updatePage._PRINT_ACTIVE must match.
PRINT_ACTIVE_STATES = frozenset({"printing", "paused"})
MOONRAKER_HOST, MOONRAKER_PORT = "127.0.0.1", 7125

_SERVICE_RE = re.compile(r"^[a-zA-Z0-9@:._-]+\.service$")
_GIT_SHA_RE = re.compile(r"^[a-f0-9]{7,40}$")
_GIT_SYMREF_RE = re.compile(r"^origin/[a-zA-Z0-9._-]+$")
_GIT_BRANCH_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._/-]*$")
_GIT_TAG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._/-]*$")
_PACKAGE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9+\-.]*$")
# dpkg's ${binary:Package}: Multi-Arch same packages carry ":<arch>".
_QUALIFIED_PACKAGE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9+\-.]*(:[a-z0-9]+)?$")

_HOOKS_DIR = Path(__file__).parent / "hooks"
_STALE_LOCK_AGE_THRESHOLD_S = 10.0
# A lock written before a backward clock step has a negative age and never goes stale.
_FUTURE_LOCK_AGE_S = -60.0


_PROC = Path("/proc")
_GIT_LOCK_ERR_RE = re.compile(r"Unable to create '([^']+\.lock)': File exists")


def _lock_is_stale(lock: Path) -> bool:
    """True if lock is gone, older than the threshold, or dated past a clock step back."""
    try:
        age_s = time.time() - lock.stat().st_mtime
    except FileNotFoundError:
        return True
    except OSError as exc:
        logger.warning("could not age-check %s: %s", lock, exc)
        return False
    return age_s >= _STALE_LOCK_AGE_THRESHOLD_S or age_s < _FUTURE_LOCK_AGE_S


def _remove_lock(lock: Path) -> bool:
    """Unlink a lock already judged stranded; True only if this call removed it."""
    try:
        lock.unlink()
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.warning("could not remove %s: %s", lock, exc)
        return False
    logger.warning("cleared stranded %s", lock)
    return True


def _git_running_in(repo: Path) -> bool:
    """True if a live git process may work inside repo (Moonraker runs git there too)."""
    for proc in _PROC.glob("[0-9]*"):
        try:
            if not (proc / "comm").read_text().startswith("git"):
                continue
            cwd = Path(os.readlink(proc / "cwd"))
        except PermissionError:
            # Another user's git (a root `sudo git`) hides its cwd: assume it is in repo.
            return True
        except OSError:
            continue
        if cwd.is_relative_to(repo):
            return True
    return False


def _remove_stranded_locks(repo: Path, locks: list[Path]) -> list[Path]:
    """Remove locks no live git holds; returns the ones this call removed."""
    stale = [lock for lock in locks if _lock_is_stale(lock)]
    # The /proc scan only runs once some lock is old enough to be a cut's leftover.
    if not stale:
        return []
    if _git_running_in(repo.resolve()):
        logger.warning("git is running in %s, its locks are kept", repo)
        return []
    return [lock for lock in stale if _remove_lock(lock)]


def _clear_stranded_locks(repo: Path, locks: Iterable[Path]) -> bool:
    """Remove locks no live git holds; True if every one of them is gone."""
    locks = list(locks)
    _remove_stranded_locks(repo, locks)
    return not any(lock.exists() for lock in locks)


def _clear_named_git_locks(path: Path, err: str) -> bool:
    """Remove the stranded locks git named in err; True if it named one and all are gone."""
    git_dir = (path / ".git").resolve()
    locks = {
        lock
        for raw in _GIT_LOCK_ERR_RE.findall(err)
        if (lock := (path / raw).resolve()).is_relative_to(git_dir)
    }
    return bool(locks) and _clear_stranded_locks(path, locks)


def clear_boot_git_locks(path: Path | None) -> list[str]:
    """Remove locks a power cut stranded in path/.git; returns the cleared names."""
    if path is None or not (git_dir := path / ".git").is_dir():
        return []
    try:
        locks = [*git_dir.glob("*.lock"), *(git_dir / "refs").rglob("*.lock")]
    except OSError:
        return []
    removed = _remove_stranded_locks(path, locks) if locks else []
    return [str(lock.relative_to(git_dir)) for lock in removed]


# A cut mid `fetch --atomic` strands one lock per ref, but git names one per failure.
_GIT_LOCK_RETRIES = 4


async def _retry_past_stale_locks(
    run: Callable[..., Awaitable[tuple[bool, str]]],
    cmd: list[str],
    path: Path,
    timeout: float,
) -> tuple[bool, str]:
    """Run cmd, retrying while each failure names a stale lock that could be cleared."""
    ok, out = await run(cmd, cwd=path, timeout=timeout)
    for _ in range(_GIT_LOCK_RETRIES):
        if ok or not await asyncio.to_thread(_clear_named_git_locks, path, out):
            break
        ok, out = await run(cmd, cwd=path, timeout=timeout)
    return ok, out


def _open_git_lock(git_dir: Path, lock: Path) -> int | None:
    """Create lock exclusively, taking over one a cut stranded; None while git holds it."""
    try:
        return os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    except FileExistsError:
        if not _clear_stranded_locks(git_dir.parent, [lock]):
            logger.warning("%s is held by a git process, repair skipped", lock)
            return None
    try:
        return os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    except FileExistsError:
        return None


def _git_locked_write(git_dir: Path, path: Path, data: bytes) -> bool:
    """Replace a git file through git's own <file>.lock; False if git holds the lock."""
    lock = path.with_name(f"{path.name}.lock")
    fd = _open_git_lock(git_dir, lock)
    if fd is None:
        return False
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        lock.replace(path)
    except BaseException:
        lock.unlink(missing_ok=True)
        raise
    return True


_PACKED_REF_LINE_RE = re.compile(
    r"# pack-refs with:.*|[0-9a-f]{40} refs/\S+|\^[0-9a-f]{40}"
)


def _repair_packed_refs(git_dir: Path) -> bool:
    """Drop malformed or truncated packed-refs lines git refuses to parse; True if fixed."""
    packed = git_dir / "packed-refs"
    try:
        text = packed.read_bytes().decode("utf-8", "replace")
    except FileNotFoundError:
        return False
    lines = text.split("\n")
    # A final line without its newline was truncated by the cut.
    complete, partial = lines[:-1], lines[-1]
    kept: list[str] = []
    kept_prev = False
    for ln in complete:
        ok = bool(_PACKED_REF_LINE_RE.fullmatch(ln))
        if ok and ln.startswith("^"):
            # A peel line is only valid right after the tag ref it peels.
            ok = kept_prev
        kept_prev = ok and ln[0] not in "#^"
        if ok:
            kept.append(ln)
    if len(kept) == len(complete) and not partial:
        return False
    backup = git_dir / f"packed-refs.corrupt-{int(time.time())}"
    shutil.copy2(packed, backup)
    if not _git_locked_write(
        git_dir, packed, "".join(f"{ln}\n" for ln in kept).encode()
    ):
        backup.unlink(missing_ok=True)
        return False
    logger.warning(
        "repaired packed-refs in %s: dropped %d line(s), original kept as %s",
        git_dir,
        len(complete) - len(kept) + bool(partial),
        backup.name,
    )
    return True


_HEAD_OK_RE = re.compile(r"(ref: refs/heads/\S+|[0-9a-f]{40}|[0-9a-f]{64})\n?")
_REFLOG_CHECKOUT_RE = re.compile(r"checkout: moving from \S+ to (\S+)$")


def _local_branches(git_dir: Path) -> set[str]:
    """Local branch names from loose refs/heads and packed-refs."""
    heads = git_dir / "refs" / "heads"
    names: set[str] = set()
    with contextlib.suppress(OSError):
        names |= {
            f.relative_to(heads).as_posix()
            for f in heads.rglob("*")
            if f.is_file() and not f.name.endswith(".lock")
        }
    packed = _packed_ref_names(git_dir)
    return names | {
        r.removeprefix("refs/heads/") for r in packed if r.startswith("refs/heads/")
    }


def _lost_head_branch(git_dir: Path, branch: str | None) -> str:
    """Branch HEAD should name: configured, else last reflog checkout, else the only one."""
    if branch and _GIT_BRANCH_RE.match(branch):
        return branch
    local = _local_branches(git_dir)
    with contextlib.suppress(OSError):
        reflog = (git_dir / "logs" / "HEAD").read_text("utf-8", "replace")
        for ln in reversed(reflog.splitlines()):
            m = _REFLOG_CHECKOUT_RE.search(ln)
            if m:
                if m.group(1) in local:
                    return m.group(1)
                break
    return next(iter(local)) if len(local) == 1 else ""


def _packed_ref_names(git_dir: Path) -> set[str]:
    """Ref names listed in packed-refs."""
    with contextlib.suppress(OSError):
        text = (git_dir / "packed-refs").read_text("utf-8", "replace")
        return {ln.split(" ", 1)[1] for ln in text.splitlines() if " refs/" in ln}
    return set()


def _restore_head_ref(git_dir: Path) -> bool:
    """Rewrite HEAD's branch ref from its reflog when a cut emptied or dropped it."""
    # IndexError: a torn reflog tail with no space; git_repair and reclone take over.
    with contextlib.suppress(OSError, UnicodeDecodeError, IndexError):
        target = (git_dir / "HEAD").read_bytes().decode("ascii").strip()
        ref = target.removeprefix("ref: ")
        if ref == target or not ref.startswith("refs/heads/"):
            return False
        loose = git_dir / ref
        if loose.is_file():
            if _GIT_SHA_RE.fullmatch(loose.read_text("ascii").strip()):
                return False
        elif ref in _packed_ref_names(git_dir):
            return False
        lines = (git_dir / "logs" / ref).read_text("utf-8", "replace").splitlines()
        sha = lines[-1].split(" ", 2)[1] if lines else ""
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            return False
        loose.parent.mkdir(parents=True, exist_ok=True)
        if not _git_locked_write(git_dir, loose, f"{sha}\n".encode()):
            return False
        logger.warning("restored %s in %s from its reflog (%s)", ref, git_dir, sha[:12])
        return True
    return False


def _head_names_missing_branch(git_dir: Path, text: str) -> bool:
    """True if HEAD names a branch with no ref and no reflog, like a cut `refs/heads/mas`."""
    ref = text.strip().removeprefix("ref: ")
    if not ref.startswith("refs/heads/"):
        return False
    name = ref.removeprefix("refs/heads/")
    return (
        name not in _local_branches(git_dir) and not (git_dir / "logs" / ref).exists()
    )


def _repair_head_file(git_dir: Path, branch: str | None = None) -> bool:
    """Rewrite a missing, garbage or dangling .git/HEAD; True if rewritten."""
    head = git_dir / "HEAD"
    try:
        text = head.read_bytes().decode("ascii")
    except FileNotFoundError:
        text = ""
    except (OSError, UnicodeDecodeError):
        text = "\0"
    parseable = bool(_HEAD_OK_RE.fullmatch(text))
    if parseable and not _head_names_missing_branch(git_dir, text):
        return False
    target = _lost_head_branch(git_dir, branch)
    # A parseable HEAD is only moved to a branch that exists, never to another unborn one.
    if not target or (parseable and target not in _local_branches(git_dir)):
        logger.error("HEAD unreadable in %s and no branch to point it at", git_dir)
        return False
    if not _git_locked_write(git_dir, head, f"ref: refs/heads/{target}\n".encode()):
        return False
    logger.warning("rewrote unreadable HEAD in %s to %s", git_dir, target)
    return True


def repair_git_files(path: Path | None, branch: str | None = None) -> list[str]:
    """Offline fix of packed-refs, HEAD and its branch ref after a power cut; returns fixed names."""
    if path is None:
        return []
    git_dir = path / ".git"
    if not git_dir.is_dir():
        return []
    # Locks are not cleared here: this runs on every status poll, boot sweeps them.
    fixed: list[str] = []
    try:
        if _repair_packed_refs(git_dir):
            fixed.append("packed-refs")
        if _repair_head_file(git_dir, branch):
            fixed.append("HEAD")
        if _restore_head_ref(git_dir):
            fixed.append("ref")
    except OSError as exc:
        logger.warning("repair_git_files: %s: %s", path, exc)
    return fixed


async def _rebuild_unreadable_index(path: Path) -> bool:
    """Rebuild a truncated .git/index from HEAD (worktree untouched); True if rebuilt."""
    ok, out = await _run([GIT, "ls-files"], cwd=path, timeout=30.0)
    # Any other failure (garbage HEAD, not a repo) is not the index's fault.
    if ok or "index" not in out:
        return False
    with contextlib.suppress(FileNotFoundError):
        (path / ".git" / "index").unlink()
    ok, out = await _run_durable([GIT, "reset", "-q"], cwd=path, timeout=60.0)
    if not ok:
        logger.warning("index rebuild failed in %s: %s", path, out)
    return ok


def _kill_proc_group(proc, sig):
    """Kill a process group; suppress errors if already gone."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(os.getpgid(proc.pid), sig)


async def _reap(proc, sig: int, grace: float) -> bool:
    """Signal the group, then drain (wait() hangs on a paused pipe); True if gone."""
    if proc.returncode is None:
        _kill_proc_group(proc, sig)
    if proc.stdin is not None and not proc.stdin.is_closing():
        proc.stdin.close()  # else the cancelled feed's drain logs BrokenPipeError
    try:
        await asyncio.wait_for(proc.communicate(), timeout=grace)
    except TimeoutError:
        return False
    return True


# Bytes/s and seconds, as Moonraker's GIT_ENV_VARS (git_deploy.py), whose TIME key has a stray space.
_GIT_LOW_SPEED_LIMIT = "1000"
_GIT_LOW_SPEED_TIME = "30"
# A full-history refetch is tens of MB on Pi Wi-Fi; the low-speed abort still ends a stall.
_GIT_REFETCH_TIMEOUT_S = 600.0


def _make_clean_env() -> dict[str, str]:
    """Build a minimal env without session bus/XDG vars or unsafe SUDO_ vars."""
    env: dict[str, str] = {}
    for key in (
        "PATH",
        "HOME",
        "USER",
        "TMPDIR",
    ):
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    env["GIT_TERMINAL_PROMPT"] = "0"
    # A link that drops mid-transfer otherwise stalls git until the subprocess cap.
    env["GIT_HTTP_LOW_SPEED_LIMIT"] = _GIT_LOW_SPEED_LIMIT
    env["GIT_HTTP_LOW_SPEED_TIME"] = _GIT_LOW_SPEED_TIME
    # git/apt error parsing matches English text.
    env["LC_ALL"] = "C"
    safe_sudo = {"SUDO_USER", "SUDO_UID", "SUDO_GID"}
    for key, val in os.environ.items():
        if key in safe_sudo:
            env[key] = val
    # Tells hooks they run mid-batch: defer daemon restarts to the sentinel.
    env["BS_UPDATER_SELF_UPDATE"] = "1"
    with contextlib.suppress(OSError):
        env["BS_UPDATER_RESTART_SENTINEL"] = str(restart_sentinel_path())
    return env


async def _log_while_running(cmd: Sequence[str | Path]) -> None:
    """Warn every _UNCAPPED_LOG_S while an uncapped step runs; cancelled when it ends."""
    what = " ".join(str(c) for c in cmd[1:3])  # helper + verb
    started = time.monotonic()
    while True:
        await asyncio.sleep(_UNCAPPED_LOG_S)
        mins = (time.monotonic() - started) / 60
        logger.warning("%s still running after %.0f min", what, mins)


async def _run(
    cmd: Sequence[str | Path],
    *,
    timeout: float | None,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    keep_stderr: bool = False,
    stdin_data: bytes | None = None,
) -> tuple[bool, str]:
    """Run a subprocess -> (success, stdout_or_stderr); timeout SIGTERM/5s/SIGKILL/5s, cancel SIGTERM/2s/SIGKILL/2s then re-raise."""
    proc = await asyncio.create_subprocess_exec(
        *[str(c) for c in cmd],
        cwd=cwd,
        env=env if env is not None else _make_clean_env(),
        stdin=asyncio.subprocess.PIPE if stdin_data is not None else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    watch = asyncio.ensure_future(_log_while_running(cmd)) if timeout is None else None
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(stdin_data), timeout=timeout
        )
        if proc.returncode == 0:
            # keep_stderr: apt prints per-source fetch failures to stderr and still exits 0.
            out = stdout + stderr if keep_stderr else stdout
            return True, out.decode(errors="replace")
        return False, stderr.decode(errors="replace")
    except TimeoutError:
        if not await _reap(proc, signal.SIGTERM, 5.0):
            await _reap(proc, signal.SIGKILL, 5.0)
        return False, f"timed out after {timeout}s"
    except asyncio.CancelledError:
        # SIGKILL skips git's lockfile cleanup and strands .git/index.lock.
        try:
            if not await _reap(proc, signal.SIGTERM, 2.0):
                await _reap(proc, signal.SIGKILL, 2.0)
        finally:
            # A second cancel during the grace wait must not leave the group alive.
            if proc.returncode is None:
                _kill_proc_group(proc, signal.SIGKILL)
        raise
    finally:
        if watch is not None:
            watch.cancel()


def _sync_fs(path: Path) -> None:
    """Flush only the filesystem holding path; os.sync would also stall on print uploads."""
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            if ctypes.CDLL(None, use_errno=True).syncfs(fd) == 0:
                return
        finally:
            os.close(fd)
    except (OSError, AttributeError):
        pass
    os.sync()


async def _run_durable(
    cmd: Sequence[str | Path],
    *,
    timeout: float,
    cwd: Path | None = None,
    sync_path: Path | None = None,
) -> tuple[bool, str]:
    """_run, then flush to disk on success: git writes the worktree without fsync."""
    ok, out = await _run(cmd, cwd=cwd, timeout=timeout)
    if ok:
        await asyncio.to_thread(_sync_fs, sync_path or cwd or Path("/"))
    return ok, out


def _validate_git_ref(ref: str) -> bool:
    """Return True if ref is a valid SHA, origin/ symref, or git tag/branch name."""
    return bool(
        _GIT_SHA_RE.match(ref) or _GIT_SYMREF_RE.match(ref) or _GIT_TAG_RE.match(ref)
    )


def _resolve_component_pip(path: Path | None) -> str:
    """Find the component venv's pip, else system pip."""
    if path is None:
        logger.warning("Path not found, using system pip")
        return PIP
    try:
        resolved_path = path.resolve()
    except (OSError, RuntimeError):
        logger.warning("Could not resolve component path, using system pip")
        return PIP
    possible_paths = [
        path.parent / f".{path.name}-env" / "bin" / "pip",
        path.parent / f"{path.name}-env" / "bin" / "pip",
        path.parent / ".venv" / "bin" / "pip",
        path / ".venv" / "bin" / "pip",
        path / "venv" / "bin" / "pip",
    ]
    for pip_path in possible_paths:
        if not pip_path.exists():
            continue
        try:
            resolved_pip = pip_path.resolve()
            resolved_pip.relative_to(resolved_path.parent)
        except (OSError, ValueError):
            logger.warning(
                "Rejected venv pip at %s (path escape or unresolvable)", pip_path
            )
            continue
        return str(pip_path)
    logger.warning("No venv found for %s, falling back to system pip", path)
    return PIP


async def _list_upgradable_packages() -> tuple[bool, list[str]]:
    """Return (success, package_names) from apt list --upgradable."""
    ok, output = await _run([APT, "list", "--upgradable"], timeout=30.0)
    if not ok:
        return False, []
    pkgs = []
    for line in output.splitlines():
        if "/" not in line or line.startswith("Listing"):
            continue
        pkg_name = line.split("/")[0].strip()
        if not pkg_name:
            continue
        if not _PACKAGE_NAME_RE.match(pkg_name):
            logger.warning("skipping suspiciously-named package: %r", pkg_name)
            continue
        pkgs.append(pkg_name)
    return True, pkgs


def _compile_exclude_patterns(exclude: tuple[str, ...]) -> list[re.Pattern]:
    """Compile apt exclude regexes; log and skip invalid patterns."""
    compiled = []
    for pat in exclude:
        try:
            compiled.append(re.compile(pat))
        except re.error:
            logger.warning("invalid apt_exclude regex %r - skipping", pat)
    return compiled


def _apply_exclude_patterns(pkgs: list[str], exclude: tuple[str, ...]) -> list[str]:
    """Drop packages matching any apt exclude pattern."""
    if not exclude:
        return pkgs
    compiled = _compile_exclude_patterns(exclude)
    return [p for p in pkgs if not any(r.search(p) for r in compiled)]


async def _count_apt_upgradable(exclude: tuple[str, ...] = ()) -> int:
    """Return the count of upgradable packages after excludes, or -1 on failure."""
    ok, pkgs = await _list_upgradable_packages()
    if not ok:
        return -1
    pkgs = _apply_exclude_patterns(pkgs, exclude)
    return len(pkgs)


async def _git_status_preflight(
    name: str, path: Path, skip_fetch: bool
) -> tuple[str, ComponentStatus | None]:
    """Fetch (unless skipped) + read current hash; return (hash, None) or ('', error)."""
    await asyncio.to_thread(repair_git_files, path)
    if not skip_fetch:
        https_ok, url_msg = await _assert_https_remote(path)
        if not https_ok:
            logger.error("Refusing status fetch for %s: %s", name, url_msg)
            return "", ComponentStatus(name=name, error=url_msg)
        result, output = await git_fetch(path, prune_remotes=False)
        if not result:
            logger.error("Failed at git_fetch operation, %s", output)
            return "", ComponentStatus(
                name=name, error=await explain_fetch_error(output)
            )
    current_hash = await git_get_hash(path)
    if current_hash == "":
        logger.error("Failed at git_hash operation")
        return "", ComponentStatus(name=name, error="Failed at git_hash operation")
    return current_hash, None


async def _commits_behind_or_error(
    path: Path,
    name: str,
    branch: str | None,
    version: str | None,
    remote_ref: str,
    current_hash: str,
    current_branch: str,
) -> tuple[int, ComponentStatus | None]:
    """Resolve commits-behind; return (n, None) or (-1, error ComponentStatus)."""
    if version:
        # Off the pin = one pending update, else a new pin is never applied.
        pin = await git_ref_hash(path, f"{version}^{{commit}}")
        return (0 if pin == current_hash else 1), None
    commits_behind = await git_commits_behind(path, remote_ref)
    if commits_behind != -1:
        return commits_behind, None
    if branch and not await git_ref_hash(path, remote_ref):
        return -1, ComponentStatus(
            name=name,
            current_hash=current_hash,
            current_branch=current_branch,
            error=f"branch {remote_ref} not found - fix components.yaml",
        )
    logger.error("Failed at git_commits_behind operation")
    return -1, ComponentStatus(
        name=name, error="Failed at git_commits_behind operation"
    )


async def check_git_status(
    name: str,
    path: Path | None,
    branch: str | None = None,
    version: str | None = None,
    skip_fetch: bool = False,
) -> ComponentStatus:
    """Return a ComponentStatus snapshot for a git-based component."""
    if path is None or not path.exists():
        return ComponentStatus(name=name, error=f"path {path} does not exist")
    current_hash, err = await _git_status_preflight(name, path, skip_fetch)
    if err is not None:
        return err
    current_branch = await git_get_current_branch(path)
    if branch:
        remote_ref = f"origin/{branch}"
    else:
        remote_ref = f"origin/{current_branch}" if current_branch else "origin/HEAD"
    branch_mismatch = bool(branch) and current_branch != branch
    commits_behind, err = await _commits_behind_or_error(
        path, name, branch, version, remote_ref, current_hash, current_branch
    )
    if err is not None:
        return err
    (
        remote_url,
        has_local_changes,
        current_version,
        remote_version,
    ) = await asyncio.gather(
        git_remote_url(path),
        git_is_dirty(path),
        git_describe(path),
        git_describe(path, version or remote_ref),
    )
    if remote_url == "":
        logger.error("Failed at git_remote_url operation")
        return ComponentStatus(
            name=name,
            current_hash=current_hash,
            commits_behind=commits_behind,
            current_version=current_version,
            remote_version=remote_version,
            has_local_changes=has_local_changes,
            error="Failed at git_remote_url operation",
        )
    return ComponentStatus(
        name=name,
        current_hash=current_hash,
        commits_behind=commits_behind,
        remote_url=remote_url,
        has_local_changes=has_local_changes,
        current_version=current_version,
        remote_version=remote_version,
        branch_mismatch=branch_mismatch,
        current_branch=current_branch,
    )


def is_git_repo(path: Path | None) -> bool:
    """True if path exists and has a .git entry (a non-repo dir can never fetch)."""
    return path is not None and (path / ".git").exists()


async def git_is_dirty(path: Path) -> bool:
    """Return True if the repo has uncommitted tracked-file changes."""
    ok, output = await _run(
        [GIT, "status", "--porcelain", "--untracked-files=no"],
        cwd=path,
        timeout=10.0,
    )
    return ok and bool(output.strip())


async def git_untracked_paths(worktree: Path, git_dir: Path) -> list[str] | None:
    """Worktree entries git_dir's index lacks (ignored too, dirs collapsed); None on error."""
    ok, output = await _run(
        [
            GIT,
            f"--git-dir={git_dir}",
            f"--work-tree={worktree}",
            "ls-files",
            "--others",
            "--directory",
            "-z",
        ],
        cwd=worktree,
        timeout=30.0,
    )
    return [p for p in output.split("\0") if p] if ok else None


async def git_prune_extra_remotes(path: Path) -> None:
    """Remove every git remote except origin."""
    ok, output = await _run([GIT, "remote"], cwd=path, timeout=10.0)
    if not ok:
        return
    extras = [r for r in output.splitlines() if r and r != "origin"]
    if not extras:
        return
    for remote in extras:
        ok, err = await _run([GIT, "remote", "remove", remote], cwd=path, timeout=10.0)
        if ok:
            logger.info("pruned extra remote %r from %s", remote, path)
        else:
            logger.warning("failed to remove remote %r from %s: %s", remote, path, err)


_BROKEN_REF_RE = re.compile(r"cannot lock ref '([^']+)'")


def _remove_broken_loose_ref(path: Path, ref: str) -> None:
    """Delete a corrupt loose ref and its reflog when `update-ref -d` cannot."""
    git_dir = path / ".git"
    for p in (git_dir / ref, git_dir / "logs" / ref):
        with contextlib.suppress(OSError):
            p.unlink()


async def _prune_broken_refs(path: Path, output: str) -> bool:
    """Delete corrupt refs named in a failed fetch. Returns True if any were."""
    pruned = False
    for ref in dict.fromkeys(_BROKEN_REF_RE.findall(output)):
        if not ref.startswith("refs/") or ".." in ref or any(c.isspace() for c in ref):
            continue
        ok, _ = await _run([GIT, "update-ref", "-d", ref], cwd=path, timeout=10.0)
        if not ok:
            await asyncio.to_thread(_remove_broken_loose_ref, path, ref)
        logger.warning("git_fetch: pruned broken ref %r in %s", ref, path)
        pruned = True
    return pruned


async def git_fetch(
    path: Path | None, *, prune_remotes: bool = True, refetch: bool = False
) -> tuple[bool, str]:
    """Fetch the repo at path; retry once after a clock heal on a clock-caused TLS failure."""
    return await _retry_after_clock_heal(
        functools.partial(
            _git_fetch_once, path, prune_remotes=prune_remotes, refetch=refetch
        ),
        _GIT_TLS_SIGNATURES,
    )


async def _git_fetch_once(
    path: Path | None, *, prune_remotes: bool = True, refetch: bool = False
) -> tuple[bool, str]:
    """Fetch origin for the repo at path (the only remote updates read)."""
    if path is None:
        return (False, "path does not exist")
    if prune_remotes:
        await git_prune_extra_remotes(path)
    # Not --all: with an extra remote --atomic refuses to run, failing every status fetch.
    cmd = [GIT, "fetch", "--atomic", "--prune", "origin"]
    timeout = 60.0
    if refetch:
        # Re-downloads every object, replacing ones fsck cannot see as corrupt (git 2.36+).
        cmd.insert(2, "--refetch")
        timeout = _GIT_REFETCH_TIMEOUT_S
    ok, out = await _retry_past_stale_locks(_run, cmd, path, timeout)
    if ok or "reference broken" not in out:
        return (ok, out)
    if not await _prune_broken_refs(path, out):
        return (ok, out)
    return await _run(cmd, cwd=path, timeout=timeout)


async def git_pull(path: Path | None) -> tuple[bool, str]:
    """Fast-forward pull for the repo at path."""
    if path is None:
        return (False, "path does not exist")
    return await _run_durable([GIT, "pull", "--ff-only"], cwd=path, timeout=60.0)


_GIT_URL_RE = re.compile(r"^https://[a-zA-Z0-9._~:/?#\[\]@!$&'()*+,;=%-]+$")


_GIT_FILTER_RE = re.compile(r"^(blob:none|blob:limit=\d+[kmg]?|tree:\d+)$")


async def git_clone(
    url: str, path: Path | None, branch: str | None = None, filter_spec: str = ""
) -> tuple[bool, str]:
    """Clone url into path (https-only), optionally at branch and partial filter."""
    if not path:
        return (False, "path error")
    if not _GIT_URL_RE.match(url):
        return (False, f"invalid or non-https clone url: {url!r}")
    if branch is not None and not _GIT_BRANCH_RE.match(branch):
        return (False, f"invalid branch name: {branch!r}")
    if filter_spec and not _GIT_FILTER_RE.match(filter_spec):
        return (False, f"invalid clone filter: {filter_spec!r}")
    cmd = [GIT, "clone"]
    if branch:
        cmd += ["--branch", branch]
    if filter_spec:
        cmd.append(f"--filter={filter_spec}")
    cmd += [url, str(path)]
    return await _run_durable(cmd, timeout=300.0, sync_path=path)


async def git_partial_filter(path: Path | None) -> str:
    """The partial-clone filter the repo was cloned with, read straight from its config."""
    if path is None:
        return ""
    # --file works even when HEAD or the index is too broken for git to open the repo.
    ok, out = await _run(
        [
            GIT,
            "config",
            "--file",
            str(path / ".git" / "config"),
            "--get",
            "remote.origin.partialclonefilter",
        ],
        timeout=10.0,
    )
    return out.strip() if ok else ""


_STASH_LABEL = "updater backup"
_STASH_KEEP = 5


async def git_stash_backup(path: Path | None) -> str:
    """Save tracked local edits as a stash entry before a hard reset; return its sha."""
    if path is None:
        return ""
    try:
        sha = await _stash_backup(path, f"{_STASH_LABEL} {time.strftime('%F %T')}")
        if sha:
            await _prune_stash_backups(path)
        return sha
    except OSError as exc:  # Best effort: a failed backup must never block the update.
        logger.warning("could not back up local edits in %s: %s", path, exc)
        return ""


async def _updater_stash_refs(path: Path) -> list[str] | None:
    """Updater backup stash refs, newest first; None if git cannot list them."""
    ok, out = await _run(
        [GIT, "stash", "list", "--format=%gd %gs"], cwd=path, timeout=30.0
    )
    if not ok:
        return None
    return [
        ref
        for ref, _, subject in (ln.partition(" ") for ln in out.splitlines())
        if subject.startswith(_STASH_LABEL)
    ]


async def git_export_stash_backup(path: Path, dest: Path) -> bool:
    """Write the newest updater backup stash as a patch to dest; raises OSError."""
    refs = await _updater_stash_refs(path)
    if not refs:
        return False
    ok, patch = await _run(
        [GIT, "stash", "show", "-p", refs[0]], cwd=path, timeout=60.0
    )
    if not ok or not patch.strip():
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(patch.rstrip("\n") + "\n")
    logger.warning("saved local-edit backup of %s to %s", path, dest)
    return True


async def _prune_stash_backups(path: Path) -> None:
    """Drop all but the newest _STASH_KEEP updater backups; user stashes are never touched."""
    ours = await _updater_stash_refs(path) or []
    # Highest index first: a drop renumbers every entry above it.
    for ref in reversed(ours[_STASH_KEEP:]):
        ok, err = await _run([GIT, "stash", "drop", "-q", ref], cwd=path, timeout=30.0)
        if not ok:
            logger.warning("could not drop old backup %s in %s: %s", ref, path, err)
            return


async def _stash_backup(path: Path, label: str) -> str:
    """Create and store the stash entry; raises OSError if the tree is unreachable."""
    if not await git_is_dirty(path):
        return ""
    ident = [
        "-c",
        "user.name=BlocksScreen-updater",
        "-c",
        "user.email=updater@localhost",
    ]
    ok, sha = await _run([GIT, *ident, "stash", "create"], cwd=path, timeout=60.0)
    sha = sha.strip()
    if not ok or not _GIT_SHA_RE.match(sha):
        logger.warning("could not back up local edits in %s: %s", path, sha)
        return ""
    ok, out = await _run(
        [GIT, *ident, "stash", "store", "-m", label, sha], cwd=path, timeout=30.0
    )
    if not ok:
        logger.warning("could not store local-edit backup in %s: %s", path, out)
        return ""
    logger.warning("backed up local edits in %s as stash %s", path, sha[:12])
    return sha


async def git_remote_reachable(url: str, timeout: float = 15.0) -> bool:
    """True if the https remote answers ls-remote in time (cheap offline probe)."""
    if not _GIT_URL_RE.match(url):
        return False
    ok, _ = await _run([GIT, "ls-remote", url, "HEAD"], timeout=timeout)
    return ok


async def git_reset_to_hash(path: Path | None, prev_hash: str = "") -> tuple[bool, str]:
    """Hard-reset repo at path directly to prev_hash (no fetch)."""
    if not path:
        return (False, "path error")
    if prev_hash == "":
        return (False, "prev_hash does not exist")
    if not _validate_git_ref(prev_hash):
        return (False, f"invalid git ref: {prev_hash!r}")
    reset = [GIT, "reset", "--hard", prev_hash]
    return await _retry_past_stale_locks(_run_durable, reset, path, 60.0)


# Written by scripts/bs-clock-sync.sh as "<wall s> <boot s>".
CLOCK_VERIFIED_MARKER = Path("/run/blocksscreen-clock-verified")
CLOCK_SYNC_UNIT = "BlocksScreen-clock.service"
# Kill switch for both the timer and the updater heal.
CLOCK_HEAL_DISABLED = Path("/etc/blocksscreen-clock.disabled")
# Concurrent fetches share one run; a failed run is retried after this window.
_CLOCK_HEAL_LOCK = asyncio.Lock()
_CLOCK_HEAL_RETRY_S = 60.0
# Longer than the unit's TimeoutStartSec, so systemd ends a hung run first.
CLOCK_HEAL_WAIT_S = 95.0
_clock_heal = {"last": float("-inf"), "healed": 0}
# gnutls (Debian git) reports a bad certificate date as a generic verify failure.
_GIT_TLS_SIGNATURES = ("certificate verification failed", "ssl certificate problem")
_APT_CLOCK_SIGNATURES = ("is expired", "is not valid yet")
_APT_CORRUPT_LISTS = (
    "problem with mergelist",
    "unable to parse package file",
    "package cache file is corrupted",
    "could not be parsed or opened",
)
# Failures scoped to one source; apt still refreshed the rest.
_APT_SOURCE_ERRORS = (
    "is not signed",
    "no_pubkey",
    "expkeysig",
    "does not have a release file",
)
_APT_LOCK_BUSY = (
    "could not get lock",
    "unable to lock directory",
    "unable to acquire the dpkg frontend lock",
    "unable to lock the administration directory",
    "was locked by another process",
)
_APT_LOCK_RETRIES = 3
_APT_LOCK_WAIT_S = 20.0
_APT_BYSRC = ("-o", "APT::Get::Upgrade-By-Source-Package=false")
_APT_INST_RE = re.compile(r"^Inst (\S+)", re.MULTILINE)
# Matches MIN_STEP_S in bs-clock-sync.sh (test_step_threshold_matches_marker_jump).
_CLOCK_MARKER_JUMP_S = 120


def clock_verified() -> bool:
    """Return True while the marker exists and no clock jump has voided it."""
    try:
        wall, boot = (int(v) for v in CLOCK_VERIFIED_MARKER.read_text().split())
    except (OSError, ValueError):
        return False
    since_boot = time.clock_gettime(time.CLOCK_BOOTTIME) - boot
    return abs((time.time() - wall) - since_boot) < _CLOCK_MARKER_JUMP_S


async def ntp_synchronized() -> bool:
    """Return the kernel NTP sync flag; unknown counts as synced."""
    try:
        ok, out = await _run(
            ["timedatectl", "show", "-p", "NTPSynchronized", "--value"], timeout=5.0
        )
    except OSError:
        return True
    return not ok or out.strip() != "no"


async def clock_trusted() -> bool:
    """Return True once the heal verified the clock or NTP synced it."""
    return clock_verified() or await ntp_synchronized()


async def heal_clock() -> bool:
    """Run the clock-sync unit now; return True once the clock is verified."""
    async with _CLOCK_HEAL_LOCK:
        if clock_verified():
            return True
        if CLOCK_HEAL_DISABLED.exists():
            return False
        if time.monotonic() - _clock_heal["last"] < _CLOCK_HEAL_RETRY_S:
            return False
        ok, err = await _run(
            [SUDO, SYSTEMCTL, "start", CLOCK_SYNC_UNIT], timeout=CLOCK_HEAL_WAIT_S
        )
        # Stamped after the run so a slow run cannot re-trigger the heal per repo.
        _clock_heal["last"] = time.monotonic()
        if not ok:
            logger.warning("clock sync via %s failed: %s", CLOCK_SYNC_UNIT, err.strip())
        trusted = await clock_trusted()
        logger.info(
            "clock sync ran: clock %s", "trusted" if trusted else "still unverified"
        )
        if trusted:
            _clock_heal["healed"] += 1
        return trusted


async def _retry_after_clock_heal(
    op: Callable[[], Awaitable[tuple[bool, str]]], signatures: tuple[str, ...]
) -> tuple[bool, str]:
    """Run op; retry once if a clock heal fixed its date failure."""
    healed = _clock_heal["healed"]
    ok, out = await op()
    if ok or not any(k in out.lower() for k in signatures):
        return (ok, out)
    # A concurrent heal already verified the clock, so explain_fetch_error sees no fault.
    if _clock_heal["healed"] != healed:
        return await op()
    if (await explain_fetch_error(out, signatures)).startswith(CLOCK_UNSYNCED):
        if await heal_clock():
            return await op()
    return (ok, out)


async def explain_fetch_error(
    output: str, signatures: tuple[str, ...] = _GIT_TLS_SIGNATURES
) -> str:
    """Prefix a date-related fetch failure with CLOCK_UNSYNCED while the clock is unverified."""
    low = output.lower()
    if (
        any(k in low for k in signatures)
        and not clock_verified()
        and not await ntp_synchronized()
    ):
        return f"{CLOCK_UNSYNCED}: {output}"
    return output


# Narrow corruption signatures: "not a git repository" etc. must not match.
_GIT_CORRUPT_SIGNATURES = (
    "corrupt",
    "is empty",
    "cannot read",
    "invalid index-pack",
    "missing blob",
    "missing tree",
    "missing commit",
    "unable to unpack",
    "inflate: data stream error",
    "checksum mismatch",
)

# Transport failures (offline, DNS, timeout, HTTP/TLS refusals): no update fixes these.
_GIT_NETWORK_SIGNATURES = (
    "could not resolve host",
    "unable to access",
    "failed to connect",
    "connection timed out",
    "connection refused",
    "network is unreachable",
    "temporary failure in name resolution",
    "could not read from remote repository",
    "timed out after",
    "operation too slow",
)


def git_is_network_error(output: str) -> bool:
    """True if git output reads as a transient network failure, not a repo fault."""
    low = output.lower()
    return any(k in low for k in _GIT_NETWORK_SIGNATURES)


# Quarantine dir inside .git/objects so it never appears as untracked.
_QUARANTINE_DIRNAME = "objects-corrupt"
_GIT_OBJ_PATH_RE = re.compile(r"objects/([0-9a-f]{2})/([0-9a-f]{38})")
_GIT_OBJ_SHA_RE = re.compile(r"\b([0-9a-f]{40})\b")
_GIT_PACK_RE = re.compile(r"(pack-[0-9a-f]{40,64})\.(?:pack|idx)")


async def git_has_corruption(path: Path | None, hint: str = "") -> bool:
    """True if `hint` or git fsck shows object corruption."""
    if path is None:
        return False
    if any(k in hint for k in _GIT_CORRUPT_SIGNATURES):
        return True
    ok, out = await _run(
        [GIT, "fsck", "--connectivity-only", "--no-progress"], cwd=path, timeout=60.0
    )
    if ok:
        return False
    return any(k in out for k in _GIT_CORRUPT_SIGNATURES)


def _prune_empty_loose_objects(objects: Path) -> int:
    """Delete 0-byte loose objects (the classic power-loss signature). Returns count."""
    removed = 0
    for sub in objects.iterdir():
        if len(sub.name) != 2 or not sub.is_dir():
            continue
        for obj in sub.iterdir():
            try:
                if obj.is_file() and obj.stat().st_size == 0:
                    obj.unlink()
                    removed += 1
            except OSError:
                continue
    return removed


async def _quarantine_corrupt_objects(path: Path, hint: str = "") -> int:
    """Move loose objects that `git fsck --full` or the failing op's error flags as corrupt."""
    ok, out = await _run(
        [GIT, "fsck", "--full", "--no-dangling", "--no-progress"],
        cwd=path,
        timeout=120.0,
    )
    if ok and not hint:
        return 0
    # fsck can pass on a corrupt blob the failing checkout already named.
    out = f"{hint}\n{out}" if hint else out
    objects = path / ".git" / "objects"
    quarantine = objects / _QUARANTINE_DIRNAME
    candidates: set[Path] = set()
    for line in out.splitlines():
        m = _GIT_OBJ_PATH_RE.search(line)
        if m:
            candidates.add(objects / m.group(1) / m.group(2))
            continue
        if any(k in line for k in ("corrupt", "unable to unpack", "missing", "empty")):
            sha = _GIT_OBJ_SHA_RE.search(line)
            if sha:
                s = sha.group(1)
                candidates.add(objects / s[:2] / s[2:])
    moved = 0
    for obj in candidates:
        if not obj.is_file():
            continue
        try:
            dest = quarantine / obj.parent.name
            dest.mkdir(parents=True, exist_ok=True)
            obj.replace(dest / obj.name)
            moved += 1
        except OSError as exc:
            logger.warning("git_repair: could not quarantine %s: %s", obj, exc)
    logger.warning("git_repair: quarantined %d corrupt object(s) from %s", moved, path)
    return moved


def _clear_quarantined_packs(path: Path) -> None:
    """Delete packs and the stash reflog set aside by a previous repair."""
    quarantine = path / ".git" / "objects" / _QUARANTINE_DIRNAME
    shutil.rmtree(quarantine / "pack", ignore_errors=True)
    with contextlib.suppress(OSError):
        (quarantine / "stash.reflog").unlink(missing_ok=True)


def _corrupt_pack_names(text: str) -> set[str]:
    """Pack names that a corruption error mentions."""
    return {
        m.group(1)
        for line in text.splitlines()
        if any(k in line for k in _GIT_CORRUPT_SIGNATURES)
        for m in _GIT_PACK_RE.finditer(line)
    }


def _quarantine_corrupt_packs(path: Path, text: str) -> list[Path]:
    """Move every pack a corruption error names out of objects/pack; returns the moved files."""
    names = _corrupt_pack_names(text)
    pack_dir = path / ".git" / "objects" / "pack"
    dest = path / ".git" / "objects" / _QUARANTINE_DIRNAME / "pack"
    moved: list[Path] = []
    for name in sorted(names):
        for f in pack_dir.glob(f"{name}.*"):
            try:
                dest.mkdir(parents=True, exist_ok=True)
                f.replace(dest / f.name)
                moved.append(dest / f.name)
            except OSError as exc:
                logger.warning("git_repair: could not quarantine %s: %s", f, exc)
    if moved:
        logger.warning(
            "git_repair: quarantined pack(s) %s from %s",
            sorted({f.stem for f in moved}),
            path,
        )
    return moved


async def _commit_readable(path: Path, sha: str) -> bool:
    """True if sha names a commit git can read."""
    ok, _ = await _run(
        [GIT, "cat-file", "-e", f"{sha}^{{commit}}"], cwd=path, timeout=10.0
    )
    return ok


def _stash_reflog_shas(path: Path) -> list[str]:
    """Stash commit of each refs/stash reflog line, oldest first."""
    reflog = path / ".git" / "logs" / "refs" / "stash"
    try:
        lines = reflog.read_text(errors="replace").splitlines()
    except OSError:
        return []
    fields = (line.partition("\t")[0].split() for line in lines)
    return [f[1] for f in fields if len(f) >= 2]


async def _rev_list_objects(path: Path, *revs: str) -> set[str] | None:
    """Objects of the given commits and their trees, without walking history."""
    ok, out = await _run(
        [GIT, "rev-list", "--objects", "--no-walk", *revs], cwd=path, timeout=60.0
    )
    return (
        {line.split()[0] for line in out.splitlines() if line.strip()} if ok else None
    )


async def _stash_own_objects(path: Path, sha: str) -> set[str] | None:
    """Objects a stash entry holds beyond its base commit, which a refetch restores."""
    ok, body = await _run([GIT, "cat-file", "commit", sha], cwd=path, timeout=10.0)
    if not ok:
        return None
    header = body.partition("\n\n")[0].splitlines()
    parents = [line.split()[1] for line in header if line.startswith("parent ")]
    own = await _rev_list_objects(path, sha, *parents[1:])
    if own is None or not parents:
        return own
    return own - (await _rev_list_objects(path, parents[0]) or set())


async def _pack_objects(path: Path, objects: set[str]) -> bool:
    """Write objects into a new pack, re-reading each instead of copying packed bytes."""
    ok, out = await _run(
        [
            GIT,
            "pack-objects",
            "-q",
            "--no-reuse-object",
            path / ".git" / "objects" / "pack" / "pack",
        ],
        cwd=path,
        timeout=300.0,
        stdin_data="".join(f"{o}\n" for o in sorted(objects)).encode(),
    )
    if not ok:
        logger.warning("git_repair: could not copy stash objects: %s", out.strip())
    return ok


async def _rescue_stash_objects(path: Path) -> None:
    """Copy readable stash entries into a new pack before their pack is moved aside."""
    shas = _stash_reflog_shas(path)
    sets = [s for s in [await _stash_own_objects(path, sha) for sha in shas] if s]
    if not sets:
        return
    if await _pack_objects(path, set().union(*sets)):
        kept = len(sets)
    else:
        # One unreadable object fails the whole pack, so retry entry by entry.
        kept = sum([await _pack_objects(path, objs) for objs in sets])
    logger.warning("git_repair: copied %d of %d stash entries", kept, len(shas))


async def _prune_unreadable_stash(path: Path) -> str:
    """Drop stash entries git can no longer read; returns the old tip if any were dropped."""
    shas = _stash_reflog_shas(path)
    newest_first = list(reversed(shas))
    bad = [
        i for i, sha in enumerate(newest_first) if not await _commit_readable(path, sha)
    ]
    if not bad:
        return ""
    saved = path / ".git" / "objects" / _QUARANTINE_DIRNAME / "stash.reflog"
    with contextlib.suppress(OSError):
        saved.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path / ".git" / "logs" / "refs" / "stash", saved)
    # Oldest first keeps the lower stash@{n} indexes valid.
    for i in reversed(bad):
        await _run(
            [
                GIT,
                "reflog",
                "delete",
                "--updateref",
                "--rewrite",
                f"refs/stash@{{{i}}}",
            ],
            cwd=path,
            timeout=10.0,
        )
    if len(bad) == len(shas):
        # reflog delete --updateref leaves the ref dangling once no entry survives.
        await _run([GIT, "update-ref", "-d", "refs/stash"], cwd=path, timeout=10.0)
    logger.warning(
        "git_repair: dropped %d of %d unreadable stash entries", len(bad), len(shas)
    )
    return newest_first[0]


def _restore_quarantined_packs(path: Path, moved: list[Path], stash: str) -> None:
    """Put quarantined packs and the stash ref back when no good copy could be fetched."""
    git_dir = path / ".git"
    for f in moved:
        with contextlib.suppress(OSError):
            f.replace(git_dir / "objects" / "pack" / f.name)
    if not stash:
        return
    with contextlib.suppress(OSError):
        (git_dir / "refs").mkdir(exist_ok=True)
        (git_dir / "refs" / "stash").write_text(stash + "\n")
        saved = git_dir / "objects" / _QUARANTINE_DIRNAME / "stash.reflog"
        (git_dir / "logs" / "refs").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(saved, git_dir / "logs" / "refs" / "stash")
    logger.warning("git_repair: fetch failed, restored quarantined packs in %s", path)


async def _git_repair_cleanup_fetch(path: Path) -> tuple[bool, str, int]:
    """Prune empty loose objects, then fetch."""
    objects = path / ".git" / "objects"
    if not objects.is_dir():
        return (False, "no .git/objects directory", 0)
    removed = _prune_empty_loose_objects(objects)
    logger.warning("git_repair: removed %d empty object(s) from %s", removed, path)
    ok, out = await git_fetch(path, prune_remotes=False)
    if not ok:
        return (False, f"fetch after cleanup failed: {out}", removed)
    return (True, "", removed)


def _room_for_refetch(path: Path) -> bool:
    """True if the disk keeps MIN_FREE_MB through a refetch and its repack."""
    packs = 0
    objects = path / ".git" / "objects"
    with contextlib.suppress(OSError):
        # Quarantined packs count too: the refetch downloads what they held.
        packs = sum(
            f.stat().st_size
            for d in (objects / "pack", objects / _QUARANTINE_DIRNAME / "pack")
            for f in d.glob("*.pack")
        )
    # --refetch auto-repacks, which briefly holds a third copy of the packs.
    need_mb = MIN_FREE_MB + 2 * packs / 1_048_576
    free_mb = free_disk_mb(path)
    if free_mb >= need_mb:
        return True
    logger.warning(
        "refetch of %s skipped: %.0f MB free, %.0f MB needed", path, free_mb, need_mb
    )
    return False


async def _git_repair_after_quarantine(
    path: Path, branch: str | None, removed: int, hint: str = ""
) -> tuple[bool, str]:
    """Quarantine corrupt objects, re-fetch, re-verify HEAD when object cleanup wasn't enough."""
    # Git reads a corrupt pack before any refetched copy, so even --refetch fails (git t5303).
    await asyncio.to_thread(_clear_quarantined_packs, path)
    if _corrupt_pack_names(hint):
        await _rescue_stash_objects(path)
    packs = await asyncio.to_thread(_quarantine_corrupt_packs, path, hint)
    stash = await _prune_unreadable_stash(path) if packs else ""
    quarantined = await _quarantine_corrupt_objects(path, hint)
    # A bad packed object needs no quarantine: git skips it once refetch adds a good copy.
    if quarantined == 0 and not hint:
        return (False, "still corrupt after fetch (no quarantinable objects found)")
    if not await asyncio.to_thread(_room_for_refetch, path):
        await asyncio.to_thread(_restore_quarantined_packs, path, packs, stash)
        return (False, f"{DISK_FULL}: no room to re-download the history")
    ok, out = await git_fetch(path, prune_remotes=False, refetch=True)
    if not ok:
        await asyncio.to_thread(_restore_quarantined_packs, path, packs, stash)
        return (False, f"fetch after quarantine failed: {out}")
    if await git_has_corruption(path):
        return (False, "still corrupt after quarantine + fetch")
    if not await _repair_corrupt_head(path, branch):
        return (False, "repaired objects but HEAD still unreadable")
    await asyncio.to_thread(_clear_quarantined_packs, path)
    return (
        True,
        f"repaired ({removed} empty + {quarantined} corrupt object(s)"
        f" + {len({f.stem for f in packs})} pack(s) removed)",
    )


async def git_repair(
    path: Path, branch: str | None = None, hint: str = ""
) -> tuple[bool, str]:
    """Fix metadata, prune 0-byte objects, re-fetch, re-verify; hint is the failing op's error."""
    await asyncio.to_thread(_clear_named_git_locks, path, hint)
    await asyncio.to_thread(repair_git_files, path, branch)
    await _rebuild_unreadable_index(path)
    ok, msg, removed = await _git_repair_cleanup_fetch(path)
    if not ok:
        # A corrupt pack fails the fetch itself; only quarantine gets past it.
        if git_is_network_error(msg) or not any(
            k in msg for k in _GIT_CORRUPT_SIGNATURES
        ):
            return (False, msg)
        hint = f"{hint}\n{msg}" if hint else msg
    hinted = any(k in hint for k in _GIT_CORRUPT_SIGNATURES)
    if not hinted and not await git_has_corruption(path):
        if not await _repair_corrupt_head(path, branch):
            return (False, "repaired objects but HEAD still unreadable")
        return (True, f"repaired ({removed} empty objects removed)")
    return await _git_repair_after_quarantine(path, branch, removed, hint)


async def git_get_hash(path: Path | None) -> str:
    """Return the current HEAD commit hash, or empty string on failure."""
    if path is None:
        return ""
    ok, output = await _run([GIT, "rev-parse", "HEAD"], cwd=path, timeout=10.0)
    return output.strip() if ok else ""


async def _is_head_readable(path: Path) -> bool:
    """Return True if HEAD is readable and points to a valid commit."""
    ok, _out = await _run([GIT, "rev-parse", "HEAD"], cwd=path, timeout=10.0)
    return ok


async def _repair_corrupt_head(path: Path, branch: str | None = None) -> bool:
    """Try to repair a corrupt HEAD by rewriting it to a valid symbolic ref."""
    if await _is_head_readable(path):
        return True
    # Garbage HEAD makes git refuse the repo, so symbolic-ref below cannot run.
    fixed = await asyncio.to_thread(repair_git_files, path, branch)
    if fixed and await _is_head_readable(path):
        return True
    branch = branch or await git_default_branch(path)
    ok, _msg = await _run(
        [GIT, "symbolic-ref", "HEAD", f"refs/heads/{branch}"],
        cwd=path,
        timeout=10.0,
    )
    if ok:
        logger.warning("repair_corrupt_head: rewrote HEAD for %s", path)
        return True
    logger.warning("repair_corrupt_head: failed to rewrite HEAD for %s", path)
    return False


async def git_ref_hash(path: Path | None, ref: str) -> str:
    """Resolve an arbitrary ref (e.g. origin/main) to its commit hash, or empty."""
    if path is None:
        return ""
    ok, output = await _run([GIT, "rev-parse", ref], cwd=path, timeout=10.0)
    return output.strip() if ok else ""


async def git_tree_has_path(path: Path | None, ref: str, repo_path: str) -> bool:
    """True if repo_path exists in the tree at ref (git cat-file -e ref:path)."""
    if path is None:
        return False
    ok, _ = await _run(
        [GIT, "cat-file", "-e", f"{ref}:{repo_path}"], cwd=path, timeout=10.0
    )
    return ok


async def git_commit_exists(path: Path | None, ref: str) -> bool:
    """True if ref resolves to a commit present in the local object store."""
    if path is None or not _validate_git_ref(ref):
        return False
    try:
        ok, _ = await _run(
            [GIT, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"],
            cwd=path,
            timeout=10.0,
        )
    except OSError:  # tree dir gone: nothing to land on
        return False
    return ok


async def git_is_ancestor(path: Path | None, ancestor: str, descendant: str) -> bool:
    """True only on merge-base exit 0; 'no', errors, timeouts and shallow gaps fail closed."""
    if path is None or not (
        _GIT_SHA_RE.match(ancestor) and _GIT_SHA_RE.match(descendant)
    ):
        return False
    try:
        ok, _ = await _run(
            [GIT, "merge-base", "--is-ancestor", ancestor, descendant],
            cwd=path,
            timeout=15.0,
        )
    except OSError:
        return False
    return ok


async def git_show_file(path: Path | None, ref: str, repo_path: str) -> str:
    """Return repo_path's content at ref (git show ref:path), or empty on any error."""
    if path is None or not _GIT_SHA_RE.match(ref):
        return ""
    ok, output = await _run([GIT, "show", f"{ref}:{repo_path}"], cwd=path, timeout=10.0)
    return output if ok else ""


async def git_commits_behind(path: Path, remote_ref: str = "origin/HEAD") -> int:
    """Return how many commits the local branch is behind remote_ref."""
    ok, output = await _run(
        [GIT, "rev-list", f"HEAD..{remote_ref}", "--count"],
        cwd=path,
        timeout=10.0,
    )
    if ok:
        try:
            return int(output.strip())
        except ValueError:
            return -1
    return -1


async def git_remote_url(path: Path) -> str:
    """Return the fetch URL for the origin remote, or empty string on failure."""
    ok, output = await _run(
        [GIT, "remote", "get-url", "origin"], cwd=path, timeout=10.0
    )
    return output.strip() if ok else ""


async def git_config_origin_url(path: Path) -> str:
    """Origin URL from the repo's own .git/config; unlike get-url it never reads a parent repo."""
    ok, output = await _run(
        [GIT, "config", "--file", str(path / ".git" / "config"), "remote.origin.url"],
        cwd=path,
        timeout=10.0,
    )
    return output.strip() if ok else ""


async def _assert_https_remote(path: Path | None) -> tuple[bool, str]:
    """Reject non-https origin remotes to guard against supply-chain attacks."""
    if path is None:
        return False, "path does not exist"
    url = await git_remote_url(path)
    if not url:
        return False, "could not read origin remote URL"
    if not url.startswith("https://"):
        return False, f"origin remote uses non-https URL {url!r}"
    return True, url


async def git_get_current_branch(path: Path) -> str:
    """Return the repo's current branch name, or empty string on failure."""
    ok, output = await _run(
        [GIT, "rev-parse", "--abbrev-ref", "HEAD"], cwd=path, timeout=10.0
    )
    return output.strip() if ok else ""


async def git_default_branch(path: Path | None) -> str:
    """Best-effort default branch: HEAD's symref, else origin/HEAD's target, else master."""
    if path is None:
        return "master"
    ok, out = await _run(
        [GIT, "symbolic-ref", "--short", "HEAD"], cwd=path, timeout=10.0
    )
    if ok and out.strip():
        return out.strip()
    ok, out = await _run(
        [GIT, "rev-parse", "--abbrev-ref", "origin/HEAD"], cwd=path, timeout=10.0
    )
    if ok and out.strip().startswith("origin/"):
        return out.strip().removeprefix("origin/")
    return "master"


async def git_describe(path: Path, ref: str | None = None) -> str:
    """Return `tag-N-gHASH` (or a bare hash without tags) for ref or HEAD; empty on error."""
    cmd = [GIT, "describe", "--tags", "--always"]
    if ref:
        cmd.append(ref)
    ok, output = await _run(cmd, cwd=path, timeout=10.0)
    return output.strip() if ok else ""


async def git_checkout(
    path: Path | None, branch: str, *, force: bool = False
) -> tuple[bool, str]:
    """Check out branch (force overwrites untracked collisions); validates the name."""
    if path is None:
        return (False, "path not found")

    if branch == "":
        return (False, "branch name is empty")

    if not _GIT_BRANCH_RE.match(branch):
        return (False, f"branch {branch} has an invalid name")
    current_branch = await git_get_current_branch(path)
    if current_branch == branch:
        return (True, "already on branch")

    cmd = [GIT, "checkout", "-f", branch] if force else [GIT, "checkout", branch]
    # A timeout SIGTERM half-writes the tree: be generous on slow SD.
    return await _retry_past_stale_locks(_run_durable, cmd, path, 60.0)


def _read_apt_cache(
    path: Path, cache_ttl_seconds: int, exclude_key: str
) -> ComponentStatus | None:
    """Return a cached apt ComponentStatus if fresh + owner-safe, else None."""
    try:
        if path.exists():
            stat = path.stat()
            if stat.st_mode & 0o077:
                raise ValueError("cache has excessive permissions")
            if stat.st_uid != os.getuid():
                raise ValueError("cache not owned by current user")
            with open(path) as f:
                parsed_json = json.load(f)
            age = time.time() - parsed_json.get("cached_ts", 0)
            if (
                age >= 0
                and age < cache_ttl_seconds
                and parsed_json.get("exclude_key") == exclude_key
            ):
                packages_upgradable = parsed_json.get("packages_upgradable", -1)
                return ComponentStatus(
                    name="system", kind="apt", packages_upgradable=packages_upgradable
                )
    except (OSError, json.JSONDecodeError, ValueError) as e:
        logger.warning("apt cache miss %s", e)
    return None


def _write_apt_cache(path: Path, packages_upgradable: int, exclude_key: str) -> None:
    """Atomically persist the apt upgradable count + exclude key to the cache file."""
    tmp_path = None
    try:
        path.parent.mkdir(parents=True, mode=0o0700, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            dir=path.parent,
            delete=False,
            prefix=".apt_cache_",
            suffix=".tmp",
        ) as f:
            json.dump(
                {
                    "packages_upgradable": packages_upgradable,
                    "exclude_key": exclude_key,
                    "cached_ts": time.time(),
                },
                f,
            )
            tmp_path = Path(f.name)
        tmp_path.chmod(0o600)
        tmp_path.replace(path)
    except (OSError, json.JSONDecodeError, ValueError) as e:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        logger.error("writing cache apt data: %s", e)


async def check_apt_status(
    cache_ttl_seconds: int = 86_400, exclude: tuple[str, ...] = ()
) -> ComponentStatus:
    """Return cached apt ComponentStatus, refreshing via apt-get past the TTL."""
    path = Path.home() / ".cache" / "blockscreen" / "apt_status_cache.json"
    exclude_key = "|".join(sorted(exclude))
    cached = _read_apt_cache(path, cache_ttl_seconds, exclude_key)
    if cached is not None:
        return cached

    packages_upgradable = await _count_apt_upgradable(exclude=exclude)
    if packages_upgradable >= 0:
        _write_apt_cache(path, packages_upgradable, exclude_key)

    if packages_upgradable < 0:
        return ComponentStatus(
            name="system",
            kind="apt",
            packages_upgradable=-1,
            error="apt status check failed",
        )
    return ComponentStatus(
        name="system", kind="apt", packages_upgradable=packages_upgradable
    )


# Pi OS ships no update-notifier hook, so nothing creates /run/reboot-required for us.
_REBOOT_REQUIRED_FLAG = Path("/run/reboot-required")
_DPKG_LOGS = (Path("/var/log/dpkg.log"), Path("/var/log/dpkg.log.1"))
# Loaded once at boot: a new version only takes effect after a reboot.
_REBOOT_PACKAGES = frozenset({"raspi-firmware", "libc6", "systemd", "dbus"})
_REBOOT_PACKAGE_PREFIX = "linux-image-"


def _boot_wall_time() -> float:
    """Wall-clock boot time (btime in /proc/stat)."""
    for line in Path("/proc/stat").read_text(encoding="ascii").splitlines():
        if line.startswith("btime "):
            return float(line.split()[1])
    raise ValueError("no btime in /proc/stat")


def _dpkg_line_needs_reboot(line: str, boot: float) -> bool:
    """True for an install/upgrade action of a boot-loaded package after boot."""
    # "<date> <time> install|upgrade <pkg>:<arch> <old> <new>"; status lines also fire on triggers.
    fields = line.split()
    if len(fields) < 6 or fields[2] not in ("install", "upgrade"):
        return False
    if fields[4] == fields[5]:
        return False
    pkg = fields[3].partition(":")[0]
    if pkg not in _REBOOT_PACKAGES and not pkg.startswith(_REBOOT_PACKAGE_PREFIX):
        return False
    try:
        stamp = time.mktime(
            time.strptime(f"{fields[0]} {fields[1]}", "%Y-%m-%d %H:%M:%S")
        )
    except (ValueError, OverflowError):
        return False
    return stamp > boot


def reboot_required() -> bool:
    """True when a kernel, firmware, libc, systemd or dbus upgrade waits for a reboot."""
    if _REBOOT_REQUIRED_FLAG.exists():
        return True
    try:
        boot = _boot_wall_time()
    except (OSError, ValueError, IndexError):
        return False
    for log in _DPKG_LOGS:
        try:
            if log.stat().st_mtime < boot:
                continue
            text = log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if any(_dpkg_line_needs_reboot(line, boot) for line in text.splitlines()):
            return True
    return False


def _apt_env() -> dict[str, str]:
    """Return the apt env: noninteractive, no needrestart prompt (it hangs upgrades)."""
    env = _make_clean_env()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    env["NEEDRESTART_MODE"] = "a"
    return env


def _apt_cmd(verb: str, pkgs: Sequence[str] = ()) -> list[str]:
    """Build the sudo apt argv via the root-owned wrapper."""
    return [SUDO, str(APT_HELPER), verb, *pkgs]


# Re-downloadable caches only; pip/uv sit under the daemon user's home.
_RECLAIM_DIRS = (Path.home() / ".cache" / "pip", Path.home() / ".cache" / "uv")


def free_disk_mb(path: Path | None = None) -> float:
    """Free MiB on the filesystem holding path (default: home)."""
    return shutil.disk_usage(path or Path.home()).free / 1_048_576


def free_disk_inodes(path: Path | None = None) -> float:
    """Free inodes on path's filesystem; inf where it has no fixed inode table (btrfs)."""
    st = os.statvfs(path or Path.home())
    return float("inf") if st.f_files == 0 else float(st.f_favail)


async def reclaim_disk(path: Path | None = None) -> float:
    """Drop pip/uv caches and apt's package archive; returns MiB free on path after."""
    before = await asyncio.to_thread(free_disk_mb, path)
    for d in _RECLAIM_DIRS:
        await asyncio.to_thread(shutil.rmtree, d, True)
    ok, out = await _run(_apt_cmd("clean"), timeout=60.0, env=_apt_env())
    if not ok:
        logger.warning("reclaim: apt clean failed: %s", out.strip()[:200])
    after = await asyncio.to_thread(free_disk_mb, path)
    # uv hard-links its cache into venvs, so freed space can be well below cache size.
    logger.info("reclaim: freed %.0f MB, %.0f MB free", after - before, after)
    return after


def purge_pycache(root: Path) -> int:
    """Delete every __pycache__ under root; a full disk leaves truncated .pyc CPython never rewrites."""
    dirs = [d for d in root.rglob("__pycache__") if d.is_dir()]
    for d in dirs:
        shutil.rmtree(d, ignore_errors=True)
    return len(dirs)


async def _dpkg_installed() -> set[str] | None:
    """Installed package names as dpkg prints them; None when dpkg-query fails."""
    ok, out = await _run(
        [DPKG_QUERY, "-W", "-f=${db:Status-Status} ${binary:Package}\n"], timeout=30.0
    )
    if not ok:
        logger.warning("dpkg-query failed: %s", out.strip()[:200])
        return None
    rows = (line.split() for line in out.splitlines())
    return {r[1] for r in rows if len(r) == 2 and r[0] == "installed"}


async def _apt_snapshot_packages() -> tuple[bool, Path | None]:
    """Save the installed package names to a temp file (no sudo)."""
    snapshot_path = (
        Path.home() / ".cache" / "blockscreen" / "apt_pre_upgrade_snapshot.txt"
    )
    tmp: Path | None = None
    try:
        snapshot_path.parent.mkdir(parents=True, mode=0o0700, exist_ok=True)
        installed = await _dpkg_installed()
        if installed is None:
            return False, None
        with tempfile.NamedTemporaryFile(
            mode="w",
            dir=snapshot_path.parent,
            delete=False,
            prefix=".apt_snapshot_",
        ) as f:
            f.write("".join(f"{p}\n" for p in sorted(installed)))
            tmp = Path(f.name)
        tmp.chmod(0o600)
        tmp.replace(snapshot_path)
        logger.info("apt snapshot saved to %s", snapshot_path)
        return True, snapshot_path
    except (OSError, ValueError) as e:
        logger.error("apt snapshot error: %s", e)
        if tmp is not None:
            with contextlib.suppress(OSError):
                tmp.unlink()
        return False, None


async def dpkg_interrupted() -> bool:
    """True when dpkg was killed mid-run or audit reports half-configured packages."""
    try:
        if any(_DPKG_UPDATES.iterdir()):
            return True
    except OSError:
        pass
    ok, out = await _run([DPKG, "--audit"], timeout=30.0)
    return not ok or bool(out.strip())


async def _reinst_required() -> list[str] | None:
    """Packages dpkg flags reinst-required (a cut mid-unpack), or None if the query fails."""
    ok, out = await _run(
        [DPKG_QUERY, "-W", "-f=${db:Status-Abbrev} ${binary:Package}\n"], timeout=30.0
    )
    if not ok:
        logger.warning("dpkg-query failed: %s", out.strip()[:200])
        return None
    rows = (line.split() for line in out.splitlines())
    return [
        r[1]
        for r in rows
        if len(r) == 2
        and len(r[0]) == 3
        and r[0][2] == "R"
        and _QUALIFIED_PACKAGE_RE.match(r[1])
    ]


async def heal_dpkg() -> tuple[bool, str]:
    """Finish an interrupted dpkg run; a no-op when the package db is clean."""
    if not await dpkg_interrupted():
        return True, "dpkg clean"
    logger.warning("dpkg was interrupted; running dpkg --configure -a")
    # dpkg runs as root, so a timeout kill would only orphan it (EPERM).
    configured, out = await _run(_apt_cmd("configure"), timeout=None, env=_apt_env())
    if not configured:
        logger.warning("dpkg --configure -a failed: %s", out.strip()[-200:])
    # A cut mid-unpack leaves reinst-required packages; configure -a may pass or fail.
    broken = await _reinst_required()
    if broken is None:
        return False, "dpkg-query failed"
    if not broken:
        return configured, out
    logger.warning("reinstalling half-unpacked packages: %s", " ".join(broken))
    ok, out = await _run(_apt_cmd("reinstall", broken), timeout=None, env=_apt_env())
    if not ok or configured:
        return ok, out
    # The failed configure -a skipped packages that depend on the broken ones.
    return await _run(_apt_cmd("configure"), timeout=None, env=_apt_env())


async def hold_kernel_firmware() -> None:
    """apt-mark hold installed kernel/firmware packages so no apt path can upgrade them."""
    ok, out = await _run(
        [DPKG_QUERY, "-W", "-f=${db:Status-Want} ${db:Status-Status} ${Package}\n"],
        timeout=30.0,
    )
    if not ok:
        logger.warning("hold: dpkg-query failed: %s", out.strip()[:200])
        return
    rows = (line.split() for line in out.splitlines())
    installed = [
        r[2]
        for r in rows
        if len(r) == 3
        and r[:2] == ["install", "installed"]
        and _PACKAGE_NAME_RE.match(r[2])
    ]
    kept = set(_apply_exclude_patterns(installed, _KERNEL_FIRMWARE_EXCLUDES))
    pkgs = [p for p in installed if p not in kept]
    if not pkgs:
        return
    ok, out = await _run(_apt_cmd("hold", pkgs), timeout=60.0, env=_apt_env())
    if ok:
        logger.info(
            "held %d kernel/firmware packages (undo one: sudo apt-mark unhold <pkg>)",
            len(pkgs),
        )
    else:
        logger.warning("hold failed: %s", out.strip()[:200])


def _release_codename(path: Path) -> str:
    """Codename field of a Release/InRelease file, or '' when absent or unreadable."""
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("Codename:"):
                    return line.partition(":")[2].strip()
    except OSError:
        pass
    return ""


def foreign_apt_sources() -> list[str]:
    """List files whose codename is a Debian release other than the fleet's."""
    try:
        files = sorted(
            p
            for p in _APT_LISTS.iterdir()
            if p.name.endswith(("_Release", "_InRelease"))
        )
    except OSError:
        return []
    foreign = []
    for path in files:
        code = _release_codename(path)
        # trixie-security counts as trixie; flat repos carry no codename.
        if code.partition("-")[0] in _DEBIAN_CODENAMES:
            foreign.append(f"{path.name} ({code})")
    return foreign


def _release_sha256(path: Path) -> dict[str, tuple[int, str]]:
    """SHA256 section of a Release/InRelease file as {relative path: (size, digest)}."""
    entries: dict[str, tuple[int, str]] = {}
    in_section = False
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.startswith(" "):
                    in_section = line.rstrip() == "SHA256:"
                    continue
                parts = line.split()
                if in_section and len(parts) == 3 and parts[1].isdigit():
                    entries[parts[2]] = (int(parts[1]), parts[0].lower())
    except OSError:
        pass
    return entries


def _list_matches(path: Path, size: int, digest: str) -> bool:
    """False only for a list file whose size or SHA256 differs from its Release entry."""
    try:
        if path.stat().st_size != size:
            return False
        with path.open("rb") as f:
            return hashlib.file_digest(f, "sha256").hexdigest() == digest
    except OSError:
        return True


def stale_apt_lists() -> list[str]:
    """List files that differ from their Release entry, e.g. truncated by a power cut."""
    try:
        releases = sorted(
            p
            for p in _APT_LISTS.iterdir()
            if p.name.endswith(("_Release", "_InRelease"))
        )
    except OSError:
        return []
    stale: set[str] = set()
    for release in releases:
        prefix = release.name[: release.name.rindex("_") + 1]
        for rel, (size, digest) in _release_sha256(release).items():
            path = _APT_LISTS / (prefix + rel.replace("/", "_"))
            if not _list_matches(path, size, digest):
                stale.add(path.name)
    return sorted(stale)


async def apt_preflight() -> tuple[bool, str]:
    """Heal dpkg, hold kernel/firmware, refuse foreign suites; runs before the snapshot."""
    ok, out = await heal_dpkg()
    if not ok:
        return False, f"dpkg --configure -a failed: {out}"
    await hold_kernel_firmware()
    foreign = await asyncio.to_thread(foreign_apt_sources)
    if foreign:
        return (
            False,
            f"{APT_REFUSED}non-bookworm Debian sources: {', '.join(foreign)}",
        )
    return True, ""


async def _apt_get_fix_broken() -> tuple[bool, str]:
    """Finish any interrupted dpkg run, then apt-get -f install -y."""
    ok, out = await heal_dpkg()
    if not ok:
        logger.warning("dpkg --configure -a failed: %s", out.strip()[:200])
    return await _run(_apt_cmd("fix-broken"), timeout=None, env=_apt_env())


async def _apt_restore_packages(snapshot_path: Path) -> tuple[bool, str]:
    """Reinstall what the failed upgrade removed; installed packages are left as is."""
    # No dpkg rollback and mirrors keep only the newest version; dselect-upgrade upgraded all.
    try:
        before = set(snapshot_path.read_text().split())
    except OSError as e:
        logger.error("apt restore: cannot read snapshot %s: %s", snapshot_path, e)
        return False, str(e)
    now = await _dpkg_installed()
    if now is None:
        return False, "dpkg-query failed"
    missing = sorted(p for p in before - now if _QUALIFIED_PACKAGE_RE.match(p))
    if not missing:
        return True, "no package was removed"
    logger.warning("apt restore: reinstalling %s", " ".join(missing))
    return await _run(
        _apt_cmd("install-missing", missing), timeout=None, env=_apt_env()
    )


def classify_apt_error(err: str) -> str:
    """Classify an apt failure: 'permanent' won't clear, 'transient' might, 'busy' = lock held."""
    lowered = err.lower()
    # Missing helper: bootstrap installs it, so retry instead of a 1h cooldown.
    if str(APT_HELPER).lower() in lowered and (
        "command not found" in lowered or "no such file" in lowered
    ):
        return "transient"
    if err.startswith(APT_REFUSED):
        return "permanent"
    if _apt_lock_busy(err):
        return "busy"
    permanent = (
        "command not found",
        "no such file or directory",
        "a password is required",
        "permission denied",
        "not allowed to execute",
    )
    return "permanent" if any(p in lowered for p in permanent) else "transient"


def _apt_errors(out: str) -> list[str]:
    """The E: lines of apt output, lowercased."""
    return [ln.lower() for ln in out.splitlines() if ln.startswith("E:")]


def _apt_lock_busy(out: str) -> bool:
    """True when apt failed only because another apt process holds its lock."""
    lowered = out.lower()
    return any(k in lowered for k in _APT_LOCK_BUSY)


async def _apt_update_attempt() -> tuple[bool, str]:
    """apt-get update, retried once after a clock heal on a Release date error."""
    return await _retry_after_clock_heal(
        functools.partial(
            _run, _apt_cmd("update"), timeout=120.0, env=_apt_env(), keep_stderr=True
        ),
        _APT_CLOCK_SIGNATURES,
    )


async def _apt_update_once() -> tuple[bool, str]:
    """apt-get update, waiting out another apt that holds the lists lock."""
    # DPkg::Lock::Timeout covers only the dpkg frontend lock, not the lists lock.
    ok, out = await _apt_update_attempt()
    for _ in range(_APT_LOCK_RETRIES):
        if ok or not _apt_lock_busy(out):
            break
        logger.info(
            "apt lock held by another apt; retrying in %.0f s", _APT_LOCK_WAIT_S
        )
        await asyncio.sleep(_APT_LOCK_WAIT_S)
        ok, out = await _apt_update_attempt()
    return ok, out


async def _refetch_apt_lists(names: Sequence[str] = ()) -> tuple[bool, str]:
    """Delete the named list files, or all if none are named or that fails, then refetch."""
    if names:
        dropped, _ = await _run(_apt_cmd("drop-lists", names), timeout=60.0)
        if dropped:
            return await _apt_update_once()
    cleared, why = await _run(_apt_cmd("clear-lists"), timeout=60.0)
    if not cleared:
        return False, why
    return await _apt_update_once()


async def apt_update() -> tuple[bool, str]:
    """Refresh package lists; rebuild corrupt lists once and tolerate per-source failures."""
    ok, out = await _apt_update_once()
    if not ok and any(k in out.lower() for k in _APT_CORRUPT_LISTS):
        logger.warning("apt lists corrupt; clearing and refetching")
        ok, out = await _refetch_apt_lists()
    elif ok and (stale := await asyncio.to_thread(stale_apt_lists)):
        # apt re-reads a list only when its Release changes, so a truncated one stays.
        logger.warning("apt lists differ from their Release: %s", ", ".join(stale[:5]))
        ok, out = await _refetch_apt_lists(stale)
    errors = _apt_errors(out)
    # One broken third-party repo must not block every other source's upgrades.
    if (
        not ok
        and errors
        and all(any(k in e for k in _APT_SOURCE_ERRORS) for e in errors)
    ):
        logger.warning("apt update: skipping failed sources: %s", out.strip()[:300])
        return True, out
    unreachable = [ln for ln in out.splitlines() if ln.startswith("W: Failed to fetch")]
    if ok and unreachable:
        logger.warning(
            "apt update: sources unreachable, using their cached lists: %s",
            " | ".join(unreachable)[:300],
        )
    return ok, out


async def _simulate_upgrade(
    pkgs: list[str], exclude: tuple[str, ...]
) -> tuple[bool, str]:
    """Dry-run the upgrade unprivileged; refuse when it would touch an excluded package."""
    ok, out = await _run(
        [APT_GET, "-s", *_APT_BYSRC, "install", "--only-upgrade", *pkgs],
        timeout=120.0,
        env=_apt_env(),
    )
    if not ok:
        return False, f"{APT_NOT_RUN}simulate failed: {out}"
    inst = sorted({m.group(1) for m in _APT_INST_RE.finditer(out)})
    pulled = sorted(set(inst) - set(_apply_exclude_patterns(inst, exclude)))
    if pulled:
        return False, f"{APT_REFUSED}upgrade would install excluded {', '.join(pulled)}"
    return True, ""


async def apt_upgrade(exclude: tuple[str, ...] = ()) -> tuple[bool, str]:
    """Upgrade an explicit package list: simulate, download, then install without a cap."""
    ok, pkgs = await _list_upgradable_packages()
    if not ok:
        return False, f"{APT_NOT_RUN}failed to list upgradable packages"
    pkgs = _apply_exclude_patterns(pkgs, exclude)
    if not pkgs:
        return True, "no packages to upgrade"
    ok, out = await _simulate_upgrade(pkgs, exclude)
    if not ok:
        return False, out
    # Only the network step is capped: a killed download costs nothing, a killed dpkg breaks the db.
    ok, out = await _run(_apt_cmd("download", pkgs), timeout=900.0, env=_apt_env())
    if not ok:
        return False, f"{APT_NOT_RUN}download failed: {out}"
    return await _run(_apt_cmd("upgrade", pkgs), timeout=None, env=_apt_env())


async def apt_autoremove() -> tuple[bool, str]:
    """Run apt-get autoremove -y to remove orphaned packages after an upgrade."""
    return await _run(_apt_cmd("autoremove"), timeout=None, env=_apt_env())


async def apt_autoclean() -> tuple[bool, str]:
    """Drop downloaded .debs no longer in any list, so the archive cannot grow forever."""
    return await _run(_apt_cmd("autoclean"), timeout=120.0, env=_apt_env())


async def run_hook(
    name: str,
    path: Path | None,
    new_hash: str,
    prev_hash: str,
    timeout: float = 60.0,
    extra_env: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """Run the component's update hook if present, refusing paths outside hooks/."""
    hook = (_HOOKS_DIR / f"{name}.sh").resolve()
    try:
        hook.relative_to(_HOOKS_DIR.resolve())
    except ValueError:
        return (False, "hook path escapes hooks directory")
    if not hook.exists():
        return (True, "no hook")
    if not os.access(hook, os.X_OK):
        return (False, "hook not executable")
    env = {**(extra_env or {}), **_make_clean_env()}
    env.update(
        {
            "COMPONENT_NAME": name,
            "COMPONENT_PATH": str(path) if path else "",
            "NEW_HASH": new_hash,
            "PREV_HASH": prev_hash,
        }
    )
    return await _run([str(hook)], env=env, timeout=timeout)


async def enable_service(name: str | None) -> tuple[bool, str]:
    """Enable a systemd unit so a newly provisioned service survives reboot."""
    if name is None:
        return (False, "service name is None")
    if not _SERVICE_RE.match(name):
        return (False, f"service name {name!r} is invalid")
    return await _run([SUDO, SYSTEMCTL, "enable", name], timeout=15.0)


async def is_service_active(name: str) -> bool:
    """One-shot systemctl is-active probe."""
    if not _SERVICE_RE.match(name):
        return False
    return (await _run([SYSTEMCTL, "is-active", name], timeout=10.0))[0]


async def wait_for_service_active(name: str, timeout: float = 90.0) -> bool:
    """Poll systemctl is-active until active or timeout."""
    if not _SERVICE_RE.match(name):
        logger.warning("wait_for_service_active: invalid service name %r", name)
        return False
    deadline = asyncio.get_running_loop().time() + timeout
    output = ""
    while True:
        ok, output = await _run([SYSTEMCTL, "is-active", name], timeout=10.0)
        if ok:
            logger.info("service %r is active", name)
            return True
        if asyncio.get_running_loop().time() >= deadline:
            break
        await asyncio.sleep(2.0)
    logger.warning(
        "service %r did not become active within %.0fs: %s",
        name,
        timeout,
        output.strip(),
    )
    return False


async def service_unit_missing(name: str) -> bool:
    """Return True only when systemd reports the unit file not found; else False.

    A component can be cloned before install-updater.sh installs its unit; any other
    answer keeps the service real so restart failures still count.
    """
    if not _SERVICE_RE.match(name):
        return False
    ok, out = await _run(
        [SYSTEMCTL, "show", "--property=LoadState", "--value", name], timeout=10.0
    )
    return ok and out.strip() == "not-found"


def _http_probe(url: str) -> bool:
    """One blocking GET; True only on a 2xx from the loopback health URL."""
    parts = urlsplit(url)
    conn = http.client.HTTPConnection(
        parts.hostname or "127.0.0.1", parts.port or 80, timeout=5.0
    )
    try:
        conn.request("GET", parts.path or "/")
        return 200 <= conn.getresponse().status < 300
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def _moonraker_call(method: str, path: str, timeout: float) -> object:
    """One blocking loopback Moonraker request; its result on a 2xx, else None."""
    conn = http.client.HTTPConnection(MOONRAKER_HOST, MOONRAKER_PORT, timeout=timeout)
    try:
        conn.request(method, path)
        resp = conn.getresponse()
        body = resp.read()
        if not 200 <= resp.status < 300:
            logger.debug("moonraker %s %s: HTTP %d", method, path, resp.status)
            return None
        return json.loads(body)["result"]
    except (OSError, http.client.HTTPException, ValueError, LookupError, TypeError):
        return None
    finally:
        conn.close()


async def moonraker_repo_hashes() -> dict[str, str] | None:
    """Commit (or "?") Moonraker last recorded per git repo; None if unreachable."""
    result = await asyncio.to_thread(
        _moonraker_call, "GET", "/machine/update/status", 5.0
    )
    info = result.get("version_info") if isinstance(result, dict) else None
    if not isinstance(info, dict):
        return None
    return {
        name: entry["current_hash"]
        for name, entry in info.items()
        if isinstance(entry, dict) and isinstance(entry.get("current_hash"), str)
    }


async def moonraker_refresh_repo(name: str) -> str | None:
    """Make Moonraker re-read one repo; the hash it now records, None if refused."""
    # The refresh runs a git fetch, so allow far more than a status read.
    path = "/machine/update/refresh?" + urlencode({"name": name})
    result = await asyncio.to_thread(_moonraker_call, "POST", path, 120.0)
    info = result.get("version_info") if isinstance(result, dict) else None
    entry = info.get(name) if isinstance(info, dict) else None
    current = entry.get("current_hash") if isinstance(entry, dict) else None
    return current if isinstance(current, str) else None


async def klipper_printing(
    sock: Path = KLIPPY_SOCK, timeout: float = 2.0, *, unanswered: bool = False
) -> bool:
    """True while a ready Klipper runs or pauses a job; unreachable means idle.

    A socket that accepts but stays silent past `timeout` returns `unanswered`.
    """
    # Moonraker's is_printing() rule: a shutdown mid-print leaves print_stats "paused"
    req = {
        "id": 1,
        "method": "objects/query",
        "params": {"objects": {"webhooks": ["state"], "print_stats": ["state"]}},
    }
    try:
        async with asyncio.timeout(timeout):
            reader, writer = await asyncio.open_unix_connection(sock)
            try:
                writer.write(json.dumps(req).encode() + b"\x03")
                await writer.drain()
                reply = json.loads((await reader.readuntil(b"\x03"))[:-1])
            finally:
                writer.close()
                await writer.wait_closed()
        status = reply["result"]["status"]
        ready = status["webhooks"]["state"] == "ready"
        state = status["print_stats"]["state"]
    except TimeoutError:
        logger.debug("klipper print state: no reply in %.1fs", timeout)
        return unanswered
    except (
        OSError,
        EOFError,
        ValueError,
        LookupError,
        TypeError,
        asyncio.LimitOverrunError,
    ) as exc:
        logger.debug("klipper print state unavailable: %r", exc)
        return False
    return ready and state in PRINT_ACTIVE_STATES


async def wait_for_http_ready(
    url: str, timeout: float = 120.0, *, service: str | None = None
) -> bool:
    """Poll a health URL until 2xx or timeout; fail fast if `service` leaves active."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        if await asyncio.to_thread(_http_probe, url):
            logger.info("health check ok: %s", url)
            return True
        if service and not await is_service_active(service):
            logger.warning("service %r left active during health check", service)
            return False
        if asyncio.get_running_loop().time() >= deadline:
            logger.warning("health check timed out after %.0fs: %s", timeout, url)
            return False
        await asyncio.sleep(2.0)


async def restart_service_noblock(name: str | None) -> tuple[bool, str]:
    """Queue a service restart without waiting (systemctl --no-block)."""
    if name is None:
        return (False, "service name is None")
    if not _SERVICE_RE.match(name):
        return (False, f"service name {name!r} is invalid")
    return await _run([SUDO, SYSTEMCTL, "--no-block", "restart", name], timeout=15.0)


async def verify_updater_importable(component_path: Path | None) -> bool:
    """Self-test the new on-disk updater code before restarting into it."""
    if component_path is None or not component_path.exists():
        return False
    ok, out = await _run(
        [sys.executable, "-c", "import updater.dbus_service"],
        cwd=component_path,
        timeout=30.0,
    )
    if not ok:
        logger.error("updater import self-test failed: %s", out.strip())
    return ok


async def disable_service(name: str | None) -> tuple[bool, str]:
    """Stop and disable a systemd service (sudoers allows only Spoolman.service)."""
    if name is None:
        return (False, "service name is None")
    if not _SERVICE_RE.match(name):
        return (False, f"service name {name!r} is invalid")
    return await _run([SUDO, SYSTEMCTL, "disable", "--now", name], timeout=30.0)


async def restart_service(name: str | None) -> tuple[bool, str]:
    """Restart a systemd service, recovering from a start-limit hit."""
    if name is None:
        return (False, "service name is None")
    if not _SERVICE_RE.match(name):
        return (False, f"service name {name!r} is invalid")
    # Type=notify READY wait (90s TimeoutStartSec default) plus slow-start margin.
    ok, err = await _run([SUDO, SYSTEMCTL, "restart", name], timeout=120.0)
    if ok:
        return (True, "")
    logger.warning("systemctl restart %s failed (%s); reset-failed + retry", name, err)
    await _run([SUDO, SYSTEMCTL, "reset-failed", name], timeout=10.0)
    ok, err2 = await _run([SUDO, SYSTEMCTL, "restart", name], timeout=120.0)
    if ok:
        return (True, f"recovered via reset-failed (first error: {err})")
    return (False, err2)
