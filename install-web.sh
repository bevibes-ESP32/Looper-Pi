#!/usr/bin/env bash
set -Eeuo pipefail

GITHUB_BASE="https://raw.githubusercontent.com/bevibes-ESP32/Looper-Pi/main"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
SOURCE_DIR="${LOOPER_PI_SOURCE_DIR:-$SCRIPT_DIR}"
CACHE_DIR="${HOME:-}/.cache/looper-pi-web-installer"
DOWNLOAD_DIR=""
SERVICE_USER=""
SERVICE_GROUP=""
SERVICE_UID=""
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
            echo "Usage: bash install-web.sh [--yes]"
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

for command_name in apt-get bash cp dirname grep id install loginctl mkdir mktemp mv python3 rm sudo systemctl tr cc; do
    if ! command -v "$command_name" >/dev/null 2>&1; then
        fail "Required command not found: $command_name"
    fi
done

if ! command -v wget >/dev/null 2>&1 && ! command -v curl >/dev/null 2>&1; then
    fail "Install curl or wget to download the web application files."
fi

if [[ ! -x /usr/local/bin/sooperlooper ]] \
    || ! command -v jack_control >/dev/null 2>&1 \
    || ! command -v jack_transport >/dev/null 2>&1; then
    fail "Install SooperLooper, JACK, and jack_transport before installing the web interface."
fi
for command_name in jack_connect jack_lsp; do
    if ! command -v "$command_name" >/dev/null 2>&1; then
        fail "Required JACK routing command not found: $command_name"
    fi
done

SERVICE_USER="$(id -un)"
SERVICE_GROUP="$(id -gn)"
SERVICE_UID="$(id -u)"
CONFIG_PATH="$HOME/.config/looper-pi"
if ! id -nG "$SERVICE_USER" | tr ' ' '\n' | grep -Fxq audio; then
    fail "The account $SERVICE_USER must belong to the audio group."
fi

if ! confirm "Install the local web interface on looper-pi.local:80 without a password, plus the JACK/SooperLooper startup service? Any device on the local network can control it."; then
    echo "Cancelled; no web or audio service files were changed."
    exit 0
fi

sudo -v
sudo env DEBIAN_FRONTEND=noninteractive apt-get update
sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y avahi-daemon avahi-utils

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

fetch_file "audio/run_audio.py" "configure_jack(settings)"
fetch_file "looper/audio.py" "def configure_jack"
fetch_file "looper/__init__.py" "Looper engine integrations"
fetch_file "looper/sooperlooper.py" "class SooperLooperOscClient"
fetch_file "looper/sooperlooper_settings.py" "def load_sooperlooper_settings"
fetch_file "looper/shared_tempo.py" "def tap_shared_tempo"
fetch_file "looper/transport.py" "def request_transport"
fetch_file "audio/transport_coordinator.py" "class TransportCoordinator"
fetch_file "drummer/options.py" "def discover_drummer_options"
fetch_file "drummer/humanization.py" "def prepare_hydrogen_song"
fetch_file "drummer/catalog.py" "def build_catalog"
fetch_file "drummer/midi_library.py" "def get_midi_library"
fetch_file "web/server.py" "class LooperRequestHandler"
fetch_file "web/jack_monitor.py" "class JackXrunMonitor"
fetch_file "web/jack_xrun.c" "looper_xrun_create"
fetch_file "web/static/index.html" "<title>Looper Pi</title>"
fetch_file "web/static/app.js" "async function refreshStatus"
fetch_file "web/static/style.css" ":root"
fetch_file "systemd/looper-pi-audio.service" "ExecStart=/usr/bin/python3 /opt/looper-pi/audio/run_audio.py"
fetch_file "systemd/looper-pi-transport.service" "ExecStart=/usr/bin/python3 /opt/looper-pi/audio/transport_coordinator.py"
fetch_file "systemd/looper-pi-web@.service" "CAP_NET_BIND_SERVICE"

