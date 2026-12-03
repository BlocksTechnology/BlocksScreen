"""Tests for bs-ensure-xauth.sh: the X cookie must follow the hostname (BUG-30)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "bs-ensure-xauth.sh"

# Text-file xauth stand-in: one "<display> <cookie>" line per entry.
_XAUTH_SHIM = """#!/bin/sh
f="$2"; cmd="$3"; name="$4"
case "$cmd" in
  list) grep -F "$name " "$f" 2>/dev/null ;;
  add) printf '%s %s\\n' "$name" "$6" >> "$f" ;;
esac
"""


def _ensure(tmp_path: Path, host: str, cookie: str = "c0ffee") -> Path:
    shim = tmp_path / "bin"
    shim.mkdir(exist_ok=True)
    for name, body in (
        ("xauth", _XAUTH_SHIM),
        ("hostname", f"#!/bin/sh\necho {host}\n"),
        ("mcookie", f"#!/bin/sh\necho {cookie}\n"),
    ):
        (shim / name).write_text(body)
        (shim / name).chmod(0o755)
    xauth = tmp_path / ".Xauthority"
    env = {**os.environ, "PATH": f"{shim}:{os.environ.get('PATH', '')}"}
    res = subprocess.run(
        ["bash", str(_SCRIPT), str(xauth)], check=False, env=env, timeout=20
    )
    assert res.returncode == 0
    return xauth


def test_missing_cookie_is_created_for_the_host(tmp_path: Path) -> None:
    text = _ensure(tmp_path, "box-a").read_text()
    assert "box-a/unix:0 c0ffee" in text


def test_matching_cookie_is_kept(tmp_path: Path) -> None:
    _ensure(tmp_path, "box-a", cookie="first")
    text = _ensure(tmp_path, "box-a", cookie="second").read_text()
    assert "first" in text and "second" not in text


def test_hostname_change_rekeys_the_cookie(tmp_path: Path) -> None:
    _ensure(tmp_path, "cloned-name", cookie="old")
    text = _ensure(tmp_path, "BLOCKS-RF50-new", cookie="new").read_text()
    assert "BLOCKS-RF50-new/unix:0 new" in text
    assert "cloned-name" not in text
