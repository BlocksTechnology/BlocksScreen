"""Per-board flash journal: every state change is on disk before the step that follows it.

`recover` reads it after a crash or power cut and knows, per board, whether the last
write was cut (reflash), finished but unconfirmed (confirm), or settled (nothing).
Each entry keeps the endpoint it was written through, so `recover` needs no new scan.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from pathlib import Path

SCHEMA = 1


class State(StrEnum):
    """Where one board is in its write; VERIFIED and FAILED are final."""

    PLANNED = "planned"
    WRITING = "writing"
    WRITTEN = "written"
    VERIFIED = "verified"
    FAILED = "failed"


class Recovery(StrEnum):
    """What `recover` does for a board found in a given state."""

    NONE = "none"
    CONFIRM = "confirm"  # write finished, Klipper has not yet reported the version
    REFLASH = "reflash"  # write was cut: the app may be torn, reflash a known image


_NEXT: dict[State, frozenset[State]] = {
    State.PLANNED: frozenset({State.WRITING, State.FAILED}),
    State.WRITING: frozenset({State.WRITTEN, State.FAILED}),
    State.WRITTEN: frozenset({State.VERIFIED, State.FAILED}),
    State.VERIFIED: frozenset(),
    State.FAILED: frozenset(),
}

_RECOVERY = {State.WRITING: Recovery.REFLASH, State.WRITTEN: Recovery.CONFIRM}


class JournalError(Exception):
    """Journal unreadable, or a state change the state machine forbids."""


@dataclass(frozen=True)
class Entry:
    """One board's write: the image it gets and how far that has gone."""

    name: str
    target_version: str
    image_sha256: str
    iface: str = ""
    device: str = ""
    action: str = ""
    state: State = State.PLANNED
    detail: str = ""
    failed_in: State | None = (
        None  # state the board was in when the run marked it failed
    )

    @property
    def final(self) -> bool:
        """True once no further change is allowed."""
        return not _NEXT[self.state]

    @property
    def recovery(self) -> Recovery:
        """Action `recover` takes for this board."""
        # A failure keeps what its state needed: a cut write still needs a reflash.
        state = self.failed_in if self.state is State.FAILED else self.state
        return _RECOVERY.get(state, Recovery.NONE) if state else Recovery.NONE


def write_atomic(path: Path, text: str) -> None:
    """Replace `path` so a crash leaves either the old or the new file, never a mix."""
    tmp = path.with_name(f".{path.name}.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    # The rename itself is only durable once the directory entry is synced.
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


class Journal:
    """Fsynced journal of one apply run, stored as a single JSON file."""

    def __init__(self, path: Path, source_version: str, entries: Iterable[Entry]):
        """Wrap entries already on disk; use `create` or `load` instead."""
        self.path = path
        self.source_version = source_version
        self._entries = {e.name: e for e in entries}

    @classmethod
    def create(
        cls, path: Path, source_version: str, entries: Iterable[Entry]
    ) -> Journal:
        """Start a run; refuses while an earlier run still needs `recover`."""
        if path.exists() and cls.load(path).unfinished():
            raise JournalError(f"{path} has unfinished boards; run recover first")
        journal = cls(path, source_version, entries)
        journal._save(journal._entries)
        return journal

    @classmethod
    def load(cls, path: Path) -> Journal:
        """Read a journal written by `create`/`advance`."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise JournalError(f"{path}: not a JSON object")
            if data.get("schema") != SCHEMA:
                raise JournalError(f"{path}: schema {data.get('schema')!r}")
            entries = [
                Entry(
                    **item
                    | {
                        "state": State(item["state"]),
                        "failed_in": State(item["failed_in"])
                        if item.get("failed_in")
                        else None,
                    }
                )
                for item in data["boards"]
            ]
            return cls(path, data["source_version"], entries)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise JournalError(f"{path}: unreadable journal: {exc}") from exc

    @property
    def entries(self) -> tuple[Entry, ...]:
        """Boards in plan order."""
        return tuple(self._entries.values())

    def unfinished(self) -> tuple[Entry, ...]:
        """Boards a crash left mid-run, which `recover` must handle."""
        return tuple(e for e in self._entries.values() if e.recovery != Recovery.NONE)

    def advance(self, name: str, state: State, detail: str = "") -> Entry:
        """Move one board to `state`; returns only after the change is on disk."""
        try:
            entry = self._entries[name]
        except KeyError as exc:
            raise JournalError(f"{name}: not in this run") from exc
        if state not in _NEXT[entry.state]:
            raise JournalError(f"{name}: {entry.state} -> {state} not allowed")
        failed_in = entry.state if state is State.FAILED else None
        new = replace(entry, state=state, detail=detail, failed_in=failed_in)
        # Memory follows disk: a failed save leaves the old state in both.
        self._save({**self._entries, name: new})
        self._entries[name] = new
        return new

    def _save(self, entries: dict[str, Entry]) -> None:
        data = {
            "schema": SCHEMA,
            "source_version": self.source_version,
            "boards": [asdict(e) for e in entries.values()],
        }
        write_atomic(self.path, json.dumps(data, indent=2) + "\n")