if ! cc -std=c11 -O2 -fPIC -shared -Wall -Wextra \
    -o "$DOWNLOAD_DIR/web/liblooper_jack_xrun.so" \
    "$DOWNLOAD_DIR/web/jack_xrun.c" -ljack -pthread; then
    fail "Could not compile the native JACK xrun monitor."
fi

sudo install -d -o root -g root -m 0755 \
    /opt/looper-pi/audio \
    /opt/looper-pi/drummer \
    /opt/looper-pi/looper \
    /opt/looper-pi/web \
    /opt/looper-pi/web/static \
    /etc/systemd/user \
    /etc/systemd/system
sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/audio/run_audio.py" \
    /opt/looper-pi/audio/run_audio.py
sudo install -o root -g root -m 0644 \
    "$DOWNLOAD_DIR/audio/transport_coordinator.py" \
    /opt/looper-pi/audio/transport_coordinator.py
sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/looper/audio.py" \
    /opt/looper-pi/looper/audio.py
sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/looper/__init__.py" \
    /opt/looper-pi/looper/__init__.py
sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/looper/sooperlooper.py" \
    /opt/looper-pi/looper/sooperlooper.py
sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/looper/sooperlooper_settings.py" \
    /opt/looper-pi/looper/sooperlooper_settings.py
sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/looper/shared_tempo.py" \
    /opt/looper-pi/looper/shared_tempo.py
sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/looper/transport.py" \
    /opt/looper-pi/looper/transport.py
sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/drummer/options.py" \
    /opt/looper-pi/drummer/options.py
sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/drummer/humanization.py" \
    /opt/looper-pi/drummer/humanization.py
sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/drummer/catalog.py" \
    /opt/looper-pi/drummer/catalog.py
sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/drummer/midi_library.py" \
    /opt/looper-pi/drummer/midi_library.py
sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/web/server.py" \
    /opt/looper-pi/web/server.py
sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/web/jack_monitor.py" \
    /opt/looper-pi/web/jack_monitor.py
sudo install -o root -g root -m 0755 \
    "$DOWNLOAD_DIR/web/liblooper_jack_xrun.so" \
    /opt/looper-pi/web/liblooper_jack_xrun.so
sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/web/static/index.html" \
    /opt/looper-pi/web/static/index.html
sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/web/static/app.js" \
    /opt/looper-pi/web/static/app.js
sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/web/static/style.css" \
    /opt/looper-pi/web/static/style.css
sudo install -o root -g root -m 0644 \
    "$DOWNLOAD_DIR/systemd/looper-pi-audio.service" \
    /etc/systemd/user/looper-pi-audio.service
sudo install -o root -g root -m 0644 \
    "$DOWNLOAD_DIR/systemd/looper-pi-transport.service" \
    /etc/systemd/user/looper-pi-transport.service
sudo install -o root -g root -m 0644 \
    "$DOWNLOAD_DIR/systemd/looper-pi-web@.service" \
    /etc/systemd/system/looper-pi-web@.service
printf '[Unit]\nRequires=user@%s.service\nAfter=user@%s.service\n\n[Service]\nReadWritePaths=%s /run/user/%s\nEnvironment=XDG_RUNTIME_DIR=/run/user/%s\nEnvironment=LOOPER_PI_TRANSPORT_SOCKET=/run/user/%s/looper-pi/transport.sock\n' \
    "$SERVICE_UID" "$SERVICE_UID" "$CONFIG_PATH" "$SERVICE_UID" "$SERVICE_UID" "$SERVICE_UID" > "$DOWNLOAD_DIR/ordering.conf"
sudo install -d -o root -g root -m 0755 \
    "/etc/systemd/system/looper-pi-web@${SERVICE_USER}.service.d"
sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/ordering.conf" \
    "/etc/systemd/system/looper-pi-web@${SERVICE_USER}.service.d/ordering.conf"
sudo install -d -o "$SERVICE_USER" -g "$SERVICE_GROUP" -m 0750 \
    "$HOME/.config/looper-pi"

