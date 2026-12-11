#!/bin/bash
# Deferred bootstrap: everything heavy or network-dependent that the UI does
# NOT need to start. Launched detached (transient unit) by BlocksScreen-start.sh
# and bs-deploy-check.sh, runs as root, is idempotent and flock-guarded.
# Anything that cannot complete now (e.g. offline) is retried on the next boot
# or finished by the next update (post-merge installs requirements too).
set -u

exec 200>/tmp/blockscreen-bootstrap.lock
flock -n 200 || exit 0

SCRIPT_PATH=$(dirname -- "$(readlink -f -- "$0")")
BS_PATH=$(dirname "$SCRIPT_PATH")
_BSENV_USER="blocks"
_BSENV_HOME=$(getent passwd "$_BSENV_USER" | cut -d: -f6)
BSENV="${BLOCKSSCREEN_VENV:-${_BSENV_HOME}/.BlocksScreen-env}"
_as_blocks() { runuser -u "$_BSENV_USER" -- "$@"; }
# shellcheck source=/dev/null
. "$SCRIPT_PATH/bs-common.sh"
# Skip pip's PyPI self-check: it stalls every install on an offline box and only prints a notice.
export PIP_DISABLE_PIP_VERSION_CHECK=1

echo "[bs-bootstrap] starting"

# 1. Build/display dependencies (network; skipped silently when offline).
_missing=""
dpkg -s libsystemd-dev >/dev/null 2>&1 || _missing="$_missing libsystemd-dev python3-dev"
command -v feh >/dev/null 2>&1 || _missing="$_missing feh"
command -v xsetroot >/dev/null 2>&1 || _missing="$_missing x11-xserver-utils"
if [ -n "$_missing" ]; then
    # shellcheck disable=SC2086
    apt-get -o DPkg::Lock::Timeout=60 install -y --quiet $_missing 2>/dev/null \
        || echo "[bs-bootstrap] apt install deferred (offline or dpkg busy):$_missing"
fi

