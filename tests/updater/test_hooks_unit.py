"""Tests for the per-component shell hooks in updater/hooks/."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[2] / "updater" / "hooks" / "DeviceDiscovery.sh"


def _run_hook(
    tmp_path: Path, repo: Path, load_state: str
) -> subprocess.CompletedProcess:
    """Run the hook with a stub systemctl that reports load_state."""
    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir()
    systemctl = stub_bin / "systemctl"
    systemctl.write_text(f"#!/bin/bash\necho {load_state}\n")
    systemctl.chmod(0o755)
    env = {
        "PATH": f"{stub_bin}:{os.environ['PATH']}",
        "COMPONENT_PATH": str(repo),
        "BS_UPDATER_SELF_UPDATE": "1",
        "BS_UPDATER_RESTART_SENTINEL": str(tmp_path / "run" / "sentinel"),
    }
    return subprocess.run(
        ["bash", str(HOOK)], env=env, capture_output=True, text=True, check=False
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "DeviceDiscovery"
    (repo / "scripts").mkdir(parents=True)
    build = repo / "scripts" / "build.sh"
    build.write_text(f"#!/bin/bash\ntouch {repo}/built\n")
    build.chmod(0o755)
    return repo


def _install_binary(repo: Path) -> None:
    (repo / "bin").mkdir()
    binary = repo / "bin" / "device_discoveryd"
    binary.write_text("")
    binary.chmod(0o755)


class TestDeviceDiscoveryHook:
    def test_fresh_clone_defers_setup_to_install_updater(self, tmp_path, repo):
        result = _run_hook(tmp_path, repo, "not-found")
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "run" / "sentinel").read_text().split() == ["install"]
        assert not (repo / "built").exists()

    def test_binary_without_unit_still_defers(self, tmp_path, repo):
        _install_binary(repo)
        result = _run_hook(tmp_path, repo, "not-found")
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "run" / "sentinel").exists()
        assert not (repo / "built").exists()

    def test_set_up_machine_rebuilds(self, tmp_path, repo):
        _install_binary(repo)
        result = _run_hook(tmp_path, repo, "loaded")
        assert result.returncode == 0, result.stderr
        assert (repo / "built").exists()
        assert not (tmp_path / "run" / "sentinel").exists()


HH_HOOK = HOOK.parent / "Happy-Hare.sh"
_NOT_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
_MOONRAKER_CONF = (
    "[server]\nhost: 0.0.0.0\n\n[mmu_server]\nenable_file_preprocessor: True\n"
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.fixture
def hh_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    hh = home / "Happy-Hare"
    (hh / "components").mkdir(parents=True)
    (hh / "components" / "mmu_server.py").write_text("v1\n")
    _git(hh, "init", "-q")
    _git(hh, "add", ".")
    _git(hh, "commit", "-qm", "v1")
    components = home / "moonraker" / "moonraker" / "components"
    components.mkdir(parents=True)
    _git(home / "moonraker", "init", "-q")
    conf = home / "printer_data" / "config" / "moonraker.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text(_MOONRAKER_CONF)
    return home


def _run_hh_hook(
    tmp_path: Path,
    home: Path,
    prev: str = "",
    new: str = "",
    hook: Path = HH_HOOK,
    **extra: str,
) -> subprocess.CompletedProcess:
    """Run a Happy-Hare/Moonraker hook with a stub sudo that records its argv."""
    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir(exist_ok=True)
    stubs = {
        "sudo": f'echo "$*" >>{tmp_path}/sudo.log; exit {extra.pop("SUDO_RC", "0")}',
    }
    for name, body in stubs.items():
        (stub_bin / name).write_text(f"#!/bin/bash\n{body}\n")
        (stub_bin / name).chmod(0o755)
    env = {
        "PATH": f"{stub_bin}:{os.environ['PATH']}",
        "HOME": str(home),
        "COMPONENT_PATH": str(home / "Happy-Hare"),
        "PREV_HASH": prev,
        "NEW_HASH": new,
        **extra,
    }
    return subprocess.run(
        ["bash", str(hook)], env=env, capture_output=True, text=True, check=False
    )


def _sudo_calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "sudo.log"
    return log.read_text().splitlines() if log.exists() else []


def _exclude(home: Path) -> list[str]:
    return (home / "moonraker" / ".git" / "info" / "exclude").read_text().splitlines()


class TestHappyHareHook:
    def test_provision_links_excludes_and_restarts(self, tmp_path, hh_home):
        result = _run_hh_hook(tmp_path, hh_home)
        assert result.returncode == 0, result.stderr
        dst = hh_home / "moonraker" / "moonraker" / "components" / "mmu_server.py"
        assert dst.resolve() == hh_home / "Happy-Hare" / "components" / "mmu_server.py"
        assert "/moonraker/components/mmu_server.py" in _exclude(hh_home)
        assert _git(hh_home / "moonraker", "status", "--porcelain") == ""
        assert _sudo_calls(tmp_path) == ["-n systemctl restart moonraker.service"]

    def test_restart_argv_matches_sudoers_rule(self, tmp_path, hh_home):
        _run_hh_hook(tmp_path, hh_home)
        root = HOOK.parents[2]
        rule = re.search(
            r"NOPASSWD: /usr/bin/(systemctl restart) %s",
            (root / "scripts" / "install-updater.sh").read_text(),
        )
        assert rule is not None
        manifest = (root / "updater" / "components.yaml").read_text()
        assert re.search(r"^\s*service: moonraker\.service$", manifest, re.M)
        assert _sudo_calls(tmp_path) == [f"-n {rule[1]} moonraker.service"]

    def test_pending_moonraker_restart_skips_restart(self, tmp_path, hh_home):
        result = _run_hh_hook(
            tmp_path,
            hh_home,
            BS_UPDATER_PENDING_RESTARTS="klipper.service moonraker.service",
        )
        assert result.returncode == 0, result.stderr
        assert _sudo_calls(tmp_path) == []

    def test_other_pending_restarts_still_restart(self, tmp_path, hh_home):
        result = _run_hh_hook(
            tmp_path, hh_home, BS_UPDATER_PENDING_RESTARTS="klipper.service"
        )
        assert result.returncode == 0, result.stderr
        assert len(_sudo_calls(tmp_path)) == 1

    def test_failed_restart_warns_and_links(self, tmp_path, hh_home):
        result = _run_hh_hook(tmp_path, hh_home, SUDO_RC="1")
        assert result.returncode == 0, result.stderr
        assert "WARN: could not restart" in result.stdout
        assert (
            hh_home / "moonraker" / "moonraker" / "components" / "mmu_server.py"
        ).is_symlink()

    def test_printing_links_without_restart(self, tmp_path, hh_home):
        result = _run_hh_hook(tmp_path, hh_home, BS_UPDATER_PRINTING="1")
        assert result.returncode == 0, result.stderr
        assert (
            hh_home / "moonraker" / "moonraker" / "components" / "mmu_server.py"
        ).is_symlink()
        assert _sudo_calls(tmp_path) == []

    @_NOT_ROOT
    def test_unwritable_exclude_warns_and_links(self, tmp_path, hh_home):
        info = hh_home / "moonraker" / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "exclude").write_text("*.pyc\n")
        (info / "exclude").chmod(0o444)
        try:
            result = _run_hh_hook(tmp_path, hh_home)
        finally:
            (info / "exclude").chmod(0o644)
        assert result.returncode == 0, result.stderr
        assert "WARN" in result.stdout
        assert (
            hh_home / "moonraker" / "moonraker" / "components" / "mmu_server.py"
        ).is_symlink()

    def test_unchanged_update_is_idempotent(self, tmp_path, hh_home):
        _run_hh_hook(tmp_path, hh_home)
        head = _git(hh_home / "Happy-Hare", "rev-parse", "HEAD")
        result = _run_hh_hook(tmp_path, hh_home, head, head)
        assert result.returncode == 0, result.stderr
        assert _exclude(hh_home).count("/moonraker/components/mmu_server.py") == 1
        assert len(_sudo_calls(tmp_path)) == 1

    def test_changed_mmu_server_restarts(self, tmp_path, hh_home):
        _run_hh_hook(tmp_path, hh_home)
        hh = hh_home / "Happy-Hare"
        prev = _git(hh, "rev-parse", "HEAD")
        (hh / "components" / "mmu_server.py").write_text("v2\n")
        _git(hh, "commit", "-qam", "v2")
        result = _run_hh_hook(tmp_path, hh_home, prev, _git(hh, "rev-parse", "HEAD"))
        assert result.returncode == 0, result.stderr
        assert len(_sudo_calls(tmp_path)) == 2

    def test_no_mmu_server_section_skips_restart(self, tmp_path, hh_home):
        (hh_home / "printer_data" / "config" / "moonraker.conf").write_text(
            "[server]\n"
        )
        result = _run_hh_hook(tmp_path, hh_home)
        assert result.returncode == 0, result.stderr
        assert (
            hh_home / "moonraker" / "moonraker" / "components" / "mmu_server.py"
        ).is_symlink()
        assert _sudo_calls(tmp_path) == []

    def test_replaces_copied_file(self, tmp_path, hh_home):
        dst = hh_home / "moonraker" / "moonraker" / "components" / "mmu_server.py"
        dst.write_text("old copy\n")
        result = _run_hh_hook(tmp_path, hh_home)
        assert result.returncode == 0, result.stderr
        assert dst.is_symlink()

    def test_exclude_without_trailing_newline(self, tmp_path, hh_home):
        exclude = hh_home / "moonraker" / ".git" / "info" / "exclude"
        exclude.write_text("*.pyc")
        _run_hh_hook(tmp_path, hh_home)
        assert _exclude(hh_home) == ["*.pyc", "/moonraker/components/mmu_server.py"]

    def test_missing_moonraker_skips(self, tmp_path, hh_home):
        subprocess.run(["rm", "-rf", str(hh_home / "moonraker")], check=True)
        result = _run_hh_hook(tmp_path, hh_home)
        assert result.returncode == 0, result.stderr
        assert _sudo_calls(tmp_path) == []

    def test_missing_source_fails(self, tmp_path, hh_home):
        (hh_home / "Happy-Hare" / "components" / "mmu_server.py").unlink()
        result = _run_hh_hook(tmp_path, hh_home)
        assert result.returncode == 1


MR_HOOK = HOOK.with_name("moonraker.sh")
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


class TestMoonrakerHook:
    """A Moonraker reclone must get the mmu_server link back."""

    def _run(self, tmp_path: Path, home: Path, prev: str = "abc"):
        return _run_hh_hook(
            tmp_path,
            home,
            prev,
            hook=MR_HOOK,
            COMPONENT_PATH=str(home / "moonraker"),
        )

    def _dst(self, home: Path) -> Path:
        return home / "moonraker" / "moonraker" / "components" / "mmu_server.py"

    def test_update_relinks_without_restart(self, tmp_path, hh_home):
        result = self._run(tmp_path, hh_home)
        assert result.returncode == 0, result.stderr
        assert self._dst(hh_home).is_symlink()
        assert "/moonraker/components/mmu_server.py" in _exclude(hh_home)
        assert _sudo_calls(tmp_path) == []

    def test_boot_reclone_relinks_and_restarts(self, tmp_path, hh_home):
        result = self._run(tmp_path, hh_home, _EMPTY_TREE)
        assert result.returncode == 0, result.stderr
        assert self._dst(hh_home).is_symlink()
        assert _sudo_calls(tmp_path) == ["-n systemctl restart moonraker.service"]

    def test_intact_link_restores_exclude_without_restart(self, tmp_path, hh_home):
        _run_hh_hook(tmp_path, hh_home)
        exclude = hh_home / "moonraker" / ".git" / "info" / "exclude"
        exclude.write_text("")
        result = self._run(tmp_path, hh_home, _EMPTY_TREE)
        assert result.returncode == 0, result.stderr
        assert self._dst(hh_home).is_symlink()
        assert "/moonraker/components/mmu_server.py" in _exclude(hh_home)
        assert len(_sudo_calls(tmp_path)) == 1

    def test_no_happy_hare_skips(self, tmp_path, hh_home):
        subprocess.run(["rm", "-rf", str(hh_home / "Happy-Hare")], check=True)
        result = self._run(tmp_path, hh_home)
        assert result.returncode == 0, result.stderr
        assert not self._dst(hh_home).exists()

    def test_removes_link_left_by_failed_provision(self, tmp_path, hh_home):
        _run_hh_hook(tmp_path, hh_home)
        subprocess.run(["rm", "-rf", str(hh_home / "Happy-Hare")], check=True)
        result = self._run(tmp_path, hh_home)
        assert result.returncode == 0, result.stderr
        assert not self._dst(hh_home).is_symlink()

    def test_keeps_foreign_link_without_happy_hare(self, tmp_path, hh_home):
        subprocess.run(["rm", "-rf", str(hh_home / "Happy-Hare")], check=True)
        self._dst(hh_home).symlink_to(tmp_path / "elsewhere.py")
        result = self._run(tmp_path, hh_home)
        assert result.returncode == 0, result.stderr
        assert self._dst(hh_home).is_symlink()

    @_NOT_ROOT
    def test_relink_failure_never_fails_hook(self, tmp_path, hh_home):
        components = self._dst(hh_home).parent
        components.chmod(0o555)
        try:
            result = self._run(tmp_path, hh_home)
        finally:
            components.chmod(0o755)
        assert result.returncode == 0, result.stderr
        assert "WARN" in result.stdout


UI_HOOK = HOOK.with_name("BlocksScreen.sh")


def _commit(repo: Path, files: dict[str, str]) -> str:
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    _git(repo, "add", "-A")
    _git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "c",
    )
    return _git(repo, "rev-parse", "HEAD")


class TestBlocksScreenHook:
    """Updater code or manifest changes must reach the daemon within the same Update."""

    @pytest.fixture
    def ui_repo(self, tmp_path: Path) -> Path:
        repo = tmp_path / "BlocksScreen"
        repo.mkdir()
        _git(repo, "init", "-q")
        return repo

    def _run(self, tmp_path: Path, repo: Path, prev: str, new: str, **extra: str):
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "COMPONENT_PATH": str(repo),
            "PREV_HASH": prev,
            "NEW_HASH": new,
            "BS_UPDATER_SELF_UPDATE": "1",
            "BS_UPDATER_RESTART_SENTINEL": str(tmp_path / "run" / "sentinel"),
            **extra,
        }
        result = subprocess.run(
            ["bash", str(UI_HOOK)], env=env, capture_output=True, text=True, check=False
        )
        assert result.returncode == 0, result.stderr
        followup = tmp_path / ".cache" / "blockscreen" / "updater_followup"
        return tmp_path / "run" / "sentinel", followup

    def test_manifest_change_queues_followup_and_restart(self, tmp_path, ui_repo):
        prev = _commit(ui_repo, {"updater/components.yaml": "a: 1\n"})
        new = _commit(ui_repo, {"updater/components.yaml": "a: 2\n"})
        sentinel, followup = self._run(tmp_path, ui_repo, prev, new)
        assert sentinel.read_text().split() == ["code"]
        assert followup.read_text().strip() == prev

    def test_code_only_change_restarts_without_followup(self, tmp_path, ui_repo):
        prev = _commit(ui_repo, {"updater/service.py": "x = 1\n"})
        new = _commit(ui_repo, {"updater/service.py": "x = 2\n"})
        sentinel, followup = self._run(tmp_path, ui_repo, prev, new)
        assert sentinel.read_text().split() == ["code"]
        assert not followup.exists()

    def test_non_updater_change_does_nothing(self, tmp_path, ui_repo):
        prev = _commit(ui_repo, {"BlocksScreen/a.py": "1\n"})
        new = _commit(ui_repo, {"BlocksScreen/a.py": "2\n"})
        sentinel, followup = self._run(tmp_path, ui_repo, prev, new)
        assert not sentinel.exists()
        assert not followup.exists()

    def test_chained_updates_keep_oldest_base(self, tmp_path, ui_repo):
        first = _commit(ui_repo, {"updater/components.yaml": "a: 1\n"})
        mid = _commit(ui_repo, {"updater/components.yaml": "a: 2\n"})
        last = _commit(ui_repo, {"updater/components.yaml": "a: 3\n"})
        _, followup = self._run(tmp_path, ui_repo, first, mid)
        followup.write_text(f"{first}\n2\n")
        self._run(tmp_path, ui_repo, mid, last)
        assert followup.read_text().split() == [first]

    @pytest.mark.parametrize(
        "unit",
        [
            "BlocksScreen.service",
            "BlocksScreen-xorg.service",
            "BlocksScreen-splash-holder.service",
        ],
    )
    def test_ui_unit_change_defers_to_install_updater(self, tmp_path, ui_repo, unit):
        # BUG-24: the hook never writes /etc itself; install-updater renders the unit atomically.
        prev = _commit(ui_repo, {f"scripts/{unit}": "[Unit]\n"})
        new = _commit(ui_repo, {f"scripts/{unit}": "[Unit]\nDescription=x\n"})
        sentinel, _ = self._run(tmp_path, ui_repo, prev, new)
        assert sentinel.read_text().split() == ["install"]

    def test_outside_updater_no_restart_sentinel(self, tmp_path, ui_repo):
        # CLI/manual runs: nothing defers the restart, so none is requested.
        prev = _commit(ui_repo, {"updater/components.yaml": "a: 1\n"})
        new = _commit(ui_repo, {"updater/components.yaml": "a: 2\n"})
        sentinel, followup = self._run(
            tmp_path, ui_repo, prev, new, BS_UPDATER_SELF_UPDATE=""
        )
        assert not sentinel.exists()
        assert followup.exists()


RF50_HOOK = HOOK.parent / "RF50-Klipper.sh"


@pytest.fixture
def rf50_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    cam = tmp_path / "dev" / "cam0"
    cam.parent.mkdir()
    cam.write_text("")
    repo = home / "RF50-Klipper"
    repo.mkdir(parents=True)
    (repo / "crowsnest.conf").write_text(f"[cam 1]\ndevice: {cam}  # by-id\n")
    conf = home / "printer_data" / "config" / "crowsnest.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text("[cam 1]\ndevice: /dev/video0\n")
    return home


def _run_rf50_hook(
    tmp_path: Path, home: Path, **extra: str
) -> subprocess.CompletedProcess:
    return _run_hh_hook(
        tmp_path,
        home,
        hook=RF50_HOOK,
        COMPONENT_PATH=str(home / "RF50-Klipper"),
        **extra,
    )


def _rf50_conf(home: Path) -> Path:
    return home / "printer_data" / "config" / "crowsnest.conf"


def _rf50_backups(home: Path) -> list[Path]:
    return sorted((home / ".rf50_backups").glob("crowsnest.conf.*"))


def _change_template(home: Path, line: str) -> None:
    template = home / "RF50-Klipper" / "crowsnest.conf"
    template.write_text(template.read_text() + line)


class TestRF50KlipperHook:
    def test_installs_backs_up_and_restarts(self, tmp_path, rf50_home):
        result = _run_rf50_hook(tmp_path, rf50_home)
        assert result.returncode == 0, result.stderr
        conf = _rf50_conf(rf50_home)
        assert not conf.is_symlink()
        assert (
            conf.read_text()
            == (rf50_home / "RF50-Klipper" / "crowsnest.conf").read_text()
        )
        backups = _rf50_backups(rf50_home)
        assert [b.read_text() for b in backups] == ["[cam 1]\ndevice: /dev/video0\n"]
        assert _sudo_calls(tmp_path) == ["-n systemctl restart crowsnest.service"]

    def test_back_to_back_runs_keep_every_backup(self, tmp_path, rf50_home):
        conf = _rf50_conf(rf50_home)
        _run_rf50_hook(tmp_path, rf50_home)
        conf.write_text("second\n")
        _change_template(rf50_home, "max_fps: 15\n")
        _run_rf50_hook(tmp_path, rf50_home)
        assert sorted(b.read_text() for b in _rf50_backups(rf50_home)) == [
            "[cam 1]\ndevice: /dev/video0\n",
            "second\n",
        ]

    def test_local_edits_kept_until_template_changes(self, tmp_path, rf50_home):
        conf = _rf50_conf(rf50_home)
        _run_rf50_hook(tmp_path, rf50_home)
        conf.write_text(conf.read_text() + "resolution: 640x480\n")
        result = _run_rf50_hook(tmp_path, rf50_home)
        assert result.returncode == 0, result.stderr
        assert "resolution: 640x480" in conf.read_text()
        assert len(_sudo_calls(tmp_path)) == 1
        _change_template(rf50_home, "max_fps: 15\n")
        _run_rf50_hook(tmp_path, rf50_home)
        assert "resolution: 640x480" not in conf.read_text()
        assert "max_fps: 15" in conf.read_text()
        assert len(_rf50_backups(rf50_home)) == 2

    def test_restart_argv_matches_sudoers_rule(self, tmp_path, rf50_home):
        _run_rf50_hook(tmp_path, rf50_home)
        manifest = (HOOK.parents[2] / "updater" / "components.yaml").read_text()
        assert re.search(r"^\s*service: crowsnest\.service$", manifest, re.M)
        assert _sudo_calls(tmp_path) == ["-n systemctl restart crowsnest.service"]

    def test_up_to_date_is_noop(self, tmp_path, rf50_home):
        _run_rf50_hook(tmp_path, rf50_home)
        result = _run_rf50_hook(tmp_path, rf50_home)
        assert result.returncode == 0, result.stderr
        assert len(_sudo_calls(tmp_path)) == 1
        assert len(_rf50_backups(rf50_home)) == 1

    def test_missing_camera_keeps_local_conf(self, tmp_path, rf50_home):
        (tmp_path / "dev" / "cam0").unlink()
        result = _run_rf50_hook(tmp_path, rf50_home)
        assert result.returncode == 0, result.stderr
        assert _rf50_conf(rf50_home).read_text() == "[cam 1]\ndevice: /dev/video0\n"
        assert _sudo_calls(tmp_path) == []

    def test_current_by_path_template_is_skipped(self, tmp_path, rf50_home):
        (rf50_home / "RF50-Klipper" / "crowsnest.conf").write_text(
            "[cam 1]\n"
            "#device: /dev/video0                     # See Log for available ...\n"
            "device: /dev/v4l/by-path/platform-xhci-hcd.4.auto-usb-0:1.4:1.0"
            "-video-index0\n"
        )
        result = _run_rf50_hook(tmp_path, rf50_home)
        assert result.returncode == 0, result.stderr
        assert "by-path/platform-xhci-hcd.4" in result.stdout
        assert _rf50_conf(rf50_home).read_text() == "[cam 1]\ndevice: /dev/video0\n"
        assert _sudo_calls(tmp_path) == []

    def test_symlinked_conf_is_replaced_by_copy(self, tmp_path, rf50_home):
        conf = _rf50_conf(rf50_home)
        conf.unlink()
        conf.symlink_to(rf50_home / "RF50-Klipper" / "crowsnest.conf")
        result = _run_rf50_hook(tmp_path, rf50_home)
        assert result.returncode == 0, result.stderr
        assert conf.is_file() and not conf.is_symlink()
        assert len(_sudo_calls(tmp_path)) == 1

    @pytest.mark.parametrize(
        "extra",
        [
            {"BS_UPDATER_PRINTING": "1"},
            {"BS_UPDATER_PENDING_RESTARTS": "crowsnest.service klipper.service"},
        ],
    )
    def test_installs_without_restart(self, tmp_path, rf50_home, extra):
        result = _run_rf50_hook(tmp_path, rf50_home, **extra)
        assert result.returncode == 0, result.stderr
        assert "by-id" in _rf50_conf(rf50_home).read_text()
        assert _sudo_calls(tmp_path) == []

    def test_failed_restart_warns(self, tmp_path, rf50_home):
        result = _run_rf50_hook(tmp_path, rf50_home, SUDO_RC="1")
        assert result.returncode == 0, result.stderr
        assert "WARN: could not restart" in result.stdout


SPOOLMAN_HOOK = HOOK.with_name("Spoolman.sh")
_RELEASE_INFO = '{\n  "project_name": "Spoolman",\n  "version": "v0.26.0"\n}\n'


@pytest.fixture
def spoolman_home(tmp_path: Path) -> Path:
    """A Spoolman clone carrying both factory leftovers."""
    home = tmp_path / "home"
    repo = home / "Spoolman"
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts" / "start.sh").write_text("")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    (repo / "Spoolman" / ".venv").mkdir(parents=True)
    (repo / "Spoolman" / "release_info.json").write_text(_RELEASE_INFO)
    (repo / "Spoolman" / ".env").write_text(
        "#SPOOLMAN_DIR_DATA=/home/pi/spoolman_data\n"
    )
    (repo / "uv").mkdir()
    for name in ("uv", "uvx"):
        (repo / "uv" / name).write_text("")
    return home


def _run_spoolman_hook(
    tmp_path: Path, home: Path, health: str = "healthy", unit_dir: str = ""
) -> subprocess.CompletedProcess:
    """Run Spoolman.sh with stub uv/curl/systemctl/sudo/sleep; no moonraker.conf."""
    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir(exist_ok=True)
    stubs = {
        "curl": f'echo \'{{"status": "{health}"}}\'',
        "systemctl": f'[ "$1" = show ] && echo "{unit_dir}"; exit 0',
        "sudo": "exit 0",
        "sleep": "exit 0",
        "uv": "exit 0",
    }
    for name, body in stubs.items():
        (stub_bin / name).write_text(f"#!/bin/bash\n{body}\n")
        (stub_bin / name).chmod(0o755)
    env = {
        "PATH": f"{stub_bin}:{os.environ['PATH']}",
        "HOME": str(home),
        "COMPONENT_PATH": str(home / "Spoolman"),
        "BLOCKSSCREEN_VENV": str(tmp_path / "no-venv"),
    }
    return subprocess.run(
        ["bash", str(SPOOLMAN_HOOK)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


class TestSpoolmanHook:
    def test_removes_factory_leftovers(self, tmp_path, spoolman_home):
        repo = spoolman_home / "Spoolman"
        result = _run_spoolman_hook(tmp_path, spoolman_home)
        assert result.returncode == 0, result.stdout + result.stderr
        assert not (repo / "Spoolman").exists()
        assert not (repo / "uv").exists()
        assert (repo / "scripts" / "start.sh").exists()

    def test_keeps_dirs_without_installer_fingerprint(self, tmp_path, spoolman_home):
        repo = spoolman_home / "Spoolman"
        (repo / "Spoolman" / "release_info.json").unlink()
        (repo / "uv" / "notes.txt").write_text("mine")
        result = _run_spoolman_hook(tmp_path, spoolman_home)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (repo / "Spoolman").is_dir()
        assert (repo / "uv" / "notes.txt").exists()

    def test_keeps_tracked_and_unit_dirs(self, tmp_path, spoolman_home):
        repo = spoolman_home / "Spoolman"
        _git(repo, "add", "uv")
        result = _run_spoolman_hook(
            tmp_path, spoolman_home, unit_dir=str(repo / "Spoolman")
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert (repo / "Spoolman" / "release_info.json").exists()
        assert (repo / "uv" / "uv").exists()

    def test_git_failure_keeps_leftovers(self, tmp_path, spoolman_home):
        repo = spoolman_home / "Spoolman"
        (repo / ".git" / "index").write_bytes(b"corrupt")
        result = _run_spoolman_hook(tmp_path, spoolman_home)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (repo / "Spoolman").is_dir()
        assert (repo / "uv").is_dir()

    @pytest.mark.parametrize(
        ("rel", "text"),
        [
            ("data/spoolman.db", ""),
            ("backups/spoolman.db.1", ""),
            (".env", "SPOOLMAN_DIR_DATA=/home/blocks/Spoolman/Spoolman/data\n"),
            (".env", "export SPOOLMAN_DIR_BACKUPS=/srv/bk\n"),
        ],
    )
    def test_keeps_release_dir_with_data(self, tmp_path, spoolman_home, rel, text):
        release = spoolman_home / "Spoolman" / "Spoolman"
        (release / rel).parent.mkdir(parents=True, exist_ok=True)
        (release / rel).write_text(text)
        result = _run_spoolman_hook(tmp_path, spoolman_home)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (release / rel).exists()
        assert "kept Spoolman/" in result.stdout

    def test_keeps_symlinked_dir(self, tmp_path, spoolman_home):
        repo = spoolman_home / "Spoolman"
        target = tmp_path / "shared-uv"
        (repo / "uv").rename(target)
        (repo / "uv").symlink_to(target)
        result = _run_spoolman_hook(tmp_path, spoolman_home)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (repo / "uv").is_symlink()
        assert (target / "uv").exists()

    def test_unhealthy_install_keeps_leftovers(self, tmp_path, spoolman_home):
        repo = spoolman_home / "Spoolman"
        result = _run_spoolman_hook(tmp_path, spoolman_home, health="down")
        assert result.returncode == 1
        assert (repo / "Spoolman").is_dir()
        assert (repo / "uv").is_dir()
