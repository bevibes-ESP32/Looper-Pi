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
    local candidate

    [[ "$EUID" -ne 0 ]] || fail "Run this installer as the regular Raspberry Pi user, without sudo."
    command -v apt-get >/dev/null 2>&1 || fail "apt-get is required."
    command -v dpkg-query >/dev/null 2>&1 || fail "dpkg-query is required."
    command -v sudo >/dev/null 2>&1 || fail "sudo is required to install JACK tools."

    if command -v jack_transport >/dev/null 2>&1; then
        printf 'jack_transport is already available at %s.\n' "$(command -v jack_transport)"
        return
    fi

    as_root apt-get update
    candidate="$(apt-cache policy jack-example-tools 2>/dev/null | awk '/Candidate:/ { print $2; exit }')"
    if [[ -n "$candidate" && "$candidate" != "(none)" ]]; then
        package="jack-example-tools"
    else
        package="jackd2"
    fi

    printf 'Installing %s to provide jack_transport and JACK client tools.\n' "$package"
    as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y "$package"
    command -v jack_transport >/dev/null 2>&1 ||
        fail "$package installed, but jack_transport is still unavailable. No substitute command was used."

    printf 'Installed jack_transport at %s.\n' "$(command -v jack_transport)"
    printf 'This module installs the verified CLI only; it does not start or configure a transport service.\n'
}

main "$@"