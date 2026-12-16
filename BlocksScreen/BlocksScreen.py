import logging
import os
import shlex
import shutil
import signal
import socket
import subprocess  # nosec B404
import sys
import threading
import typing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from configfile import get_configparser
from lib.klipper_message_filter import Severity  # noqa: E402
from lib.panels.mainWindow import MainWindow  # noqa: E402
from logger import (
    APP_LOG_PATH,
    CrashHandler,
    LogManager,
    install_crash_handler,
    setup_logging,
)
from PyQt6 import QtCore, QtGui, QtWidgets  # noqa: E402
from tools.configuration_manager import DeviceConfigManager, DeviceConfigWatcher

install_crash_handler()

_SPLASH_CACHE = Path("/home/blocks/.cache/blockscreen/splash.raw")
_SPLASH_PNG = Path("/home/blocks/.cache/blockscreen/splash.png")
_FB0 = Path("/dev/fb0")
_BOOT_CACHE = _SPLASH_CACHE.parent
_BS_REPO = Path(__file__).resolve().parent.parent

_LOGO: Path | None = next(
    (
        p
        for p in [
            Path(__file__).parent / "lib/ui/resources/media/logoblocks400x300.png",
            Path(__file__).parent / "lib/ui/resources/media/logoblocks.png",
            Path(__file__).parent / "lib/ui/resources/media/graphics/logo_blocks.png",
        ]
        if p.exists()
    ),
    None,
)


class BlocksScreenApp(QtWidgets.QApplication):
    """Application object; PyQt hands slot and event exceptions to CrashHandler's excepthook."""


QtGui.QGuiApplication.setAttribute(
    QtCore.Qt.ApplicationAttribute.AA_SynthesizeMouseForUnhandledTouchEvents,
    True,
)
QtGui.QGuiApplication.setAttribute(
    QtCore.Qt.ApplicationAttribute.AA_SynthesizeTouchForUnhandledMouseEvents,
    True,
)

