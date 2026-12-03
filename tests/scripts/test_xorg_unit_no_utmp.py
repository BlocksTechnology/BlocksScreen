"""Contract: the X unit keeps its logind session but never registers a utmp record."""

from __future__ import annotations

from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
_XORG = _SCRIPTS / "BlocksScreen-xorg.service"


def _directives(unit: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in unit.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith(("#", ";", "[")) and "=" in line:
            key, value = line.split("=", 1)
            out[key.strip()] = value.strip()
    return out


@pytest.mark.parametrize(
    "unit", sorted(_SCRIPTS.glob("*.service")), ids=lambda p: p.name
)
def test_no_unit_registers_utmp(unit: Path) -> None:
    """A utmp tty receives logind's shutdown broadcast, which then shows on the screen."""
    keys = _directives(unit)
    assert "UtmpIdentifier" not in keys
    assert "UtmpMode" not in keys


def test_xorg_unit_keeps_logind_session() -> None:
    """PAM session on tty7 is what grants the DRM device ACL to X."""
    keys = _directives(_XORG)
    assert keys["PAMName"] == "login"
    assert keys["TTYPath"] == "/dev/tty7"
