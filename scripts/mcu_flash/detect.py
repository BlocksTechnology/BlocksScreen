"""Which boards are present and what they run, found without touching any of them.

`observe` reads Moonraker, `/dev/serial/by-id` and USB sysfs: no sudo, no bus query,
no port opened. `match` turns those facts into plan Detections and is pure.
Boards are named by the `[mcu ...]` section Klipper itself uses, never guessed by chip.
"""

from __future__ import annotations

import http.client
import logging
import urllib.parse
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from fnmatch import fnmatchcase
from pathlib import Path

from mcu_flash.inventory import Board
from mcu_flash.model import Detection, Iface
from mcu_versions import moonraker_get

_LOG = logging.getLogger("mcu_flash.detect")

MOONRAKER_URL = "http://127.0.0.1:7125"
SERIAL_BY_ID = Path("/dev/serial/by-id")
USB_SYSFS = Path("/sys/bus/usb/devices")
HOST_MCU_BINARY = Path("/usr/local/bin/klipper_mcu")


@dataclass(frozen=True)
class KlipperMcu:
    """One `[mcu ...]` section as the running Klipper reports it."""

    section: str
    version: str = ""  # empty until the MCU has connected
    canbus_uuid: str = ""
    serial: str = ""


@dataclass(frozen=True)
class UsbDevice:
    """A USB device in sysfs; `path` is the bus-port name dfu-util `--path` takes."""

    path: str
    vidpid: str
    serial: str = ""
    interfaces: tuple[str, ...] = ()


@dataclass(frozen=True)
class Observations:
    """Everything `scan` saw, before any matching."""

    host_version: str = ""
    klippy_state: str = ""
    print_state: str = ""
    idle_state: str = ""  # idle_timeout: Idle, Ready, or Printing (any gcode running)
    mcus: tuple[KlipperMcu, ...] = ()
    serial_paths: tuple[str, ...] = ()
    usb: tuple[UsbDevice, ...] = ()
    host_mcu_installed: bool = False
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        """JSON-ready form."""
        return asdict(self)


@dataclass(frozen=True)
class KlipperView:
    """What Moonraker says about Klipper and its MCUs."""

    host_version: str
    klippy_state: str
    print_state: str
    idle_state: str
    mcus: tuple[KlipperMcu, ...]


def parse_klipper(info: dict, objects: Sequence[str], status: dict) -> KlipperView:
    """Klipper state and MCUs from the three Moonraker replies."""
    settings = (status.get("configfile") or {}).get("settings") or {}
    mcus = []
    for section in objects:
        if section != "mcu" and not section.startswith("mcu "):
            continue
        cfg = settings.get(section.lower()) or {}
        mcus.append(
            KlipperMcu(
                section=section,
                version=(status.get(section) or {}).get("mcu_version") or "",
                canbus_uuid=str(cfg.get("canbus_uuid") or ""),
                serial=str(cfg.get("serial") or ""),
            )
        )
    return KlipperView(
        host_version=info.get("software_version", ""),
        klippy_state=info.get("state", ""),
        print_state=(status.get("print_stats") or {}).get("state", ""),
        idle_state=(status.get("idle_timeout") or {}).get("state", ""),
        mcus=tuple(mcus),
    )


def _query_klipper(base_url: str, timeout: float) -> KlipperView:
    info = moonraker_get(base_url, "/printer/info", timeout)
    objects = moonraker_get(base_url, "/printer/objects/list", timeout)["objects"]
    wanted = ["configfile=settings", "print_stats=state", "idle_timeout=state"] + [
        f"{urllib.parse.quote(o)}=mcu_version"
        for o in objects
        if o == "mcu" or o.startswith("mcu ")
    ]
    query = "/printer/objects/query?" + "&".join(wanted)
    status = moonraker_get(base_url, query, timeout)["status"]
    return parse_klipper(info, objects, status)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def read_usb_sysfs(root: Path) -> tuple[UsbDevice, ...]:
    """USB devices under `root`; interface names carry the DFU memory layout."""
    devices = []
    for dev in sorted(root.glob("*")):
        vid, pid = _read(dev / "idVendor"), _read(dev / "idProduct")
        if not vid or not pid:
            continue  # an interface entry such as `1-1:1.0`, not a device
        interfaces = tuple(
            name
            for name in (_read(p) for p in sorted(dev.glob(f"{dev.name}:*/interface")))
            if name
        )
        devices.append(
            UsbDevice(
                dev.name, f"{vid}:{pid}".lower(), _read(dev / "serial"), interfaces
            )
        )
    return tuple(devices)


