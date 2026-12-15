#!/usr/bin/env bash
set -Eeuo pipefail

GITHUB_BASE="https://raw.githubusercontent.com/bevibes-ESP32/Looper-Pi/main"
STATE_DIR="${HOME:-}/.local/state/looper-pi-audio-installer"
CACHE_DIR="${HOME:-}/.cache/looper-pi-audio-installer"
PREPARED_MARKER="$STATE_DIR/system-prepared"
BOOT_ID_FILE="$STATE_DIR/boot-id-before-preparation"
AUTO_CONFIRM=false
DEFER_DEVICE_CONFIGURATION=false

umask 077

fail() {
    printf 'ERROR: %s\n' "$1" >&2
    exit 1
}

confirm() {
    local answer

    if [[ "$AUTO_CONFIRM" == true ]]; then
        return 0
    fi

    read -r -p "$1 [y/N] " answer
    case "$answer" in
        y|Y|yes|YES)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

while (($#)); do
    case "$1" in
        --yes)
            AUTO_CONFIRM=true
            ;;
        --defer-device-configuration)
            DEFER_DEVICE_CONFIGURATION=true
            ;;
        -h|--help)
            echo "Usage: bash install-audio.sh [--yes] [--defer-device-configuration]"
            exit 0
            ;;
        *)
            fail "Unknown option: $1"
            ;;
    esac
    shift
done

download_script() {
    local relative_path="$1"
    local destination="$CACHE_DIR/$relative_path"
    local temporary_file
    local url="$GITHUB_BASE/$relative_path"
    local first_line=""
    local line=""

    mkdir -p "$(dirname "$destination")"
    temporary_file="$(mktemp "${destination}.XXXXXX")"

    if command -v curl >/dev/null 2>&1; then
        if ! curl --fail --location --silent --show-error --retry 3 \
            --connect-timeout 15 --proto '=https' --proto-redir '=https' \
            --output "$temporary_file" "$url"; then
            rm -f -- "$temporary_file"
            printf 'ERROR: Failed to download %s\n' "$relative_path" >&2
            return 1
        fi
    elif command -v wget >/dev/null 2>&1; then
        if ! wget --quiet --tries=3 --timeout=15 --https-only \
            --output-document="$temporary_file" "$url"; then
            rm -f -- "$temporary_file"
            printf 'ERROR: Failed to download %s\n' "$relative_path" >&2
            return 1
        fi
    else
        rm -f -- "$temporary_file"
        fail "Install curl or wget to download setup scripts."
    fi

    if [[ ! -s "$temporary_file" ]]; then
        rm -f -- "$temporary_file"
        fail "Downloaded file is empty: $relative_path"
    fi

    if LC_ALL=C grep -q $'\r' "$temporary_file"; then
        rm -f -- "$temporary_file"
        fail "Downloaded script has Windows line endings: $relative_path"
    fi

    while IFS= read -r line || [[ -n "$line" ]]; do
        if [[ -n "${line//[[:space:]]/}" ]]; then
            first_line="$line"
            break
        fi
    done < "$temporary_file"

    if [[ "$first_line" != '#!/usr/bin/env bash' ]]; then
        rm -f -- "$temporary_file"
        fail "Downloaded file is not a Bash script: $relative_path"
    fi

    chmod 700 "$temporary_file"
    mv -f -- "$temporary_file" "$destination"
    printf 'Downloaded %s\n' "$relative_path"
}

run_audio_configuration() {
    download_script "scripts/audio/02-configure-ux1-jack.sh"
    download_script "scripts/audio/03-diagnose-ux1-jack.sh"

    bash "$CACHE_DIR/scripts/audio/02-configure-ux1-jack.sh"
    bash "$CACHE_DIR/scripts/audio/03-diagnose-ux1-jack.sh"

    echo "Audio setup and configuration diagnostics completed."
}

if [[ $EUID -eq 0 ]]; then
    fail "Run this launcher as your regular Raspberry Pi user, without sudo."
fi

if [[ -z "${HOME:-}" || ! -d "$HOME" ]]; then
    fail "Your home directory could not be determined."
fi

if [[ ! -t 0 ]]; then
    fail "Run this script from an interactive Raspberry Pi terminal."
fi

for command_name in bash cat chmod dirname grep id mkdir mktemp mv rm sudo touch tr; do
    if ! command -v "$command_name" >/dev/null 2>&1; then
        fail "Required command not found: $command_name"
    fi
done

if ! command -v curl >/dev/null 2>&1 && ! command -v wget >/dev/null 2>&1; then
    fail "Install curl or wget to download setup scripts."
fi

mkdir -p "$STATE_DIR" "$CACHE_DIR"

if [[ -f "$PREPARED_MARKER" ]]; then
    if [[ ! -s "$BOOT_ID_FILE" ]]; then
        fail "Saved setup state is incomplete: $BOOT_ID_FILE is missing."
    fi

    prepared_boot_id="$(cat "$BOOT_ID_FILE")"
    current_boot_id="$(cat /proc/sys/kernel/random/boot_id)"
    if [[ "$prepared_boot_id" == "$current_boot_id" ]]; then
        echo "System preparation is complete, but the Pi has not rebooted yet."
        echo "Reboot with 'sudo reboot', reconnect, then run this launcher again."
        exit 0
    fi

    if ! id -nG | tr ' ' '\n' | grep -Fxq audio; then
        fail "This login is not in the audio group. Reboot or reconnect, then retry."
    fi

    if [[ "$DEFER_DEVICE_CONFIGURATION" == true ]]; then
        echo "System audio permissions are ready."
        echo "Select and configure the ALSA/JACK device from the Looper Pi web interface."
        exit 0
    fi

    if ! confirm "Run UX1/JACK2 configuration and diagnostics now?"; then
        echo "Cancelled; no audio configuration changes were made."
        exit 0
    fi

    run_audio_configuration
    exit 0
fi

if ! confirm "This will update the OS and change system audio services. Continue?"; then
    echo "Cancelled; no system changes were made."
    exit 0
fi

download_script "scripts/system/01-prepare-audio.sh"

boot_id="$(cat /proc/sys/kernel/random/boot_id)"
if [[ -z "$boot_id" ]]; then
    fail "Could not read the current boot ID."
fi
printf '%s\n' "$boot_id" > "$BOOT_ID_FILE"

if ! sudo -v; then
    fail "Could not authenticate with sudo."
fi

sudo bash "$CACHE_DIR/scripts/system/01-prepare-audio.sh"
touch "$PREPARED_MARKER"

echo
echo "System preparation completed."
echo "Reboot with 'sudo reboot', reconnect, and run this launcher again."
