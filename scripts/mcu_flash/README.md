# mcu_flash: design

Standalone flasher that brings every Klipper MCU on a printer to the host Klipper commit.
It replaces `scripts/flash_mcus.sh` in phases; both live side by side until the last phase.

## Goals

- The updater can update outdated boards, first after on-screen confirmation, finally unattended.
- No failure ever needs someone at the printer: every fault ends as old firmware running, new firmware verified, or the board waiting in Katapult for the next `recover`.
- Klipper tracks upstream master; our fork is a gate, not a divergent tree.

## Boundaries

- Python 3.11 standard library only. No BlocksScreen imports; the UI talks to it only through the CLI below.
- Runs as its own transient systemd unit, so a UI or updater restart cannot kill a write.
- Reuses `scripts/mcu_versions.py` (version match, `mcu_versions.json` schema 1) and `scripts/mcu_preflight.py` (kconfig and image checks). Board definitions stay in `scripts/mcu_config/*.config` with their `# key: value` headers.
- Run with `scripts/` on `sys.path`: `cd scripts && python3 -m mcu_flash ...`.

## Layers

Functional core, imperative shell. Decisions are pure and unit-tested; side effects sit in thin adapters that the runner calls in a fixed order.

| Module | Layer | Role | Phase |
|---|---|---|---|
| `model.py` | core | Shared types: `Iface`, `Detection`, bootloader tests | done |
| `inventory.py` | core | Desired boards from `mcu_config/` | done |
| `plan.py` | core | Which boards, by which path, in what order; defers or refuses before any write | done |
| `journal.py` | core | Fsynced per-board state machine read by `recover` | done |
| `detect.py` | shell, read-only | Observed boards: Moonraker `mcu_version` and config, USB by-id, USB sysfs | done |
| `cli.py`, `__main__.py` | shell | `scan`, `status`, `plan` with `--json`; exit codes | done |
| `image.py` | shell | Build from `git archive` of the host commit, sanity checks, sha256, cache and last-known-good | P2 |
| `transports/` | shell | Katapult CAN and USB via `flashtool.py` as a library, Linux host MCU, ROM DFU (gated) | P3 |
| `system.py` | shell | Single-instance lock, Klipper hold drop-in, print guard | P3 |
| `runner.py` | shell | Executes a plan: lock, hold, write, journal, confirm through Moonraker | P3 |
| `events.py` | shell | JSON-lines progress events for the updater and the screen | P3 |

## CLI contract

- `scan --json`, `status --json`, `plan --json`: read-only, safe at any time, including during a print.
- `apply`: runs a plan and writes JSON-lines events to stdout.
- `recover`: reads the journal at boot and settles every unfinished board.
- Exit codes: `0` done, `1` failed with the board still on its old firmware (or a refused plan), `2` usage, `4` needs a person (a deferred board or a ROM step).
- `status` and `scan` always exit `0`; a source that could not be read is listed under `errors`.

## Invariants

- The plan is decided in full before the first write; any refusal means nothing is written.
- In the default plan a board that needs a person is deferred and the rest still update; a board the operator named is refused instead.
- A board whose version is unknown is skipped unless named; a board waiting in a bootloader is always flashed.
- Build and preflight happen before Klipper is stopped. A failed build never touches a board.
- Images are built from a clean `git archive` of the host commit, never inside `~/klipper`: untracked extras make that tree dirty and its version unmatchable.
- Only images whose sha256 matches the gate manifest are written.
- Order: Linux host MCU and CAN nodes first, the USB-to-CAN bridge last. While the bridge waits in a bootloader the CAN bus is down, so CAN nodes are skipped (refused if named) that run.
- One write per board and per device: a board named twice, or two rows for one board or endpoint, refuses the plan.
- Katapult COMPLETE is sent only after a verified readback. Upstream `flashtool.py` sends it in a `finally`, even after a checksum mismatch.
- Done means Moonraker reports the expected `mcu_version`, not that the transfer finished.
- Every journal change is fsynced before the step that follows it.
- Never flashes a bootloader, and refuses any image that overlaps one.
- Never touches a board without a protected Katapult (today: the Octopus bridge, whose app sits at `0x8000000`). ROM DFU drives heater outputs, so it always needs a person.
- Refuses unless `print_stats.state` is standby, complete, cancelled or error, and `idle_timeout.state` is Idle or Ready (Printing means any gcode is running, macros included). An unknown state refuses. One run at a time. One attempt per target version, no retry loops.

