#!/usr/bin/env bash
set -Eeuo pipefail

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

main() {
    local package
    local missing=()

    [[ "$EUID" -ne 0 ]] || fail "Run this installer as the regular Raspberry Pi user, without sudo."
    command -v apt-get >/dev/null 2>&1 || fail "apt-get is required."
    command -v dpkg-query >/dev/null 2>&1 || fail "dpkg-query is required."
    command -v sudo >/dev/null 2>&1 || fail "sudo is required to install Hydrogen and MIDI packages."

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
    printf 'Hydrogen: %s\n' "$(command -v hydrogen)"
    printf 'Hydrogen MIDI ports and commands are not mapped until verified on the target system.\n'
}

main "$@"