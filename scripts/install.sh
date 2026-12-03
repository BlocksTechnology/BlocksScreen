#!/bin/bash

# BlocksScreen install script
#
# Copyright (C) 2025 Hugo Costa <h.costa@blockstec.com>
#
# Based on the work:
# https://github.com/KlipperScreen/KlipperScreen/blob/master/scripts/KlipperScreen-install.sh
# Copyright (C) KlipperScreen contributors
#
# Modified from the work referenced above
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

Red='\033[0;31m'
Green='\033[0;32m'
Blue='\033[0;34m'
Cyan='\033[0;36m'
Normal='\033[0m'

echo_info() {
    printf '%s%s%s\n' "$Blue" "$1" "$Normal"
}

echo_text() {
    printf '%s%s%s\n' "$Normal" "$1" "$Cyan"
}

echo_error() {
    printf '%s%s%s\n' "$Red" "$1" "$Normal"
}

echo_ok() {
    printf '%s%s%s\n' "$Green" "$1" "$Normal"
}

MOONRAKER_ASVC="${HOME}/printer_data/moonraker.asvc"
MOONRAKER_CONFIG="${HOME}/printer_data/config/moonraker.conf"
SCRIPT_PATH=$(dirname -- "$(readlink -f -- "$0")")
echo_info "Script Path -> ${SCRIPT_PATH}"
# shellcheck source=/dev/null
if [ -f "$SCRIPT_PATH/bs-common.sh" ]; then . "$SCRIPT_PATH/bs-common.sh"; fi
BS_PATH=$(dirname "$SCRIPT_PATH")
echo_info "BlocksScreen path ->  ${BS_PATH}"
BSENV="${BLOCKSSCREEN_VENV:-${HOME}/.BlocksScreen-env}"
echo_info "BlocksScreen virtual environment path -> ${BSENV}"
PYTHON_VERSION=3.11.2
# SHA-256 of python.org's GPG-signed Python-$PYTHON_VERSION.tgz; bump together.
PYTHON_TGZ_SHA256=2411c74bda5bbcfcddaf4531f66d1adc73f247f529aee981b029513aefdbf849

XSERVER=(xinit xinput x11-xserver-utils xserver-xorg-input-evdev xserver-xorg-input-libinput xserver-xorg-legacy xserver-xorg-video-fbdev)
CAGE=(cage seatd xwayland)
PYOBJECT=(pkg-config python3-dev openssl libssl-dev python3-venv)
MISC=(autoconf libdbus-glib-1-dev udiskie xdg-utils libsystemd-dev build-essential cmake)
QTMISC=('^libxcb.*-dev' libx11-xcb-dev libglu1-mesa-dev libxrender-dev libxi-dev libxkbcommon-dev libxkbcommon-x11-dev libxcb-cursor0)

function install_graphical_backend() {
    while true; do
        if [ -z "$BACKEND" ]; then
            echo_text ""
            echo_text "Choose graphical backend"
            echo_info "Default is Xserver"
            echo_text "Wayland is Experimental needs kms/drm drivers doesn't support DPMS and may need autologin"
            echo_text ""
            echo_info "Press enter for default (XServer)"
            read -r -e -p "Backend Xserver or Wayland (cage)? [X/w]" BACKEND
            if [[ "$BACKEND" =~ ^[wW]$ ]]; then
                echo_text "Installing Wayland Cage Kiosk"
                if sudo apt install -y "${CAGE[@]}"; then
                    echo_ok "Installed Cage"
                    BACKEND="W"
                    break
                else
                    echo_error "Installation of Cage dependencies failed (${CAGE[*]})"
                    exit 1
                fi
            else
                echo_text "Installing Xserver"
                if sudo apt install -y "${XSERVER[@]}"; then
                    echo_ok "Installed X"
                    update_x11
                    BACKEND="X"
                    break
                else
                    echo_error "Installation of X-server dependencies failed (${XSERVER[*]})"
                    exit 1
                fi
            fi
        fi
    done
}