## Journal

`planned -> writing -> written -> verified`, and any non-final state can go to `failed`.

| State found by `recover` | Action |
|---|---|
| `writing`, or `failed` while writing | Write was cut and the app may be torn: reflash the target or last-known-good image through Katapult |
| `written`, or `failed` after written | Confirm the version through Moonraker |
| `planned`, `verified`, `failed` before writing | Nothing |

Each entry stores the interface, device and action it was written through, so `recover` needs no fresh scan.

A state change reaches memory only after it is on disk. A new run is refused while the previous one has unfinished boards.

## Detection (P1)

Passive only: no sudo, no bus query, no port opened. Precedence per board:

1. ROM bootloader in USB sysfs (`dfu`/`katapult_dfu`, `bootsel`/`katapult_bootsel`). A memory-layout match (whole `/`-separated segments of the DFU interface name) claims before a bare vid:pid.
2. Waiting in Katapult: only the exact `usb-katapult_` twin of the serial path Klipper has configured for that section.
3. What Klipper reports for the board's `klipper_section`: `canbus_uuid` gives CAN, `serial` gives USB, a Linux config gives the host MCU. Versions count in any Klippy state: shutdown and startup errors still report what identify read, and a board never reached reports null. Only a `ready` Klippy marks a board live for the ROM claim.
4. The host MCU binary, then a unique serial-glob hit running Klipper, for USB-serial builds only (`CONFIG_USBSERIAL=y`).

A ROM device or by-id path is claimed only when exactly one board and one device fit; anything ambiguous is left undetected rather than guessed. Boards live in Klipper are never ROM-claimed, and a device fitting a live board's layout is taken as a second unit of that board, never as a bare-id match. Every open board sharing a vid:pid is a rival: today the EBB in DFU stays undetected unless the Octopus is live, until `katapult_dfu_mem` is recorded (P0). Paths Klipper has bound are never globbed. Katapult names itself `katapult` in lowercase, Klipper uses `Klipper`, so by-id names are compared case-insensitively.

A USB-to-CAN bridge waiting in Katapult has no Klipper serial path to twin, so `scan` does not see it; `recover` finds it through the journal.

Unverified: whether Moonraker serves `configfile.settings` and `mcu_version` while Klippy is in error. Check on a box, read-only. Until then a failed query leaves the print state unknown, and `plan` refuses.

## Rules for later phases (from the P1 design review)

- P2: the target version is the `git describe` of the tree the image is built from; `--source-version` stays an override. A `git archive` build has no `.git`, so Klipper's `buildcommands.py` reads `klippy/.version`: the image builder must write the host version there.
- P2: record each board's ROM DFU memory layout (`katapult_dfu_mem` for the EBB) during the P0 install; the string is not yet verified on hardware.
- P3: a Katapult step requires a per-box proof that Katapult is installed, written at the supervised P0 install. The config alone is not enough: on an STM32 without Katapult, Klipper's bootloader request enters ROM DFU.
- P3: the bridge step needs separate endpoints for the request (CAN uuid, or the running `usb-Klipper_` path) and the write (the re-enumerated `usb-katapult_` path), matched by the chip serial. Never cache device paths across that switch.
- P3: keep an attempt history per board and target version to enforce one attempt per version; `recover` needs a way to settle an old journal after reflashing. If history grows past one run, move the journal to SQLite (stdlib, transactional) instead of more JSON files.
- P3: journal entries store the chip serial or CAN uuid, not a by-id path, which changes across the Katapult switch. `recover` quarantines an unreadable or future-schema journal instead of failing every boot.
- P3: a per-box identity file (Katapult present, chip serials, DFU layouts) is written at the supervised P0 install and read by `plan`.
- P4: Moonraker is queried with three sequential calls of up to 5 s each; give the whole query one deadline.

## Phases

Each phase is its own PR and is box-tested before release.

- P0: patched Katapult (5 upstream PRs) installed once per board, supervised.
- P1: `scan`, `status`, `plan`. The updater shows outdated boards. Read-only.
- P2: build, preflight, kconfig drift check, image cache. Still no writes.
- P3: transports, runner, journal, `recover`, run by hand, plus the hardware fault matrix (power cut mid-write, bus unplugged, corrupt image, Klipper not returning, runner killed).
- P4: updater integration behind on-screen confirmation, never during a print.
- P5: ship Klipper on upstream master through P4.
- P6: unattended, after every machine has passed P4 and P5.
