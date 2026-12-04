#!/usr/bin/env bash
# Install / update sendspin-frame on Raspberry Pi OS Lite (64-bit, Bookworm or Trixie).
#
#   git clone https://github.com/Benoit-LdL/sendspin_frame.git
#   cd sendspin_frame && sudo ./install.sh
#
# Re-running it updates the app and keeps your /etc/sendspin-frame/config.toml.
# Options:  --no-boot-tweaks   don't touch /boot/firmware/cmdline.txt
#           --no-debloat       don't switch off unneeded background services (Bluetooth, ...), now
#                              or in later updates; see bin/sendspin-frame-debloat
set -euo pipefail

APP_DIR=/opt/sendspin-frame
CONF_DIR=/etc/sendspin-frame
SVC_USER=sendspin
FONT_DIR=/usr/local/share/fonts/inter
INTER_URL=https://github.com/rsms/inter/releases/download/v4.1/Inter-4.1.zip
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BOOT_TWEAKS=1
DEBLOAT=1
for arg in "$@"; do
    case "$arg" in
        --no-boot-tweaks) BOOT_TWEAKS=0 ;;
        --no-debloat) DEBLOAT=0 ;;
        *) echo "Unknown option: $arg (options: --no-boot-tweaks, --no-debloat)"; exit 1 ;;
    esac
done

say() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }

[[ $EUID -eq 0 ]] || { echo "Please run with sudo."; exit 1; }
if [[ "$(uname -m)" != "aarch64" ]]; then
    echo "This needs the 64-bit Raspberry Pi OS (aarch64); found $(uname -m)."
    echo "The Python audio/crypto libraries have no prebuilt 32-bit ARM packages."
    exit 1
fi

# apt reads all of Debian's package lists, ~30 s a time on a Zero 2 W: only when something is
# missing (a first install, or a new dependency), not on every update.
APT_PACKAGES=(libportaudio2 alsa-utils fonts-dejavu-core curl unzip ca-certificates git sudo)
missing=()
for pkg in "${APT_PACKAGES[@]}"; do
    if ! dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null | grep -q "install ok installed"; then
        missing+=("$pkg")
    fi