function install_packages() {
    echo_info "Updating package data"
    sudo apt update
    sudo apt upgrade -y

    echo_info "Checking for broken packages...."
    if dpkg-query -W -f='${db:Status-Abbrev} ${binary:Package}\n' | grep -E "^.[^nci]"; then
        echo_text "Detected brocken packages. Attempting fix"
        sudo apt -f install

        if dpkg-query -W -f='${db:Status-Abbrev} ${binary:Package}\n' | grep -E "^.[^nci]"; then
            echo_error "Unable to fix broken packages. These must be fixed before BlocksScreen can be installed"
            exit 1
        fi

    else
        echo_info "No broken packages"
    fi

    echo_info "Installing dependencies"
    echo "$_"

    if sudo apt install -y "${PYOBJECT[@]}"; then
        echo_ok "Installed PyObject dependencies"
    else
        echo_error "Installation of PyObject dependencies failed (${PYOBJECT[*]})"
        exit 1
    fi

    if sudo apt install -y "${MISC[@]}"; then
        echo_ok "Installed Misc packages"
    else
        echo_error "Installation of Misc packages failed (${MISC[*]})"
        exit 1
    fi

    if sudo apt install -y "${QTMISC[@]}"; then
        echo_ok "Installed PyQt6 dependencies"
    else
        echo_error "Installation of PyQT dependencies packages failed (${QTMISC[*]})"
        exit 1
    fi
}

function check_requirements() {
    echo_info "Checking Python version > ""$VERSION"
    python3 --version

    if ! python3 -c 'import sys; exit(1) if sys.version_info <= ('"$VERSION"') else exit(0)'; then
        echo_error 'Not supported'
        exit 1
    fi
}

function install_app_python_version() {
    echo_info "Checking python version on target 3.11.2; Installing if needed"
    if python${PYTHON_VERSION:0:4} --version &>/dev/null; then
        # if command -v python$PYTHON_VERSION &>/dev/null; then
        echo_ok "Python $PYTHON_VERSION is already installed."
    else
        echo_warning "BlocksScreen requires python $PYTHON_VERSION, Installing ...."

        echo_info "Downloading Python 3.11.2"
        # -O replaces a stale copy (-P would save .tgz.1 and unpack the old one).
        _tgz=/usr/src/Python-$PYTHON_VERSION.tgz
        if ! sudo wget --https-only -O "$_tgz" "https://www.python.org/ftp/python/$PYTHON_VERSION/Python-$PYTHON_VERSION.tgz" \
            || ! echo "$PYTHON_TGZ_SHA256  $_tgz" | sha256sum -c --quiet -; then
            sudo rm -f "$_tgz"
            echo_error "Python $PYTHON_VERSION download failed or checksum mismatch. Exiting"
            exit 1
        fi

        sudo tar xzf /usr/src/Python-$PYTHON_VERSION.tgz -C /usr/src/ #Unpack to a dir

        # Remove the tgz file
        sudo rm -rf /usr/src/Python-$PYTHON_VERSION.tgz

        # Install python
        sudo chmod +x /usr/src/Python-$PYTHON_VERSION/configure

        # cd /us
        sudo sh /usr/src/Python-$PYTHON_VERSION/configure --enable-optimizations --prefix=/usr/local
        # sudo ./usr/src/Python-$PYTHON_VERSION/configure --enable-optimizations --prefix=/usr/local

        sudo make -j "$(nproc)" # Compile software and try to use all cores

        echo_info "Using $(nproc) Cores to compile python 3.11.2"
        echo_info "Preceding with compiling and installation with 'make altinstall'"

        sudo make altinstall

        if python${PYTHON_VERSION:0:4} --version &>/dev/null; then
            # if command -v python$PYTHON_VERSION &>/dev/null; then
            echo_ok "Python $PYTHON_VERSION installed successfully"
        else
            echo_error "Python version $PYTHON_VERSION was not installed for some reason. Exiting"
            exit 1
        fi

    fi

    echo_info "Python Verification ended"
}

