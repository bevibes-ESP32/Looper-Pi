#!/usr/bin/env bash
set -Eeuo pipefail

readonly SOURCE_BRANCH="${LOOPER_PI_SOURCE_BRANCH:-transport-baseline}"
readonly SOURCE_BASE="https://raw.githubusercontent.com/bevibes-ESP32/Looper-Pi/${SOURCE_BRANCH}"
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

prepare_metronome_samples() {
    local source_dir="$1"
    local extracted_dir="$2"
    local archive="$TEMP_DIR/looper-pi-source.tar.gz"
    local sample_dir=""
    local url="https://github.com/bevibes-ESP32/Looper-Pi/archive/refs/heads/${SOURCE_BRANCH}.tar.gz"
    local sample_count

    if [[ -d "$source_dir" ]]; then
        sample_dir="$source_dir"
    else
        command -v tar >/dev/null 2>&1 ||
            fail "tar is required to retrieve the metronome samples."
        if command -v curl >/dev/null 2>&1; then
            curl --fail --location --silent --show-error --connect-timeout 15 \
                --max-time 300 --retry 2 --output "$archive" "$url"
        elif command -v wget >/dev/null 2>&1; then
            wget --https-only --quiet --tries=3 --timeout=300 \
                --output-document="$archive" "$url"
        else
            fail "curl or wget is required to retrieve the metronome samples."
        fi
        tar -tzf "$archive" |
            grep -E '/assets/Metronome/[^/]+\.wav$' >/dev/null ||
            fail "The selected source branch does not contain the metronome WAV files."
        mkdir -p "$extracted_dir"
        tar -xzf "$archive" -C "$extracted_dir" --wildcards \
            '*/assets/Metronome/*.wav'
        sample_dir="$(find "$extracted_dir" -type d -path '*/assets/Metronome' -print -quit)"
    fi

    [[ -n "$sample_dir" && -d "$sample_dir" ]] ||
        fail "Could not find assets/Metronome in the selected source."
    sample_count="$(find "$sample_dir" -maxdepth 1 -type f -name '*.wav' | wc -l)"
    [[ "$sample_count" -eq 140 ]] ||
        fail "Expected 140 metronome WAV samples in $sample_dir; found $sample_count."
    printf '%s\n' "$sample_dir"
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
        fail "curl or wget is required to download the JACK transport runtime."
    fi
}