def observe(
    base_url: str = MOONRAKER_URL,
    *,
    timeout: float = 5.0,
    serial_dir: Path = SERIAL_BY_ID,
    usb_root: Path = USB_SYSFS,
    host_mcu: Path = HOST_MCU_BINARY,
) -> Observations:
    """Read every source; a source that fails is reported, never fatal."""
    errors: list[str] = []
    view = KlipperView("", "", "", "", ())
    try:
        view = _query_klipper(base_url, timeout)
    except (
        OSError,  # URLError and socket timeouts included
        http.client.HTTPException,  # e.g. IncompleteRead on a cut reply
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ) as exc:
        # Type/AttributeError: a reply of the wrong shape, e.g. a list for a dict.
        errors.append(f"moonraker: {exc!r}")
        _LOG.warning("Moonraker query failed: %r", exc)
    serials: tuple[str, ...] = ()
    try:
        if serial_dir.is_dir():
            serials = tuple(sorted(str(p) for p in serial_dir.iterdir()))
    except OSError as exc:
        errors.append(f"{serial_dir}: {exc}")
    return Observations(
        host_version=view.host_version,
        klippy_state=view.klippy_state,
        print_state=view.print_state,
        idle_state=view.idle_state,
        mcus=view.mcus,
        serial_paths=serials,
        usb=read_usb_sysfs(usb_root),
        host_mcu_installed=host_mcu.exists(),
        errors=tuple(errors),
    )


def _rom_ids(board: Board) -> list[tuple[Iface, str, str]]:
    """ROM bootloader ids a board may show, most specific first."""
    meta = board.meta
    ids = [
        (Iface.DFU, meta.get("dfu", ""), meta.get("dfu_mem", "")),
        (Iface.DFU, meta.get("katapult_dfu", ""), meta.get("katapult_dfu_mem", "")),
        (Iface.BOOTSEL, meta.get("bootsel", ""), ""),
        (Iface.BOOTSEL, meta.get("katapult_bootsel", ""), ""),
    ]
    return [(i, v.lower(), m) for i, v, m in ids if v]


def _layout_fits(mem: str, interfaces: Iterable[str]) -> bool:
    """True when `mem` equals whole `/`-separated segments of one DFU interface name."""
    want = [seg.strip() for seg in mem.split("/")]
    for name in interfaces:
        have = [seg.strip() for seg in name.split("/")]
        if any(
            have[i : i + len(want)] == want for i in range(len(have) - len(want) + 1)
        ):
            return True
    return False


def _claim_rom(
    boards: Sequence[Board], usb: Iterable[UsbDevice], live: set[str]
) -> dict[str, Detection]:
    """Boards in a ROM bootloader, claimed only where board and device pair up uniquely."""
    free = list(usb)
    found: dict[str, Detection] = {}
    settled = set(live)  # live, claimed, or ambiguous and never guessed
    # A memory-layout match is more specific than a bare vid:pid, so its tier goes first.
    for specific in (True, False):
        hits: dict[str, list[tuple[Iface, UsbDevice]]] = {}
        claimants: dict[str, set[str]] = {}  # device path -> boards it could be
        for board in boards:
            is_open = board.name not in settled
            if not is_open and not specific:
                continue
            for iface, vidpid, mem in _rom_ids(board):
                for dev in free:
                    if dev.vidpid != vidpid:
                        continue
                    if specific and not (mem and _layout_fits(mem, dev.interfaces)):
                        continue
                    # Tier 1: a device fitting a live board's layout is another unit of it.
                    # Tier 2: every open board with this vid:pid is a rival, layout or not.
                    claimants.setdefault(dev.path, set()).add(board.name)
                    if is_open and (specific or not mem):
                        hits.setdefault(board.name, []).append((iface, dev))
        for name, pairs in hits.items():
            settled.add(name)
            iface, dev = pairs[0]
            unique = {d.path for _, d in pairs} == {dev.path}
            if unique and claimants[dev.path] == {name}:
                found[name] = Detection(name, iface, dev.path)
        free = [d for d in free if d.path not in claimants]
    return found