function create_virtualenv() {

    install_app_python_version

    if [ "${BSENV}" = "/" ]; then
        echo_error "Failed to resolve venv location. Aborting."
        exit 1
    fi

    if [ -d "$BSENV" ]; then
        echo_text "Removing old virtual environment"
        # A survivor (e.g. root-owned pip) makes venv skip pip, so never continue past a partial rm.
        if ! rm -rf "${BSENV}"; then
            echo_error "Could not remove ${BSENV}, run: sudo rm -rf ${BSENV}"
            exit 1
        fi
    fi

    echo_text "Creating virtual environment"
    python${PYTHON_VERSION:0:4} -m venv "${BSENV}"

    # shellcheck disable=SC1091
    if ! . "${BSENV}/bin/activate"; then
        echo_error "Could not activate the environment, try deleting ${BSENV} and retry"
        exit 1
    fi

    # Pinned so a fresh box runs the pip CI tested; on failure the stock pip still installs the requirements.
    pip3 --disable-pip-version-check install -r "${BS_PATH}/scripts/requirements-pip.txt" ||
        echo_info "Could not install the pinned pip, continuing with $(pip3 --version)"

    if [[ "$(uname -m)" =~ armv[67]l|aarch64 ]]; then
        echo_text "Using $(uname -m)! Building sdbus from source, installing PyQt6 + rest from wheels (piwheels)..."
        grep -v "^sdbus==" "${BS_PATH}/scripts/requirements.txt" >/tmp/bs-requirements.txt
        SDBUS_VERSION=$(grep "^sdbus==" "${BS_PATH}/scripts/requirements.txt")
        pip3 --disable-pip-version-check install --use-pep517 --no-binary sdbus --use-feature=no-binary-enable-wheel-cache "$SDBUS_VERSION" &&
            pip3 --disable-pip-version-check install --extra-index-url https://www.piwheels.org/simple -r /tmp/bs-requirements.txt
    else
        pip3 --disable-pip-version-check install -r "${BS_PATH}"/scripts/requirements.txt
    fi
    pip_status=$?
    if [ "$pip_status" -gt 0 ]; then
        echo_error "Error: pip install exited with status code $pip_status"
        echo_text "Trying again with new tools..."
        sudo apt install -y build-essential cmake libsystemd-dev
        if [[ "$(uname -m)" =~ armv[67]l|aarch64 ]]; then
            echo_text "Adding piwheels.org as extra index..."
            echo_info "Installing pinned pip and app requirements"
            pip3 install -r "${BS_PATH}/scripts/requirements-pip.txt"
            pip3 install --use-pep517 --no-binary sdbus --use-feature=no-binary-enable-wheel-cache "$SDBUS_VERSION" &&
                pip3 install --extra-index-url https://www.piwheels.org/simple -r /tmp/bs-requirements.txt
            pip_status=$?
        else
            echo_info "Installing pinned pip and app requirements"
            pip3 install -r "${BS_PATH}/scripts/requirements-pip.txt"
            pip3 install -r "${BS_PATH}"/scripts/requirements.txt
            pip_status=$?
            printf "\n"
        fi
        if [ "$pip_status" -gt 0 ]; then
            echo_error "Unable to install dependencies, aborting install."
            deactivate
            exit 1
        fi
    fi
    deactivate
    if [ "${BSENV}" = "/" ]; then
        echo_info "Blocks Screen Virtual environment created."
    fi

}

function install_systemd_service() {
    echo_info "Installing BlocksScreen unit file"

    _blocks_home=$(getent passwd blocks | cut -d: -f6)
    sudo -u blocks mkdir -p "${_blocks_home}/.config/blockscreen"
    printf 'BS_DIR=%s\nBSENV=%s\nBS_BACKEND=%s\n' "$BS_PATH" "$BSENV" "$BACKEND" |
        sudo -u blocks tee "${_blocks_home}/.config/blockscreen/env" >/dev/null

    # Regular copy, never a link into the tree: a torn checkout would mask it (BUG-24).
    bs_install_unit "$SCRIPT_PATH/BlocksScreen.service" BlocksScreen.service ||
        echo_error "could not install BlocksScreen.service"
    sudo systemctl unmask BlocksScreen.service
    sudo systemctl daemon-reload
    sudo systemctl enable BlocksScreen
    sudo systemctl set-default multi-user.target
    sudo adduser "$USER" tty
    echo "blocks ALL=(root) NOPASSWD: /usr/bin/chvt 7" |
        sudo tee /etc/sudoers.d/blockscreen-chvt >/dev/null
    sudo chmod 440 /etc/sudoers.d/blockscreen-chvt
    # blocksscreen group must exist before the chown (create_policy creates it
    # later); groupadd -f is idempotent. Without this the chown failed and logs/
    # stayed root-owned, crashing the blocks GUI on first start.
    sudo groupadd -f blocksscreen
    sudo mkdir -p "$BS_PATH/logs"
    sudo chown blocks:blocksscreen "$BS_PATH/logs"
    # setgid so files created by root or blocks inherit the blocksscreen group.
    sudo chmod 2775 "$BS_PATH/logs"

    if systemctl is-enabled "BlocksScreen.service" &>/dev/null; then
        echo_ok "BlocksScreen service installed and enabled"
    else
        echo_error "BlocksScreen service could not be enabled. Please fix that."
    fi
}

