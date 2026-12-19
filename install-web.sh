#!/usr/bin/env bash
set -Eeuo pipefail

readonly SOURCE_BASE="https://raw.githubusercontent.com/bevibes-ESP32/Looper-Pi/main"
readonly APP_RELATIVE_DIR=".local/share/looper-pi"
readonly UNIT_DIR=".config/systemd/user"
TEMP_DIR=""

cleanup() {
    if [[ -n "$TEMP_DIR" && -d "$TEMP_DIR" ]]; then
        rm -rf -- "$TEMP_DIR"
    fi
}
trap cleanup EXIT

fail() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

as_root() {
    if [[ "$EUID" -eq 0 ]]; then
        "$@"
    else
        sudo "$@"
    fi
}

download() {
    local remote_path="$1"
    local destination="$2"
    local url="${SOURCE_BASE%/}/${remote_path#/}"
    if command -v curl >/dev/null 2>&1; then
        curl --fail --location --silent --show-error --connect-timeout 15 \
            --max-time 120 --retry 2 --output "$destination" "$url"
    elif command -v wget >/dev/null 2>&1; then
        wget --https-only --quiet --tries=3 --timeout=120 \
            --output-document="$destination" "$url"
    else
        fail "curl or wget is required to install the web application."
    fi
}

main() {
    local user
    local user_group
    local user_home
    local app_dir
    local unit_dir
    local package
    local host

    [[ "$EUID" -ne 0 ]] || fail "Run this installer as the regular Raspberry Pi user, without sudo."
    command -v apt-get >/dev/null 2>&1 || fail "apt-get is required."
    command -v dpkg-query >/dev/null 2>&1 || fail "dpkg-query is required."
    command -v sudo >/dev/null 2>&1 || fail "sudo is required to install system packages."
    command -v systemctl >/dev/null 2>&1 || fail "systemctl is required."
    command -v loginctl >/dev/null 2>&1 || fail "loginctl is required for a persistent user service."

    user="$(id -un)"
    user_group="$(id -gn "$user")"
    user_home="$HOME"
    app_dir="$user_home/$APP_RELATIVE_DIR"
    unit_dir="$user_home/$UNIT_DIR"
    TEMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/looper-pi-web.XXXXXX")"

    local missing=()
    for package in alsa-utils avahi-daemon ca-certificates curl python3; do
        if [[ "$(dpkg-query -W -f='${Status}' "$package" 2>/dev/null || true)" != "install ok installed" ]]; then
            missing+=("$package")
        fi
    done
    if ((${#missing[@]})); then
        printf 'Installing web/audio discovery prerequisites: %s\n' "${missing[*]}"
        as_root apt-get update
        as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y "${missing[@]}"
    else
        printf 'Web/audio discovery prerequisites are already installed.\n'
    fi

    download "web/web.py" "$TEMP_DIR/web.py"
    download "audio/audio_settings.py" "$TEMP_DIR/audio_settings.py"
    download "systemd/looper-pi-web.service" "$TEMP_DIR/looper-pi-web.service"
    as_root install -d -o "$user" -g "$user_group" -m 0755 \
        "$app_dir" "$app_dir/web" "$app_dir/audio" "$unit_dir"
    install -m 0644 "$TEMP_DIR/web.py" "$app_dir/web/web.py"
    install -m 0644 "$TEMP_DIR/audio_settings.py" "$app_dir/audio/audio_settings.py"
    install -m 0644 "$TEMP_DIR/looper-pi-web.service" "$unit_dir/looper-pi-web.service"
    as_root systemctl enable --now avahi-daemon.service
    as_root loginctl enable-linger "$user"
    systemctl --user daemon-reload
    systemctl --user enable --now looper-pi-web.service
    if ! systemctl --user is-active --quiet looper-pi-web.service; then
        systemctl --user --no-pager --full status looper-pi-web.service >&2 || true
        journalctl --user -u looper-pi-web.service --no-pager -n 30 >&2 || true
        fail "The web service did not become active."
    fi
    curl --fail --silent --show-error --max-time 5 \
        http://127.0.0.1:8080/health >/dev/null ||
        fail "The web service is active but its local health endpoint did not respond."

    host="$(hostname -s)"
    printf '\nAudio configuration page is running at http://%s.local:8080/\n' "$host"
    printf 'The service is available on the local network; do not expose port 8080 to the Internet.\n'
    printf 'Settings apply immediately by restarting JACK. The first audio setup requires an ALSA interface.\n'
}

main "$@"