sudo python3 - /etc/avahi/avahi-daemon.conf <<'PY'
from pathlib import Path
import os
import re
import tempfile
import sys

path = Path(sys.argv[1])
try:
    original = path.read_text(encoding="utf-8")
except OSError as exc:
    raise SystemExit(f"Cannot read Avahi configuration {path}: {exc}")

lines = original.splitlines()
section_start = next(
    (index for index, line in enumerate(lines) if line.strip().lower() == "[server]"),
    None,
)
if section_start is None:
    lines[0:0] = ["[server]", "host-name=looper-pi"]
else:
    section_end = next(
        (index for index in range(section_start + 1, len(lines)) if re.match(r"\s*\[", lines[index])),
        len(lines),
    )
    name_line = next(
        (
            index
            for index in range(section_start + 1, section_end)
            if re.match(r"\s*host-name\s*=", lines[index], re.IGNORECASE)
        ),
        None,
    )
    if name_line is None:
        lines.insert(section_start + 1, "host-name=looper-pi")
    else:
        lines[name_line] = "host-name=looper-pi"

updated = "\n".join(lines) + "\n"
if updated != original:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix="avahi-daemon.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(updated)
        os.chmod(temporary_name, path.stat().st_mode & 0o777 if path.exists() else 0o644)
        os.replace(temporary_name, path)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)
PY

sudo loginctl enable-linger "$SERVICE_USER"
systemctl --user daemon-reload
systemctl --user enable looper-pi-audio.service looper-pi-transport.service
if systemctl --user is-active --quiet looper-pi-audio.service; then
    systemctl --user restart looper-pi-transport.service
fi
sudo systemctl daemon-reload
sudo systemctl enable avahi-daemon.service
sudo systemctl restart avahi-daemon.service
sudo systemctl enable "looper-pi-web@${SERVICE_USER}.service"
sudo systemctl restart "looper-pi-web@${SERVICE_USER}.service"

if ! sudo systemctl is-active --quiet avahi-daemon.service; then
    fail "Avahi did not start; looper-pi.local cannot be advertised."
fi
if ! sudo systemctl is-active --quiet "looper-pi-web@${SERVICE_USER}.service"; then
    sudo journalctl -u "looper-pi-web@${SERVICE_USER}.service" -n 40 --no-pager || true
    fail "The web interface service did not start."
fi

resolved=false
for attempt in 1 2 3 4 5; do
    if avahi-resolve-host-name -4 looper-pi.local >/dev/null 2>&1; then
        resolved=true
        break
    fi
    sleep 1
done
if [[ "$resolved" != true ]]; then
    fail "Avahi is active but looper-pi.local did not resolve."
fi

python3 - <<'PY'
from http.client import HTTPConnection
import time

for attempt in range(10):
    connection = HTTPConnection("127.0.0.1", 80, timeout=5)
    try:
        connection.request("GET", "/", headers={"Host": "looper-pi.local"})
        response = connection.getresponse()
        body = response.read(65536)
    except OSError as exc:
        if attempt == 9:
            raise SystemExit(f"Web interface did not accept connections: {exc}") from exc
        time.sleep(1)
        continue
    finally:
        connection.close()

    if response.status != 200 or b"<title>Looper Pi</title>" not in body:
        raise SystemExit(f"Web interface health check failed: HTTP {response.status}")
    break
PY

echo
echo "Web interface: http://looper-pi.local/"
echo "No password is configured; every device on the local network can control loops and audio."
echo "Choose an ALSA duplex device and save the audio settings to enable the JACK/SooperLooper service."
echo "Once enabled, JACK and four SooperLooper loops start automatically at boot."
echo "Audio service: systemctl --user status looper-pi-audio.service"
echo "Audio logs: journalctl --user -u looper-pi-audio.service -f"
echo "Web logs: sudo journalctl -u 'looper-pi-web@${SERVICE_USER}.service' -f"
