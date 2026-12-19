#!/usr/bin/env bash
set -Eeuo pipefail

GITHUB_BASE="https://raw.githubusercontent.com/bevibes-ESP32/Looper-Pi/main"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
CACHE_DIR="${HOME:-}/.cache/looper-pi-install-all/installers"
MANIFEST="$CACHE_DIR/installers.sha256"
STATE_DIR="${HOME:-}/.local/state/looper-pi-install-all"
STAGE_FILE="$STATE_DIR/stage"
INSTALL_LOG="$STATE_DIR/install.log"
AUDIO_STATE_DIR="${HOME:-}/.local/state/looper-pi-audio-installer"
AUDIO_PREPARED_MARKER="$AUDIO_STATE_DIR/system-prepared"
AUDIO_BOOT_ID_FILE="$AUDIO_STATE_DIR/boot-id-before-preparation"
AUTO_CONFIRM=false
REPAIR=false
REFRESH_INSTALLERS=false
TEMP_DOWNLOAD_DIR=""
TEMP_STAGE_FILE=""

umask 077

fail() {
    printf 'ERROR: %s\n' "$1" >&2
    exit 1
}

cleanup() {
    if [[ -n "$TEMP_DOWNLOAD_DIR" && -d "$TEMP_DOWNLOAD_DIR" ]]; then
        rm -rf -- "$TEMP_DOWNLOAD_DIR"
    fi
    if [[ -n "$TEMP_STAGE_FILE" && -e "$TEMP_STAGE_FILE" ]]; then
        rm -f -- "$TEMP_STAGE_FILE"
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

write_stage() {
    local next_stage="$1"

    TEMP_STAGE_FILE="$(mktemp "$STATE_DIR/stage.XXXXXX")"
    printf '%s\n' "$next_stage" > "$TEMP_STAGE_FILE"
    mv -f -- "$TEMP_STAGE_FILE" "$STAGE_FILE"
    TEMP_STAGE_FILE=""
}

validate_installer() {
    local installer_path="$1"
    local first_line=""

    if [[ ! -s "$installer_path" ]]; then
        fail "Installer is missing or empty: $installer_path"
    fi
    if LC_ALL=C grep -q $'\r' "$installer_path"; then
        fail "Installer has Windows line endings: $installer_path"
    fi
    IFS= read -r first_line < "$installer_path" || true
    if [[ "$first_line" != '#!/usr/bin/env bash' ]]; then
        fail "Downloaded file is not a Bash script: $installer_path"
    fi
}

download_installer() {
    local name="$1"
    local destination="$2"
    local url="$GITHUB_BASE/$name"

    if command -v curl >/dev/null 2>&1; then
        if ! curl --fail --location --silent --show-error --retry 3 \
            --connect-timeout 15 --proto '=https' --proto-redir '=https' \
            --output "$destination" "$url"; then
            fail "Failed to download $name from GitHub."
        fi
    elif command -v wget >/dev/null 2>&1; then
        if ! wget --quiet --tries=3 --timeout=15 --https-only \
            --output-document="$destination" "$url"; then
            fail "Failed to download $name from GitHub."
        fi
    else
        fail "Install curl or wget to download the installer scripts."
    fi

    validate_installer "$destination"
    printf 'Downloaded %s\n' "$name"
}

prepare_installers() {
    local names=(install-audio.sh install-ble-midi.sh install-sooperlooper.sh install-web.sh install-drummer.sh)
    local local_sources=true
    local cached_set_complete=true
    local name

    if [[ "$REFRESH_INSTALLERS" != true && -f "$MANIFEST" ]]; then
        if ! (cd "$CACHE_DIR" && sha256sum --check --status installers.sha256); then
            fail "Cached installer files do not match their checksums: $CACHE_DIR"
        fi
        for name in "${names[@]}"; do
            if ! grep -Fq "  $name" "$MANIFEST"; then
                cached_set_complete=false
                break
            fi
        done
        if [[ "$cached_set_complete" == true ]]; then
            for name in "${names[@]}"; do
                validate_installer "$CACHE_DIR/$name"
            done
            echo "Using the verified installer set cached from the first run."
            return
        fi
    elif [[ "$REFRESH_INSTALLERS" == true ]]; then
        echo "Refreshing the installer cache to include newly added components."
    fi

    if [[ "$REFRESH_INSTALLERS" != true ]]; then
        for name in "${names[@]}"; do
            if [[ ! -f "$SCRIPT_DIR/$name" ]]; then
                local_sources=false
                break
            fi
        done
    else
        local_sources=false
    fi

    mkdir -p "$CACHE_DIR"
    TEMP_DOWNLOAD_DIR="$(mktemp -d "$CACHE_DIR/download.XXXXXX")"

    for name in "${names[@]}"; do
        if [[ "$local_sources" == true ]]; then
            cp -- "$SCRIPT_DIR/$name" "$TEMP_DOWNLOAD_DIR/$name"
            validate_installer "$TEMP_DOWNLOAD_DIR/$name"
            printf 'Cached local %s\n' "$name"
        else
            download_installer "$name" "$TEMP_DOWNLOAD_DIR/$name"
        fi
    done

    (
        cd "$TEMP_DOWNLOAD_DIR"
        sha256sum "${names[@]}" > installers.sha256
    )
    for name in "${names[@]}"; do
        mv -f -- "$TEMP_DOWNLOAD_DIR/$name" "$CACHE_DIR/$name"
    done
    mv -f -- "$TEMP_DOWNLOAD_DIR/installers.sha256" "$MANIFEST"
    rm -rf -- "$TEMP_DOWNLOAD_DIR"
    TEMP_DOWNLOAD_DIR=""
}

run_audio_installer() {
    bash "$CACHE_DIR/install-audio.sh" --yes --defer-device-configuration
}

while (($#)); do
    case "$1" in
        --yes)
            AUTO_CONFIRM=true
            ;;
        --repair)
            REPAIR=true
            ;;
        -h|--help)
            echo "Usage: bash install-all.sh [--yes] [--repair]"
            echo "  --repair  Refresh installers and resume from the current component stage,"
            echo "            or rerun all components after completion, without repeating system preparation."
            echo "            Restarts active audio and clears loops currently in memory."
            exit 0
            ;;
        *)
            fail "Usage: bash install-all.sh [--yes] [--repair]"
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
    fail "Run this script from an interactive Raspberry Pi terminal."