done
if ((${#missing[@]})); then
    say "Installing system packages: ${missing[*]}"
    apt-get update -qq
    apt-get install -y -qq "${missing[@]}"
else
    say "System packages: already installed"
fi

if ! command -v uv >/dev/null 2>&1; then
    say "Installing uv (Python package manager)"
    curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin INSTALLER_NO_MODIFY_PATH=1 sh
fi

say "Creating service user '$SVC_USER'"
if ! id "$SVC_USER" >/dev/null 2>&1; then
    useradd --system --user-group --home-dir /var/lib/sendspin-frame --no-create-home \
        --shell /usr/sbin/nologin "$SVC_USER"
fi
usermod -a -G audio,video,tty "$SVC_USER"

say "Installing the app into $APP_DIR"
mkdir -p "$APP_DIR"
# Copy the source (not .git / venvs) so the checkout can be deleted or updated freely.
tar -C "$SRC_DIR" --exclude=.git --exclude=.venv --exclude=__pycache__ --exclude=previews \
    -cf - . | tar -C "$APP_DIR" -xf -
# sendspin needs Python >= 3.12; uv downloads one if the system Python is older (Bookworm).
export UV_PYTHON_INSTALL_DIR="$APP_DIR/python"
uv venv --quiet --allow-existing --python ">=3.12" "$APP_DIR/.venv"
# --upgrade: also move the dependencies to their newest allowed versions, sendspin included
# (its own libraries, such as aiosendspin, follow what that sendspin release asks for).
uv pip install --quiet --upgrade --python "$APP_DIR/.venv/bin/python" "$APP_DIR"

if [[ ! -f "$FONT_DIR/Inter-Regular.ttf" ]]; then
    say "Installing the Inter font"
    tmp="$(mktemp -d)"
    curl -LsSf -o "$tmp/inter.zip" "$INTER_URL"
    unzip -q -o "$tmp/inter.zip" -d "$tmp/inter"
    mkdir -p "$FONT_DIR"
    for w in Light Regular Medium SemiBold Bold; do
        cp "$tmp/inter/extras/ttf/Inter-$w.ttf" "$FONT_DIR/"
    done
    cp "$tmp/inter/LICENSE.txt" "$FONT_DIR/" 2>/dev/null || true
    rm -rf "$tmp"
fi

say "Configuration"
mkdir -p "$CONF_DIR"
if [[ ! -f "$CONF_DIR/config.toml" ]]; then
    cp "$APP_DIR/config.example.toml" "$CONF_DIR/config.toml"
    echo "Created $CONF_DIR/config.toml - edit it to add your Photo Frames link."
else
    echo "Keeping existing $CONF_DIR/config.toml"
fi
# The config can hold the MQTT password: readable by root and the service only.
chown root:"$SVC_USER" "$CONF_DIR/config.toml"
chmod 640 "$CONF_DIR/config.toml"

say "Update helper for Home Assistant"
# The service runs unprivileged; this helper (and only this one) may be run as root by it, for
# the update checks and the "Update ..." buttons in Home Assistant. See sendspin_frame/update_helper.py.
install -m 755 "$APP_DIR/bin/sendspin-frame-update" /usr/local/sbin/sendspin-frame-update
printf '%s
' "# Lets the sendspin-frame service check for and install updates (Home Assistant buttons)."     "$SVC_USER ALL=(root) NOPASSWD: /usr/local/sbin/sendspin-frame-update" > /etc/sudoers.d/sendspin-frame.tmp
chmod 0440 /etc/sudoers.d/sendspin-frame.tmp
if visudo -cf /etc/sudoers.d/sendspin-frame.tmp >/dev/null; then
    mv /etc/sudoers.d/sendspin-frame.tmp /etc/sudoers.d/sendspin-frame
else
    rm -f /etc/sudoers.d/sendspin-frame.tmp
    echo "WARNING: could not install the sudoers rule; the update buttons won't work."
fi
# Remember where this code came from, so "Update sendspin-frame" knows what to fetch.
if git -c safe.directory='*' -C "$SRC_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    branch="$(git -c safe.directory='*' -C "$SRC_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
    origin="$(git -c safe.directory='*' -C "$SRC_DIR" remote get-url origin 2>/dev/null || true)"
    commit="$(git -c safe.directory='*' -C "$SRC_DIR" rev-parse HEAD 2>/dev/null || true)"
    [[ "$branch" == "HEAD" ]] && origin=""   # detached checkout: nothing to follow
    printf 'ORIGIN=%s
BRANCH=%s
COMMIT=%s
' "$origin" "$branch" "$commit" > "$CONF_DIR/update.conf"
    chmod 644 "$CONF_DIR/update.conf"
else
    echo "Not a git checkout: the \"Update sendspin-frame\" button will only upgrade the Python packages."
fi

say "Setting up the systemd service"
# Every systemctl call that changes units makes systemd reload (~4 s on a Zero 2 W): each one
# only when there's something to change.
UNIT_FILE=/etc/systemd/system/sendspin-frame.service
if ! cmp -s "$APP_DIR/systemd/sendspin-frame.service" "$UNIT_FILE"; then
    cp "$APP_DIR/systemd/sendspin-frame.service" "$UNIT_FILE"
    systemctl daemon-reload
fi
# The screen belongs to sendspin-frame now: no login prompt on the HDMI console.
# (SSH is unaffected. Undo with: sudo systemctl enable --now getty@tty1)
if systemctl is-enabled --quiet getty@tty1.service 2>/dev/null ||
        systemctl is-active --quiet getty@tty1.service 2>/dev/null; then
    systemctl disable --now getty@tty1.service >/dev/null 2>&1 || true
fi
if ! systemctl is-enabled --quiet sendspin-frame.service 2>/dev/null; then
    systemctl enable sendspin-frame.service >/dev/null
fi

if [[ $BOOT_TWEAKS -eq 1 ]]; then
    CMDLINE=/boot/firmware/cmdline.txt
    [[ -f $CMDLINE ]] || CMDLINE=/boot/cmdline.txt
    if [[ -f $CMDLINE ]]; then
        say "Boot options: no console blanking, no blinking cursor, no logo ($CMDLINE)"
        cp -n "$CMDLINE" "$CMDLINE.sendspin-frame.bak"
        for opt in consoleblank=0 vt.global_cursor_default=0 logo.nologo; do
            grep -qw -- "$opt" "$CMDLINE" || sed -i "1 s/\$/ $opt/" "$CMDLINE"
        done
    fi
fi

say "Switching off background services sendspin-frame doesn't need"
# Bluetooth, ModemManager, ... and WiFi power saving, unless listed in KEEP in
# /etc/sendspin-frame/debloat.conf. --no-debloat puts "all" there, so updates skip it too.
install -m 755 "$APP_DIR/bin/sendspin-frame-debloat" /usr/local/sbin/sendspin-frame-debloat
if [[ $DEBLOAT -eq 1 ]]; then
    /usr/local/sbin/sendspin-frame-debloat || echo "WARNING: some of them could not be switched off (see above)."
else
    /usr/local/sbin/sendspin-frame-debloat --keep all || echo "WARNING: could not write $CONF_DIR/debloat.conf."
fi

systemctl restart sendspin-frame.service

say "Done!"
cat <<EOF
  * Status / logs:   systemctl status sendspin-frame    journalctl -u sendspin-frame -f
  * Configuration:   sudo nano $CONF_DIR/config.toml && sudo systemctl restart sendspin-frame
  * Audio outputs:   sudo -u $SVC_USER $APP_DIR/.venv/bin/sendspin audio-devices list
  * The player shows up in Music Assistant automatically (Sendspin provider, via mDNS).
  * Background services switched off:   sudo sendspin-frame-debloat --status
EOF
[[ $BOOT_TWEAKS -eq 1 || $DEBLOAT -eq 1 ]] && echo "  * Reboot once so the boot options take effect:  sudo reboot"
exit 0
