#!/usr/bin/env bash
set -Eeuo pipefail

GITHUB_BASE="https://raw.githubusercontent.com/bevibes-ESP32/Looper-Pi/main"
CACHE_DIR="${HOME:-}/.cache/looper-pi-ble-midi-installer"
INSTALL_DIR="/opt/looper-pi/midi"
UNIT_TEMPLATE="looper-pi-ble-midi@.service"
UNIT_PATH="/etc/systemd/system/$UNIT_TEMPLATE"
SERVICE_USER=""
DOWNLOAD_TEMP=""
AUTO_CONFIRM=false

umask 077

fail() {
    printf 'ERROR: %s\n' "$1" >&2
    exit 1
}

cleanup() {
    [[ -z "$DOWNLOAD_TEMP" ]] || rm -f -- "$DOWNLOAD_TEMP"
}
trap cleanup EXIT

confirm() {
    local answer

    if [[ "$AUTO_CONFIRM" == true ]]; then
        return 0
    fi

    read -r -p "$1 [y/N] " answer
    case "$answer" in
        y|Y|yes|YES)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

while (($#)); do
    case "$1" in
        --yes)
            AUTO_CONFIRM=true
            ;;
        -h|--help)
            echo "Usage: bash install-ble-midi.sh [--yes]"
            exit 0
            ;;
        *)
            fail "Unknown option: $1"
            ;;
    esac
    shift
done

download_file() {
    local relative_path="$1"
    local destination="$2"
    local expected_first_line="$3"
    local url="$GITHUB_BASE/$relative_path?cachebust=${RANDOM}${RANDOM}"
    local first_line=""
    local line=""

    mkdir -p "$(dirname "$destination")"
    DOWNLOAD_TEMP="$(mktemp "${destination}.XXXXXX")"

    if command -v curl >/dev/null 2>&1; then
        if ! curl --fail --location --silent --show-error --retry 3 \
            --connect-timeout 15 --proto '=https' --proto-redir '=https' \
            --output "$DOWNLOAD_TEMP" "$url"; then
            fail "Failed to download $relative_path."
        fi
    elif command -v wget >/dev/null 2>&1; then
        if ! wget --quiet --tries=3 --timeout=15 --https-only \
            --output-document="$DOWNLOAD_TEMP" "$url"; then
            fail "Failed to download $relative_path."
        fi
    else
        fail "Install curl or wget to download the BLE MIDI files."
    fi

    if [[ ! -s "$DOWNLOAD_TEMP" ]]; then
        fail "Downloaded file is empty: $relative_path"
    fi

    if LC_ALL=C grep -q $'\r' "$DOWNLOAD_TEMP"; then
        fail "Downloaded file has Windows line endings: $relative_path"
    fi

    while IFS= read -r line || [[ -n "$line" ]]; do
        if [[ -n "${line//[[:space:]]/}" ]]; then
            first_line="$line"
            break
        fi
    done < "$DOWNLOAD_TEMP"

    if [[ "$first_line" != "$expected_first_line" ]]; then
        fail "Downloaded file has an unexpected format: $relative_path"
    fi

    mv -f -- "$DOWNLOAD_TEMP" "$destination"
    DOWNLOAD_TEMP=""
    printf 'Downloaded %s\n' "$relative_path"
}

if [[ $EUID -eq 0 ]]; then
    fail "Run this installer as your regular Raspberry Pi user, without sudo."
fi

if [[ -z "${HOME:-}" || ! -d "$HOME" ]]; then
    fail "Your home directory could not be determined."
fi

if [[ ! -t 0 ]]; then
    fail "Run this installer from an interactive Raspberry Pi terminal."
fi

for command_name in dirname grep id install mkdir mktemp mv rm sudo systemctl; do
    if ! command -v "$command_name" >/dev/null 2>&1; then
        fail "Required command not found: $command_name"
    fi
done

if ! command -v curl >/dev/null 2>&1 && ! command -v wget >/dev/null 2>&1; then
    fail "Install curl or wget to download the BLE MIDI files."
fi

SERVICE_USER="$(id -un)"
mkdir -p "$CACHE_DIR"

