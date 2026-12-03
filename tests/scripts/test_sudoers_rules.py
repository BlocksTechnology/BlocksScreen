"""Guard: apt privilege now flows only through the root-owned bs-apt-helper.

sudo matches the FULL argv, so the daemon's apt argvs and the sudoers rules
install-updater.sh emits must agree. The wrapper is the single grant; its own
argument validation is what makes the trailing '*' safe.
"""

from __future__ import annotations

import fnmatch
import re
import subprocess
from pathlib import Path

import pytest

import updater.executor as executor
from BlocksScreen.lib.machine import MachineControl
from updater.executor import _apt_cmd

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
_INSTALLER = _SCRIPTS / "install-updater.sh"
_HELPER = _SCRIPTS / "bs-apt-helper.sh"
_COMPONENTS = _SCRIPTS.parent / "updater" / "components.yaml"

_WRAPPER_RULE = "/usr/local/sbin/bs-apt-helper *"


def _sudoers_rules() -> list[str]:
    """Extract every literal NOPASSWD rule body emitted by install-updater.sh."""
    return re.findall(
        r"printf 'blocks ALL=\(ALL\) NOPASSWD: ([^']+?)(?:\\n)?'",
        _INSTALLER.read_text(),
    )


def _daemon_apt_argvs() -> list[list[str]]:
    """The sudo apt argvs the daemon builds (mirrors executor call sites)."""
    return [
        _apt_cmd("update"),
        _apt_cmd("download", ["vim", "curl"]),
        _apt_cmd("upgrade", ["vim", "curl"]),
        _apt_cmd("hold", ["linux-image-rpi-v8"]),
        _apt_cmd("autoremove"),
        _apt_cmd("autoclean"),
        _apt_cmd("clear-lists"),
        _apt_cmd("drop-lists", ["deb.debian.org_debian_dists_bookworm_InRelease"]),
        _apt_cmd("configure"),
        _apt_cmd("fix-broken"),
        _apt_cmd("install-missing", ["vim", "gcc-12-base:arm64"]),
        _apt_cmd("reinstall", ["vim-runtime", "libc6:arm64"]),
        _apt_cmd("clean"),
    ]


class TestSudoersRules:
    def test_wrapper_rule_emitted(self):
        assert _WRAPPER_RULE in _sudoers_rules()

    def test_deployed_path_pins_all_three_sides(self):
        # executor constant == sudoers rule command == installer destination.
        rule_path = _WRAPPER_RULE.split()[0]
        assert str(executor.APT_HELPER) == rule_path
        assert f"mv -Tf /usr/local/sbin/.bs-apt-helper.new {rule_path}" in (
            _INSTALLER.read_text()
        )

    def test_no_direct_apt_rules_remain(self):
        for rule in _sudoers_rules():
            assert "apt-get" not in rule and "/usr/bin/dpkg" not in rule, (
                f"direct apt/dpkg rule bypasses the wrapper: {rule!r}"
            )

    def test_wrapper_argvs_match_rule(self):
        for argv in _daemon_apt_argvs():
            cmd = " ".join(argv[1:])
            assert fnmatch.fnmatch(cmd, _WRAPPER_RULE), f"unmatched argv: {cmd!r}"


def _expanded_rules() -> set[str]:
    """Rules with each per-service template expanded for every components.yaml service."""
    services = re.findall(r"^\s*service:\s*(\S+)", _COMPONENTS.read_text(), re.M)
    rules = set()
    for rule in _sudoers_rules():
        rules.update(rule % s for s in services) if "%s" in rule else rules.add(rule)
    return rules


@pytest.fixture
def sudo_argvs() -> tuple[MachineControl, list[list[str]]]:
    """A MachineControl that records its argvs instead of running them."""
    argvs: list[list[str]] = []

    def record(argv: list[str]) -> str:
        argvs.append(argv)
        return "loaded\n"

    mc = MachineControl(None)
    mc._run_command = record
    return mc, argvs


@pytest.mark.parametrize(
    "slot",
    [
        "machine_restart",
        "machine_shutdown",
        "restart_klipper_service",
        "restart_moonraker_service",
    ],
)
def test_machine_control_argv_matches_a_rule(sudo_argvs, slot):
    mc, argvs = sudo_argvs
    getattr(mc, slot)()
    sudo = [a for a in argvs if a[0] == "sudo"]
    assert sudo
    for argv in sudo:
        assert argv[:2] == ["sudo", "-n"]
        assert f"/usr/bin/{' '.join(argv[2:])}" in _expanded_rules()


class TestWrapperValidation:
    """The wrapper must reject anything but its fixed verbs and clean names.

    All cases exit before reaching apt, so they run unprivileged.
    """

    def _run(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["/bin/bash", str(_HELPER), *args], capture_output=True, timeout=10
        )

    @pytest.mark.parametrize(
        "args",
        [
            [],
            ["badverb"],
            ["upgrade"],  # needs at least one package
            ["upgrade", "-o"],  # option injection
            ["upgrade", "--reinstall"],
            ["upgrade", "vim;rm"],  # shell metachars
            ["upgrade", "vim", "-oAPT::Update::Pre-Invoke::=x"],
            ["download"],
            ["hold", "-x"],
            ["update", "extra"],  # fixed verbs take no args
            ["autoremove", "extra"],
            ["autoclean", "extra"],
            ["clean", "extra"],
            ["clear-lists", "extra"],
            ["drop-lists"],
            ["drop-lists", "../../etc/passwd"],
            ["drop-lists", "-rf"],
            ["drop-lists", ".."],
            ["drop-lists", "lock"],
            ["drop-lists", "a/b"],
            ["configure", "extra"],
            ["install-missing"],
            ["install-missing", "vim:-o"],
            ["reinstall"],
            ["reinstall", "-y"],
            ["dselect-upgrade"],  # removed: it upgraded every package
            ["set-selections"],
        ],
    )
    def test_rejects(self, args):
        assert self._run(*args).returncode == 2

    def test_valid_package_names_pass_validation(self):
        # Passes validation, then fails at apt (no root): anything but exit 2.
        res = self._run("upgrade", "libstdc++6", "python3.11-dev", "gcc-12-base:arm64")
        assert res.returncode != 2


def test_clock_heal_argv_matches_a_rule():
    argv = [executor.SYSTEMCTL, "start", executor.CLOCK_SYNC_UNIT]
    assert " ".join(argv) in _expanded_rules()
