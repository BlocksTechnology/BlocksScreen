"""Tests for the polkit rule the installer writes."""

from __future__ import annotations

import re
from pathlib import Path

_INSTALL = Path(__file__).resolve().parents[2] / "scripts" / "install.sh"


def test_rule_sorts_before_pkla_compat() -> None:
    text = _INSTALL.read_text()
    match = re.search(r'RULE_FILE="\$\{POLKIT_DIR\}/([^"]+)"', text)
    assert match, "create_policy must write the rule under /etc/polkit-1/rules.d"
    # polkit stops at the first result; the pkla bridge denies the session-less service.
    assert match.group(1) < "49-polkit-pkla-compat.rules"


def test_installer_keeps_networkmanager_polkit_enabled() -> None:
    assert "auth-polkit" not in _INSTALL.read_text()
