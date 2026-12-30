#!/usr/bin/env bash
set -Eeuo pipefail

readonly SOURCE_BRANCH="${LOOPER_PI_SOURCE_BRANCH:-transport-baseline}"
readonly SOURCE_BASE="https://raw.githubusercontent.com/bevibes-ESP32/Looper-Pi/${SOURCE_BRANCH}"
readonly APP_RELATIVE_DIR=".local/share/looper-pi"
readonly UNIT_DIR=".config/systemd/user"
readonly -a TABLER_ICONS=(
    arrow-back-up
    arrow-forward-up
    eraser
    player-record
    player-play
    stack-plus
    player-stop
    player-pause
    refresh
    hand-click
    metronome
    music
    volume-2
    volume-off
    arrows-left-right-bars
)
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

validate_source_branch() {
    [[ "$SOURCE_BRANCH" =~ ^[A-Za-z0-9][A-Za-z0-9._/-]*$ &&
        "$SOURCE_BRANCH" != *".."* &&
        "$SOURCE_BRANCH" != *"//"* &&
        "$SOURCE_BRANCH" != */ ]] ||
        fail "Invalid Looper Pi source branch: $SOURCE_BRANCH"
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
    local local_file=""

    if [[ -n "${LOOPER_PI_SOURCE_DIR:-}" ]]; then
        local_file="$LOOPER_PI_SOURCE_DIR/${remote_path#/}"
        if [[ -s "$local_file" ]]; then
            cp -- "$local_file" "$destination"
            return 0
        fi
    fi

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

remove_old_user_service() {
    local user_unit_file="$1"

    if systemctl --user is-active --quiet looper-pi-web.service; then
        systemctl --user stop looper-pi-web.service
    fi
    if systemctl --user is-enabled --quiet looper-pi-web.service; then
        systemctl --user disable looper-pi-web.service
    fi
    rm -f -- "$user_unit_file"
    systemctl --user daemon-reload
}

install_system_web_service() {
    local user="$1"
    local group="$2"
    local user_id="$3"
    local user_home="$4"
    local app_dir="$5"
    local source="$6"
    local generated="$7"

    sed \
        -e "s|@USER_ID@|$user_id|g" \
        -e "s|@USER@|$user|g" \
        -e "s|@GROUP@|$group|g" \
        -e "s|@HOME@|$user_home|g" \
        -e "s|@APP_DIR@|$app_dir|g" \
        "$source" > "$generated"
    if grep -Eq '@(USER_ID|USER|GROUP|HOME|APP_DIR)@' "$generated"; then
        fail "Could not render the system web-service unit for $user."
    fi
    as_root install -D -o root -g root -m 0644 \
        "$generated" /etc/systemd/system/looper-pi-web.service
}

wait_for_web_health() {
    local attempt

    for ((attempt = 1; attempt <= 15; attempt++)); do
        if curl --fail --silent --max-time 2 \
            http://127.0.0.1/health >/dev/null; then
            return 0
        fi
        if ((attempt < 15)); then
            sleep 1
        fi
    done

    as_root systemctl --no-pager --full status looper-pi-web.service >&2 || true
    as_root journalctl -u looper-pi-web.service --no-pager -n 30 >&2 || true
    fail "The web service is active but its local health endpoint did not respond on port 80 after 15 seconds."
}

main() {
    local user
    local user_group
    local user_id
    local user_home
    local app_dir
    local unit_dir
    local package
    local host
    local icon

    [[ "$EUID" -ne 0 ]] || fail "Run this installer as the regular Raspberry Pi user, without sudo."
    command -v apt-get >/dev/null 2>&1 || fail "apt-get is required."
    command -v dpkg-query >/dev/null 2>&1 || fail "dpkg-query is required."
    command -v sudo >/dev/null 2>&1 || fail "sudo is required to install system packages."
    command -v systemctl >/dev/null 2>&1 || fail "systemctl is required."
    command -v loginctl >/dev/null 2>&1 || fail "loginctl is required for a persistent user service."
    validate_source_branch

    user="$(id -un)"
    user_group="$(id -gn "$user")"
    user_id="$(id -u "$user")"
    user_home="$(getent passwd "$user" | cut -d: -f6)"
    [[ -n "$user_home" && -n "$user_group" && "$user_id" =~ ^[0-9]+$ ]] ||
        fail "Could not resolve the installing user's home directory, group, or UID."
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
    download "web/ui.py" "$TEMP_DIR/ui.py"
    download "web/static/app.css" "$TEMP_DIR/app.css"
    download "web/static/logo-waveform.svg" "$TEMP_DIR/logo-waveform.svg"
    mkdir -p "$TEMP_DIR/tabler-icons"
    for icon in "${TABLER_ICONS[@]}"; do
        download \
            "web/static/icons/tabler/$icon.svg" \
            "$TEMP_DIR/tabler-icons/$icon.svg"
        [[ -s "$TEMP_DIR/tabler-icons/$icon.svg" ]] ||
            fail "Downloaded Tabler icon is empty: $icon.svg"
    done
    download "web/static/icons/tabler/LICENSE" "$TEMP_DIR/tabler-icons/LICENSE"
    [[ -s "$TEMP_DIR/tabler-icons/LICENSE" ]] ||
        fail "Downloaded Tabler icon license is empty."
    download "audio/audio_settings.py" "$TEMP_DIR/audio_settings.py"
    download "audio/transport_client.py" "$TEMP_DIR/transport_client.py"
    download "audio/transport_protocol.py" "$TEMP_DIR/transport_protocol.py"
    download "audio/looper_controller.py" "$TEMP_DIR/looper_controller.py"
    download "audio/sooperlooper_client.py" "$TEMP_DIR/sooperlooper_client.py"
    download "audio/metronome.py" "$TEMP_DIR/metronome.py"
    download "systemd/looper-pi-web.service" "$TEMP_DIR/looper-pi-web.service.template"
    [[ -s "$TEMP_DIR/web.py" && -s "$TEMP_DIR/ui.py" &&
        -s "$TEMP_DIR/app.css" && -s "$TEMP_DIR/audio_settings.py" &&
        -s "$TEMP_DIR/transport_client.py" && -s "$TEMP_DIR/transport_protocol.py" &&
        -s "$TEMP_DIR/looper_controller.py" &&
        -s "$TEMP_DIR/sooperlooper_client.py" &&
        -s "$TEMP_DIR/metronome.py" && -s "$TEMP_DIR/logo-waveform.svg" ]] ||
        fail "One or more downloaded web runtime files are empty."
    python3 -m py_compile \
        "$TEMP_DIR/web.py" "$TEMP_DIR/ui.py" "$TEMP_DIR/looper_controller.py" \
        "$TEMP_DIR/sooperlooper_client.py" "$TEMP_DIR/metronome.py" ||
        fail "The downloaded web runtime did not pass syntax validation."
    as_root install -d -o "$user" -g "$user_group" -m 0755 \
        "$app_dir" "$app_dir/web" "$app_dir/web/static" \
        "$app_dir/web/static/icons" "$app_dir/web/static/icons/tabler" "$app_dir/audio"
    install -m 0644 "$TEMP_DIR/web.py" "$app_dir/web/web.py"
    install -m 0644 "$TEMP_DIR/ui.py" "$app_dir/web/ui.py"
    install -m 0644 "$TEMP_DIR/app.css" "$app_dir/web/static/app.css"
    install -m 0644 "$TEMP_DIR/logo-waveform.svg" "$app_dir/web/static/logo-waveform.svg"
    for icon in "${TABLER_ICONS[@]}"; do
        install -m 0644 "$TEMP_DIR/tabler-icons/$icon.svg" \
            "$app_dir/web/static/icons/tabler/$icon.svg"
    done
    install -m 0644 "$TEMP_DIR/tabler-icons/LICENSE" \
        "$app_dir/web/static/icons/tabler/LICENSE"
    install -m 0644 "$TEMP_DIR/audio_settings.py" "$app_dir/audio/audio_settings.py"
    install -m 0644 "$TEMP_DIR/transport_client.py" "$app_dir/audio/transport_client.py"
    install -m 0644 "$TEMP_DIR/transport_protocol.py" "$app_dir/audio/transport_protocol.py"
    install -m 0644 "$TEMP_DIR/looper_controller.py" "$app_dir/audio/looper_controller.py"
    install -m 0644 "$TEMP_DIR/sooperlooper_client.py" "$app_dir/audio/sooperlooper_client.py"
    install -m 0644 "$TEMP_DIR/metronome.py" "$app_dir/audio/metronome.py"
    as_root loginctl enable-linger "$user"
    remove_old_user_service "$unit_dir/looper-pi-web.service"
    install_system_web_service \
        "$user" "$user_group" "$user_id" "$user_home" "$app_dir" \
        "$TEMP_DIR/looper-pi-web.service.template" "$TEMP_DIR/looper-pi-web.service"
    as_root systemctl enable --now avahi-daemon.service
    as_root systemctl daemon-reload
    as_root systemctl enable looper-pi-web.service
    as_root systemctl restart looper-pi-web.service
    if ! as_root systemctl is-active --quiet looper-pi-web.service; then
        as_root systemctl --no-pager --full status looper-pi-web.service >&2 || true
        as_root journalctl -u looper-pi-web.service --no-pager -n 30 >&2 || true
        fail "The system web service did not become active."
    fi
    wait_for_web_health

    host="$(hostname -s)"
    printf '\nAudio configuration page is running at http://%s.local/\n' "$host"
    printf 'The web process runs as %s and receives only CAP_NET_BIND_SERVICE to listen on port 80.\n' "$user"
    printf 'The service is available on the local network; do not expose port 80 to the Internet.\n'
    printf 'Settings apply immediately by restarting JACK. The first audio setup requires an ALSA interface.\n'
}

main "$@"