install_transport_runtime() {
    local user="$1"
    local user_group="$2"
    local user_home="$3"
    local app_dir="$user_home/.local/share/looper-pi/audio"
    local application_dir="$user_home/.local/share/looper-pi"
    local sample_source
    local sample_files=()
    local unit_dir="$user_home/.config/systemd/user"

    [[ -s "$unit_dir/looper-pi-audio.service" ]] ||
        fail "Run install-audio.sh before installing the JACK transport service."
    TEMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/looper-pi-transport.XXXXXX")"
    download "audio/transport_coordinator.py" "$TEMP_DIR/transport_coordinator.py"
    download "audio/jack_transport_api.py" "$TEMP_DIR/jack_transport_api.py"
    download "audio/transport_client.py" "$TEMP_DIR/transport_client.py"
    download "audio/transport_protocol.py" "$TEMP_DIR/transport_protocol.py"
    download "audio/metronome.py" "$TEMP_DIR/metronome.py"
    download "systemd/looper-pi-transport.service" "$TEMP_DIR/looper-pi-transport.service"
    [[ -s "$TEMP_DIR/transport_coordinator.py" &&
        -s "$TEMP_DIR/jack_transport_api.py" &&
        -s "$TEMP_DIR/transport_client.py" &&
        -s "$TEMP_DIR/transport_protocol.py" &&
        -s "$TEMP_DIR/metronome.py" &&
        -s "$TEMP_DIR/looper-pi-transport.service" ]] ||
        fail "One or more downloaded transport runtime files are empty."
    sample_source="$(prepare_metronome_samples \
        "${LOOPER_PI_SOURCE_DIR:-}/assets/Metronome" "$TEMP_DIR/source")"
    shopt -s nullglob
    sample_files=("$sample_source"/*.wav)
    shopt -u nullglob
    ((${#sample_files[@]} == 140)) ||
        fail "The metronome sample set changed while it was being prepared."
    python3 -m py_compile \
        "$TEMP_DIR/transport_coordinator.py" \
        "$TEMP_DIR/jack_transport_api.py" \
        "$TEMP_DIR/transport_client.py" \
        "$TEMP_DIR/transport_protocol.py" \
        "$TEMP_DIR/metronome.py" ||
        fail "The downloaded transport Python files did not pass syntax validation."

    as_root install -d -o "$user" -g "$user_group" -m 0755 \
        "$app_dir" "$application_dir/metronome" "$unit_dir"
    as_root install -o "$user" -g "$user_group" -m 0644 \
        "$TEMP_DIR/transport_coordinator.py" "$app_dir/transport_coordinator.py"
    as_root install -o "$user" -g "$user_group" -m 0644 \
        "$TEMP_DIR/jack_transport_api.py" "$app_dir/jack_transport_api.py"
    as_root install -o "$user" -g "$user_group" -m 0644 \
        "$TEMP_DIR/transport_client.py" "$app_dir/transport_client.py"
    as_root install -o "$user" -g "$user_group" -m 0644 \
        "$TEMP_DIR/transport_protocol.py" "$app_dir/transport_protocol.py"
    as_root install -o "$user" -g "$user_group" -m 0644 \
        "$TEMP_DIR/metronome.py" "$app_dir/metronome.py"
    as_root install -o "$user" -g "$user_group" -m 0644 \
        "${sample_files[@]}" "$application_dir/metronome/"
    as_root install -o "$user" -g "$user_group" -m 0644 \
        "$TEMP_DIR/looper-pi-transport.service" "$unit_dir/looper-pi-transport.service"
    printf 'Installed JACK transport runtime and user service for %s.\n' "$user"
}

main() {
    local package
    local candidate
    local user
    local user_group
    local user_home
    local missing=()
    local apt_updated=false

    [[ "$EUID" -ne 0 ]] || fail "Run this installer as the regular Raspberry Pi user, without sudo."
    validate_source_branch
    command -v apt-get >/dev/null 2>&1 || fail "apt-get is required."
    command -v dpkg-query >/dev/null 2>&1 || fail "dpkg-query is required."
    command -v sudo >/dev/null 2>&1 || fail "sudo is required to install JACK tools."
    command -v systemctl >/dev/null 2>&1 || fail "systemctl is required."
    command -v getent >/dev/null 2>&1 || fail "getent is required to resolve the operator account."
    command -v python3 >/dev/null 2>&1 || fail "python3 is required."

    user="$(id -un)"
    user_group="$(id -gn "$user")"
    user_home="$(getent passwd "$user" | cut -d: -f6)"
    [[ -n "$user_home" && -n "$user_group" ]] ||
        fail "Could not resolve the installing user's home directory or primary group."

    if ! command -v jack_transport >/dev/null 2>&1; then
        as_root apt-get update
        apt_updated=true
        candidate="$(apt-cache policy jack-example-tools 2>/dev/null | awk '/Candidate:/ { print $2; exit }')"
        if [[ -n "$candidate" && "$candidate" != "(none)" ]]; then
            package="jack-example-tools"
        else
            package="jackd2"
        fi
        missing+=("$package")
    fi

    if [[ "$(dpkg-query -W -f='${Status}' python3-jack-client 2>/dev/null || true)" != "install ok installed" ]]; then
        missing+=(python3-jack-client)
    fi

    if [[ "$(dpkg-query -W -f='${Status}' python3-numpy 2>/dev/null || true)" != "install ok installed" ]]; then
        missing+=(python3-numpy)
    fi

    if ((${#missing[@]})); then
        if [[ "$apt_updated" != true ]]; then
            as_root apt-get update
        fi
        printf 'Installing transport prerequisites: %s\n' "${missing[*]}"
        as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y "${missing[@]}"
    else
        printf 'JACK transport packages are already installed.\n'
    fi
    command -v jack_transport >/dev/null 2>&1 ||
        fail "The installed JACK packages did not provide jack_transport. No substitute command was used."
    /usr/bin/python3 -c 'import numpy' ||
        fail "NumPy is not importable by /usr/bin/python3, the transport service interpreter."

    printf 'Installed jack_transport at %s.\n' "$(command -v jack_transport)"
    install_transport_runtime "$user" "$user_group" "$user_home"
    systemctl --user daemon-reload
    systemctl --user enable looper-pi-transport.service
    if systemctl --user is-active --quiet looper-pi-audio.service; then
        if systemctl --user is-active --quiet looper-pi-transport.service; then
            systemctl --user restart looper-pi-transport.service
            printf 'Refreshed the transport service without restarting JACK audio.\n'
        else
            systemctl --user start looper-pi-transport.service
            printf 'Started the transport service without restarting JACK audio.\n'
        fi
    else
        printf 'Transport service will start when the JACK audio service starts.\n'
    fi
    printf 'The transport coordinator is enabled and retries while JACK is unavailable.\n'
    printf 'It never starts or stops Hydrogen, SooperLooper, or the JACK audio service.\n'
}

main "$@"
