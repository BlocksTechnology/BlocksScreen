#!/bin/bash

# BlocksScreen start script
#
# Copyright (C) 2025 Hugo Costa <h.costa@blockstec.com>
#
# Based on the work :
# https://github.com/KlipperScreen/KlipperScreen/blob/master/scripts/KlipperScreen-start.sh
# Copyright (C) KlipperScreen contributors
#
# This file is part of BlocksScreen.
#
# BlocksScreen is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# BlocksScreen is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with BlocksScreen. If not, see <https://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: AGPL-3.0-or-later

XDG_RUNTIME_DIR=/run/user/$(id -u)
export XDG_RUNTIME_DIR

SCRIPT_PATH=$(dirname "$(realpath "$0")")
BS_PATH=$(dirname "$SCRIPT_PATH")
_BSENV_HOME=$(getent passwd "$(id -un)" | cut -d: -f6)
BSENV="${BLOCKSSCREEN_VENV:-${_BSENV_HOME}/.BlocksScreen-env}"

# shellcheck source=/dev/null
[ -f "$SCRIPT_PATH/bs-common.sh" ] && . "$SCRIPT_PATH/bs-common.sh"

# When installed, the X.Org unit owns tty7 and X; leaving tty7 during X startup fails its DRM probe.
_BS_XORG_UNIT=0
if [ "$(systemctl show -p LoadState --value BlocksScreen-xorg.service 2>/dev/null)" = loaded ]; then
    _BS_XORG_UNIT=1
fi
if [ "$_BS_XORG_UNIT" -eq 0 ]; then
    sudo chvt 8 2>/dev/null || true
    _SPLASH_RAW="$_BSENV_HOME/.cache/blockscreen/splash.raw"
    if [ -e /dev/fb0 ] && [ -r "$_SPLASH_RAW" ]; then
        cat "$_SPLASH_RAW" > /dev/fb0 2>/dev/null || true
    fi
fi

# Heavy / network-dependent bootstrap is deferred to a background job (below)
# so the UI starts immediately with whatever is already on disk.
# On Pi 5 vc4 modesetting, hardware cursor planes ignore -nocursor.
# SWcursor routes cursor through X11 software path so -nocursor and
# xsetroot can actually suppress it.
_XORG_KIOSK="/etc/X11/xorg.conf.d/99-bs-kiosk.conf"
if [ ! -f "$_XORG_KIOSK" ]; then
    sudo mkdir -p "/etc/X11/xorg.conf.d" 2>/dev/null || true
    # Atomic write: a truncated Xorg snippet breaks config parse and the [ ! -f ] guard never rewrites it.
    printf '%s\n' \
        'Section "Device"' \
        '    Identifier "modesetting"' \
        '    Driver "modesetting"' \
        '    Option "SWcursor" "true"' \
        'EndSection' \
        | sudo tee "${_XORG_KIOSK}.new" >/dev/null 2>/dev/null || true
    sudo mv -Tf "${_XORG_KIOSK}.new" "$_XORG_KIOSK" 2>/dev/null || true
