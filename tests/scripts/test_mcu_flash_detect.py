"""Tests for scripts/mcu_flash/detect.py: passive observation and board matching."""

from __future__ import annotations

import http.client
import sys
import urllib.error
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(_SCRIPTS))

from mcu_flash import detect  # noqa: E402
from mcu_flash.detect import (  # noqa: E402
    KlipperMcu,
    KlipperView,
    Observations,
    UsbDevice,
    match,
    parse_klipper,
    read_usb_sysfs,
)
from mcu_flash.inventory import load_board, load_inventory  # noqa: E402
from mcu_flash.model import Detection, Iface  # noqa: E402

VER = "v0.13.0-bl.1-225-g14edee70"
DFU = "0483:df11"


@pytest.fixture(scope="module")
def boards():
    return load_inventory(_SCRIPTS / "mcu_config")


def _by_name(dets):
    return {d.name: d for d in dets}


def test_parse_klipper_reads_identity_from_lowercase_settings():
    info = {"software_version": f"{VER}-dirty", "state": "ready"}
    objects = ["mcu", "mcu Toolhead", "mcu pi", "mcu_extra", "heater_bed"]
    status = {
        "configfile": {
            "settings": {
                "mcu": {"canbus_uuid": "a52c4af41c6e"},
                "mcu toolhead": {"canbus_uuid": "8c5d825022d2"},
                "mcu pi": {"serial": "/tmp/klipper_host_mcu"},
            }
        },
        "print_stats": {"state": "standby"},
        "idle_timeout": {"state": "Idle"},
        "mcu": {"mcu_version": VER},
        "mcu Toolhead": {"mcu_version": VER},
    }
    assert parse_klipper(info, objects, status) == KlipperView(
        host_version=f"{VER}-dirty",
        klippy_state="ready",
        print_state="standby",
        idle_state="Idle",
        mcus=(
            KlipperMcu("mcu", VER, "a52c4af41c6e", ""),
            KlipperMcu("mcu Toolhead", VER, "8c5d825022d2", ""),
            KlipperMcu("mcu pi", "", "", "/tmp/klipper_host_mcu"),
        ),
    )


def test_read_usb_sysfs_keeps_devices_and_dfu_layout(tmp_path):
    dev = tmp_path / "1-1.3"
    (dev / "1-1.3:1.0").mkdir(parents=True)
    (dev / "idVendor").write_text("0483\n")
    (dev / "idProduct").write_text("DF11\n")
    (dev / "serial").write_text("205E3A\n")
    (dev / "1-1.3:1.0" / "interface").write_text(
        "@Internal Flash  /0x08000000/8*128Kg\n"
    )
    (tmp_path / "1-1.3:1.0").mkdir()  # sysfs lists interfaces beside devices
    (usb,) = read_usb_sysfs(tmp_path)
    assert usb == UsbDevice(
        "1-1.3", DFU, "205E3A", ("@Internal Flash  /0x08000000/8*128Kg",)
    )


def test_klipper_reported_boards(boards):
    obs = Observations(
        klippy_state="ready",
        mcus=(
            KlipperMcu("mcu", VER, canbus_uuid="a52c4af41c6e"),
            KlipperMcu("mcu Toolhead", VER, canbus_uuid="8c5d825022d2"),
            KlipperMcu("mcu pi", VER, serial="/tmp/klipper_host_mcu"),
            KlipperMcu("mcu EDDY", "", serial="/dev/serial/by-id/usb-Klipper_rp2040_X"),
        ),
    )
    assert _by_name(match(boards, obs)) == {
        "octopus": Detection("octopus", Iface.CAN, "a52c4af41c6e", VER),
        "ebb_can": Detection("ebb_can", Iface.CAN, "8c5d825022d2", VER),
        "pi": Detection("pi", Iface.LINUX, "klipper-mcu", VER),
        "eddy_duo": Detection(
            "eddy_duo", Iface.USB, "/dev/serial/by-id/usb-Klipper_rp2040_X", ""
        ),
    }


def test_rom_beats_klipper_and_specific_layout_claims_first(boards):
    ebb_rom = UsbDevice(
        "1-1.2", DFU, interfaces=("@Internal Flash /0x08000000/256*02Kg",)
    )
    octo_rom = UsbDevice(
        "1-1.4", DFU, interfaces=("@Internal Flash /0x08000000/8*128Kg",)
    )
    # EBB's bare vid:pid would take the first DFU device if the layout match went second.
    obs = Observations(
        mcus=(KlipperMcu("mcu", VER, canbus_uuid="a52c4af41c6e"),),
        usb=(octo_rom, ebb_rom),
    )
    found = _by_name(match(boards, obs))
    assert found["octopus"] == Detection("octopus", Iface.DFU, "1-1.4")
    assert found["ebb_can"] == Detection("ebb_can", Iface.DFU, "1-1.2")


