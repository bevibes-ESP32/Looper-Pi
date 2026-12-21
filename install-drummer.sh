#!/usr/bin/env bash
set -Eeuo pipefail

readonly SOURCE_BRANCH="${LOOPER_PI_SOURCE_BRANCH:-main}"
readonly SOURCE_BASE="https://raw.githubusercontent.com/bevibes-ESP32/Looper-Pi/${SOURCE_BRANCH}"
readonly APP_RELATIVE_DIR=".local/share/looper-pi"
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
    if command -v curl >/dev/null 2>&1; then
        curl --fail --location --silent --show-error --connect-timeout 15 \
            --max-time 120 --retry 2 --output "$destination" "$url"
    elif command -v wget >/dev/null 2>&1; then
        wget --https-only --quiet --tries=3 --timeout=120 \
            --output-document="$destination" "$url"
    else
        fail "curl or wget is required to download the Drummer runtime."
    fi
}

main() {
    local package
    local missing=()
    local user
    local user_group
    local app_dir

    [[ "$EUID" -ne 0 ]] || fail "Run this installer as the regular Raspberry Pi user, without sudo."
    command -v apt-get >/dev/null 2>&1 || fail "apt-get is required."
    command -v dpkg-query >/dev/null 2>&1 || fail "dpkg-query is required."
    command -v sudo >/dev/null 2>&1 || fail "sudo is required to install Hydrogen and MIDI packages."
    validate_source_branch
    user="$(id -un)"
    user_group="$(id -gn "$user")"
    app_dir="$HOME/$APP_RELATIVE_DIR"
    TEMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/looper-pi-drummer.XXXXXX")"

    for package in hydrogen hydrogen-data python3-mido python3-rtmidi; do
        if [[ "$(dpkg-query -W -f='${Status}' "$package" 2>/dev/null || true)" != "install ok installed" ]]; then
            missing+=("$package")
        fi
    done
    if ((${#missing[@]})); then
        printf 'Installing Hydrogen and Python MIDI dependencies: %s\n' "${missing[*]}"
        as_root apt-get update
        as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y "${missing[@]}"
    else
        printf 'Hydrogen and Python MIDI packages are already installed.\n'
    fi

    command -v hydrogen >/dev/null 2>&1 || fail "Hydrogen package is installed, but its executable is unavailable."
    python3 -c 'import mido, rtmidi; print("mido and python-rtmidi imports OK")' ||
        fail "Python imports mido and rtmidi failed after package installation."

    download "drummer/hydrogen.py" "$TEMP_DIR/hydrogen.py"
    [[ -s "$TEMP_DIR/hydrogen.py" ]] || fail "Downloaded Hydrogen control runtime is empty."
    python3 -m py_compile "$TEMP_DIR/hydrogen.py" ||
        fail "The downloaded Hydrogen control runtime did not pass syntax validation."
    install -d -o "$user" -g "$user_group" -m 0755 \
        "$app_dir" "$app_dir/drummer"
    install -m 0755 "$TEMP_DIR/hydrogen.py" "$app_dir/drummer/hydrogen.py"

    printf 'Hydrogen: %s\n' "$(command -v hydrogen)"
    printf 'Hydrogen OSC and Mido MIDI discovery runtime installed.\n'
    printf 'Hydrogen MIDI action mappings are not sent automatically until learned and verified on the target.\n'
}

main "$@"