fi
# Force X.Org to use the native fb0 resolution.
# On Pi 5, EDID can fail so xrandr --auto finds no preferred mode and
# X.Org stays at a lower resolution; KMS then upscales, making the
# splash logo appear zoomed.  Writing a Screen section with the fb0
# resolution makes X.Org select the correct mode at startup.
_FB_SIZE=$(cat /sys/class/graphics/fb0/virtual_size 2>/dev/null || true)
_FB_W=${_FB_SIZE%,*}
_FB_H=${_FB_SIZE#*,}
_XORG_RES="/etc/X11/xorg.conf.d/97-bs-resolution.conf"
if [ -n "$_FB_W" ] && [ -n "$_FB_H" ] && [ "$_FB_W" -gt 0 ] 2>/dev/null; then
    _XORG_RES_WANT=$(printf 'Section "Screen"\n    Identifier "Screen0"\n    DefaultDepth 24\n    SubSection "Display"\n        Depth 24\n        Modes "%s"\n    EndSubSection\nEndSection\n' "${_FB_W}x${_FB_H}")
    _XORG_RES_HAVE=$(cat "$_XORG_RES" 2>/dev/null || true)
    if [ "$_XORG_RES_HAVE" != "$_XORG_RES_WANT" ]; then
        sudo mkdir -p "/etc/X11/xorg.conf.d" 2>/dev/null || true
        printf '%s' "$_XORG_RES_WANT" | sudo tee "${_XORG_RES}.new" >/dev/null 2>/dev/null || true
        sudo mv -Tf "${_XORG_RES}.new" "$_XORG_RES" 2>/dev/null || true
    fi
fi
git -C "$BS_PATH" config core.hooksPath scripts 2>/dev/null || true

bs_ensure_install_state "$BS_PATH" "$BSENV" BlocksScreen-start
bs_ensure_usb_max_current /boot/firmware/config.txt BlocksScreen-start || true

# Serialize the boot git surgery below with the updater daemon/CLI (their flock):
# the daemon's boot reconcile can heal this same repo concurrently. Proceed after
# 20s rather than hold up the UI; the fd is closed before exec'ing the UI.
_BS_LOCK_DIR="/run/blockscreen"
if ! mkdir -p "$_BS_LOCK_DIR" 2>/dev/null; then
    # Same fallback as updater/locking.py, which also creates it.
    _BS_LOCK_DIR="$_BSENV_HOME/.cache/blockscreen"
    mkdir -p "$_BS_LOCK_DIR" 2>/dev/null || true
fi
if exec 9>"$_BS_LOCK_DIR/updater.lock" 2>/dev/null; then
    flock -w 20 9 2>/dev/null \
        || echo "[BlocksScreen-start] updater lock busy - proceeding without it"
fi

# Remove stale git index lock left by an interrupted update (e.g. power loss during git reset)
rm -f "$BS_PATH/.git/index.lock"

# Delete zero-byte loose refs (interrupted write): one broken ref aborts every fetch --prune
find "$BS_PATH/.git/refs" -type f -empty -delete 2>/dev/null || true

# Recover from corrupt loose objects (empty files written by an interrupted git fetch/reset).
# This is the boot-time counterpart of updater.executor.git_repair (which heals the
# other components from the daemon); keep the two prune+fetch flows in sync.
# git cat-file -e HEAD fails when the commit object is missing/empty; symbolic-ref still works
# because .git/HEAD is a plain-text ref file, not a commit object.
_bs_branch=$(git -C "$BS_PATH" symbolic-ref --short HEAD 2>/dev/null || echo "")
if ! git -C "$BS_PATH" cat-file -e HEAD 2>/dev/null; then
    echo "BlocksScreen: corrupt git objects detected - pruning empty objects and re-fetching"
    find "$BS_PATH/.git/objects" -type f -empty -delete 2>/dev/null || true
    if [ -n "$_bs_branch" ]; then
        git -C "$BS_PATH" fetch origin "$_bs_branch" 2>/dev/null || true
        git -C "$BS_PATH" reset --hard "origin/$_bs_branch" 2>/dev/null || true
    fi
fi

# -- Crash-loop auto-rollback (last_good_commit only - see migration note) --
# A bad update can pass compileall yet crash at runtime. The app records
# last_good_commit + zeroes boot_attempts ~5s after a stable start. Here we
# count each boot; after N failures with HEAD != last_good, revert to it.
# No prev_hash fallback: it could revert across the dev->update-manager
# migration boundary and leave a half-swapped service topology.
_BOOT_DIR="$_BSENV_HOME/.cache/blockscreen"
_MAX_BOOT_ATTEMPTS=3
# Full disk: skip resets and bytecode writes, accepting a UI loop if the commit is also bad.
_disk_low=0
if command -v bs_disk_low >/dev/null && bs_disk_low "$BS_PATH" "$_BSENV_HOME"; then
    _disk_low=1
    export PYTHONDONTWRITEBYTECODE=1
    echo "BlocksScreen: disk full after reclaim - skipping rollback and source check"
fi
mkdir -p "$_BOOT_DIR" 2>/dev/null || true
_attempts=$(cat "$_BOOT_DIR/boot_attempts" 2>/dev/null || echo 0)
case "$_attempts" in ''|*[!0-9]*) _attempts=0 ;; esac
_attempts=$((_attempts + 1))
printf '%s\n' "$_attempts" > "$_BOOT_DIR/.boot_attempts.tmp" 2>/dev/null \
    && mv -f "$_BOOT_DIR/.boot_attempts.tmp" "$_BOOT_DIR/boot_attempts" 2>/dev/null || true
echo "[BlocksScreen-start] boot attempt $_attempts"
if [ "$_attempts" -ge 2 ] && command -v bs_purge_pycache >/dev/null; then
    bs_purge_pycache "$BS_PATH/BlocksScreen" "$BS_PATH/updater"
fi
_last_good=$(tr -d '[:space:]' < "$_BOOT_DIR/last_good_commit" 2>/dev/null || echo "")
_cur_head=$(git -C "$BS_PATH" rev-parse HEAD 2>/dev/null || echo "")
if [ "$_disk_low" -eq 1 ]; then
    :
elif [ "$_attempts" -ge "$_MAX_BOOT_ATTEMPTS" ] \
   && bs_selfheal_engaged "$_BOOT_DIR/updater_state.json" "$BSENV/bin/python3.11"; then
    # One rollback authority at a time: reverting here would undo the daemon's rung (it resets HEAD on purpose).
    echo "BlocksScreen: crash loop ($_attempts boots) - updater self-heal owns recovery, not rolling back"
    printf '0\n' > "$_BOOT_DIR/boot_attempts" 2>/dev/null || true
