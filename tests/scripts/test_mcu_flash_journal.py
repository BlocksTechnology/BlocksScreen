"""Tests for scripts/mcu_flash/journal.py state machine and persistence."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(_SCRIPTS))

from mcu_flash.journal import (  # noqa: E402
    Entry,
    Journal,
    JournalError,
    Recovery,
    State,
)

SRC = "v0.13.0-100-gabc1234"


@pytest.fixture
def journal(tmp_path):
    entries = [Entry("pi", SRC, "aa"), Entry("ebb_can", SRC, "bb")]
    return Journal.create(tmp_path / "journal.json", SRC, entries)


def test_full_run_reaches_final_and_leaves_no_temp(journal):
    for state in (State.WRITING, State.WRITTEN, State.VERIFIED):
        journal.advance("pi", state)
    journal.advance("ebb_can", State.FAILED, "checksum mismatch")
    assert all(e.final for e in journal.entries)
    assert not journal.unfinished()
    assert [p.name for p in journal.path.parent.iterdir()] == ["journal.json"]


def test_every_change_is_on_disk_before_advance_returns(journal):
    journal.advance("ebb_can", State.WRITING)
    reloaded = Journal.load(journal.path)
    assert [e.state for e in reloaded.entries] == [State.PLANNED, State.WRITING]
    assert reloaded.source_version == SRC


@pytest.mark.parametrize(
    ("states", "recovery"),
    [
        ((), Recovery.NONE),
        ((State.WRITING,), Recovery.REFLASH),
        ((State.WRITING, State.WRITTEN), Recovery.CONFIRM),
        ((State.WRITING, State.WRITTEN, State.VERIFIED), Recovery.NONE),
        ((State.FAILED,), Recovery.NONE),
        ((State.WRITING, State.FAILED), Recovery.REFLASH),  # app may be torn
        ((State.WRITING, State.WRITTEN, State.FAILED), Recovery.CONFIRM),
    ],
)
def test_recovery_follows_last_state(journal, states, recovery):
    for state in states:
        journal.advance("pi", state)
    assert Journal.load(journal.path).entries[0].recovery is recovery


@pytest.mark.parametrize(
    "states",
    [
        (State.WRITTEN,),  # skips writing
        (State.WRITING, State.VERIFIED),  # skips written
        (State.WRITING, State.FAILED, State.WRITING),  # leaves a final state
    ],
)
def test_illegal_transition_refused_and_not_saved(journal, states):
    *legal, bad = states
    for state in legal:
        journal.advance("pi", state)
    before = journal.path.read_text()
    with pytest.raises(JournalError, match="not allowed"):
        journal.advance("pi", bad)
    assert journal.path.read_text() == before


def test_entry_keeps_endpoint_and_failure_point(tmp_path):
    entry = Entry("octopus", SRC, "cc", "usb", "/dev/serial/by-id/x", "katapult")
    journal = Journal.create(tmp_path / "journal.json", SRC, [entry])
    journal.advance("octopus", State.WRITING)
    journal.advance("octopus", State.FAILED, "usb gone")
    (loaded,) = Journal.load(journal.path).entries
    assert (loaded.device, loaded.action, loaded.failed_in) == (
        "/dev/serial/by-id/x",
        "katapult",
        State.WRITING,
    )
    assert loaded.recovery is Recovery.REFLASH


def test_unknown_board_refused(journal):
    with pytest.raises(JournalError, match="not in this run"):
        journal.advance("octopus", State.WRITING)


def test_new_run_refused_while_old_run_needs_recover(journal):
    journal.advance("pi", State.WRITING)
    with pytest.raises(JournalError, match="recover first"):
        Journal.create(journal.path, SRC, [Entry("pi", SRC, "cc")])


def test_new_run_replaces_settled_run(journal):
    journal.advance("pi", State.FAILED)
    journal.advance("ebb_can", State.FAILED)
    fresh = Journal.create(journal.path, SRC, [Entry("pi", SRC, "cc")])
    assert Journal.load(fresh.path).entries == (Entry("pi", SRC, "cc"),)


@pytest.mark.parametrize(
    "text",
    [
        "{not json",
        json.dumps({"schema": 99, "source_version": SRC, "boards": []}),
        json.dumps({"schema": 1, "source_version": SRC, "boards": [{"name": "pi"}]}),
        json.dumps({"schema": 1, "boards": []}),
        "[]",
        "null",
        json.dumps({"schema": 1, "source_version": SRC, "boards": [[]]}),
    ],
)
def test_unreadable_journal_raises(tmp_path, text):
    path = tmp_path / "journal.json"
    path.write_text(text)
    with pytest.raises(JournalError):
        Journal.load(path)


def test_failed_save_leaves_memory_unchanged(journal, monkeypatch):
    def _full_disk(*_args):
        raise OSError("no space")

    monkeypatch.setattr("mcu_flash.journal.write_atomic", _full_disk)
    with pytest.raises(OSError):
        journal.advance("pi", State.WRITING)
    assert [e.state for e in journal.entries] == [State.PLANNED, State.PLANNED]


def test_fresh_entry_has_no_failure_point():
    assert Entry("pi", SRC, "cc").failed_in is None