if ! confirm "Install the BLE MIDI gateway and enable its systemd service for $SERVICE_USER?"; then
    echo "Cancelled; no BLE MIDI files or services were changed."
    exit 0
fi

download_file "midi/ble_gateway.py" "$CACHE_DIR/ble_gateway.py" \
    "#!/usr/bin/env python3"
download_file "looper/__init__.py" "$CACHE_DIR/looper/__init__.py" \
    '"""Looper engine integrations."""'
download_file "looper/sooperlooper.py" "$CACHE_DIR/looper/sooperlooper.py" \
    '"""UDP OSC control client for SooperLooper."""'
download_file "looper/sooperlooper_settings.py" "$CACHE_DIR/looper/sooperlooper_settings.py" \
    '"""Persist validated SooperLooper parameters across audio-engine restarts."""'
download_file "looper/shared_tempo.py" "$CACHE_DIR/looper/shared_tempo.py" \
    '"""Synchronize SooperLooper and Hydrogen to one persisted tempo."""'
download_file "systemd/$UNIT_TEMPLATE" "$CACHE_DIR/$UNIT_TEMPLATE" "[Unit]"
download_file "tests/test_ble_midi.py" "$CACHE_DIR/test_ble_midi.py" \
    "#!/usr/bin/env python3"

if [[ ! -x /usr/bin/python3 ]]; then
    fail "/usr/bin/python3 is required."
fi

if ! /usr/bin/python3 -c 'import bleak' >/dev/null 2>&1; then
    echo "Bleak is missing; installing the Raspberry Pi OS package."
    sudo -v
    sudo env DEBIAN_FRONTEND=noninteractive apt-get update
    sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y python3-bleak
fi

if ! systemctl cat bluetooth.service >/dev/null 2>&1; then
    fail "bluetooth.service is missing; run scripts/system/01-prepare-audio.sh first."
fi

sudo -v
if command -v rfkill >/dev/null 2>&1; then
    sudo rfkill unblock bluetooth
fi
sudo systemctl enable --now bluetooth.service
sudo install -d -o root -g root -m 0755 "$INSTALL_DIR"
sudo install -d -o root -g root -m 0755 /opt/looper-pi/looper
sudo install -d -o root -g root -m 0755 /opt/looper-pi/tests
sudo install -o root -g root -m 0755 \
    "$CACHE_DIR/ble_gateway.py" "$INSTALL_DIR/ble_gateway.py"
sudo install -o root -g root -m 0644 "$CACHE_DIR/looper/__init__.py" \
    /opt/looper-pi/looper/__init__.py
sudo install -o root -g root -m 0644 "$CACHE_DIR/looper/sooperlooper.py" \
    /opt/looper-pi/looper/sooperlooper.py
sudo install -o root -g root -m 0644 "$CACHE_DIR/looper/sooperlooper_settings.py" \
    /opt/looper-pi/looper/sooperlooper_settings.py
sudo install -o root -g root -m 0644 "$CACHE_DIR/looper/shared_tempo.py" \
    /opt/looper-pi/looper/shared_tempo.py
sudo install -o root -g root -m 0644 \
    "$CACHE_DIR/test_ble_midi.py" /opt/looper-pi/tests/test_ble_midi.py
sudo install -o root -g root -m 0644 "$CACHE_DIR/$UNIT_TEMPLATE" "$UNIT_PATH"
sudo systemctl daemon-reload

SERVICE_NAME="looper-pi-ble-midi@$SERVICE_USER.service"
sudo systemctl enable "$SERVICE_NAME"
sudo systemctl restart "$SERVICE_NAME"

if ! sudo systemctl is-active --quiet "$SERVICE_NAME"; then
    sudo journalctl -u "$SERVICE_NAME" -n 40 --no-pager || true
    fail "The BLE MIDI systemd service did not start."
fi

echo
echo "BLE MIDI gateway installed at $INSTALL_DIR/ble_gateway.py"
echo "Manual BLE MIDI debug: /usr/bin/python3 /opt/looper-pi/tests/test_ble_midi.py --monitor"
echo "Service enabled and running: $SERVICE_NAME"
echo "Follow logs with: sudo journalctl -u '$SERVICE_NAME' -f"
echo "Stop it with: sudo systemctl disable --now '$SERVICE_NAME'"
