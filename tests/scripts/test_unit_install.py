"""Tests for bs_install_unit / bs_sync_service_files: units are rendered regular files (BUG-24)."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
_FN = _SCRIPTS / "bs-common.sh"
_PLACEHOLDERS = ("BS_DIR", "BS_PRIMARY_HOME", "BSENV")

# Runs the command as the caller; "sudo mv" fails when FAIL_MV is set.
_SUDO = """#!/bin/bash
while [[ "${1:-}" == -* ]]; do shift; done
[[ "$1" == mv && -n "${FAIL_MV:-}" ]] && exit 1
[[ "$1" == systemctl ]] && { echo "$*" >>"$SYSTEMCTL_LOG"; exit 0; }
exec "$@"
"""


@pytest.fixture
def units(tmp_path: Path) -> Path:
    shim = tmp_path / "bin"
    shim.mkdir()
    (shim / "sudo").write_text(_SUDO)
    (shim / "systemctl").write_text('#!/bin/bash\necho "$*" >>"$SYSTEMCTL_LOG"\n')
    for f in shim.iterdir():
        f.chmod(0o755)
    unit_dir = tmp_path / "etc"
    (unit_dir / "multi-user.target.wants").mkdir(parents=True)
    return unit_dir


def _run(units: Path, script: str, **env: str) -> subprocess.CompletedProcess[str]:
    tmp = units.parent
    return subprocess.run(
        ["bash", "-c", f'set -euo pipefail; . "{_FN}"; {script}'],
        capture_output=True,
        check=False,
        env={
            **os.environ,
            "PATH": f"{tmp / 'bin'}:{os.environ.get('PATH', '')}",
            "BS_UNIT_DIR": str(units),
            "SYSTEMCTL_LOG": str(tmp / "systemctl.log"),
            **env,
        },
        text=True,
        timeout=20,
    )


def _install(units: Path, src: Path, name: str, *args: str, **env: str):
    quoted = " ".join(f'"{a}"' for a in args)
    return _run(
        units,
        f'BS_UNITS_CHANGED=0; bs_install_unit "{src}" {name} {quoted}; '
        'rc=$?; echo "changed=$BS_UNITS_CHANGED"; exit $rc',
        **env,
    )


def _template(tmp_path: Path, text: str, name: str = "demo.service") -> Path:
    src = tmp_path / "tree" / name
    src.parent.mkdir(exist_ok=True)
    src.write_text(text)
    return src


def test_symlink_into_tree_becomes_regular_copy(tmp_path: Path, units: Path) -> None:
    src = _template(tmp_path, "[Service]\nExecStart=/bin/true\n")
    (units / "demo.service").symlink_to(src)
    res = _install(units, src, "demo.service")
    assert res.returncode == 0, res.stderr
    dst = units / "demo.service"
    assert not dst.is_symlink()
    assert dst.read_text() == src.read_text()
    # A later torn checkout of the tree no longer reaches the installed unit.
    src.write_text("")
    assert dst.read_text().startswith("[Service]")


def test_empty_template_keeps_installed_unit(tmp_path: Path, units: Path) -> None:
    src = _template(tmp_path, "")
    (units / "demo.service").write_text("old\n")
    res = _install(units, src, "demo.service")
    assert res.returncode == 1
    assert (units / "demo.service").read_text() == "old\n"


def test_unchanged_unit_is_not_rewritten(tmp_path: Path, units: Path) -> None:
    src = _template(tmp_path, "[Unit]\n")
    assert _install(units, src, "demo.service").returncode == 0
    inode = (units / "demo.service").stat().st_ino
    res = _install(units, src, "demo.service")
    assert "changed=0" in res.stdout
    assert (units / "demo.service").stat().st_ino == inode


def test_failed_rename_keeps_old_unit_and_no_tmp(tmp_path: Path, units: Path) -> None:
    src = _template(tmp_path, "new\n")
    (units / "demo.service").write_text("old\n")
    res = _install(units, src, "demo.service", FAIL_MV="1")
    assert res.returncode == 1
    assert (units / "demo.service").read_text() == "old\n"
    assert [p.name for p in units.iterdir() if p.is_file()] == ["demo.service"]


def test_wants_link_into_tree_is_repointed(tmp_path: Path, units: Path) -> None:
    src = _template(tmp_path, "[Install]\nWantedBy=multi-user.target\n")
    (units / "demo.service").symlink_to(src)
    want = units / "multi-user.target.wants" / "demo.service"
    want.symlink_to(src)
    res = _install(units, src, "demo.service")
    assert res.returncode == 0, res.stderr
    assert os.readlink(want) == str(units / "demo.service")
    assert "changed=1" in res.stdout
    assert list((units / "multi-user.target.wants").iterdir()) == [want]


def test_wants_link_already_correct_is_left_alone(tmp_path: Path, units: Path) -> None:
    src = _template(tmp_path, "[Unit]\n")
    _install(units, src, "demo.service")
    want = units / "multi-user.target.wants" / "demo.service"
    want.symlink_to(units / "demo.service")
    assert "changed=0" in _install(units, src, "demo.service").stdout


def test_self_locator_is_rendered_to_tree_path(units: Path) -> None:
    src = _SCRIPTS / "BlocksScreen-bootstrap.service"
    res = _install(units, src, "BlocksScreen-bootstrap.service", "/home/blocks/BS")
    assert res.returncode == 0, res.stderr
    text = (units / "BlocksScreen-bootstrap.service").read_text()
    assert "readlink" not in text
    assert '"/home/blocks/BS/scripts/install-updater.sh"' in text


def test_placeholders_are_rendered(units: Path) -> None:
    src = _SCRIPTS / "BlocksScreen-updater.service"
    args = ("/home/blocks/BS", "/home/blocks", "/home/blocks/.BlocksScreen-env")
    assert _install(units, src, "BlocksScreen-updater.service", *args).returncode == 0
    text = (units / "BlocksScreen-updater.service").read_text()
    assert not [p for p in _PLACEHOLDERS if re.search(rf"\b{p}\b", text)]


_TEMPLATES = sorted(
    p.name for ext in ("*.service", "*.timer", "*.path") for p in _SCRIPTS.glob(ext)
)


@pytest.mark.parametrize("name", _TEMPLATES)
def test_no_template_survives_rendering_with_a_self_locator(
    units: Path, name: str
) -> None:
    # A self-locator left in an installed copy would resolve to /etc, not the tree.
    args = ("/home/blocks/BS", "/home/blocks", "/home/blocks/.BlocksScreen-env")
    res = _install(units, _SCRIPTS / name, name, *args)
    assert res.returncode == 0, res.stderr
    assert "readlink" not in (units / name).read_text()


def test_sync_converts_symlinked_ui_unit_and_reloads(
    tmp_path: Path, units: Path
) -> None:
    (units / "BlocksScreen.service").symlink_to(_SCRIPTS / "BlocksScreen.service")
    res = _run(units, f'bs_sync_service_files "{_SCRIPTS}" test')
    assert res.returncode == 0, res.stderr
    dst = units / "BlocksScreen.service"
    assert dst.is_file() and not dst.is_symlink()
    assert "daemon-reload" in (tmp_path / "systemctl.log").read_text()


def test_sync_without_changes_skips_reload(tmp_path: Path, units: Path) -> None:
    _run(units, f'bs_sync_service_files "{_SCRIPTS}" test')
    (tmp_path / "systemctl.log").unlink()
    _run(units, f'bs_sync_service_files "{_SCRIPTS}" test')
    log = tmp_path / "systemctl.log"
    assert not log.exists() or "daemon-reload" not in log.read_text()


def _unit_lines(script: str) -> list[str]:
    text = (_SCRIPTS / script).read_text()
    return [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]


@pytest.mark.parametrize("script", ["install-updater.sh", "install.sh"])
def test_installers_never_link_or_tee_our_units(script: str) -> None:
    for line in _unit_lines(script):
        # DeviceDiscovery ships its unit in its own repo.
        if "systemctl link" in line:
            assert "_DD_" in line, line
        assert not re.search(r"tee\s+/etc/systemd/system/", line), line


def test_bootstrap_and_clock_get_the_tree_path() -> None:
    text = (_SCRIPTS / "install-updater.sh").read_text()
    loop = re.search(
        r"for _unit in BlocksScreen-bootstrap\.service[^\n]*\n(.*?)done", text, re.S
    )
    assert loop and "BlocksScreen-clock.service" in loop.group(0)
    assert 'bs_install_unit "$SCRIPT_PATH/$_unit" "$_unit" "$BS_PATH"' in loop.group(1)