def test_bare_dfu_unclaimed_while_octopus_may_own_it(boards):
    obs = Observations(usb=(UsbDevice("1-1", "2e8a:0003"), UsbDevice("1-2", DFU)))
    found = match(boards, obs)
    assert [(d.name, d.iface, d.device) for d in found] == [
        ("eddy_duo", Iface.BOOTSEL, "1-1"),
    ]


def test_bare_dfu_claimed_once_octopus_is_live(boards):
    obs = Observations(
        klippy_state="ready",
        mcus=(KlipperMcu("mcu", VER, canbus_uuid="a52c4af41c6e"),),
        usb=(UsbDevice("1-2", DFU),),
    )
    found = _by_name(match(boards, obs))
    assert found["ebb_can"] == Detection("ebb_can", Iface.DFU, "1-2")
    assert found["octopus"] == Detection("octopus", Iface.CAN, "a52c4af41c6e", VER)


def test_second_octopus_in_dfu_never_claimed_as_ebb(boards):
    obs = Observations(
        klippy_state="ready",
        mcus=(KlipperMcu("mcu", VER, canbus_uuid="a52c4af41c6e"),),
        usb=(
            UsbDevice("1-2", DFU, interfaces=("@Internal Flash /0x08000000/8*128Kg",)),
        ),
    )
    found = _by_name(match(boards, obs))
    assert "ebb_can" not in found and found["octopus"].iface is Iface.CAN


def test_layout_matches_whole_segments_only(boards):
    only = [b for b in boards if b.name == "octopus"]
    near = UsbDevice("1-2", DFU, interfaces=("@Internal Flash /0x08000000/18*128Kg",))
    assert match(only, Observations(usb=(near,))) == []


def test_octopus_layout_never_claimed_by_wrong_chip(boards):
    only = [b for b in boards if b.name == "octopus"]
    obs = Observations(usb=(UsbDevice("1-2", DFU, interfaces=("/256*02Kg",)),))
    assert match(only, obs) == []


BY_ID = "/dev/serial/by-id/"
OCTO_KLIPPER = BY_ID + "usb-Klipper_stm32h723xx_ABC-if00"
OCTO_KATAPULT = (
    BY_ID + "usb-katapult_stm32h723xx_ABC-if00"
)  # Katapult names itself lowercase


@pytest.fixture
def usb_serial_board(tmp_path):
    cfg = tmp_path / "toy.config"
    cfg.write_text(
        "# serial: /dev/serial/by-id/usb-Klipper_stm32f103*\n"
        "CONFIG_MACH_STM32=y\nCONFIG_USBSERIAL=y\n"
    )
    return load_board(cfg)


@pytest.mark.parametrize(
    ("name", "found"),
    [("usb-Klipper_stm32f103_X-if00", True), ("usb-katapult_stm32f103_X-if00", False)],
)
def test_serial_glob_finds_klipper_name_only(usb_serial_board, name, found):
    dets = match([usb_serial_board], Observations(serial_paths=(BY_ID + name,)))
    want = [Detection("toy", Iface.USB, BY_ID + name)] if found else []
    assert dets == want


def test_serial_glob_unused_for_can_builds(boards):
    assert match(boards, Observations(serial_paths=(OCTO_KLIPPER, OCTO_KATAPULT))) == []


def test_katapult_sighting_beats_stale_klipper_report(boards):
    obs = Observations(
        mcus=(KlipperMcu("mcu", VER, serial=OCTO_KLIPPER),),
        serial_paths=(OCTO_KATAPULT,),
    )
    found = _by_name(match(boards, obs))
    assert found["octopus"] == Detection(
        "octopus", Iface.USB, OCTO_KATAPULT, in_katapult=True
    )


def test_foreign_katapult_sighting_ignored_beside_live_bridge(boards):
    obs = Observations(
        klippy_state="ready",
        mcus=(KlipperMcu("mcu", VER, canbus_uuid="a52c4af41c6e"),),
        serial_paths=(OCTO_KATAPULT,),
    )
    found = _by_name(match(boards, obs))
    assert found["octopus"] == Detection("octopus", Iface.CAN, "a52c4af41c6e", VER)


def test_versions_kept_when_klippy_halted(boards):
    obs = Observations(
        klippy_state="error",
        mcus=(KlipperMcu("mcu Toolhead", VER, canbus_uuid="8c5d825022d2"),),
    )
    assert _by_name(match(boards, obs))["ebb_can"].version == VER


def test_unreached_mcu_reported_null_has_no_version(boards):
    status = {"mcu Toolhead": {"mcu_version": None}}
    view = parse_klipper({"state": "error"}, ["mcu Toolhead"], status)
    assert view.mcus[0].version == ""