elif [ "$_attempts" -ge "$_MAX_BOOT_ATTEMPTS" ] && [ -n "$_last_good" ] \
   && [ -n "$_cur_head" ] && [ "$_last_good" != "$_cur_head" ]; then
    echo "BlocksScreen: crash loop ($_attempts boots) - rolling back to ${_last_good:0:8}"
    # Update refuses this commit until its branch moves (BUG-20).
    printf '%s\n' "$_cur_head" > "$_BOOT_DIR/.crashloop_bad_commit.tmp" 2>/dev/null \
        && mv -f "$_BOOT_DIR/.crashloop_bad_commit.tmp" "$_BOOT_DIR/crashloop_bad_commit" 2>/dev/null || true
    _rb_ok=false
    if git -C "$BS_PATH" reset --hard "$_last_good" 2>/dev/null; then
        _rb_ok=true
        rm -f "$BSENV/.blockscreen-reqs-hash"
        printf '0\n' > "$_BOOT_DIR/boot_attempts" 2>/dev/null || true
    fi
    printf '{"ts": "%s", "event": "crashloop_rollback", "component": "BlocksScreen", "bad": "%s", "reverted_to": "%s", "ok": %s}\n' \
        "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${_cur_head:0:12}" "${_last_good:0:12}" "$_rb_ok" \
        >> "$_BOOT_DIR/update_history.jsonl" 2>/dev/null || true
fi
# -------------------------------------------------------------------------

# If any source file fails to compile the working tree is corrupt (partial file write).
# Hard-reset to HEAD to restore all tracked files to the last known-good commit.
if [ "$_disk_low" -eq 0 ] && ! "$BSENV/bin/python3.11" -m compileall -q \
      "$BS_PATH/BlocksScreen" "$BS_PATH/updater" 2>/dev/null; then
    echo "BlocksScreen: source check failed - running git reset --hard HEAD to recover"
    git -C "$BS_PATH" reset --hard HEAD 2>/dev/null || true
fi

# Release the updater lock now: the exec'd UI must never inherit (and hold) it.
exec 9>&- 2>/dev/null || true

# -- Deferred bootstrap (background) ------------------------------------------
# Heavy / network-dependent setup (apt packages, pip requirements, updater
# install, splash-holder unit, splash precompute) runs detached in a transient
# unit so it survives BlocksScreen restarts and never delays the UI. It is
# idempotent and flock-guarded; whatever cannot finish now (offline) is retried
# next boot or completed by the next update.
if ! systemctl is-active --quiet bs-bootstrap.service 2>/dev/null; then
    sudo systemd-run --unit=bs-bootstrap --collect \
        /bin/bash "$SCRIPT_PATH/bs-bootstrap.sh" >/dev/null 2>&1 \
        || { nohup sudo /bin/bash "$SCRIPT_PATH/bs-bootstrap.sh" \
             >>/tmp/bs-bootstrap.log 2>&1 & }
fi

bs_sync_service_files "$SCRIPT_PATH" BlocksScreen-start

command -v bs_fault_backoff >/dev/null && bs_fault_backoff "$_BOOT_DIR" 30

if [ -f $SCRIPT_PATH/launch_BlocksScreen.sh ]; then
    echo "Running $SCRIPT_PATH/launch_BlocksScreen.sh"
    $SCRIPT_PATH/launch_BlocksScreen.sh
    exit $?
fi

_XCLIENT="${BSENV}/bin/python3.11 ${BS_PATH}/BlocksScreen/BlocksScreen.py"

if [[ "${BS_BACKEND:-X}" =~ ^[wW]$ ]]; then
    echo "Running BlocksScreen on Cage"
    timeout 3 /usr/bin/plymouth quit 2>/dev/null || true
    pkill -x plymouthd 2>/dev/null || true
    exec /usr/bin/cage -ds $_XCLIENT
else
    echo "Running BlocksScreen on X (DISPLAY=:0)"
    # Wait for X.Org socket - up to 15 s on first boot, instant on Qt restart
    for _i in $(seq 1 30); do
        [ -S /tmp/.X11-unix/X0 ] && break
        sleep 0.5
    done
    # Fallback for boxes without the X.Org unit (e.g. power cut mid-update).
    if [ ! -S /tmp/.X11-unix/X0 ] && [ "$_BS_XORG_UNIT" -eq 0 ]; then
        echo "X.Org service not installed - starting X inline (transitional)" >&2
        /bin/bash "$SCRIPT_PATH/bs-ensure-xauth.sh" /home/blocks/.Xauthority
        exec /usr/bin/xinit $_XCLIENT -- :0 vt7 -keeptty -novtswitch -nocursor \
            -auth /home/blocks/.Xauthority
    fi
    # Only switch back to tty7 if we left it for the tty8 splash above.
    [ "$_BS_XORG_UNIT" -eq 0 ] && sudo chvt 7 2>/dev/null || true
    exec $_XCLIENT
fi
