#!/usr/bin/env bash
set -Eeuo pipefail

readonly LIMITS_FILE="/etc/security/limits.d/95-looper-pi-audio.conf"
readonly JACK_PACKAGE="jackd2"
readonly SOURCE_BRANCH="${LOOPER_PI_SOURCE_BRANCH:-transport-baseline}"
readonly SOURCE_BASE="https://raw.githubusercontent.com/bevibes-ESP32/Looper-Pi/${SOURCE_BRANCH}"
TEMPORARY_FILE=""
DOWNLOAD_DIR=""
SESSION_REFRESH_REQUIRED=false

cleanup() {
    if [[ -n "$TEMPORARY_FILE" && -e "$TEMPORARY_FILE" ]]; then
        rm -f -- "$TEMPORARY_FILE"
    fi
    if [[ -n "$DOWNLOAD_DIR" && -d "$DOWNLOAD_DIR" ]]; then
        rm -rf -- "$DOWNLOAD_DIR"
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

download_file() {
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
        fail "curl or wget is required to download the JACK runtime files."
    fi
}

detect_target() {
    local os_release="/etc/os-release"
    local model_file="/proc/device-tree/model"
    local model=""
    local mem_kib
    local os_ids

    [[ -r "$os_release" ]] || fail "Cannot identify the operating system: $os_release is unavailable."
    # shellcheck disable=SC1091
    . "$os_release"

    os_ids=" ${ID:-} ${ID_LIKE:-} "
    case "$os_ids" in
        *" debian "*|*" raspbian "*) ;;
        *) fail "Unsupported operating system (${PRETTY_NAME:-unknown}). Target Raspberry Pi OS Lite on Raspberry Pi 4 (2 GB)." ;;
    esac
    if [[ "${ID:-}" != "raspbian" && "${PRETTY_NAME:-}" != *"Raspberry Pi OS"* && ! -e /etc/rpi-issue ]]; then
        fail "This Debian-based operating system is not identified as Raspberry Pi OS."
    fi

    if [[ -r "$model_file" ]]; then
        model="$(tr -d '\000' < "$model_file")"
    fi
    [[ "$model" == *"Raspberry Pi 4"* ]] || fail "Unsupported hardware (${model:-model unavailable}). Target Raspberry Pi 4 with 2 GB RAM."

    command -v dpkg-query >/dev/null 2>&1 || fail "dpkg-query is required to verify the Raspberry Pi OS edition."
    if [[ "$(dpkg-query -W -f='${db:Status-Status}' raspberrypi-ui-mods raspberrypi-desktop 2>/dev/null || true)" == "installed" ]]; then
        fail "The Raspberry Pi desktop package is installed. This project targets Raspberry Pi OS Lite."
    fi

    mem_kib="$(awk '/^MemTotal:/ { print $2 }' /proc/meminfo)"
    [[ "$mem_kib" =~ ^[0-9]+$ ]] || fail "Could not determine system memory."
    ((mem_kib >= 1500000 && mem_kib <= 2500000)) ||
        fail "Detected ${mem_kib} KiB RAM; target hardware is Raspberry Pi 4 with 2 GB RAM."

    printf 'Target detected: %s, %s, %s KiB RAM\n' \
        "${PRETTY_NAME:-Debian-based Raspberry Pi OS}" "$model" "$mem_kib"
}

target_user() {
    local candidate
    if [[ "$EUID" -eq 0 ]]; then
        candidate="${SUDO_USER:-}"
    else
        candidate="$(id -un)"
    fi
    [[ "$candidate" != root ]] || fail "Run this installer as the regular Raspberry Pi user, not directly as root."
    [[ -n "$candidate" ]] || fail "When run as root, invoke this script through sudo so the installing user can be identified."
    getent passwd "$candidate" >/dev/null || fail "Could not resolve the installing user: $candidate"
    printf '%s\n' "$candidate"
}

install_jack() {
    local package_status=""

    package_status="$(dpkg-query -W -f='${Status}' "$JACK_PACKAGE" 2>/dev/null || true)"
    if [[ "$package_status" != "install ok installed" ]]; then
        printf 'Refreshing APT package metadata and installing %s\n' "$JACK_PACKAGE"
        as_root apt-get update
        if command -v debconf-set-selections >/dev/null 2>&1; then
            printf '%s\n' 'jackd2 jackd/tweak_rt_limits boolean true' |
                as_root debconf-set-selections
        fi
        as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y "$JACK_PACKAGE"
        SESSION_REFRESH_REQUIRED=true
    else
        printf '%s is already installed; leaving package versions unchanged.\n' "$JACK_PACKAGE"
    fi
}

