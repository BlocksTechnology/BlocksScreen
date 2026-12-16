"""Persist a held Klipper restart across BlocksScreen restarts within one boot."""

import logging
import pathlib

_logger = logging.getLogger(__name__)

BOOT_ID_PATH = pathlib.Path("/proc/sys/kernel/random/boot_id")
DEFAULT_PATH = (
    pathlib.Path.home() / ".cache" / "blockscreen" / "klipper-restart-pending"
)


class RestartMarker:
    """File holding the boot id of a pending restart; a reboot makes it stale."""

    def __init__(
        self,
        path: pathlib.Path = DEFAULT_PATH,
        boot_id_path: pathlib.Path = BOOT_ID_PATH,
    ) -> None:
        self.path = path
        self._boot_id_path = boot_id_path

    def _boot_id(self) -> str:
        try:
            return self._boot_id_path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def set(self) -> None:
        """Record that Klipper still has to reload printer.cfg this boot."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(self._boot_id(), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as e:
            _logger.warning("Cannot save the pending Klipper restart: %s", e)

    def clear(self) -> None:
        """Forget the pending restart."""
        try:
            self.path.unlink(missing_ok=True)
        except OSError as e:
            _logger.warning("Cannot clear the pending Klipper restart: %s", e)

    def pending(self) -> bool:
        """True if a restart was held earlier in this boot and never ran."""
        try:
            saved = self.path.read_text(encoding="utf-8").strip()
        except OSError:
            return False
        # Klipper starts fresh on every boot and reads the rewritten printer.cfg
        if saved != self._boot_id() or not saved:
            self.clear()
            return False
        return True
