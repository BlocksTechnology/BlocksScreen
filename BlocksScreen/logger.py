from __future__ import annotations

import atexit
import contextlib
import copy
import faulthandler
import json
import logging
import logging.handlers
import os
import pathlib
import queue
import re
import sys
import threading
import time
import traceback
import types
from collections import deque
from datetime import datetime
from typing import Any, ClassVar, TextIO

DEFAULT_FORMAT = (
    "[%(levelname)s] | %(asctime)s | %(name)s | "
    "%(relativeCreated)6d | %(threadName)s : %(message)s"
)


def log_dir() -> pathlib.Path:
    """Moonraker's logs root, so Mainsail lists our logs; the cwd's logs/ without one."""
    override = os.environ.get("BS_LOG_DIR")
    if override:
        return pathlib.Path(override)
    root = pathlib.Path.home() / "printer_data" / "logs"
    if root.is_dir() and os.access(root, os.W_OK):
        return root
    return pathlib.Path("logs")


LOG_DIR = log_dir()
APP_LOG_PATH = str(LOG_DIR / "BlocksScreen.log")
CRASH_LOG_PATH = str(LOG_DIR / "blocksscreen_crash.log")
FAULT_LOG_PATH = str(LOG_DIR / "blocksscreen_fault.log")
RING_NAME = "blocksscreen_crashes.json"

# Past these limits the UI exits so systemd and the updater rollback take over.
STORM_SAME = (5, 60.0)
STORM_TOTAL = (20, 600.0)
DEGRADED_SIGNATURES = 3
RING_MAX = 6
RING_BYTES = 4096
HISTORY_MAX_BYTES = 512 * 1024
FAULT_MAX_BYTES = 256 * 1024
_FAULT_TAIL_BYTES = 64 * 1024
RING_REPEAT_S = 60.0
_REPORT_HEADERS = {
    "thread": "UNHANDLED THREAD EXCEPTION",
    "unraisable": "UNRAISABLE EXCEPTION",
}
_FAULT_FRAME = re.compile(r'File "([^"]+)", line (\d+)')


def _fsync_dir(path: pathlib.Path) -> None:
    """Persist a rename; best effort, some filesystems refuse a directory fd."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass  # rename already happened; durability is best effort
    finally:
        os.close(fd)


def atomic_write(path: pathlib.Path, text: str) -> None:
    """Replace path via fsynced tmp + rename: a power cut leaves the old or new file, never a torn one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _rotate_if_large(path: pathlib.Path, limit: int) -> None:
    """Keep one previous copy so an append-only file cannot fill the SD card."""
    try:
        if path.stat().st_size > limit:
            os.replace(path, path.with_name(path.name + ".1"))
    except OSError:
        pass  # missing file or read-only dir


class StreamToLogger(TextIO):
    """
    Redirects a stream (stdout/stderr) to a logger.

    Useful for capturing output from subprocesses, X11, or print statements.
    """

    def __init__(
        self,
        logger: logging.Logger,
        level: int = logging.INFO,
        original_stream: TextIO | None = None,
    ) -> None:
        self._logger = logger
        self._level = level
        self._original = original_stream
        self._buffer = ""

    def write(self, message: str) -> int:
        """Write message to logger."""
        if message:
            if self._original:
                try:
                    self._original.write(message)
                    self._original.flush()
                except OSError:
                    # Original stream closed or broken pipe — continue logging
                    self._original = None

            self._buffer += message

            while "\n" in self._buffer:
                line, self._buffer = self._buffer.split("\n", 1)
                if line.strip():
                    self._logger.log(self._level, line.rstrip())

        return len(message)

    def flush(self) -> None:
        """Flush remaining buffer."""
        if self._buffer.strip():
            self._logger.log(self._level, self._buffer.rstrip())
            self._buffer = ""

        if self._original:
            try:
                self._original.flush()
            except OSError:
                # Original stream closed or broken pipe
                self._original = None

    def fileno(self) -> int:
        """Return file descriptor for compatibility."""
        if self._original:
            return self._original.fileno()
        raise OSError("No file descriptor available")

    def isatty(self) -> bool:
        """Check if stream is a TTY."""
        if self._original:
            return self._original.isatty()
        return False

    # Required for TextIO interface
    def read(self, n: int = -1) -> str:
        return ""

    def readline(self, limit: int = -1) -> str:
        return ""

    def readlines(self, hint: int = -1) -> list[str]:
        return []

    def seek(self, offset: int, whence: int = 0) -> int:
        return 0

    def tell(self) -> int:
        return 0

    def truncate(self, size: int | None = None) -> int:
        return 0

    def writable(self) -> bool:
        return True

    def readable(self) -> bool:
        return False

    def seekable(self) -> bool:
        return False

    def close(self) -> None:
        self.flush()

    @property
    def closed(self) -> bool:
        return False

    def __enter__(self) -> StreamToLogger:
        return self

    def __exit__(self, *args) -> None:
        self.close()