configure_realtime_permissions() {
    local user="$1"

    getent group audio >/dev/null || as_root groupadd --system audio
    if id -nG "$user" | tr ' ' '\n' | grep -Fxq audio; then
        printf '%s already belongs to the audio group.\n' "$user"
    else
        as_root usermod -aG audio "$user"
        SESSION_REFRESH_REQUIRED=true
        printf 'Added %s to the audio group.\n' "$user"
    fi

    TEMPORARY_FILE="$(mktemp)"
    cat > "$TEMPORARY_FILE" <<'EOF'
# Looper Pi: real-time scheduling and locked memory for audio users.
@audio - rtprio 95
@audio - memlock unlimited
EOF
    if ! cmp -s "$TEMPORARY_FILE" "$LIMITS_FILE"; then
        as_root install -D -o root -g root -m 0644 "$TEMPORARY_FILE" "$LIMITS_FILE"
        SESSION_REFRESH_REQUIRED=true
        printf 'Installed targeted PAM audio limits at %s\n' "$LIMITS_FILE"
    else
        printf 'PAM audio limits are already configured at %s.\n' "$LIMITS_FILE"
    fi
    rm -f -- "$TEMPORARY_FILE"
    TEMPORARY_FILE=""
}

install_audio_runtime() {
    local user="$1"
    local user_home
    local user_group
    local app_base
    local app_dir
    local unit_dir

    user_home="$(getent passwd "$user" | cut -d: -f6)"
    user_group="$(id -gn "$user")"
    [[ -n "$user_home" && -n "$user_group" ]] || fail "Could not resolve the installing user's home directory or primary group."
    app_base="$user_home/.local/share/looper-pi"
    app_dir="$app_base/audio"
    unit_dir="$user_home/.config/systemd/user"
    DOWNLOAD_DIR="$(mktemp -d "${TMPDIR:-/tmp}/looper-pi-audio.XXXXXX")"

    download_file "audio/audio_settings.py" "$DOWNLOAD_DIR/audio_settings.py"
    download_file "audio/run_audio.py" "$DOWNLOAD_DIR/run_audio.py"
    download_file "systemd/looper-pi-audio.service" "$DOWNLOAD_DIR/looper-pi-audio.service"
    [[ -s "$DOWNLOAD_DIR/audio_settings.py" && -s "$DOWNLOAD_DIR/run_audio.py" && \
        -s "$DOWNLOAD_DIR/looper-pi-audio.service" ]] ||
        fail "One or more downloaded JACK runtime files are empty."

    as_root install -d -o "$user" -g "$user_group" -m 0755 \
        "$app_base" "$app_dir" "$unit_dir"
    as_root install -o "$user" -g "$user_group" -m 0644 \
        "$DOWNLOAD_DIR/audio_settings.py" "$app_dir/audio_settings.py"
    as_root install -o "$user" -g "$user_group" -m 0644 \
        "$DOWNLOAD_DIR/run_audio.py" "$app_dir/run_audio.py"
    as_root install -o "$user" -g "$user_group" -m 0644 \
        "$DOWNLOAD_DIR/looper-pi-audio.service" "$unit_dir/looper-pi-audio.service"
    printf 'Installed JACK runtime and user service for %s.\n' "$user"
}

main() {
    local user

    validate_source_branch
    detect_target
    command -v apt-get >/dev/null 2>&1 || fail "apt-get is required on the target operating system."
    command -v dpkg-query >/dev/null 2>&1 || fail "dpkg-query is required to manage JACK2 packages."
    command -v sudo >/dev/null 2>&1 || [[ "$EUID" -eq 0 ]] || fail "sudo is required to install JACK2 and configure audio permissions."
    command -v getent >/dev/null 2>&1 || fail "getent is required to resolve the audio group and user."
    command -v usermod >/dev/null 2>&1 || [[ "$EUID" -eq 0 ]] || fail "usermod is required to add the user to the audio group."

    user="$(target_user)"
    install_jack
    configure_realtime_permissions "$user"
    install_audio_runtime "$user"

    cat <<EOF

JACK2 audio prerequisites are installed.
No audio interface or JACK buffer size was selected; those are hardware-dependent.
This script does not start JACK and never reboots automatically.
EOF
    if [[ "$SESSION_REFRESH_REQUIRED" == true ]]; then
        printf 'Log out and back in (or reboot manually) for the audio-group membership and PAM limits to apply.\n'
        return 75
    fi
    printf 'No session refresh is required; JACK2 and audio permissions were already configured.\n'
}

main "$@"