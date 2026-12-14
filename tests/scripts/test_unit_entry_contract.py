"""Every in-tree unit entry point is guarded: required on every tree move, or skipped by ExecCondition."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from updater.service import _REQUIRED_TREE_PATHS

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
_TREE_PATH_RE = re.compile(r"(?:/home/blocks/BlocksScreen|BS_DIR)/(\S+)")
_EXEC_RE = re.compile(r"^(Exec\w+)=([-@:+!]*)(.*)$")


def _entries(unit: Path) -> tuple[set[str], set[str]]:
    """(in-tree paths a failing Exec line needs, paths an ExecCondition guards)."""
    needed: set[str] = set()
    guarded: set[str] = set()
    for line in unit.read_text().splitlines():
        m = _EXEC_RE.match(line.strip())
        if not m:
            continue
        key, prefix, cmd = m.groups()
        paths = set(_TREE_PATH_RE.findall(cmd))
        if "-m updater" in cmd:
            paths.add("updater/__main__.py")
        if key == "ExecCondition":
            guarded |= paths
        elif "-" not in prefix:
            needed |= paths
    return needed, guarded


@pytest.mark.parametrize(
    "unit", sorted(_SCRIPTS.glob("*.service")), ids=lambda p: p.name
)
def test_unit_entry_points_are_guarded(unit: Path) -> None:
    needed, guarded = _entries(unit)
    assert needed - guarded - set(_REQUIRED_TREE_PATHS) == set()


def test_contract_sees_the_known_entry_points() -> None:
    seen = set()
    for unit in _SCRIPTS.glob("*.service"):
        seen |= _entries(unit)[0]
    assert {"updater/__main__.py", "scripts/BlocksScreen-start.sh"} <= seen
    assert (
        "scripts/bs-splash-holder.py"
        in _entries(_SCRIPTS / "BlocksScreen-splash-holder.service")[1]
    )