# 2. Python deps. PyYAML is required by the updater daemon's component loader.
REQS="$BS_PATH/scripts/requirements.txt"
SENTINEL="$BSENV/.blockscreen-reqs-hash"
ATTEMPT="$BSENV/.blockscreen-reqs-attempt"
REINSTALL=""
# A truncated package (interrupted pip, power cut) still imports and yields only its dunders.
_probe() { _as_blocks "$BSENV/bin/python3.11" -c 'import sys
for n in sys.argv[1:]: assert len(dir(__import__(n, fromlist=["_"]))) > 15' "$@" >/dev/null 2>&1; }
_pin() { grep -im1 "^$1[=><]" "$REQS"; }
# pip's exit 0 is no proof (a truncated pip is a silent no-op); flush first so the sentinel never outlives the files.
_reqs_verified() {
    sync -f "$BSENV" || return 1
    _as_blocks "$BSENV/bin/python3.11" -I "$SCRIPT_PATH/bs-venv-heal.py" --pins "$REQS"
}
# Truncation is never limited to one package, so make step 3 rewrite the whole pinned set.
_deps_broken() {
    echo "[bs-bootstrap] $1 missing or broken - reinstalling venv"
    REINSTALL="--force-reinstall --no-cache-dir"
    rm -f "$SENTINEL" "$ATTEMPT" 2>/dev/null || true
}
# Every venv writer (also install-updater.sh, post-merge) flocks the venv dir: a probe mid-replace forces a reinstall.
_VENV_LOCKED=0
{ exec 201<"$BSENV" && flock -w 900 201 && _VENV_LOCKED=1; } || echo "[bs-bootstrap] venv lock not acquired (busy 900s or no venv) - continuing unlocked"
# Older installers ran pip as root; return those files to blocks before any pip-as-blocks run.
[ -d "$BSENV" ] && find "$BSENV" ! -user "$_BSENV_USER" -exec chown -h "$_BSENV_USER" {} + || true
# RECORD-based scan: catches truncated pip/uv that the import probes never touch, repairs pip offline.
# Locked only: a live pip upgrade stashes the old dist's files, which reads as truncation.
# Exit 1 = damaged dists reinstalled (re-verify the set); 2 = reinstall pending offline, retried by the helper itself.
_heal_rc=0
[ "$_VENV_LOCKED" = 1 ] && { _as_blocks "$BSENV/bin/python3.11" -I "$SCRIPT_PATH/bs-venv-heal.py" || _heal_rc=$?; }
if [ "$_heal_rc" = 1 ]; then
    echo "[bs-bootstrap] truncated package healed - re-verifying the pinned set"
    rm -f "$SENTINEL" "$ATTEMPT" 2>/dev/null || true
fi
# Repair the daemon's own dependency up front so an update can still run if the full set below fails.
if ! _probe yaml; then
    _deps_broken PyYAML
    _as_blocks "$BSENV/bin/pip" install --quiet --force-reinstall --no-cache-dir "$(_pin PyYAML)" || true
fi
if ! _probe sdbus; then
    _deps_broken sdbus
    _as_blocks "$BSENV/bin/pip" install --quiet --force-reinstall --no-cache-dir \
        --no-binary sdbus,sdbus-networkmanager \
        "$(_pin sdbus)" "$(_pin sdbus-networkmanager)" || true
fi
if [ -z "$REINSTALL" ] && ! _probe requests websocket numpy PIL.Image qrcode; then
    _deps_broken "UI dependency"
fi
# A zero-length .so is never legitimate: it means the filesystem lost writes mid-flush.
if [ -z "$REINSTALL" ] && [ -n "$(find "$BSENV/lib" -name '*.so' -size 0 -print -quit 2>/dev/null)" ]; then
    _deps_broken "truncated extension module"
fi

# 3. Full pinned requirements when the set changed (also done by post-merge).
_install_reqs() {
    REQS_HASH=$(md5sum "$REQS" | cut -d' ' -f1)
    if [ ! -f "$SENTINEL" ] || [ "$(cat "$SENTINEL")" != "$REQS_HASH" ]; then
        # shellcheck disable=SC2086
        if _as_blocks "$BSENV/bin/pip" install --quiet $REINSTALL \
            --only-binary :all: \
            --no-binary sdbus,sdbus-networkmanager \
            --upgrade-strategy=only-if-needed \
            -r "$BS_PATH/scripts/requirements.txt" && _reqs_verified; then
            echo "$REQS_HASH" >"$SENTINEL"
            chown "$_BSENV_USER" "$SENTINEL" 2>/dev/null || true
            rm -f "$ATTEMPT" 2>/dev/null || true
        else
            # pip resolves -r atomically: a single dep without an aarch64 wheel
            # rejects the whole set, the sentinel never advances, and bootstrap
            # re-thrashes this install on every boot. Bound the retries - keep
            # trying for a few boots (covers transient/offline failures), then
            # accept the partial venv so a deterministically-failing set stops
            # thrashing the boot path.
            _prev=$(cut -d' ' -f1 "$ATTEMPT" 2>/dev/null || true)
            _cnt=$(cut -d' ' -f2 "$ATTEMPT" 2>/dev/null || true)
            case "$_cnt" in '' | *[!0-9]*) _cnt=0 ;; esac
            if [ "$_prev" = "$REQS_HASH" ]; then _cnt=$((_cnt + 1)); else _cnt=1; fi
            echo "$REQS_HASH $_cnt" >"$ATTEMPT"
            chown "$_BSENV_USER" "$ATTEMPT" 2>/dev/null || true
            if [ "$_cnt" -ge 3 ]; then
                echo "[bs-bootstrap] requirements failed ${_cnt}x; giving up to stop boot thrash (venv left as-is)"
                echo "$REQS_HASH" >"$SENTINEL"
                chown "$_BSENV_USER" "$SENTINEL" 2>/dev/null || true
            fi
        fi
    fi
}
_install_reqs
# post-merge skips pip while we hold the venv lock: install what it merged meanwhile.
if [ "$(md5sum "$REQS" | cut -d' ' -f1)" != "$REQS_HASH" ]; then
    echo "[bs-bootstrap] requirements changed during install - installing again"
    REINSTALL=""
    _install_reqs