def _from_klipper(board: Board, mcu: KlipperMcu) -> Detection | None:
    # Shutdown or error still reports what identify read; a board never reached is null.
    version = mcu.version
    if board.mach == "linux":
        return Detection(board.name, Iface.LINUX, board.meta.get("linux", ""), version)
    if mcu.canbus_uuid:
        return Detection(board.name, Iface.CAN, mcu.canbus_uuid, version)
    if mcu.serial:
        return Detection(board.name, Iface.USB, mcu.serial, version)
    return None


def _serial_glob(board: Board) -> str:
    """Casefolded by-id glob of a USB-serial board running Klipper, or empty."""
    if board.kconfig.get("CONFIG_USBSERIAL") != "y":
        return ""  # a CAN or USB-to-CAN build never shows a by-id serial path
    name = Path(board.meta.get("serial", "")).name.casefold()
    return name.replace("usb-katapult_", "usb-klipper_")


def _claim_serial(boards: Sequence[Board], paths: Sequence[str]) -> dict[str, str]:
    """By-id path per board, only where exactly one path fits and no other board wants it."""
    globs = {b.name: _serial_glob(b) for b in boards}
    hits = {
        name: [p for p in paths if fnmatchcase(Path(p).name.casefold(), glob)]
        for name, glob in globs.items()
        if glob
    }
    owners = Counter(p for ps in hits.values() for p in ps)
    return {n: ps[0] for n, ps in hits.items() if len(ps) == 1 and owners[ps[0]] == 1}


def _katapult_twin(mcu: KlipperMcu | None, paths: Sequence[str]) -> str:
    """The by-id path Klipper's serial device takes once the board waits in Katapult."""
    if mcu is None or not mcu.serial:
        return ""
    name = Path(mcu.serial).name.casefold()
    if not name.startswith("usb-klipper_"):
        return ""
    twin = "usb-katapult_" + name.removeprefix("usb-klipper_")
    return next((p for p in paths if Path(p).name.casefold() == twin), "")


def match(boards: Sequence[Board], obs: Observations) -> list[Detection]:
    """Detections in inventory order: ROM, then Katapult, then what Klipper reports."""
    ready = obs.klippy_state == "ready"
    by_section = {m.section.casefold(): m for m in obs.mcus}
    sections = {b.name: b.meta.get("klipper_section", "").casefold() for b in boards}
    live = {n for n, sec in sections.items() if ready and sec in by_section}
    rom = _claim_rom(boards, obs.usb, live)
    # A path Klipper has bound belongs to that section, never to a glob.
    bound = {m.serial for m in obs.mcus if m.serial}
    globbed = _claim_serial(boards, [p for p in obs.serial_paths if p not in bound])
    found: list[Detection] = []
    for board in boards:
        mcu = by_section.get(sections[board.name])
        kat = _katapult_twin(mcu, obs.serial_paths)
        det: Detection | None
        if board.name in rom:
            det = rom[board.name]
        elif kat:
            det = Detection(board.name, Iface.USB, kat, in_katapult=True)
        else:
            det = _from_klipper(board, mcu) if mcu else None
            if det is None and board.mach == "linux" and obs.host_mcu_installed:
                det = Detection(board.name, Iface.LINUX, board.meta.get("linux", ""))
            if det is None and board.name in globbed:
                det = Detection(board.name, Iface.USB, globbed[board.name])
        if det is not None:
            found.append(det)
    return found