fi

for command_name in bash cat cp dpkg grep id mkdir mktemp mv rm sha256sum sudo systemctl tee touch tr; do
    if ! command -v "$command_name" >/dev/null 2>&1; then
        fail "Required command not found: $command_name"
    fi
done

if [[ "$(dpkg --print-architecture)" != "arm64" ]]; then
    fail "This installer requires a 64-bit ARM Raspberry Pi OS installation."
fi

mkdir -p "$STATE_DIR"
touch "$INSTALL_LOG"
exec > >(tee -a "$INSTALL_LOG") 2>&1

stage="audio-preparation"
if [[ -f "$STAGE_FILE" ]]; then
    stage="$(cat "$STAGE_FILE")"
    if [[ -z "$stage" ]]; then
        fail "Installation state is empty: $STAGE_FILE"
    fi
fi

if [[ "$REPAIR" == true ]]; then
    case "$stage" in
        complete)
            if ! confirm "Refresh and rerun BLE MIDI, SooperLooper, the web interface, and Hydrogen Drummer installers? If audio is active, it will restart and erase loops currently in memory."; then
                echo "Cancelled; installed components and state were not changed."
                exit 0
            fi
            stage="ble-midi"
            write_stage "$stage"
            ;;
        ble-midi|sooperlooper|web-interface|drummer)
            if ! confirm "Refresh installer files and resume from '$stage'? If audio is active, it may restart and erase loops currently in memory."; then
                echo "Cancelled; installed components and state were not changed."
                exit 0
            fi
            ;;
        *)
            fail "--repair cannot run during system audio preparation. Resume the current stage without --repair."
            ;;
    esac
    REFRESH_INSTALLERS=true
elif [[ "$stage" == "complete" ]]; then
    web_service="looper-pi-web@$(id -un).service"
    if systemctl is-active --quiet "$web_service"; then
        echo "Installation is already complete."
        echo "To refresh the installed components, run: bash $SCRIPT_DIR/$(basename "$0") --repair"
        echo "Web interface: http://looper-pi.local/"
        echo "Log: $INSTALL_LOG"
        exit 0
    fi
    stage="web-interface"
    write_stage "$stage"
fi

case "$stage" in
    audio-preparation|awaiting-audio-reboot|audio-configuration|ble-midi|sooperlooper|web-interface|drummer) ;;
    *)
        fail "Unknown installation stage '$stage' in $STAGE_FILE"
        ;;
esac

if [[ ! -f "$STAGE_FILE" ]]; then
    if ! confirm "Prepare audio/JACK, install BLE MIDI, SooperLooper, Hydrogen Drummer, and the local web interface? A manual reboot will be required after system preparation."; then
        echo "Cancelled; no installers were run."
        exit 0
    fi
    write_stage "audio-preparation"
fi

prepare_installers