fi
# pip -r never removes a dropped pin; the glob keeps this free on every start once the stale backport is gone.
if compgen -G "$BSENV/lib/python3*/site-packages/typing-*-info" >/dev/null; then
    _as_blocks "$BSENV/bin/pip" uninstall --quiet --yes typing || true
fi
# Released before step 4: install-updater.sh takes the venv lock itself and would wait on ours.
exec 201<&-

# 4. Updater stack (local files only - works offline).
_installed=0
# Verify each critical artifact: an old-installer box can have the service but no apt helper.
if [ ! -f /etc/systemd/system/BlocksScreen-updater.service ] \
    || [ ! -x /usr/local/sbin/bs-apt-helper ]; then
    bash "$SCRIPT_PATH/install-updater.sh" && _installed=1
elif [ "$(cat "$BSENV/.blockscreen-updater-hash" 2>/dev/null)" != "$(bs_updater_install_hash "$SCRIPT_PATH")" ]; then
    # Stale stamp: an update skipped or interrupted the install.
    if bs_updater_install_busy; then
        echo "[bs-bootstrap] updater install owed, but an update or install is running - next boot"
    else
        echo "[bs-bootstrap] updater install owed (stale stamp) - running install-updater.sh"
        BS_INSTALL_IF_STALE=1 bash "$SCRIPT_PATH/install-updater.sh" && _installed=1
    fi
fi

# 5. Splash holder unit (local).
_HOLDER_SRC="$SCRIPT_PATH/BlocksScreen-splash-holder.service"
_HOLDER_DST="/etc/systemd/system/BlocksScreen-splash-holder.service"
if [ ! -f "$_HOLDER_DST" ]; then
    # Atomic install: a truncated-but-present unit would never be retried by the [ ! -f ] guard.
    if cp "$_HOLDER_SRC" "${_HOLDER_DST}.new" && mv -Tf "${_HOLDER_DST}.new" "$_HOLDER_DST"; then
        systemctl daemon-reload || true
        systemctl enable BlocksScreen-splash-holder.service 2>/dev/null || true
    fi
fi
systemctl is-active --quiet BlocksScreen-splash-holder.service \
    || systemctl start --no-block BlocksScreen-splash-holder.service || true

# 6. Precompute splash cache (needs Pillow; skips gracefully until installed).
_as_blocks "$BSENV/bin/python3.11" "$SCRIPT_PATH/bs-splash.py" --precompute 2>/dev/null || true

# 7. Hostname helper, install-only: the rename waits for the next boot.
bash "$SCRIPT_PATH/hostname-helper.sh" --install-only || true

# 8. Restart a daemon left on old code; Moonraker pulls never restart it.
if [ "$_installed" = 0 ] && bs_updater_code_stale "$BS_PATH"; then
    if bs_updater_install_busy; then
        echo "[bs-bootstrap] updater daemon runs old code, but an update is running - next start"
    else
        echo "[bs-bootstrap] updater daemon runs old code - restarting it"
        systemctl restart BlocksScreen-updater.service || true
    fi
fi

# 9. moonraker.conf migration, last: its restart waits for updates and prints.
_MR_CONF="$_BSENV_HOME/printer_data/config/moonraker.conf"
_MR_OWED=/run/blockscreen-moonraker-restart-owed
_mr_pid=$(systemctl show -p MainPID --value moonraker.service 2>/dev/null)
# As blocks: sed -i as root would leave moonraker.conf root-owned.
# shellcheck disable=SC2016
_owed=$(_as_blocks /bin/bash -c '. "$1"; bs_migrate_moonraker_conf "$2" bs-bootstrap defer >&2; echo "${BS_MOONRAKER_RESTART_OWED:-false}"' \
    _ "$SCRIPT_PATH/bs-common.sh" "$_MR_CONF")
# The flag stores the pre-patch PID for a later run.
if [ "$_owed" = true ] && [ ! -e "$_MR_OWED" ]; then echo "$_mr_pid" >"$_MR_OWED"; fi
bs_settle_moonraker_restart "$_MR_CONF" "$_MR_OWED" 1800 "$(cat "$_MR_OWED" 2>/dev/null)"

echo "[bs-bootstrap] done"
