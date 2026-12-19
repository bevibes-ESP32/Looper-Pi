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

detect_target() {
    local model=""
    local mem_kib

    [[ -r /etc/os-release ]] || fail "Cannot identify the operating system."
    # shellcheck disable=SC1091
    . /etc/os-release
    if [[ "${ID:-}" != "raspbian" && "${PRETTY_NAME:-}" != *"Raspberry Pi OS"* && ! -e /etc/rpi-issue ]]; then
        fail "Unsupported operating system (${PRETTY_NAME:-unknown}); Raspberry Pi OS Lite is required."
    fi
    [[ -r /proc/device-tree/model ]] && model="$(tr -d '\000' < /proc/device-tree/model)"
    [[ "$model" == *"Raspberry Pi 4"* ]] ||
        fail "Unsupported hardware (${model:-model unavailable}); target is Raspberry Pi 4 with 2 GB RAM."
    if dpkg-query -W -f='${db:Status-Status}' raspberrypi-ui-mods raspberrypi-desktop 2>/dev/null |
        grep -Fxq installed; then
        fail "Raspberry Pi desktop packages are installed; this project targets Raspberry Pi OS Lite."
    fi
    mem_kib="$(awk '/^MemTotal:/ { print $2 }' /proc/meminfo)"
    [[ "$mem_kib" =~ ^[0-9]+$ ]] || fail "Could not determine system memory."
    ((mem_kib >= 1500000 && mem_kib <= 2500000)) ||
        fail "Detected ${mem_kib} KiB RAM; target hardware is Raspberry Pi 4 with 2 GB RAM."

    printf 'Target detected: %s, %s, %s KiB RAM\n' \
        "${PRETTY_NAME:-Raspberry Pi OS}" "$model" "$mem_kib"
}

main() {
    local package_status
    local package
    local missing=()

    [[ "$EUID" -ne 0 ]] || fail "Run this installer as the regular Raspberry Pi user, without sudo."
    command -v apt-get >/dev/null 2>&1 || fail "apt-get is required."
    command -v sudo >/dev/null 2>&1 || fail "sudo is required to install system packages."
    detect_target

    for package in ca-certificates curl python3; do
        package_status="$(dpkg-query -W -f='${Status}' "$package" 2>/dev/null || true)"
        [[ "$package_status" == "install ok installed" ]] || missing+=("$package")
    done
    if ((${#missing[@]})); then
        printf 'Installing common prerequisites: %s\n' "${missing[*]}"
        as_root apt-get update
        as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y "${missing[@]}"
    else
        printf 'Common prerequisites are already installed.\n'
    fi
}

main "$@"