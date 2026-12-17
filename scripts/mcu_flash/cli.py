"""Command line for the flasher; every command here is read-only."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from dataclasses import asdict
from enum import IntEnum
from pathlib import Path

from mcu_flash import detect
from mcu_flash.inventory import Board, InventoryError, load_inventory
from mcu_flash.model import Detection, in_bootloader
from mcu_flash.plan import Note, Plan, make_plan
from mcu_versions import versions_match

_LOG = logging.getLogger("mcu_flash")

DEFAULT_CONFIG_DIR = Path(__file__).resolve().parents[1] / "mcu_config"


class ExitCode(IntEnum):
    """Process exit codes the updater acts on."""

    OK = 0
    FAILED = 1  # nothing written, or the board still runs its old firmware
    USAGE = 2
    NEEDS_PERSON = 4


def board_state(det: Detection | None, source_version: str) -> str:
    """One word for the screen: current, outdated, unknown, bootloader, not detected."""
    if det is None:
        return "not detected"
    if in_bootloader(det):
        return "bootloader"
    if not det.version or not source_version:
        return "unknown"
    return "current" if versions_match(det.version, source_version) else "outdated"


def status_rows(
    boards: Sequence[Board], detections: Sequence[Detection], source_version: str
) -> list[dict]:
    """One row per configured board, in inventory order."""
    by_name = {d.name: d for d in detections}
    rows = []
    for board in boards:
        det = by_name.get(board.name)
        rows.append(
            {
                "name": board.name,
                "section": board.meta.get("klipper_section", ""),
                "iface": str(det.iface) if det else "",
                "device": det.device if det else "",
                "version": det.version if det else "",
                "state": board_state(det, source_version),
                "bridge": board.is_bridge,
                "katapult": board.behind_bootloader,
            }
        )
    return rows


def plan_exit(plan: Plan) -> ExitCode:
    """Refused plans fail; a deferred board or any ROM step needs a person."""
    if not plan.ok:
        return ExitCode.FAILED
    if plan.deferred or any(step.needs_person for step in plan.steps):
        return ExitCode.NEEDS_PERSON
    return ExitCode.OK


def _emit(data: dict, as_json: bool, text: str) -> None:
    sys.stdout.write(json.dumps(data, indent=2) + "\n" if as_json else text)


def _table(rows: list[dict], keys: Sequence[str]) -> str:
    if not rows:
        return "(none)\n"
    widths = {k: max(len(k), *(len(str(r[k])) for r in rows)) for k in keys}
    lines = ["  ".join(k.ljust(widths[k]) for k in keys)]
    lines += ["  ".join(str(r[k]).ljust(widths[k]) for k in keys) for r in rows]
    return "\n".join(line.rstrip() for line in lines) + "\n"


def _cmd_scan(args: argparse.Namespace, boards: list[Board]) -> ExitCode:
    obs = detect.observe(args.moonraker)
    dets = detect.match(boards, obs)
    data = {
        "observations": obs.to_dict(),
        "detections": [asdict(d) for d in dets],
    }
    _emit(
        data,
        args.json,
        _table(data["detections"], ("name", "iface", "device", "version")),
    )
    return ExitCode.OK


def _cmd_status(args: argparse.Namespace, boards: list[Board]) -> ExitCode:
    obs = detect.observe(args.moonraker)
    rows = status_rows(boards, detect.match(boards, obs), obs.host_version)
    data = {
        "source_version": obs.host_version,
        "klippy_state": obs.klippy_state,
        "print_state": obs.print_state,
        "idle_state": obs.idle_state,
        "boards": rows,
        "errors": list(obs.errors),
    }
    text = _table(rows, ("name", "iface", "state", "version", "device"))
    _emit(data, args.json, text + "".join(f"error: {e}\n" for e in obs.errors))
    return ExitCode.OK


def _cmd_plan(args: argparse.Namespace, boards: list[Board]) -> ExitCode:
    obs = detect.observe(args.moonraker)
    source = args.source_version or obs.host_version
    if source:
        plan = make_plan(
            boards,
            detect.match(boards, obs),
            source,
            print_state=obs.print_state,
            idle_state=obs.idle_state,
            klippy_state=obs.klippy_state,
            names=args.names,
            force=args.force,
            unattended=args.unattended,
        )
    else:
        # Still a plan, so a JSON reader always gets one document.
        why = "no source version: Moonraker gave none; pass --source-version"
        plan = Plan(source_version="", steps=(), skipped=(), refused=(Note("*", why),))
    data = plan.to_dict() | {"errors": list(obs.errors)}
    text = _table(data["steps"], ("name", "iface", "action", "device", "needs_person"))
    text += "".join(f"skip {n['name']}: {n['reason']}\n" for n in data["skipped"])
    text += "".join(f"deferred {n['name']}: {n['reason']}\n" for n in data["deferred"])
    text += "".join(f"REFUSED {n['name']}: {n['reason']}\n" for n in data["refused"])
    _emit(data, args.json, text)
    return plan_exit(plan)


def build_parser() -> argparse.ArgumentParser:
    """Argument parser for every subcommand."""
    parser = argparse.ArgumentParser(prog="mcu_flash", description=__doc__)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG_DIR)
    common.add_argument("--moonraker", default=detect.MOONRAKER_URL)
    common.add_argument("--json", action="store_true", help="machine-readable output")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("scan", parents=[common], help="raw observations and matches")
    sub.add_parser("status", parents=[common], help="every board and its state")
    plan = sub.add_parser("plan", parents=[common], help="what apply would write")
    plan.add_argument("names", nargs="*", help="boards to flash; the bridge goes last")
    plan.add_argument("--force", action="store_true", help="include current boards")
    plan.add_argument("--unattended", action="store_true", help="defer ROM steps")
    plan.add_argument("--source-version", default="", help="override host version")
    return parser


_COMMANDS = {"scan": _cmd_scan, "status": _cmd_status, "plan": _cmd_plan}


def main(argv: list[str] | None = None) -> int:
    """Run one subcommand and return its exit code."""
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        boards = load_inventory(args.config_dir)
        if not boards:
            raise InventoryError(f"no board configs in {args.config_dir}")
    except (InventoryError, OSError) as exc:
        _LOG.error("Board inventory unusable: %s", exc)
        if args.json:
            _emit({"errors": [f"inventory: {exc}"]}, True, "")
        return ExitCode.USAGE
    return _COMMANDS[args.command](args, boards)