RED = "\033[31m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RESET = "\033[0m"


def _write_splash_to_fb0() -> None:
    """Write the precomputed splash to fb0 on SIGTERM, before window teardown."""
    try:
        if _SPLASH_CACHE.exists():
            _FB0.write_bytes(_SPLASH_CACHE.read_bytes())
    except OSError as exc:
        logging.getLogger(__name__).warning("splash write to fb0 failed: %s", exc)


def show_splash() -> QtWidgets.QSplashScreen:
    """Show a fullscreen splash at once; the caller runs finish(main_window) on it."""
    screen = QtWidgets.QApplication.primaryScreen()
    geom = screen.geometry() if screen is not None else None

    if _SPLASH_PNG.exists() and geom is not None:
        # Re-use the PIL-rendered PNG so both splashes are pixel-identical.
        bg = QtGui.QPixmap(str(_SPLASH_PNG)).scaled(
            geom.size(),
            QtCore.Qt.AspectRatioMode.IgnoreAspectRatio,
            QtCore.Qt.TransformationMode.SmoothTransformation,
        )
        splash = QtWidgets.QSplashScreen(bg, QtCore.Qt.WindowType.WindowStaysOnTopHint)
        splash.setGeometry(geom)
    else:
        # Fallback: render in Qt when no cached PNG exists yet.
        logo = QtGui.QPixmap(str(_LOGO)) if _LOGO is not None else QtGui.QPixmap()
        if geom is not None:
            if not logo.isNull():
                max_w = min(geom.width() // 2, 600)
                max_h = min(geom.height() // 2, 400)
                lw, lh = logo.width(), logo.height()
                if lw > 0 and lh > 0:
                    scale = min(max_w / lw, max_h / lh, 1.0)
                    if scale < 1.0:
                        logo = logo.scaled(
                            int(lw * scale),
                            int(lh * scale),
                            QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                            QtCore.Qt.TransformationMode.SmoothTransformation,
                        )
            bg = QtGui.QPixmap(geom.size())
            bg.fill(QtGui.QColor(20, 20, 20))
            painter = QtGui.QPainter(bg)
            lx = (bg.width() - logo.width()) // 2
            ly = (bg.height() - logo.height()) // 2
            if not logo.isNull():
                painter.drawPixmap(lx, ly, logo)
            painter.setFont(QtGui.QFont("DejaVu Sans", 14))
            painter.setPen(QtGui.QColor(180, 180, 180))
            painter.drawText(
                0,
                ly + logo.height() + 24,
                bg.width(),
                32,
                QtCore.Qt.AlignmentFlag.AlignHCenter,
                "Starting ...",
            )
            painter.end()
            splash = QtWidgets.QSplashScreen(
                bg, QtCore.Qt.WindowType.WindowStaysOnTopHint
            )
            splash.setGeometry(geom)
        else:
            splash = QtWidgets.QSplashScreen(
                logo, QtCore.Qt.WindowType.WindowStaysOnTopHint
            )
    splash.show()
    QtWidgets.QApplication.processEvents()
    return splash


def _setup_sigterm(app: BlocksScreenApp) -> None:
    def _do_shutdown() -> None:
        logging.getLogger(__name__).info("SIGTERM: showing restart splash before exit")
        # Cover the live UI before the multi-second teardown freezes its last frame.
        try:
            show_splash()
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).warning("restart splash failed: %s", exc)
        _write_splash_to_fb0()
        app.quit()

    def _handler(__signum: int, __frame: typing.Any) -> None:
        # Defer off the signal trampoline: inline paint reenters Qt mid-paint and SEGVs.
        QtCore.QTimer.singleShot(0, _do_shutdown)

    signal.signal(signal.SIGTERM, _handler)


def on_quit() -> None:
    # Daemon threads alive here can emit into widgets sip destroys at exit (the stop SEGV).
    _alive = [t.name for t in threading.enumerate() if t is not threading.main_thread()]
    logging.info("Final exit cleanup, threads still alive: %s", _alive)
    LogManager.shutdown()


conf_man: DeviceConfigManager | None = None
device_watcher: DeviceConfigWatcher | None = None


def initialize_conf_manager() -> None:
    global conf_man
    try:
        logging.info("[DeviceConfigManager] Initializing...")
        conf_man = DeviceConfigManager(get_configparser())
    except Exception as e:
        logging.error(
            "Caught Exception on configuration_manager tool: %s" % e, exc_info=True
        )


def _seed_variables(main_window: MainWindow, manager: DeviceConfigManager) -> None:
    """SAVE_VARIABLE repo keys Klipper lacks: a file append is lost on its next save."""
    defaults = manager.variable_defaults()
    sent: set[str] = set()

    def _on_update(status: dict) -> None:
        live = status.get("variables")
        if live is None:
            return
        for key in defaults.keys() - live.keys() - sent:
            sent.add(key)
            logging.info("Seeding Klipper variable %s = %s", key, defaults[key])
            main_window.run_gcode_signal.emit(
                f"SAVE_VARIABLE VARIABLE={key} VALUE={shlex.quote(defaults[key])}"
            )

    def _on_state(_state: str) -> None:
        # Emits are change-only and a fast restart emits just "ready": clear on any.
        sent.clear()

    main_window.printer.save_variables_update.connect(_on_update)
    main_window.ws.klippy_state_signal.connect(_on_state)


def _sd_notify(msg: str) -> None:
    sock_path = os.environ.get("NOTIFY_SOCKET", "")
    if not sock_path:
        return
    if sock_path.startswith("@"):
        sock_path = "\0" + sock_path[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.sendto(msg.encode(), sock_path)
    except OSError as exc:
        logging.getLogger(__name__).warning("sd_notify(%s) failed: %s", msg, exc)


def _setup_watchdog() -> None:
    """Ping the systemd watchdog from the Qt event loop.

    A frozen UI then stops the pings so WatchdogSec restarts it; a thread would not.
    The interval is half WATCHDOG_USEC, else 15 s.
    """
    usec = os.environ.get("WATCHDOG_USEC", "")
    try:
        interval_ms = int(usec) // 2000 if usec else 15000
    except ValueError:
        interval_ms = 15000
    interval_ms = max(1000, interval_ms)
    _sd_notify("WATCHDOG=1")
    timer = QtCore.QTimer(QtWidgets.QApplication.instance())
    timer.timeout.connect(lambda: _sd_notify("WATCHDOG=1"))
    timer.start(interval_ms)


def _record_boot_success() -> None:
    """Mark this commit known-good and clear the boot counter.

    BlocksScreen-start.sh reads both to roll back a crash-looping update.
    """
    log = logging.getLogger(__name__)
    if CrashHandler.bless_withheld():
        log.warning("record_boot_success: run degraded by repeated faults, not blessed")
        return
    try:
        _git = shutil.which("git") or "/usr/bin/git"
        head = subprocess.run(  # nosec B603
            [_git, "-C", str(_BS_REPO), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.strip()
    except (subprocess.SubprocessError, OSError) as exc:
        log.warning("record_boot_success: git rev-parse failed: %s", exc)
        return
    if not head:
        return
    try:
        _BOOT_CACHE.mkdir(parents=True, exist_ok=True)
        marker = _BOOT_CACHE / "last_good_commit"
        try:
            already = marker.read_text().strip()
        except OSError:
            already = ""
        # Rewrite the commit marker only on change, sparing an SD write per boot.
        writes = [("boot_attempts", "0\n")]
        if already != head:
            writes.append(("last_good_commit", head + "\n"))
        for name, text in writes:
            tmp = _BOOT_CACHE / f".{name}.tmp"
            tmp.write_text(text)
            os.replace(tmp, _BOOT_CACHE / name)
    except OSError as exc:
        log.warning("record_boot_success: write failed %s", exc)


def _force_screen_refresh() -> None:
    """Repaint so a restarted GUI shows over the frozen feh splash; no-op on cold boot.

    X.Org outlives Qt restarts, so the new window gets no Expose and is never flushed.
    """
    if not os.environ.get("DISPLAY"):
        return
    xrefresh = shutil.which("xrefresh")
    if not xrefresh:
        return
    try:
        subprocess.run([xrefresh], timeout=5, check=False)  # nosec B603
    except (subprocess.SubprocessError, OSError) as exc:
        logging.getLogger(__name__).warning("xrefresh failed: %s", exc)


class _FirstPaintRefresh(QtCore.QObject):
    """Run :func:`_force_screen_refresh` once on the window's first paint, then detach.

    Deferred via ``singleShot(0)`` so xrefresh never blocks the paint handler.
    """

    def __init__(self, target: QtCore.QObject) -> None:
        super().__init__(target)
        target.installEventFilter(self)

    def eventFilter(self, a0: QtCore.QObject | None, a1: QtCore.QEvent | None) -> bool:
        if a1 is not None and a1.type() == QtCore.QEvent.Type.Paint:
            if a0 is not None:
                a0.removeEventFilter(self)
            QtCore.QTimer.singleShot(0, _force_screen_refresh)
        return False


if __name__ == "__main__":
    setup_logging(
        filename=APP_LOG_PATH,
        level=logging.INFO,
        console_output=True,
        console_level=logging.INFO,
        capture_stderr=True,
        capture_stdout=False,
    )
    _logger = logging.getLogger(__name__)
    _logger.info("============ BlocksScreen Initializing ============")

    initialize_conf_manager()
    BlocksScreen = BlocksScreenApp([])
    BlocksScreen.setApplicationName("BlocksScreen")
    BlocksScreen.setApplicationDisplayName("BlocksScreen")
    BlocksScreen.setDesktopFileName("BlocksScreen")
    _splash = show_splash()
    main_window = MainWindow()

    if conf_man is not None:
        if conf_man.boot_changed or main_window.restart_held_by_last_run():
            # Klipper may predate the boot config sync; restart it once that is safe.
            main_window.request_klipper_restart()
        _seed_variables(main_window, conf_man)
        if notice := conf_man.replaced_notice():
            main_window.show_notifications.emit(
                "configurator", notice, Severity.WARNING.value, False
            )
        # Hotplug: printer.cfg follows plugged-in devices and Klipper reloads it.
        # Optional: without it the screen works, just without hotplug.
        try:
            _logger.info("[DEVICE WATCHER] Initializing...")
            device_watcher = DeviceConfigWatcher(conf_man, parent=main_window)
            device_watcher.config_changed.connect(main_window.on_device_config_changed)
            device_watcher.confirmation_required.connect(
                main_window.on_device_confirmation_required
            )
            main_window.device_config_accepted.connect(device_watcher.accept)
            main_window.device_config_declined.connect(device_watcher.decline)
            device_watcher.start()
            BlocksScreen.aboutToQuit.connect(device_watcher.stop)
        except Exception as e:  # noqa: BLE001
            _logger.error("Device hotplug disabled: %s", e, exc_info=True)
    main_window.notify_selfheal_fault()
    BlocksScreen.processEvents()
    BlocksScreen.aboutToQuit.connect(on_quit)
    _setup_sigterm(BlocksScreen)

    # Parented to main_window so it lives as long as the window.
    _FirstPaintRefresh(main_window)
    main_window.show()
    CrashHandler.mark_window_up()
    _splash.finish(main_window)
    _sd_notify("READY=1")
    _setup_watchdog()
    # Fallback: fixed nudges still cover a very slow first paint.
    QtCore.QTimer.singleShot(300, _force_screen_refresh)
    QtCore.QTimer.singleShot(1500, _force_screen_refresh)
    QtCore.QTimer.singleShot(5000, _record_boot_success)
    sys.exit(BlocksScreen.exec())
