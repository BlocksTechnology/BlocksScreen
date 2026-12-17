"""Tests for scripts/mcu_flash inventory loading and plan decisions."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(_SCRIPTS))

from mcu_flash.inventory import (  # noqa: E402
    InventoryError,
    load_board,
    load_inventory,
    parse_int,
    parse_metadata,
)
from mcu_flash.model import Detection, Iface  # noqa: E402
from mcu_flash.plan import Action, make_plan  # noqa: E402

CONFIGS = _SCRIPTS / "mcu_config"
SRC = "v0.13.0-100-gabc1234"
OLD = "v0.12.0-5-gdeadbee"


@pytest.fixture(scope="module")
def boards():
    return {b.name: b for b in load_inventory(CONFIGS)}


def _plan(boards, dets, **kw):
    return make_plan(
        list(boards.values()),
        dets,
        SRC,
        **{"print_state": "standby", "idle_state": "Idle"} | kw,
    )


@pytest.fixture
def katapult_bridge(boards, tmp_path):
    """The Octopus bridge as it will be once Katapult sits in its first sector."""
    text = (
        (CONFIGS / "octopus.config")
        .read_text()
        .replace(
            "CONFIG_FLASH_APPLICATION_ADDRESS=0x8000000",
            "CONFIG_FLASH_APPLICATION_ADDRESS=0x8020000",
        )
    )
    cfg = tmp_path / "octopus.config"
    cfg.write_text(text)
    return boards | {"octopus": load_board(cfg)}


def test_shipped_inventory_shape(boards):
    assert sorted(boards) == ["ebb_can", "eddy_duo", "octopus", "pi"]
    ebb, eddy, octo, pi = (boards[n] for n in ("ebb_can", "eddy_duo", "octopus", "pi"))
    assert (ebb.mach, ebb.behind_bootloader, ebb.is_bridge) == ("stm32", True, False)
    assert ebb.katapult_kconfig is not None
    assert (eddy.mach, eddy.behind_bootloader) == ("rp2040", True)
    assert (octo.mach, octo.behind_bootloader, octo.is_bridge) == ("stm32", False, True)
    assert octo.app_addr == 0x8000000
    assert pi.mach == "linux" and pi.meta["linux"] == "klipper-mcu"


def test_metadata_stops_at_first_setting_and_strips_ids():
    text = (
        "# dfu: 0483 : df11\n# serial: usb-Klipper rp2040*\nX=y\n# bootsel: 2e8a:0003\n"
    )
    assert parse_metadata(text) == {"dfu": "0483:df11", "serial": "usb-Klipper rp2040*"}


def test_bad_vidpid_rejected(tmp_path):
    cfg = tmp_path / "bad.config"
    cfg.write_text("# dfu: 0483-df11\nCONFIG_MACH_STM32=y\n")
    with pytest.raises(InventoryError, match="vid:pid"):
        load_board(cfg)


def test_current_boards_skipped_and_bridge_last(katapult_bridge):
    boards = katapult_bridge
    dets = [
        Detection("octopus", Iface.USB, "/dev/serial/by-id/x", OLD),
        Detection("ebb_can", Iface.CAN, "aabbccddeeff", OLD),
        Detection("pi", Iface.LINUX, "klipper-mcu", SRC),
    ]
    plan = _plan(boards, dets)
    assert plan.ok
    assert [s.name for s in plan.steps] == ["ebb_can", "octopus"]
    assert [s.action for s in plan.steps] == [Action.KATAPULT, Action.KATAPULT]
    assert {n.name: n.reason for n in plan.skipped} == {
        "pi": "up to date",
        "eddy_duo": "not detected",
    }


@pytest.mark.parametrize("iface", [Iface.CAN, Iface.USB])
def test_board_without_katapult_deferred_while_others_update(boards, iface):
    dets = [
        Detection("octopus", iface, "a52c4af41c6e", OLD),
        Detection("ebb_can", Iface.CAN, "uuid", OLD),
    ]
    plan = _plan(boards, dets)
    assert plan.ok and [s.name for s in plan.steps] == ["ebb_can"]
    assert "only ROM DFU" in plan.deferred[0].reason


def test_named_board_without_katapult_refused(boards):
    plan = _plan(
        boards, [Detection("octopus", Iface.USB, "/dev/x", OLD)], names=["octopus"]
    )
    assert not plan.ok and not plan.steps and "only ROM DFU" in plan.refused[0].reason


@pytest.mark.parametrize("state", ["printing", "paused", ""])
def test_refused_unless_printer_idle(boards, state):
    plan = _plan(
        boards, [Detection("ebb_can", Iface.CAN, "uuid", OLD)], print_state=state
    )
    assert not plan.ok and not plan.steps and plan.refused[0].name == "*"


@pytest.mark.parametrize("klippy", ["shutdown", "error"])
def test_halted_klippy_stale_job_does_not_block(boards, klippy):
    # An MCU error mid-print leaves print_stats "paused"; the flash that fixes it must run.
    dets = [Detection("ebb_can", Iface.CAN, "uuid", OLD)]
    plan = _plan(
        boards, dets, klippy_state=klippy, print_state="paused", idle_state="Printing"
    )
    assert [s.name for s in plan.steps] == ["ebb_can"]


def test_startup_klippy_still_counts_as_busy(boards):
    dets = [Detection("ebb_can", Iface.CAN, "uuid", OLD)]
    plan = _plan(boards, dets, klippy_state="startup", print_state="")
    assert not plan.ok and plan.refused[0].name == "*"


def test_unknown_version_skipped_unless_named(boards):
    dets = [Detection("ebb_can", Iface.CAN, "uuid")]
    skipped = {n.name: n.reason for n in _plan(boards, dets).skipped}
    assert skipped["ebb_can"] == "version unknown; name it to flash"
    assert [s.name for s in _plan(boards, dets, names=["ebb_can"]).steps] == ["ebb_can"]


def test_board_waiting_in_katapult_flashed_despite_version(katapult_bridge):
    det = Detection("octopus", Iface.USB, "/dev/k", SRC, in_katapult=True)
    plan = _plan(katapult_bridge, [det])
    assert [s.action for s in plan.steps] == [Action.KATAPULT]


def test_named_boards_flash_even_when_current(boards):
    dets = [Detection("pi", Iface.LINUX, "klipper-mcu", SRC)]
    plan = _plan(boards, dets, names=["PI"])
    assert plan.ok and [s.action for s in plan.steps] == [Action.HOST]


def test_named_but_missing_refuses_whole_plan(boards):
    dets = [Detection("ebb_can", Iface.CAN, "uuid", OLD)]
    plan = _plan(boards, dets, names=["ebb_can", "eddy_duo", "nope"])
    assert not plan.ok
    assert {n.name: n.reason for n in plan.refused} == {
        "eddy_duo": "requested but not detected",
        "nope": "no board config with this name",
    }


def test_repeated_name_refused(boards):
    dets = [Detection("ebb_can", Iface.CAN, "uuid1", OLD)]
    plan = _plan(boards, dets, names=["ebb_can", "EBB_CAN"])
    assert not plan.ok
    assert {n.name: n.reason for n in plan.refused} == {"EBB_CAN": "named twice"}


def test_two_rows_for_one_board_refused(boards):
    dets = [
        Detection("ebb_can", Iface.CAN, "uuid1", OLD),
        Detection("ebb_can", Iface.CAN, "uuid2", OLD),
    ]
    plan = _plan(boards, dets)
    assert not plan.ok and len(plan.refused) == 2
    assert "two writes" in plan.refused[0].reason


@pytest.mark.parametrize("idle", ["Printing", ""])
def test_refused_while_gcode_runs(boards, idle):
    dets = [Detection("ebb_can", Iface.CAN, "uuid", OLD)]
    plan = _plan(boards, dets, idle_state=idle)
    assert not plan.ok and not plan.steps
    assert plan.refused[0].reason == f"toolhead state is {idle or 'unknown'}"


def test_can_nodes_wait_while_bridge_in_bootloader(katapult_bridge):
    dets = [
        Detection("octopus", Iface.USB, "/dev/k", in_katapult=True),
        Detection("ebb_can", Iface.CAN, "uuid", OLD),
    ]
    plan = _plan(katapult_bridge, dets)
    assert plan.ok and [s.name for s in plan.steps] == ["octopus"]
    assert "CAN bus down" in {n.name: n.reason for n in plan.skipped}["ebb_can"]
    named = _plan(katapult_bridge, dets, names=["ebb_can"])
    assert not named.ok and "CAN bus down" in named.refused[0].reason


def test_blank_ebb_in_rom_dfu_gets_katapult_and_app(boards):
    plan = _plan(boards, [Detection("ebb_can", Iface.DFU, "205e3a", SRC)])
    (step,) = plan.steps
    assert plan.ok
    assert (step.action, step.write_addr, step.needs_person) == (
        Action.ROM_FULL,
        0x8000000,
        True,
    )


def test_eddy_in_bootsel_gets_full_image_despite_version(boards):
    plan = _plan(boards, [Detection("eddy_duo", Iface.BOOTSEL, "2e8a:0003", SRC)])
    (step,) = plan.steps
    assert plan.ok and step.action is Action.ROM_FULL and step.needs_person


def test_octopus_dfu_writes_app_at_boot_address(boards):
    plan = _plan(boards, [Detection("octopus", Iface.DFU, "serial", OLD)])
    (step,) = plan.steps
    assert (step.action, step.write_addr, step.bridge) == (
        Action.ROM_APP,
        0x8000000,
        True,
    )


def test_rp2040_without_katapult_in_bootsel_needs_person(tmp_path):
    cfg = tmp_path / "rp.config"
    cfg.write_text("# bootsel: 2e8a:0003\nCONFIG_MACH_RPXXXX=y\n")
    det = Detection("rp", Iface.BOOTSEL, "1-1", OLD)
    plan = make_plan([load_board(cfg)], [det], SRC, print_state="", idle_state="")
    assert not plan.ok
    plan = make_plan(
        [load_board(cfg)], [det], SRC, print_state="standby", idle_state="Idle"
    )
    (step,) = plan.steps
    assert (step.action, step.write_addr, step.needs_person) == (
        Action.ROM_APP,
        None,
        True,
    )


def test_dfu_without_app_address_refused(tmp_path):
    cfg = tmp_path / "octo.config"
    cfg.write_text("# dfu: 0483:df11\nCONFIG_MACH_STM32=y\n")
    det = Detection("octo", Iface.DFU, "1-1", OLD)
    plan = make_plan(
        [load_board(cfg)], [det], SRC, print_state="standby", idle_state="Idle"
    )
    assert not plan.ok and "CONFIG_FLASH_APPLICATION_ADDRESS" in plan.refused[0].reason


def test_duplicate_klipper_section_rejected(tmp_path):
    for name in ("a", "b"):
        (tmp_path / f"{name}.config").write_text(
            "# klipper_section: mcu Toolhead\nCONFIG_MACH_STM32=y\n"
        )
    with pytest.raises(InventoryError, match="already used"):
        load_inventory(tmp_path)


@pytest.mark.parametrize(
    ("text", "want"),
    [("0x8000000", 0x8000000), ("16", 16), ("", None), (None, None), ("0xZZ", None)],
)
def test_parse_int(text, want):
    assert parse_int(text) == want


@pytest.mark.parametrize(
    "det",
    [
        Detection("octopus", Iface.DFU, "serial", OLD),
        Detection("eddy_duo", Iface.BOOTSEL, "1-1"),
    ],
)
def test_unattended_defers_rom_writes(boards, det):
    plan = _plan(boards, [det], unattended=True)
    assert plan.ok and not plan.steps and "someone" in plan.deferred[0].reason
    named = _plan(boards, [det], unattended=True, names=[det.name])
    assert not named.ok and "someone" in named.refused[0].reason


def test_iface_chip_mismatch_refused(boards):
    plan = _plan(boards, [Detection("eddy_duo", Iface.DFU, "serial", OLD)])
    assert not plan.ok and not plan.steps
    assert "needs a stm32" in plan.refused[0].reason


def test_behind_bootloader_without_katapult_config_refused(tmp_path):
    cfg = tmp_path / "ebb_can.config"
    cfg.write_text((CONFIGS / "ebb_can.config").read_text())
    board = load_board(cfg)
    det = Detection("ebb_can", Iface.DFU, "s", OLD)
    plan = make_plan([board], [det], SRC, print_state="standby", idle_state="Idle")
    assert not plan.ok and "katapult.config is missing" in plan.refused[0].reason


def test_dfu_addr_mismatch_refused(tmp_path):
    cfg = tmp_path / "octo.config"
    cfg.write_text(
        "# dfu: 0483:df11\n# dfu_addr: 0x8002000\nCONFIG_MACH_STM32=y\n"
        "CONFIG_FLASH_BOOT_ADDRESS=0x8000000\nCONFIG_FLASH_APPLICATION_ADDRESS=0x8000000\n"
    )
    det = Detection("octo", Iface.DFU, "s", OLD)
    plan = make_plan(
        [load_board(cfg)], [det], SRC, print_state="complete", idle_state="Ready"
    )
    assert not plan.ok and "disagrees" in plan.refused[0].reason


def test_detected_without_config_refused(boards):
    plan = _plan(boards, [Detection("ghost", Iface.CAN, "uuid", OLD)])
    assert not plan.ok and plan.refused[0].name == "ghost"


def test_to_dict_hex_addresses(boards):
    data = _plan(boards, [Detection("ebb_can", Iface.DFU, "s", OLD)]).to_dict()
    assert data["ok"] and data["steps"][0]["write_addr"] == "0x8000000"
    assert data["steps"][0]["action"] == "rom-full"