def test_board_in_rom_wins_over_halted_klipper_report(boards):
    obs = Observations(
        klippy_state="shutdown",
        mcus=(KlipperMcu("mcu", VER, canbus_uuid="a52c4af41c6e"),),
        usb=(
            UsbDevice("1-2", DFU, interfaces=("@Internal Flash /0x08000000/8*128Kg",)),
        ),
    )
    assert _by_name(match(boards, obs))["octopus"].iface is Iface.DFU


def test_ambiguous_serial_glob_claims_nothing(usb_serial_board):
    paths = (BY_ID + "usb-Klipper_stm32f103_X-if00", BY_ID + "usb-Klipper_stm32f103_Y")
    assert match([usb_serial_board], Observations(serial_paths=paths)) == []


def test_path_bound_by_klipper_never_globbed(boards):
    eddy = BY_ID + "usb-Klipper_rp2040_X"
    obs = Observations(
        klippy_state="ready",
        mcus=(KlipperMcu("mcu EDDY", VER, serial=eddy),),
        serial_paths=(eddy,),
    )
    found = _by_name(match(boards, obs))
    assert found["eddy_duo"] == Detection("eddy_duo", Iface.USB, eddy, VER)


def test_ambiguous_rom_devices_claim_nothing(boards):
    layout = ("@Internal Flash /0x08000000/8*128Kg",)
    obs = Observations(
        usb=(
            UsbDevice("1-1", DFU, interfaces=layout),
            UsbDevice("1-2", DFU, interfaces=layout),
        )
    )
    # Neither the Octopus nor, through its bare vid:pid, the EBB may guess.
    assert match(boards, obs) == []


def test_host_mcu_binary_detects_unreported_pi(boards):
    found = _by_name(match(boards, Observations(host_mcu_installed=True)))
    assert found["pi"] == Detection("pi", Iface.LINUX, "klipper-mcu")


def test_nothing_seen_nothing_detected(boards):
    assert match(boards, Observations()) == []


def _refuse(*_args):
    raise urllib.error.URLError("refused")


class _FakeMoonraker:
    """Records each path asked for and answers like a ready printer."""

    def __init__(self):
        self.calls = []

    def __call__(self, _url, path, _timeout):
        self.calls.append(path)
        if path == "/printer/info":
            return {"software_version": VER, "state": "ready"}
        if path == "/printer/objects/list":
            return {"objects": ["mcu", "mcu Toolhead", "toolhead"]}
        return {"status": {"mcu": {"mcu_version": VER}}}


def test_observe_reports_moonraker_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(detect, "moonraker_get", _refuse)
    (tmp_path / "by-id").mkdir()
    (tmp_path / "by-id" / "usb-Klipper_x").touch()
    obs = detect.observe(
        serial_dir=tmp_path / "by-id",
        usb_root=tmp_path / "none",
        host_mcu=tmp_path / "klipper_mcu",
    )
    assert obs.errors and "refused" in obs.errors[0]
    assert obs.serial_paths == (str(tmp_path / "by-id" / "usb-Klipper_x"),)
    assert (obs.mcus, obs.usb, obs.host_mcu_installed) == ((), (), False)


def test_observe_queries_each_mcu_section(tmp_path, monkeypatch):
    fake = _FakeMoonraker()
    monkeypatch.setattr(detect, "moonraker_get", fake)
    obs = detect.observe(
        serial_dir=tmp_path, usb_root=tmp_path, host_mcu=tmp_path / "x"
    )
    assert fake.calls[-1] == (
        "/printer/objects/query?configfile=settings&print_stats=state"
        "&idle_timeout=state&mcu=mcu_version&mcu%20Toolhead=mcu_version"
    )
    assert [m.section for m in obs.mcus] == ["mcu", "mcu Toolhead"]
    assert not obs.errors


def _wrong_shape(_url, _path, _timeout):
    return ["not", "a", "dict"]


def test_observe_survives_wrong_reply_shape(tmp_path, monkeypatch):
    monkeypatch.setattr(detect, "moonraker_get", _wrong_shape)
    obs = detect.observe(
        serial_dir=tmp_path, usb_root=tmp_path, host_mcu=tmp_path / "x"
    )
    assert obs.errors and obs.mcus == ()


def _cut_reply(_url, _path, _timeout):
    raise http.client.IncompleteRead(b"{")


def test_observe_survives_cut_reply(tmp_path, monkeypatch):
    monkeypatch.setattr(detect, "moonraker_get", _cut_reply)
    obs = detect.observe(
        serial_dir=tmp_path, usb_root=tmp_path, host_mcu=tmp_path / "x"
    )
    assert obs.errors and "IncompleteRead" in obs.errors[0]
