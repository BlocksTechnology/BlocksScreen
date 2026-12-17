"""Decide every write before any write: which boards, by which path, in what order.

Pure: the same inventory, detections and options always give the same plan.
Selection, version skip and bridge-last order follow flash_mcus.sh `cmd_flash`.
A board that needs someone present is deferred, so the rest of the fleet still updates;
a board the operator named is refused instead, and any refusal stops the whole plan.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from enum import StrEnum

from mcu_flash.inventory import Board, parse_int
from mcu_flash.model import Detection, Iface, in_bootloader, in_rom
from mcu_versions import versions_match


class Action(StrEnum):
    """What gets written, and by which bootloader."""

    KATAPULT = "katapult"  # app only, through Katapult over CAN or USB
    ROM_APP = "rom-app"  # app only, by the ROM bootloader at the boot address
    ROM_FULL = "rom-full"  # Katapult plus app in one ROM write: first flash or recovery
    HOST = "host"  # Linux host MCU binary


@dataclass(frozen=True)
class Step:
    """One write the runner performs, in plan order."""

    name: str
    iface: Iface
    device: str
    action: Action
    current_version: str
    bridge: bool
    needs_person: bool
    write_addr: int | None


@dataclass(frozen=True)
class Note:
    """A board left out of the steps, and why."""

    name: str
    reason: str


@dataclass(frozen=True)
class Plan:
    """Steps to run; any refusal means nothing runs, deferred boards wait for a person."""

    source_version: str
    steps: tuple[Step, ...]
    skipped: tuple[Note, ...]
    refused: tuple[Note, ...]
    deferred: tuple[Note, ...] = ()

    @property
    def ok(self) -> bool:
        """True when the runner may apply the steps."""
        return not self.refused

    def to_dict(self) -> dict:
        """JSON-ready form; addresses as hex strings."""
        steps = []
        for step in self.steps:
            item = asdict(step)
            item["write_addr"] = (
                None if step.write_addr is None else f"0x{step.write_addr:x}"
            )
            steps.append(item)
        return {
            "ok": self.ok,
            "source_version": self.source_version,
            "steps": steps,
            "skipped": [asdict(n) for n in self.skipped],
            "refused": [asdict(n) for n in self.refused],
            "deferred": [asdict(n) for n in self.deferred],
        }


def _select(
    boards: dict[str, Board], detections: Sequence[Detection], names: Sequence[str]
) -> tuple[list[Detection], list[Note], list[Note]]:
    """Rows to consider, undetected boards, refusals for unmatched requests."""
    if not names:
        seen = {d.name for d in detections}
        missing = [Note(n, "not detected") for n in boards if n not in seen]
        return list(detections), missing, []
    remaining = list(detections)
    rows: list[Detection] = []
    refused: list[Note] = []
    asked: set[str] = set()
    for req in names:
        if req.casefold() in asked:
            refused.append(Note(req, "named twice"))
            continue
        asked.add(req.casefold())
        match = next((d for d in remaining if d.name.lower() == req.lower()), None)
        if match is not None:
            remaining.remove(match)
            rows.append(match)
        elif req.lower() in {n.lower() for n in boards}:
            refused.append(Note(req, "requested but not detected"))
        else:
            refused.append(Note(req, "no board config with this name"))
    return rows, [], refused


def _classify(board: Board, det: Detection) -> tuple[Action, int | None, str]:
    """Action, ROM write address, and a refusal reason ('' when fine)."""
    if det.iface in (Iface.CAN, Iface.USB):
        return Action.KATAPULT, None, ""
    if det.iface is Iface.LINUX:
        if board.mach != "linux":
            return Action.HOST, None, "linux interface on a non-Linux config"
        return Action.HOST, None, ""
    want = "stm32" if det.iface is Iface.DFU else "rp2040"
    if board.mach != want:
        return (
            Action.ROM_APP,
            None,
            f"{det.iface} needs a {want} config, not {board.mach}",
        )
    if not board.behind_bootloader:
        if det.iface is Iface.BOOTSEL:
            return Action.ROM_APP, None, ""
        addr = board.app_addr
        if addr is None:
            return Action.ROM_APP, None, "config lacks CONFIG_FLASH_APPLICATION_ADDRESS"
        meta_addr = parse_int(board.meta.get("dfu_addr"))
        if meta_addr is not None and meta_addr != addr:
            return (
                Action.ROM_APP,
                addr,
                f"dfu_addr 0x{meta_addr:x} disagrees with the app address 0x{addr:x}",
            )
        return Action.ROM_APP, addr, ""
    if board.katapult_kconfig is None:
        return (
            Action.ROM_FULL,
            None,
            f"app sits behind Katapult but {board.name}.katapult.config is missing",
        )
    if det.iface is Iface.BOOTSEL:
        return Action.ROM_FULL, None, ""
    boot = parse_int(board.katapult_kconfig.get("CONFIG_FLASH_BOOT_ADDRESS"))
    if boot is None:
        return Action.ROM_FULL, None, "Katapult config lacks CONFIG_FLASH_BOOT_ADDRESS"
    return Action.ROM_FULL, boot, ""


# Klipper print_stats states in which no print is running or paused.
IDLE_PRINT_STATES = frozenset({"standby", "complete", "cancelled", "error"})
# Klipper idle_timeout states in which no gcode is running ("Printing" covers macros).
IDLE_TOOLHEAD_STATES = frozenset({"Idle", "Ready"})
# Klippy states that run no job; a shutdown mid-print leaves print_stats "paused".
HALTED_KLIPPY_STATES = frozenset({"shutdown", "error"})


def _busy_reason(klippy_state: str, print_state: str, idle_state: str) -> str:
    """Why the printer is not free for a flash ('' when it is); unknown counts as busy."""
    if klippy_state in HALTED_KLIPPY_STATES:
        return ""
    if print_state not in IDLE_PRINT_STATES:
        return f"print state is {print_state or 'unknown'}"
    if idle_state not in IDLE_TOOLHEAD_STATES:
        return f"toolhead state is {idle_state or 'unknown'}"
    return ""


def _duplicates(steps: Sequence[Step]) -> list[Note]:
    """Refusals for two steps on one board or one endpoint."""
    names = Counter(s.name.casefold() for s in steps)
    devices = Counter(s.device for s in steps if s.device)
    return [
        Note(s.name, f"two writes to one board or device ({s.device})")
        for s in steps
        if names[s.name.casefold()] > 1 or devices[s.device] > 1
    ]


def _person_reason(board: Board, step: Step, unattended: bool) -> str:
    """Why this write must wait for someone at the printer ('' when it need not)."""
    if step.action is Action.KATAPULT and not board.behind_bootloader:
        # Without Katapult in front, the only write path is ROM DFU: never chosen silently.
        return "no Katapult in front of the app; only ROM DFU can write it"
    if step.needs_person and unattended:
        return "ROM write needs someone at the printer"
    return ""


def make_plan(
    boards: Sequence[Board],
    detections: Sequence[Detection],
    source_version: str,
    *,
    print_state: str,
    idle_state: str,
    klippy_state: str = "ready",
    names: Sequence[str] = (),
    force: bool = False,
    unattended: bool = False,
) -> Plan:
    """Plan for the named boards, or for every outdated detected board; bridge last."""
    busy = _busy_reason(klippy_state, print_state, idle_state)
    if busy:
        return Plan(source_version, (), (), (Note("*", busy),))
    by_name = {b.name: b for b in boards}
    rows, skipped, refused = _select(by_name, detections, names)
    # A bridge running no app carries no CAN bus, so no CAN node is reachable this run.
    can_down = any(
        in_bootloader(d) and d.name in by_name and by_name[d.name].is_bridge
        for d in detections
    )
    deferred: list[Note] = []
    steps: list[Step] = []
    for det in rows:
        board = by_name.get(det.name)
        if board is None:
            refused.append(Note(det.name, "detected but has no board config"))
            continue
        # Named boards are flashed even when current, as the operator asked for them.
        if not force and not names and not in_bootloader(det):
            if not det.version:
                skipped.append(Note(det.name, "version unknown; name it to flash"))
                continue
            if versions_match(det.version, source_version):
                skipped.append(Note(det.name, "up to date"))
                continue
        if det.iface is Iface.CAN and can_down:
            note = Note(det.name, "CAN bus down while the bridge is in its bootloader")
            (refused if names else skipped).append(note)
            continue
        action, addr, problem = _classify(board, det)
        if problem:
            refused.append(Note(det.name, problem))
            continue
        step = Step(
            name=det.name,
            iface=det.iface,
            device=det.device,
            action=action,
            current_version=det.version,
            bridge=board.is_bridge,
            # ROM DFU on some boards drives heater outputs, a ROM write has no Katapult
            # to fall back on, and a full one replaces Katapult: none without a person.
            needs_person=in_rom(det),
            write_addr=addr,
        )
        reason = _person_reason(board, step, unattended)
        if reason:
            (refused if names else deferred).append(Note(det.name, reason))
            continue
        steps.append(step)
    refused += _duplicates(steps)
    # The bridge carries the CAN bus, so it goes last or the boards behind it are lost.
    steps.sort(key=lambda s: s.bridge)
    return Plan(
        source_version, tuple(steps), tuple(skipped), tuple(refused), tuple(deferred)
    )
