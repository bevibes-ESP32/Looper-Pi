#!/usr/bin/env bash
set -Eeuo pipefail

GITHUB_BASE="https://raw.githubusercontent.com/bevibes-ESP32/Looper-Pi/main"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
SOURCE_DIR="${LOOPER_PI_SOURCE_DIR:-$SCRIPT_DIR}"
CACHE_DIR="${HOME:-}/.cache/looper-pi-drummer-installer"
DOWNLOAD_DIR=""
AUTO_CONFIRM=false

umask 077

fail() {
    printf 'ERROR: %s\n' "$1" >&2
    exit 1
}

cleanup() {
    if [[ -n "$DOWNLOAD_DIR" && -d "$DOWNLOAD_DIR" ]]; then
        rm -rf -- "$DOWNLOAD_DIR"
    fi
}
trap cleanup EXIT

confirm() {
    local answer

    if [[ "$AUTO_CONFIRM" == true ]]; then
        return 0
    fi

    read -r -p "$1 [y/N] " answer
    case "$answer" in
        y|Y|yes|YES) return 0 ;;
        *) return 1 ;;
    esac
}

while (($#)); do
    case "$1" in
        --yes)
            AUTO_CONFIRM=true
            ;;
        -h|--help)
            echo "Usage: bash install-drummer.sh [--yes]"
            exit 0
            ;;
        *)
            fail "Unknown option: $1"
            ;;
    esac
    shift
done

if [[ $EUID -eq 0 ]]; then
    fail "Run this installer as your regular Raspberry Pi user, without sudo."
fi

if [[ -z "${HOME:-}" || ! -d "$HOME" ]]; then
    fail "Your home directory could not be determined."
fi

if [[ ! -t 0 ]]; then
    fail "Run this installer from an interactive Raspberry Pi terminal."
fi

for command_name in apt-get bash cp dirname grep install mkdir mktemp mv rm sudo systemctl; do
    if ! command -v "$command_name" >/dev/null 2>&1; then
        fail "Required command not found: $command_name"
    fi
done

if ! command -v curl >/dev/null 2>&1 && ! command -v wget >/dev/null 2>&1; then
    fail "Install curl or wget to download the Drummer files."
fi

if [[ ! -f /etc/systemd/user/looper-pi-audio.service ]]; then
    fail "Install the Looper Pi web/audio services before installing the Drummer."
fi

if ! confirm "Install Hydrogen and the Looper Pi Drummer service?"; then
    echo "Cancelled; no Drummer files, packages, or services were changed."
    exit 0
fi

sudo -v
sudo env DEBIAN_FRONTEND=noninteractive apt-get update
sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y hydrogen hydrogen-data

mkdir -p "$CACHE_DIR"
DOWNLOAD_DIR="$(mktemp -d "$CACHE_DIR/download.XXXXXX")"

fetch_file() {
    local relative_path="$1"
    local expected="$2"
    local source="$SOURCE_DIR/$relative_path"
    local destination="$DOWNLOAD_DIR/$relative_path"
    local url="$GITHUB_BASE/$relative_path"

    mkdir -p "$(dirname "$destination")"
    if [[ -f "$source" ]]; then
        cp -- "$source" "$destination"
    elif command -v curl >/dev/null 2>&1; then
        if ! curl --fail --location --silent --show-error --retry 3 \
            --connect-timeout 15 --proto '=https' --proto-redir '=https' \
            --output "$destination" "$url"; then
            fail "Failed to download $relative_path."
        fi
    else
        if ! wget --quiet --tries=3 --timeout=15 --https-only \
            --output-document="$destination" "$url"; then
            fail "Failed to download $relative_path."
        fi
    fi

    if [[ ! -s "$destination" ]] || LC_ALL=C grep -q $'\r' "$destination"; then
        fail "Downloaded file is empty or has Windows line endings: $relative_path"
    fi
    if ! grep -Fq "$expected" "$destination"; then
        fail "Downloaded file has an unexpected format: $relative_path"
    fi
}

fetch_file "audio/run_drummer.py" "def connect_hydrogen_outputs"
fetch_file "drummer/__init__.py" "Hydrogen"
fetch_file "drummer/hydrogen.py" "class HydrogenOscClient"
fetch_file "drummer/options.py" "def discover_drummer_options"
fetch_file "drummer/humanization.py" "def prepare_hydrogen_song"
fetch_file "systemd/looper-pi-drummer.service" "ExecStart=/usr/bin/python3 /opt/looper-pi/audio/run_drummer.py"

if ! command -v hydrogen >/dev/null 2>&1; then
    fail "Hydrogen installed, but the hydrogen executable is not available."
fi
if [[ ! -f /usr/share/hydrogen/data/demo_songs/GM_kit_demo1.h2song ]]; then
    fail "Hydrogen demo song is missing after installing hydrogen-data."
fi

if systemctl --user is-active --quiet looper-pi-drummer.service; then
    systemctl --user stop looper-pi-drummer.service
fi

sudo install -d -o root -g root -m 0755 \
    /opt/looper-pi/audio \
    /opt/looper-pi/drummer \
    /etc/systemd/user
sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/audio/run_drummer.py" \
    /opt/looper-pi/audio/run_drummer.py
sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/drummer/__init__.py" \
    /opt/looper-pi/drummer/__init__.py
sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/drummer/hydrogen.py" \
    /opt/looper-pi/drummer/hydrogen.py
sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/drummer/options.py" \
    /opt/looper-pi/drummer/options.py
sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/drummer/humanization.py" \
    /opt/looper-pi/drummer/humanization.py
sudo install -o root -g root -m 0644 \
    "$DOWNLOAD_DIR/systemd/looper-pi-drummer.service" \
    /etc/systemd/user/looper-pi-drummer.service
systemctl --user daemon-reload
if [[ -f /etc/systemd/user/looper-pi-transport.service ]]; then
    systemctl --user enable looper-pi-transport.service
fi
systemctl --user enable --now looper-pi-drummer.service
if ! systemctl --user is-active --quiet looper-pi-drummer.service; then
    fail "Hydrogen Drummer service did not start automatically."
fi

echo
echo "Hydrogen and the Drummer service are installed."
echo "The Drummer service starts automatically with the user session."
echo "Logs: journalctl --user -u looper-pi-drummer.service -f"