function create_policy() {
    POLKIT_DIR="/etc/polkit-1/rules.d"
    POLKIT_USR_DIR="/usr/share/polkit-1/rules.d"

    echo_text "Installing BlocksScreen PolicyKit Rules"
    sudo groupadd -f blocksscreen
    sudo groupadd -f network
    sudo usermod -aG plugdev "$USER"
    sudo adduser "$USER" netdev
    sudo adduser "$USER" network
    sudo adduser "$USER" blocksscreen

    if [ ! -x "$(command -v pkaction)" ]; then
        echo "Policykit not installed"
        return
    fi

    POLKIT_VERSION="$(pkaction --version | grep -Po "(\d+\.?\d*)")"
    echo_info "PolicyKit Version ${POLKIT_VERSION} Detected"
    if [ "$POLKIT_VERSION" = "0.105" ]; then
        # install legacy pkla
        create_policy_legacy
        return
    fi

    RULE_FILE=""
    if [ -d $POLKIT_USR_DIR ]; then
        RULE_FILE="${POLKIT_USR_DIR}/90-BlocksScreen.rules"
    elif [ -d $POLKIT_DIR ]; then
        RULE_FILE="${POLKIT_DIR}/90-BlocksScreen.rules"
    else
        echo_error "PolicyKit rules folder not detected"
        exit 1
    fi
    echo_text "Installing PolicyKit Rules to ${RULE_FILE}..."
    sudo rm -r ${RULE_FILE}

    cat <<EOF | sudo tee ${RULE_FILE} >/dev/null

polkit.addRule(function(action, subject) {
        if (action.id.startsWith("org.freedesktop.NetworkManager") &&
                subject.user == "$USER") {
                return polkit.Result.YES;
        }
});

polkit.addRule(function(action, subject) {
    var allowed_actions = [
        "org.freedesktop.login1.power-off-multiple-sessions",
        "org.freedesktop.login1.reboot-multiple-sessions",
        "org.freedesktop.login1.halt-multiple-sessions",
        "org.freedesktop.login1.power-off",
        "org.freedesktop.login1.reboot",
        "org.freedesktop.login1.halt",
        "org.freedesktop.NetworkManager.reload",
        "org.freedesktop.NetworkManager.network-control",
        "org.freedesktop.NetworkManager.settings.modify.own",
        "org.freedesktop.NetworkManager.settings.modify.system"
    ];

    polkit.log("Evaluating Rule: " + action.id + " " + subject.user + " " + subject.local + " " + subject.active);

    if (
        allowed_actions.indexOf(action.id) >= 0 ||
        action.id.indexOf("org.freedesktop.NetworkManager.") >= 0 ||
        action.id.indexOf("org.freedesktop.udisks2.") >= 0
    ) {
        if (
            subject.user == "$USER" &&
            (
                subject.isInGroup("network") ||
                subject.isInGroup("netdev") ||
                subject.isInGroup("blocksscreen") ||
                subject.isInGroup("blocksscreensudo")
            )
        ) {
            return polkit.Result.YES;
        }
    }
});
EOF

    sudo systemctl restart polkit.service
}