class QueueHandler(logging.Handler):
    """
    Logging handler that sends records to a queue.

    Records are formatted before being placed on the queue,
    then consumed by a ThreadedFileHandler worker in a background thread.
    """

    def __init__(
        self,
        log_queue: queue.Queue,
        level: int = logging.DEBUG,
    ) -> None:
        super().__init__(level)
        self._queue = log_queue

    def emit(self, record: logging.LogRecord) -> None:
        """Format and queue the log record."""
        try:
            # Format the message
            msg = self.format(record)

            # Copy record and update message
            record = copy.copy(record)
            record.msg = msg
            record.args = None  # Already formatted
            record.message = msg

            self._queue.put_nowait(record)
        except Exception:
            self.handleError(record)


class ThreadedFileHandler(logging.handlers.TimedRotatingFileHandler):
    """
    File handler that writes on a background thread.

    Wraps TimedRotatingFileHandler with a queue and worker thread
    for non-blocking log writes. Automatically recreates log file
    if deleted during runtime.
    """

    def __init__(
        self,
        filename: str,
        when: str = "midnight",
        backup_count: int = 10,
        encoding: str = "utf-8",
        fmt: str = DEFAULT_FORMAT,
    ) -> None:
        self._log_path = pathlib.Path(filename)

        # Create log directory if needed
        if self._log_path.parent != pathlib.Path("."):
            self._log_path.parent.mkdir(parents=True, exist_ok=True)

        super().__init__(
            filename=filename,
            when=when,
            backupCount=backup_count,
            encoding=encoding,
            delay=True,
        )
        self.setFormatter(logging.Formatter(fmt))

        self._queue: queue.Queue[logging.LogRecord | None] = queue.Queue()
        self._stop_event = threading.Event()
        self._thread = threading.Thread(
            name=f"logger-{self._log_path.stem}",
            target=self._worker,
            daemon=True,
        )
        self._thread.start()

    def _ensure_file_exists(self) -> None:
        """Ensure log file and directory exist, recreate if deleted."""
        try:
            # Check if directory exists
            if not self._log_path.parent.exists():
                self._log_path.parent.mkdir(parents=True, exist_ok=True)

            # Check if file was deleted (stream is open but file gone)
            if self.stream is not None and not self._log_path.exists():
                # Close old stream
                try:
                    self.stream.close()
                except OSError:
                    pass  # Stream already closed; safe to discard
                self.stream = None

            # Reopen stream if needed
            if self.stream is None:
                self.stream = self._open()

        except OSError as exc:
            sys.__stderr__.write(
                f"[logger] Failed to recreate log file {self._log_path}: {exc}\n"
            )

    def emit(self, record: logging.LogRecord) -> None:
        """Emit a record, recovering if the log file was deleted."""
        try:
            super().emit(record)
        except (OSError, ValueError):
            self._ensure_file_exists()
            try:
                super().emit(record)
            except OSError as exc:
                sys.__stderr__.write(f"[logger] Failed to write log record: {exc}\n")

    def _worker(self) -> None:
        """Background worker that processes queued log records."""
        while not self._stop_event.is_set():
            try:
                record = self._queue.get(timeout=0.5)
                if record is None:
                    break
                self.emit(record)
            except queue.Empty:
                continue
            except Exception as exc:
                # Last resort: surface unexpected worker errors without crashing the thread
                sys.__stderr__.write(f"[logger] Worker thread error: {exc}\n")

    @property
    def queue(self) -> queue.Queue:
        """Get the log queue for QueueHandler."""
        return self._queue

    def close(self) -> None:
        """Stop worker thread and close file handler."""
        if self._thread is None or not self._thread.is_alive():
            super().close()
            return

        # Signal worker to stop
        self._stop_event.set()
        self._queue.put_nowait(None)

        # Wait for worker to finish
        self._thread.join(timeout=2.0)
        self._thread = None

        # Close the file handler
        super().close()