while true; do
    case "$stage" in
        audio-preparation)
            echo
            echo "[1/5] Preparing the system audio permissions"
            run_audio_installer
            if [[ ! -f "$AUDIO_PREPARED_MARKER" || ! -s "$AUDIO_BOOT_ID_FILE" ]]; then
                fail "Audio preparation did not save its completion state."
            fi
            prepared_boot_id="$(cat "$AUDIO_BOOT_ID_FILE")"
            current_boot_id="$(cat /proc/sys/kernel/random/boot_id)"
            if [[ "$prepared_boot_id" == "$current_boot_id" ]]; then
                write_stage "awaiting-audio-reboot"
                echo
                echo "System preparation is complete. Reboot manually with 'sudo reboot'."
                printf 'After reconnecting, resume with: bash %q\n' "$SCRIPT_DIR/$(basename "$0")"
                echo "The remaining installers will resume after that reboot."
                exit 0
            fi
            stage="ble-midi"
            write_stage "$stage"
            ;;
        awaiting-audio-reboot)
            if [[ ! -f "$AUDIO_PREPARED_MARKER" || ! -s "$AUDIO_BOOT_ID_FILE" ]]; then
                fail "Audio preparation state is missing or incomplete."
            fi
            prepared_boot_id="$(cat "$AUDIO_BOOT_ID_FILE")"
            current_boot_id="$(cat /proc/sys/kernel/random/boot_id)"
            if [[ "$prepared_boot_id" == "$current_boot_id" ]]; then
                echo "The Pi has not rebooted since system preparation."
                echo "Run 'sudo reboot', reconnect, then run install-all.sh again."
                exit 0
            fi
            stage="audio-configuration"
            write_stage "$stage"
            ;;
        audio-configuration)
            if [[ ! -f "$AUDIO_PREPARED_MARKER" || ! -s "$AUDIO_BOOT_ID_FILE" ]]; then
                fail "Audio preparation state is missing or incomplete."
            fi
            prepared_boot_id="$(cat "$AUDIO_BOOT_ID_FILE")"
            current_boot_id="$(cat /proc/sys/kernel/random/boot_id)"
            if [[ "$prepared_boot_id" == "$current_boot_id" ]]; then
                write_stage "awaiting-audio-reboot"
                echo "The Pi has not rebooted since system preparation."
                echo "Run 'sudo reboot', reconnect, then run install-all.sh again."
                exit 0
            fi
            echo
            echo "[1/5] Completing system audio preparation after reboot"
            run_audio_installer
            stage="ble-midi"
            write_stage "$stage"
            ;;
        ble-midi)
            echo
            echo "[2/5] Installing the BLE MIDI gateway"
            bash "$CACHE_DIR/install-ble-midi.sh" --yes
            stage="sooperlooper"
            write_stage "$stage"
            ;;
        sooperlooper)
            echo
            echo "[3/5] Installing headless SooperLooper"
            bash "$CACHE_DIR/install-sooperlooper.sh" --yes

            if ! command -v jack_control >/dev/null 2>&1; then
                fail "JACK control tools are missing after installation."
            fi
            if [[ ! -x /usr/local/bin/sooperlooper ]]; then
                fail "SooperLooper is missing after installation."
            fi
            version_output="$(/usr/local/bin/sooperlooper -V 2>&1)"
            if ! grep -Fxq "SooperLooper 1.7.9" <<<"$version_output"; then
                fail "Unexpected SooperLooper version: $version_output"
            fi

            service_name="looper-pi-ble-midi@$(id -un).service"
            if ! systemctl is-active --quiet "$service_name"; then
                sudo journalctl -u "$service_name" -n 40 --no-pager || true
                fail "The BLE MIDI gateway service is not active: $service_name"
            fi
            if ! id -nG "$(id -un)" | tr ' ' '\n' | grep -Fxq audio; then
                fail "The audio group was not added to the current user."
            fi

            stage="web-interface"
            write_stage "$stage"
            ;;
        web-interface)
            echo
            echo "[4/5] Installing the local web interface and audio service"
            LOOPER_PI_SOURCE_DIR="$SCRIPT_DIR" bash "$CACHE_DIR/install-web.sh" --yes

            web_service="looper-pi-web@$(id -un).service"
            if ! systemctl is-active --quiet "$web_service"; then
                sudo journalctl -u "$web_service" -n 40 --no-pager || true
                fail "The local web interface service is not active: $web_service"
            fi
            if ! systemctl is-active --quiet avahi-daemon.service; then
                fail "Avahi is not active; looper-pi.local may not resolve."
            fi
            if systemctl --user is-active --quiet looper-pi-audio.service \
                && ! systemctl --user is-active --quiet looper-pi-transport.service; then
                fail "The transport coordinator service is not active."
            fi

            stage="drummer"
            write_stage "$stage"
            ;;
        drummer)
            echo
            echo "[5/5] Installing Hydrogen Drummer"
            LOOPER_PI_SOURCE_DIR="$SCRIPT_DIR" bash "$CACHE_DIR/install-drummer.sh" --yes

            if [[ ! -f /etc/systemd/user/looper-pi-drummer.service ]]; then
                fail "The Hydrogen Drummer user service was not installed."
            fi
            if systemctl --user is-active --quiet looper-pi-audio.service; then
                echo "Restarting the active audio service to load the updated audio runner."
                systemctl --user restart looper-pi-audio.service
                if ! systemctl --user is-active --quiet looper-pi-audio.service; then
                    fail "The audio service did not return to active after restart."
                fi
            fi

            write_stage "complete"
            echo
            echo "All installers completed successfully; no further reboot is required."
            echo "Open http://looper-pi.local/ and select an ALSA duplex device."
            echo "Saving audio settings enables JACK and SooperLooper at boot."
            echo "Log: $INSTALL_LOG"
            exit 0
            ;;
        *)
            fail "Unexpected installation stage: $stage"
            ;;
    esac
done