function create_policy_legacy() {
    RULE_FILE="/etc/polkit-1/localauthority/50-local.d/20-blocksscreen.pkla"
    sudo tee ${RULE_FILE} >/dev/null <<EOF
[BlocksScreen] 
Identity=unix-user:$USER
Action=org.freedesktop.login1.power-off; 
       org.freedesktop.login1.power-off-multiple-sessions; 
       org.freedesktop.login1.reboot; 
       org.freedesktop.login1.reboot-multiple-sessions; 
       org.freedesktop.login1.halt; 
       org.freedesktop.login1.halt-multiple-sessions; 
       org.freedesktop.NetworkManager.*
ResultAny=yes
EOF
}

function update_x11() {
    sudo tee /etc/X11/Xwrapper.config >/dev/null <<EOF
allowed_users=anybody
needs_root_rights=yes
EOF
}

function add_moonraker_update() {
    if grep -q "^\[update_manager BlocksScreen\]" "$MOONRAKER_CONFIG" 2>/dev/null; then
        echo_info "BlocksScreen update_manager entry already exists, skipping"
        return
    fi
    cat <<EOF | sudo tee -a "$MOONRAKER_CONFIG" >/dev/null
    
[update_manager BlocksScreen]
type: git_repo
primary_branch: main
path: $BS_PATH
origin: https://github.com/BlocksTechnology/BlocksScreen.git
is_system_service: True
managed_services: BlocksScreen
virtualenv: $BSENV
requirements: scripts/requirements.txt
system_dependencies: scripts/system-dependencies.json
EOF
}

function add_asvc() {
    # Delegated so the installer and the on-update self-heal share one idempotent implementation.
    bs_ensure_asvc "$MOONRAKER_ASVC" install || true
}
# fix fbturbo
function add_desktop_file() {
    echo_info "Adding desktop file"
    mkdir -p "$HOME"/.local/share/applications/
    cp "$SCRIPT_PATH"/BlocksScreen.desktop "$HOME"/.local/share/applications/BlocksScreen.desktop
    LOGO_SRC="$BS_PATH/BlocksScreen/lib/ui/resources/media/logoblocks.png"
    if [ -f "$LOGO_SRC" ]; then
        sudo cp "$LOGO_SRC" /usr/share/icons/hicolor/scalable/apps/BlocksScreen.png
    fi
}

function start_BlocksScreen() {
    echo_info "Starting Blocks Screen service"
    sudo systemctl restart BlocksScreen.service
}

function restart_klipper() {
    echo_info "Restarting Klipper"
    sudo systemctl restart klipper
}

function restart_moonraker() {
    echo_info "Restarting Moonraker"
    sudo systemctl restart moonraker
}

function is_package_installed() {
    dpkg -s "$1" &>/dev/null
    return $?
}
function configure_nmcli() {
    sudo tee /etc/NetworkManager/conf.d/any-user.conf >/dev/null <<EOF
[main]
auto-polkit=false
EOF
}
function configure_hostname_setter() {
    # The old body only echoed and tested filenames with -d, so the hostname setter was never installed.
    if [ ! -f "$SCRIPT_PATH/hostname-helper.sh" ]; then
        echo_error "Missing hostname-helper.sh, per-board hostname not configured"
        return 0
    fi
    bash "$SCRIPT_PATH/hostname-helper.sh" || echo_error "Hostname setter failed, continuing install"
}
function configure_usb_max_current() {
    bs_ensure_usb_max_current /boot/firmware/config.txt install || echo_error "usb_max_current_enable not applied, continuing install"
}

printf "\n===================================\n"
echo_info "-Blocks Screen installation script-"
printf "\n===================================\n"

# Run the actual installation
echo_ok "Starting Blocks Screen installation"
configure_hostname_setter
configure_usb_max_current
install_graphical_backend
install_systemd_service
bash "$SCRIPT_PATH/install-updater.sh" || { echo_error "install-updater.sh failed, aborting install"; exit 1; }
install_packages

create_virtualenv
create_policy

# fix fbturbo
add_desktop_file

# Add update_manager entry to moonraker conf
add_moonraker_update
add_asvc

restart_klipper
restart_moonraker

start_BlocksScreen
if [ -z "$START" ] || [ "$START" -eq 0 ]; then
    echo_ok "Blocks Screen was installed"
else
    echo "Starting Blocks Screen"
    start_BlocksScreen
fi