class _ExcludeStreamLoggers(logging.Filter):
    """Filter to exclude stdout/stderr loggers from console output."""

    def filter(self, record: logging.LogRecord) -> bool:
        # Exclude to avoid double printing (already goes to console via StreamToLogger)
        return record.name not in ("stdout", "stderr")


class CrashHandler:
    """
    Handles unhandled exceptions and C-level crashes.

    Once the window is up an exception is logged and the UI keeps running; it exits
    before that, on MemoryError, a non-daemon thread fault, or a storm. Every fault
    lands in a small JSON ring that survives restarts; the first of each signature
    also gets a detailed crash log with locals.
    """

    _instance: ClassVar[CrashHandler | None] = None
    _installed: ClassVar[bool] = False

    def __init__(
        self,
        crash_log_path: str = CRASH_LOG_PATH,
        fault_log_path: str = FAULT_LOG_PATH,
        include_locals: bool = True,
        exit_on_crash: bool = True,
    ) -> None:
        self._crash_log_path = pathlib.Path(crash_log_path)
        self._fault_log_path = pathlib.Path(fault_log_path)
        self._include_locals = include_locals
        self._exit_on_crash = exit_on_crash
        self._ring_path = self._crash_log_path.with_name(RING_NAME)
        self._original_excepthook = sys.excepthook
        self._original_threading_excepthook = getattr(threading, "excepthook", None)
        self._original_unraisablehook = sys.unraisablehook
        self._fault_file: TextIO | None = None
        # RLock: a __del__ run by GC inside a hook re-enters through the unraisable hook.
        self._lock = threading.RLock()
        self._window_up = False
        self._events: deque[tuple[float, str]] = deque()
        self._signatures: set[str] = set()
        self._seen: set[str] = set()
        self._pending: dict[str, int] = {}
        self._ring_written: dict[str, float] = {}

    @classmethod
    def install(
        cls,
        crash_log_path: str = CRASH_LOG_PATH,
        fault_log_path: str = FAULT_LOG_PATH,
        include_locals: bool = True,
        exit_on_crash: bool = True,
    ) -> CrashHandler:
        """
        Install the crash handler.

        Should be called as early as possible in the application startup.

        Args:
            crash_log_path: Path to write Python exception logs
            fault_log_path: Path to write C-level fault logs (segfaults)
            include_locals: Include local variables in traceback
            exit_on_crash: Force exit after logging (for systemd restart)

        Returns:
            The CrashHandler instance
        """
        if cls._installed and cls._instance:
            return cls._instance

        handler = cls(crash_log_path, fault_log_path, include_locals, exit_on_crash)
        handler._install()
        cls._instance = handler
        cls._installed = True

        return handler

    @classmethod
    def mark_window_up(cls) -> None:
        """From here on a main-thread exception is logged and the UI keeps running."""
        if cls._instance is not None:
            cls._instance._window_up = True

    @classmethod
    def bless_withheld(cls) -> bool:
        """True once this run hit enough distinct faults that it must not be marked known-good."""
        handler = cls._instance
        return handler is not None and len(handler._signatures) >= DEGRADED_SIGNATURES

    def _install(self) -> None:
        """Install exception hooks."""
        self._fold_previous_fault()
        _rotate_if_large(self._fault_log_path, FAULT_MAX_BYTES)
        # Setup faulthandler for C-level crashes (segfaults, etc.)
        try:
            self._fault_log_path.parent.mkdir(parents=True, exist_ok=True)
            # Append: the systemd restart right after a SEGV would otherwise wipe its trace
            self._fault_file = open(self._fault_log_path, "a")
            self._fault_file.write(
                f"--- run started {datetime.now().isoformat()} pid {os.getpid()} ---\n"
            )
            self._fault_file.flush()
            # A header lost to a power cut makes the next fold miscount the runs.
            with contextlib.suppress(OSError):
                os.fsync(self._fault_file.fileno())
            faulthandler.enable(file=self._fault_file, all_threads=True)

            # Also dump traceback on SIGUSR1 (useful for debugging hangs)
            try:
                import signal

                faulthandler.register(
                    signal.SIGUSR1,
                    file=self._fault_file,
                    all_threads=True,
                )
            except (AttributeError, OSError):
                pass  # Not available on all platforms

        except Exception as e:
            # Fall back to stderr
            faulthandler.enable()
            sys.stderr.write(f"Warning: Could not setup fault log file: {e}\n")

        # Install Python exception hook
        sys.excepthook = self._exception_hook

        # Install threading exception hook (Python 3.8+)
        if hasattr(threading, "excepthook"):
            threading.excepthook = self._threading_exception_hook
        sys.unraisablehook = self._unraisable_hook

    def _fold_previous_fault(self) -> None:
        """Ring the previous run's faulthandler dump, which no Python hook could see."""
        try:
            stat = self._fault_log_path.stat()
            with open(self._fault_log_path, "rb") as f:
                f.seek(max(0, stat.st_size - _FAULT_TAIL_BYTES))
                tail = f.read().decode("utf-8", errors="replace")
        except OSError:
            return
        last_run = tail.rpartition("--- run started ")[2]
        error = next(
            (ln for ln in last_run.splitlines() if ln.startswith("Fatal Python error")),
            None,
        )
        if error is None:
            return
        # faulthandler lists the crashing thread first, innermost frame first.
        current = last_run.partition("Current thread")[2] or last_run
        frame = _FAULT_FRAME.search(current)
        where = f"{pathlib.Path(frame[1]).name}:{frame[2]}" if frame else "?"
        what = error.partition(":")[2].strip() or "fault"
        try:
            with self._lock:
                self._ring_record(
                    f"{what}@{where}", "fault", error, True, stat.st_mtime
                )
        except Exception as exc:  # a broken ring must never block startup
            _stderr(f"[logger] Could not fold fault log: {exc}\n")

    def _format_exception_detailed(
        self,
        exc_type: type[BaseException],
        exc_value: BaseException | None,
        exc_tb: types.TracebackType | None,
    ) -> str:
        """Format exception with detailed information."""
        lines: list[str] = []

        # Header
        lines.append("=" * 80)
        lines.append("UNHANDLED EXCEPTION")
        lines.append("=" * 80)
        lines.append(f"Time: {datetime.now().isoformat()}")
        lines.append(f"Thread: {threading.current_thread().name}")
        lines.append(f"Exception Type: {exc_type.__module__}.{exc_type.__name__}")
        lines.append(f"Exception Value: {exc_value}")
        lines.append("")

        # Full traceback with context
        lines.append("-" * 80)
        lines.append("TRACEBACK (most recent call last):")
        lines.append("-" * 80)

        # Extract frames for detailed info
        tb_frames = traceback.extract_tb(exc_tb)

        for i, frame in enumerate(tb_frames):
            lines.append("")
            lines.append(f"  Frame {i + 1}: {frame.filename}")
            lines.append(f"    Line {frame.lineno} in {frame.name}()")
            lines.append(f"    Code: {frame.line}")

            # Try to get local variables if enabled
            if self._include_locals and exc_tb:
                try:
                    # Navigate to the correct frame
                    current_tb = exc_tb
                    for _ in range(i):
                        if current_tb.tb_next:
                            current_tb = current_tb.tb_next

                    frame_locals = current_tb.tb_frame.f_locals
                    if frame_locals:
                        lines.append("    Locals:")
                        for name, value in frame_locals.items():
                            # Skip private/dunder and limit value length
                            if name.startswith("__"):
                                continue
                            try:
                                value_str = repr(value)
                                if len(value_str) > 200:
                                    value_str = value_str[:200] + "..."
                            except (
                                Exception
                            ):  # repr() may raise arbitrary errors on broken objects
                                value_str = "<repr failed>"
                            lines.append(f"      {name} = {value_str}")
                except (AttributeError, TypeError):
                    lines.append("    Locals: <unavailable>")

        # Standard traceback
        lines.append("")
        lines.append("-" * 80)
        lines.append("STANDARD TRACEBACK:")
        lines.append("-" * 80)
        lines.append("".join(traceback.format_exception(exc_type, exc_value, exc_tb)))

        # Thread info
        lines.append("-" * 80)
        lines.append("ACTIVE THREADS:")
        lines.append("-" * 80)
        for thread in threading.enumerate():
            daemon_str = " (daemon)" if thread.daemon else ""
            lines.append(
                f"  - {thread.name}{daemon_str}: {'alive' if thread.is_alive() else 'dead'}"
            )

        lines.append("")
        lines.append("=" * 80)

        return "\n".join(lines)

    def _write_crash_log(self, content: str) -> None:
        """Write the detailed report durably: the process may exit or lose power right after."""
        try:
            atomic_write(self._crash_log_path, content)
            history_path = self._crash_log_path.with_suffix(".history.log")
            _rotate_if_large(history_path, HISTORY_MAX_BYTES)
            with open(history_path, "a", encoding="utf-8") as f:
                f.write(content)
                f.write("\n\n")
                f.flush()
                os.fsync(f.fileno())
        except Exception as e:
            # Last resort: write to stderr
            _stderr(f"Failed to write crash log: {e}\n{content}\n")

    @staticmethod
    def _signature(
        exc_type: type[BaseException], exc_tb: types.TracebackType | None
    ) -> str:
        """Type plus innermost frame: stable across runs, distinct per fault site."""
        frames = traceback.extract_tb(exc_tb)
        if not frames:
            return f"{exc_type.__name__}@?"
        inner = frames[-1]
        return f"{exc_type.__name__}@{pathlib.Path(inner.filename).name}:{inner.lineno}"

    def _admit(self, sig: str, kind: str, fatal_kind: bool) -> tuple[bool, str]:
        """Count one fault toward degraded state and, for the main thread, the storm limits."""
        self._signatures.add(sig)
        if fatal_kind:
            return True, "fatal context"
        if kind != "main":
            return False, ""
        now = time.monotonic()
        self._events.append((now, sig))
        while self._events and now - self._events[0][0] > STORM_TOTAL[1]:
            self._events.popleft()
        same = sum(1 for t, s in self._events if s == sig and now - t <= STORM_SAME[1])
        if same >= STORM_SAME[0]:
            return True, f"{same} times in {STORM_SAME[1]:.0f} s"
        if len(self._events) >= STORM_TOTAL[0]:
            return True, f"{len(self._events)} faults in {STORM_TOTAL[1]:.0f} s"
        return False, ""

    def _ring_record(
        self,
        sig: str,
        kind: str,
        msg: str,
        fatal: bool,
        ts: float | None = None,
        add: int = 1,
    ) -> None:
        """Upsert sig into the ring: newest last, at most RING_MAX entries and RING_BYTES."""
        try:
            loaded = json.loads(self._ring_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded = []
        valid = (
            [e for e in loaded if isinstance(e, dict)]
            if isinstance(loaded, list)
            else []
        )
        prev = next((e for e in valid if e.get("sig") == sig), {})
        entries = [e for e in valid if e.get("sig") != sig]
        now = round(time.time() if ts is None else ts)
        count, first = prev.get("count"), prev.get("first")
        entries.append(
            {
                "sig": sig,
                "kind": kind,
                "msg": msg[:160],
                "count": (count if isinstance(count, int) else 0) + add,
                "first": first if isinstance(first, int) else now,
                "last": now,
                "fatal": fatal or prev.get("fatal") is True,
            }
        )
        entries = entries[-RING_MAX:]
        text = json.dumps(entries, separators=(",", ":"))
        while len(text) > RING_BYTES and len(entries) > 1:
            entries.pop(0)
            text = json.dumps(entries, separators=(",", ":"))
        atomic_write(self._ring_path, text)

    def _handle(
        self,
        kind: str,
        exc_type: type[BaseException],
        exc_value: BaseException | None,
        exc_tb: types.TracebackType | None,
        fatal_kind: bool,
    ) -> bool:
        """Record one fault in the logs and ring; True when the process must exit."""
        sig = self._signature(exc_type, exc_tb)
        with self._lock:
            if kind == "unraisable":
                fatal, why = False, ""
            else:
                fatal_kind = fatal_kind or issubclass(exc_type, MemoryError)
                fatal, why = self._admit(sig, kind, fatal_kind)
            first = sig not in self._seen
            self._seen.add(sig)
            if first or fatal:
                report = self._format_exception_detailed(exc_type, exc_value, exc_tb)
                if kind in _REPORT_HEADERS:
                    report = report.replace(
                        "UNHANDLED EXCEPTION", _REPORT_HEADERS[kind], 1
                    )
                self._write_crash_log(report)
            self._pending[sig] = self._pending.get(sig, 0) + 1
            now = time.monotonic()
            # Repeats are batched so a fault loop cannot hammer the SD card.
            if (
                first
                or fatal
                or now - self._ring_written.get(sig, 0.0) >= RING_REPEAT_S
            ):
                try:
                    self._ring_record(
                        sig,
                        kind,
                        f"{exc_type.__name__}: {exc_value}",
                        fatal,
                        add=self._pending.pop(sig),
                    )
                    self._ring_written[sig] = now
                except Exception as exc:  # the crash log already has it
                    _stderr(f"[logger] Could not update crash ring: {exc}\n")
        exc_info = (exc_type, exc_value, exc_tb) if first or fatal else None
        log = logging.getLogger("crash")
        if fatal:
            log.critical(
                "Unhandled %s exception %s, exiting (%s) - see %s",
                kind,
                sig,
                why,
                self._crash_log_path,
                exc_info=exc_info,
            )
        else:
            log.error(
                "Unhandled %s exception %s, continuing", kind, sig, exc_info=exc_info
            )
        return fatal

    def _dispatch(
        self,
        kind: str,
        exc_type: type[BaseException],
        exc_value: BaseException | None,
        exc_tb: types.TracebackType | None,
        fatal_kind: bool,
    ) -> None:
        """Run _handle, falling back to the old exit-on-crash if the hook itself breaks."""
        fatal = fatal_kind
        try:
            fatal = self._handle(kind, exc_type, exc_value, exc_tb, fatal_kind)
        except BaseException as exc:  # a broken hook must never hide the original fault
            _stderr(f"[logger] crash hook failed: {exc!r}\n")
            traceback.print_exception(exc_type, exc_value, exc_tb, file=sys.__stderr__)
            fatal = fatal or kind != "unraisable"
        if fatal and self._exit_on_crash:
            os._exit(1)

    def _exception_hook(
        self,
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: types.TracebackType | None,
    ) -> None:
        """Handle uncaught main-thread exceptions, including those PyQt raises out of slots."""
        if issubclass(exc_type, KeyboardInterrupt):
            self._original_excepthook(exc_type, exc_value, exc_tb)
            return
        self._dispatch("main", exc_type, exc_value, exc_tb, not self._window_up)

    def _threading_exception_hook(self, args: threading.ExceptHookArgs) -> None:
        """Handle uncaught thread exceptions; a non-daemon thread fault still exits."""
        if issubclass(args.exc_type, SystemExit):
            return
        # Daemon workers (network, D-Bus) fail transiently and must not kill the UI.
        fatal = args.thread is None or not args.thread.daemon
        self._dispatch(
            "thread", args.exc_type, args.exc_value, args.exc_traceback, fatal
        )

    def _unraisable_hook(self, unraisable: Any) -> None:
        """Record exceptions Python cannot raise (__del__, GC callbacks); never exits."""
        self._dispatch(
            "unraisable",
            unraisable.exc_type,
            unraisable.exc_value,
            unraisable.exc_traceback,
            False,
        )

    def uninstall(self) -> None:
        """Restore original exception hooks."""
        sys.excepthook = self._original_excepthook

        if self._original_threading_excepthook and hasattr(threading, "excepthook"):
            threading.excepthook = self._original_threading_excepthook
        sys.unraisablehook = self._original_unraisablehook

        # Kept open: faulthandler writes teardown SEGVs here; a closed fd gets reused.

        CrashHandler._installed = False
        CrashHandler._instance = None


def _stderr(text: str) -> None:
    """Write to the real stderr, which can be None under pythonw or a closed tty."""
    stream = sys.__stderr__
    if stream is not None:
        try:
            stream.write(text)
            stream.flush()
        except (OSError, ValueError):
            pass  # nowhere left to report


class LogManager:
    """
    Manages application logging.

    Creates async file loggers with queue-based handlers.
    Ensures proper cleanup on application exit.
    """

    _handlers: ClassVar[dict[str, ThreadedFileHandler]] = {}
    _initialized: ClassVar[bool] = False
    _original_stdout: ClassVar[TextIO | None] = None
    _original_stderr: ClassVar[TextIO | None] = None
    _crash_handler: ClassVar[CrashHandler | None] = None

    @classmethod
    def _ensure_initialized(cls) -> None:
        """Register cleanup handler on first use."""
        if not cls._initialized:
            atexit.register(cls.shutdown)
            cls._initialized = True

    @classmethod
    def setup(
        cls,
        filename: str = APP_LOG_PATH,
        level: int = logging.DEBUG,
        fmt: str = DEFAULT_FORMAT,
        capture_stdout: bool = False,
        capture_stderr: bool = True,
        console_output: bool = True,
        console_level: int | None = None,
        enable_crash_handler: bool = True,
        crash_log_path: str = CRASH_LOG_PATH,
        include_locals_in_crash: bool = True,
    ) -> None:
        """
        Setup root logger for entire application.

        Call once at startup. After this, all modules can use:
            logger = logging.getLogger(__name__)

        Args:
            filename: Log file path
            level: Logging level for all loggers
            fmt: Log format string
            capture_stdout: Redirect stdout to logger
            capture_stderr: Redirect stderr to logger
            console_output: Also print logs to console
            console_level: Console log level (defaults to same as level)
            enable_crash_handler: Enable crash handler for unhandled exceptions
            crash_log_path: Path to write crash logs
            include_locals_in_crash: Include local variables in crash logs
        """
        # Install crash handler FIRST (before anything else can fail)
        if enable_crash_handler:
            cls._crash_handler = CrashHandler.install(
                crash_log_path=crash_log_path,
                include_locals=include_locals_in_crash,
            )

        cls._ensure_initialized()

        # Store original streams before any redirection
        if cls._original_stdout is None:
            cls._original_stdout = sys.stdout
        if cls._original_stderr is None:
            cls._original_stderr = sys.stderr

        # Get root logger
        root = logging.getLogger()

        # Don't add duplicate handlers
        if root.handlers:
            logging.getLogger(__name__).warning(
                "Root logger already has handlers; skipping LogManager.setup()"
            )
            return

        root.setLevel(level)

        # Create async file handler
        file_handler = ThreadedFileHandler(filename, fmt=fmt)
        cls._handlers["root"] = file_handler

        # Create queue handler that feeds the file handler
        queue_handler = QueueHandler(file_handler.queue, level)
        root.addHandler(queue_handler)

        # Add console handler
        if console_output:
            cls._add_console_handler(root, console_level or level, fmt)

        # Suppress verbose third-party library debug logs
        for noisy in ("urllib3", "websocket", "PIL"):
            logging.getLogger(noisy).setLevel(logging.WARNING)

        # Capture stdout/stderr (after console handler is set up)
        if capture_stdout:
            cls.redirect_stdout()
        if capture_stderr:
            cls.redirect_stderr()

        # Log startup
        logging.getLogger(__name__).info(
            "Logging initialized - crash logs: %s", crash_log_path
        )

    @classmethod
    def _add_console_handler(cls, logger: logging.Logger, level: int, fmt: str) -> None:
        """Add a console handler that prints to original stdout."""
        # Use original stdout to avoid recursion if stdout is redirected
        stream = cls._original_stdout or sys.stdout

        console_handler = logging.StreamHandler(stream)
        console_handler.setLevel(level)
        console_handler.setFormatter(logging.Formatter(fmt))

        # Filter out stderr logger to avoid double printing
        console_handler.addFilter(_ExcludeStreamLoggers())

        logger.addHandler(console_handler)

    @classmethod
    def get_logger(
        cls,
        name: str,
        filename: str | None = None,
        level: int = logging.INFO,
        fmt: str = DEFAULT_FORMAT,
    ) -> logging.Logger:
        """
        Get or create a named logger with its own file output.

        Args:
            name: Logger name
            filename: Log file path (defaults to LOG_DIR/{name}.log)
            level: Logging level
            fmt: Log format string

        Returns:
            Configured Logger instance
        """
        cls._ensure_initialized()

        logger = logging.getLogger(name)

        # Don't add duplicate handlers
        if logger.handlers:
            return logger

        logger.setLevel(level)

        # Create async file handler
        if filename is None:
            filename = str(LOG_DIR / f"{name}.log")

        file_handler = ThreadedFileHandler(filename, fmt=fmt)
        cls._handlers[name] = file_handler

        # Create queue handler that feeds the file handler
        queue_handler = QueueHandler(file_handler.queue, level)
        logger.addHandler(queue_handler)

        # Don't propagate to root (has its own file)
        logger.propagate = False

        return logger

    @classmethod
    def redirect_stdout(cls, logger_name: str = "stdout") -> None:
        """
        Redirect stdout to logger.

        Captures print() statements and subprocess output.
        """
        logger = logging.getLogger(logger_name)
        sys.stdout = StreamToLogger(logger, logging.INFO, cls._original_stdout)

    @classmethod
    def redirect_stderr(cls, logger_name: str = "stderr") -> None:
        """
        Redirect stderr to logger.

        Captures X11 errors, warnings, and subprocess errors.
        """
        logger = logging.getLogger(logger_name)
        sys.stderr = StreamToLogger(logger, logging.WARNING, cls._original_stderr)

    @classmethod
    def restore_streams(cls) -> None:
        """Restore original stdout/stderr."""
        if cls._original_stdout:
            sys.stdout = cls._original_stdout
        if cls._original_stderr:
            sys.stderr = cls._original_stderr

    @classmethod
    def shutdown(cls) -> None:
        """Close all handlers. Called automatically on exit."""
        # Restore original streams
        cls.restore_streams()

        # Close handlers
        for handler in cls._handlers.values():
            handler.close()
        cls._handlers.clear()

        # Uninstall crash handler
        if cls._crash_handler:
            cls._crash_handler.uninstall()
            cls._crash_handler = None


def setup_logging(
    filename: str = APP_LOG_PATH,
    level: int = logging.DEBUG,
    fmt: str = DEFAULT_FORMAT,
    capture_stdout: bool = False,
    capture_stderr: bool = True,
    console_output: bool = True,
    console_level: int | None = None,
    enable_crash_handler: bool = True,
    crash_log_path: str = CRASH_LOG_PATH,
    include_locals_in_crash: bool = True,
) -> None:
    """
    Setup logging for entire application.

    Call once at startup. After this, all modules can use:
        import logging
        logger = logging.getLogger(__name__)

    Args:
        filename: Log file path
        level: Logging level
        fmt: Log format string
        capture_stdout: Redirect stdout (print statements) to logger
        capture_stderr: Redirect stderr (X11 errors, warnings) to logger
        console_output: Also print logs to console/terminal
        console_level: Console log level (defaults to same as level)
        enable_crash_handler: Enable crash handler for unhandled exceptions
        crash_log_path: Path to write crash logs
        include_locals_in_crash: Include local variables in crash logs
    """
    LogManager.setup(
        filename=filename,
        level=level,
        fmt=fmt,
        capture_stdout=capture_stdout,
        capture_stderr=capture_stderr,
        console_output=console_output,
        console_level=console_level,
        enable_crash_handler=enable_crash_handler,
        crash_log_path=crash_log_path,
        include_locals_in_crash=include_locals_in_crash,
    )


def get_logger(
    name: str,
    filename: str | None = None,
    level: int = logging.INFO,
    fmt: str = DEFAULT_FORMAT,
) -> logging.Logger:
    """
    Get or create a logger with its own file output.

    Args:
        name: Logger name
        filename: Log file path (defaults to LOG_DIR/{name}.log)
        level: Logging level
        fmt: Log format string

    Returns:
        Configured Logger instance
    """
    return LogManager.get_logger(name, filename, level, fmt)


def install_crash_handler(
    crash_log_path: str = CRASH_LOG_PATH,
    fault_log_path: str = FAULT_LOG_PATH,
    include_locals: bool = True,
    exit_on_crash: bool = True,
) -> CrashHandler:
    """
    Install crash handler without full logging setup.

    Use this if you want crash handling before logging is configured.
    Call at the very beginning of your main.py.

    Args:
        crash_log_path: Path to write Python exception logs
        fault_log_path: Path to write C-level fault logs
        include_locals: Include local variables in traceback
        exit_on_crash: Force process exit after logging crash (for systemd restart)

    Returns:
        CrashHandler instance
    """
    return CrashHandler.install(
        crash_log_path, fault_log_path, include_locals, exit_on_crash
    )
