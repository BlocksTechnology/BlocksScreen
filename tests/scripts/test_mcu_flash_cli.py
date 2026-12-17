"""Tests for scripts/mcu_flash/cli.py: board states and plan exit codes."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(_SCRIPTS))

from mcu_flash import cli, detect  # noqa: E402
from mcu_flash.cli import ExitCode, board_state, main  # noqa: E402
from mcu_flash.detect import KlipperMcu, Observations, UsbDevice  # noqa: E402
from mcu_flash.model import Detection, Iface  # noqa: E402

SRC = "v0.13.0-bl.1-225-g14edee70-dirty"
OLD = "v0.12.0-5-gdeadbee"
CAN_IDS = {"mcu": "a52c4af41c6e", "mcu Toolhead": "8c5d825022d2"}


def _obs(versions: dict[str, str], **kw) -> Observations:
    mcus = tuple(
        KlipperMcu(
            s, v, canbus_uuid=CAN_IDS.get(s, ""), serial="" if s in CAN_IDS else "x"
        )
        for s, v in versions.items()
    )
    kw.setdefault("print_state", "standby")
    kw.setdefault("idle_state", "Idle")
    return Observations(host_version=SRC, klippy_state="ready", mcus=mcus, **kw)


def _run(monkeypatch, capsys, obs: Observations, *argv: str) -> tuple[int, dict]:
    monkeypatch.setattr(detect, "observe", lambda *_a, **_k: obs)
    code = main([*argv, "--json"])
    return code, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    ("det", "state"),
    [
        (None, "not detected"),
        (Detection("b", Iface.DFU, "1-1"), "bootloader"),
        (Detection("b", Iface.USB, "/dev/x", OLD, in_katapult=True), "bootloader"),
        (Detection("b", Iface.CAN, "uuid"), "unknown"),
        (Detection("b", Iface.CAN, "uuid", SRC.removesuffix("-dirty")), "current"),
        (Detection("b", Iface.CAN, "uuid", OLD), "outdated"),
    ],
)
def test_board_state(det, state):
    assert board_state(det, SRC) == state


def test_status_lists_every_board(monkeypatch, capsys):
    obs = _obs({"mcu": SRC, "mcu Toolhead": OLD, "mcu pi": SRC})
    code, data = _run(monkeypatch, capsys, obs, "status")
    assert code == ExitCode.OK
    states = {r["name"]: r["state"] for r in data["boards"]}
    assert states == {
        "ebb_can": "outdated",
        "eddy_duo": "not detected",
        "octopus": "current",
        "pi": "current",
    }


def test_plan_all_current_is_ok(monkeypatch, capsys):
    obs = _obs({"mcu": SRC, "mcu Toolhead": SRC, "mcu pi": SRC})
    code, data = _run(monkeypatch, capsys, obs, "plan")
    assert code == ExitCode.OK and data["ok"] and data["steps"] == []


def test_plan_outdated_can_node_is_ok(monkeypatch, capsys):
    obs = _obs({"mcu": SRC, "mcu Toolhead": OLD, "mcu pi": SRC})
    code, data = _run(monkeypatch, capsys, obs, "plan")
    assert code == ExitCode.OK
    assert [(s["name"], s["action"]) for s in data["steps"]] == [
        ("ebb_can", "katapult")
    ]


def test_plan_defers_bridge_without_katapult(monkeypatch, capsys):
    obs = _obs({"mcu": OLD, "mcu Toolhead": OLD, "mcu pi": SRC})
    code, data = _run(monkeypatch, capsys, obs, "plan")
    assert code == ExitCode.NEEDS_PERSON and data["ok"]
    assert [s["name"] for s in data["steps"]] == ["ebb_can"]
    assert data["deferred"][0]["name"] == "octopus"


def test_plan_refused_while_printing(monkeypatch, capsys):
    obs = _obs({"mcu Toolhead": OLD}, print_state="printing")
    code, data = _run(monkeypatch, capsys, obs, "plan")
    assert code == ExitCode.FAILED and data["steps"] == []


def test_plan_rom_bootsel_needs_person(monkeypatch, capsys):
    obs = _obs({"mcu": SRC, "mcu pi": SRC}, usb=(UsbDevice("1-2", "2e8a:0003"),))
    code, data = _run(monkeypatch, capsys, obs, "plan")
    assert code == ExitCode.NEEDS_PERSON
    assert [(s["name"], s["action"]) for s in data["steps"]] == [
        ("eddy_duo", "rom-full")
    ]


def test_plan_refused_while_gcode_runs(monkeypatch, capsys):
    obs = _obs({"mcu Toolhead": OLD}, idle_state="Printing")
    code, data = _run(monkeypatch, capsys, obs, "plan")
    assert code == ExitCode.FAILED and data["refused"][0]["name"] == "*"


def test_plan_without_source_version_still_emits_plan(monkeypatch, capsys):
    code, data = _run(
        monkeypatch, capsys, Observations(errors=("moonraker: down",)), "plan"
    )
    assert code == ExitCode.FAILED and not data["ok"]
    assert "source version" in data["refused"][0]["reason"]
    assert data["errors"] == ["moonraker: down"]


def test_empty_config_dir_is_usage_error_with_json(tmp_path, monkeypatch, capsys):
    code, data = _run(
        monkeypatch, capsys, Observations(), "scan", "--config-dir", str(tmp_path)
    )
    assert code == ExitCode.USAGE and "no board configs" in data["errors"][0]


def test_scan_detections_are_json(monkeypatch, capsys):
    code, data = _run(monkeypatch, capsys, _obs({"mcu Toolhead": OLD}), "scan")
    assert code == ExitCode.OK
    assert data["detections"][0]["iface"] == "can"


def test_default_config_dir_is_shipped_inventory():
    assert cli.DEFAULT_CONFIG_DIR == _SCRIPTS / "mcu_config"
