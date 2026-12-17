"""Unit test for RestartMarker boot-scoped persistence"""

import pathlib

import pytest

from BlocksScreen.lib.utils.restart_marker import RestartMarker


@pytest.fixture
def boot_id(tmp_path) -> pathlib.Path:
    path = tmp_path / "boot_id"
    path.write_text("boot-a\n", encoding="utf-8")
    return path


@pytest.fixture
def marker(tmp_path, boot_id) -> RestartMarker:
    return RestartMarker(tmp_path / "state" / "pending", boot_id)


def test_set_survives_a_new_instance(marker, boot_id) -> None:
    marker.set()
    assert RestartMarker(marker.path, boot_id).pending()


def test_clear_drops_it(marker) -> None:
    marker.set()
    marker.clear()
    assert not marker.pending()


def test_unset_is_not_pending(marker) -> None:
    assert not marker.pending()


def test_reboot_makes_it_stale(marker, boot_id) -> None:
    marker.set()
    boot_id.write_text("boot-b\n", encoding="utf-8")
    assert not marker.pending()
    assert not marker.path.exists()


def test_unreadable_boot_id_is_never_pending(tmp_path) -> None:
    marker = RestartMarker(tmp_path / "pending", tmp_path / "missing")
    marker.set()
    assert not marker.pending()
