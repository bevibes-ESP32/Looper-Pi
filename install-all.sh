#!/usr/bin/env bash
set -Eeuo pipefail

readonly SOURCE_BRANCH="${LOOPER_PI_SOURCE_BRANCH:-transport-baseline}"
readonly SOURCE_BASE="https://raw.githubusercontent.com/bevibes-ESP32/Looper-Pi/${SOURCE_BRANCH}"
export LOOPER_PI_SOURCE_BRANCH="$SOURCE_BRANCH"
SOURCE_DIR="${LOOPER_PI_SOURCE_DIR-}"
SOURCE_REVISION="remote"
readonly CACHE_DIR="${XDG_CACHE_HOME:-${HOME:?HOME must be set}/.cache}/looper-pi-install-all/installers"
readonly STATE_DIR="${XDG_STATE_HOME:-${HOME:?HOME must be set}/.local/state}/looper-pi-install-all"
readonly STAGE_FILE="$STATE_DIR/completed-stage"
readonly CACHE_SOURCE_BRANCH_FILE="$CACHE_DIR/source-branch"
readonly CACHE_SOURCE_REVISION_FILE="$CACHE_DIR/source-revision"
readonly INSTALLERS=(
    install-server.sh
    install-audio.sh
    install-transport.sh
    install-looper.sh
    install-drummer.sh
    install-web.sh
)

FORCE_REFRESH=false
RESET_PROGRESS=false
REPAIR=false
ONLY_INSTALLER=""
TEMP_DIR=""
SUDO_KEEPALIVE_PID=""

umask 077

fail() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

usage() {
    cat <<'EOF'
Usage: bash install-all.sh [options]

Download, validate, and run Looper Pi installers in dependency order.

Options:
  --only INSTALLER   Run one installer only (for example install-audio.sh).
  --repair           Refresh installers and rerun every component from stage 1.
  --refresh          Download installers again instead of using the valid cache.
  --reset-progress   Start the full installation again from its first stage.
  -h, --help         Show this help.

All installer modules are validated before the first installation stage.
No reboot is performed automatically.

Set LOOPER_PI_SOURCE_BRANCH to select another branch (default:
transport-baseline). A matching local Git checkout is preferred; otherwise
installers are downloaded over HTTPS.
EOF
}

validate_source_branch() {
    [[ "$SOURCE_BRANCH" =~ ^[A-Za-z0-9][A-Za-z0-9._/-]*$ &&
        "$SOURCE_BRANCH" != *".."* &&
        "$SOURCE_BRANCH" != *"//"* &&
        "$SOURCE_BRANCH" != */ ]] ||
        fail "Invalid Looper Pi source branch: $SOURCE_BRANCH"
}

cleanup() {
    if [[ -n "$SUDO_KEEPALIVE_PID" ]]; then
        kill "$SUDO_KEEPALIVE_PID" 2>/dev/null || true
        wait "$SUDO_KEEPALIVE_PID" 2>/dev/null || true
    fi
    if [[ -n "$TEMP_DIR" && -d "$TEMP_DIR" ]]; then
        rm -rf -- "$TEMP_DIR"
    fi
}
trap cleanup EXIT

configure_source_dir() {
    local script_dir
    local repository_root
    local checked_out_branch

    if [[ -z "$SOURCE_DIR" && "${LOOPER_PI_SOURCE_DIR+x}" != x ]]; then
        script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
        if command -v git >/dev/null 2>&1; then
            repository_root="$(git -C "$script_dir" rev-parse --show-toplevel 2>/dev/null || true)"
            checked_out_branch="$(git -C "$script_dir" branch --show-current 2>/dev/null || true)"
            if [[ -n "$repository_root" && "$checked_out_branch" == "$SOURCE_BRANCH" ]]; then
                SOURCE_DIR="$repository_root"
            fi
        fi
    fi

    if [[ -n "$SOURCE_DIR" ]]; then
        repository_root="$(git -C "$SOURCE_DIR" rev-parse --show-toplevel 2>/dev/null || true)"
        [[ -n "$repository_root" ]] ||
            fail "LOOPER_PI_SOURCE_DIR is not inside a Git checkout: $SOURCE_DIR"
        checked_out_branch="$(git -C "$repository_root" branch --show-current 2>/dev/null || true)"
        [[ "$checked_out_branch" == "$SOURCE_BRANCH" ]] ||
            fail "Local source checkout is on '$checked_out_branch', but installer source is '$SOURCE_BRANCH'."
        SOURCE_DIR="$repository_root"
        SOURCE_REVISION="$(git -C "$repository_root" rev-parse HEAD)-$(sha256sum \
            "$repository_root"/install-*.sh | sha256sum | awk '{print $1}')"
        export LOOPER_PI_SOURCE_DIR="$SOURCE_DIR"
        printf 'Using local installer sources from %s (%s).\n' \
            "$SOURCE_DIR" "$SOURCE_BRANCH"
    else
        unset LOOPER_PI_SOURCE_DIR
    fi
}

ensure_sudo_session() {
    [[ "$EUID" -ne 0 ]] || return 0
    command -v sudo >/dev/null 2>&1 || fail "sudo is required to install system packages."
    if ! sudo -v; then
        fail "Could not authenticate sudo. Run install-all.sh from an interactive terminal and retry."
    fi

    (
        while sleep 60; do
            sudo -n -v || exit
        done
    ) </dev/null >/dev/null 2>&1 &
    SUDO_KEEPALIVE_PID=$!
}

is_known_installer() {
    local candidate="$1"
    local installer
    for installer in "${INSTALLERS[@]}"; do
        if [[ "$candidate" == "$installer" ]]; then
            return 0
        fi
    done
    return 1
}

validate_installer() {
    local installer_path="$1"
    local first_line=""

    if [[ ! -s "$installer_path" ]]; then
        printf 'ERROR: Installer is missing or empty: %s\n' "$installer_path" >&2
        return 1
    fi
    if LC_ALL=C grep -q $'\r' "$installer_path"; then
        printf 'ERROR: Installer contains Windows line endings: %s\n' "$installer_path" >&2
        return 1
    fi
    IFS= read -r first_line < "$installer_path" || true
    if [[ "$first_line" != '#!/usr/bin/env bash' ]]; then
        printf 'ERROR: Unexpected installer format: %s\n' "$installer_path" >&2
        return 1
    fi
    if ! bash -n "$installer_path"; then
        printf 'ERROR: Bash syntax validation failed: %s\n' "$installer_path" >&2
        return 1
    fi
}

cache_matches_manifest() {
    local manifest="$CACHE_DIR/installers.sha256"
    local installer

    [[ -s "$manifest" ]] || return 1
    [[ -s "$CACHE_SOURCE_BRANCH_FILE" ]] || return 1
    [[ -s "$CACHE_SOURCE_REVISION_FILE" ]] || return 1
    [[ "$(<"$CACHE_SOURCE_BRANCH_FILE")" == "$SOURCE_BRANCH" ]] || return 1
    [[ "$(<"$CACHE_SOURCE_REVISION_FILE")" == "$SOURCE_REVISION" ]] || return 1
    for installer in "$@"; do
        [[ -s "$CACHE_DIR/$installer" ]] || return 1
    done
    (cd -- "$CACHE_DIR" && sha256sum --check --status "$manifest") || return 1
    for installer in "$@"; do
        validate_installer "$CACHE_DIR/$installer" || return 1
    done
}

download_file() {
    local url="$1"
    local destination="$2"
    local relative_path=""
    local local_file=""

    if [[ -n "$SOURCE_DIR" && "$url" == "$SOURCE_BASE/"* ]]; then
        relative_path="${url#"$SOURCE_BASE"/}"
        local_file="$SOURCE_DIR/$relative_path"
        if [[ -s "$local_file" ]]; then
            cp -- "$local_file" "$destination"
            return 0
        fi
    fi

    if command -v curl >/dev/null 2>&1; then
        curl --fail --location --silent --show-error \
            --connect-timeout 15 --max-time 120 --retry 2 \
            --output "$destination" "$url"
    elif command -v wget >/dev/null 2>&1; then
        wget --https-only --quiet --tries=3 --timeout=120 \
            --output-document="$destination" "$url"
    else
        fail "curl or wget is required to download installers."
    fi
}

download_installers() {
    local installer
    local url
    local temp_manifest
    local temp_source_branch
    local temp_source_revision

    [[ "$SOURCE_BASE" == https://* ]] || fail "Installer source must use HTTPS."

    mkdir -p -- "$CACHE_DIR"
    TEMP_DIR="$(mktemp -d "$CACHE_DIR/.download.XXXXXX")"
    temp_manifest="$TEMP_DIR/installers.sha256"
    temp_source_branch="$TEMP_DIR/source-branch"
    temp_source_revision="$TEMP_DIR/source-revision"
    : > "$temp_manifest"

    for installer in "$@"; do
        url="${SOURCE_BASE%/}/$installer"
        printf 'Downloading %s\n' "$installer"
        if ! download_file "$url" "$TEMP_DIR/$installer"; then
            fail "Could not download $installer from $url"
        fi
        validate_installer "$TEMP_DIR/$installer" || fail "Downloaded installer failed validation: $installer"
        sha256sum "$TEMP_DIR/$installer" | awk -v name="$installer" '{ print $1 "  " name }' >> "$temp_manifest"
    done

    for installer in "$@"; do
        mv -f -- "$TEMP_DIR/$installer" "$CACHE_DIR/$installer"
    done
    printf '%s\n' "$SOURCE_BRANCH" > "$temp_source_branch"
    mv -f -- "$temp_source_branch" "$CACHE_SOURCE_BRANCH_FILE"
    printf '%s\n' "$SOURCE_REVISION" > "$temp_source_revision"
    mv -f -- "$temp_source_revision" "$CACHE_SOURCE_REVISION_FILE"
    mv -f -- "$temp_manifest" "$CACHE_DIR/installers.sha256"
    rmdir -- "$TEMP_DIR"
    TEMP_DIR=""
}

run_cached_installer() {
    local installer="$1"
    local record_progress="${2:-true}"
    local installer_path="$CACHE_DIR/$installer"
    local installer_status=0

    printf '\n========== %s ==========\n' "$installer"
    if bash "$installer_path"; then
        installer_status=0
    else
        installer_status=$?
    fi

    if ((installer_status != 0 && installer_status != 75)); then
        fail "$installer failed. Fix the reported problem and rerun this command; completed stages are retained."
    fi
    if [[ "$record_progress" == true ]]; then
        printf '%s\n' "$installer" > "$STAGE_FILE.tmp"
        mv -f -- "$STAGE_FILE.tmp" "$STAGE_FILE"
    fi
    if ((installer_status == 75)); then
        printf '%s completed but requested a manual session refresh or reboot.\n' "$installer"
        if [[ "$record_progress" == true ]]; then
            printf 'No reboot was performed. Complete the requested action, then rerun install-all.sh to resume.\n' >&2
        else
            printf 'No reboot was performed. Complete the requested action, then rerun the same --only command.\n' >&2
        fi
        exit 75
    fi
    printf 'Completed %s\n' "$installer"
}

while (($#)); do
    case "$1" in
        --only)
            (($# >= 2)) || fail "--only requires an installer filename."
            ONLY_INSTALLER="$2"
            is_known_installer "$ONLY_INSTALLER" || fail "Unknown installer: $ONLY_INSTALLER"
            shift 2
            ;;
        --refresh)
            FORCE_REFRESH=true
            shift
            ;;
        --repair)
            REPAIR=true
            shift
            ;;
        --reset-progress)
            RESET_PROGRESS=true
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            fail "Unknown option: $1"
            ;;
    esac
done

[[ "$EUID" -ne 0 ]] || fail "Run this orchestrator as your regular user, without sudo."
validate_source_branch
configure_source_dir
[[ "$SOURCE_BASE" == https://* ]] || fail "Installer source must use HTTPS."
command -v bash >/dev/null 2>&1 || fail "bash is required."
command -v sha256sum >/dev/null 2>&1 || fail "sha256sum is required."
command -v grep >/dev/null 2>&1 || fail "grep is required."
command -v awk >/dev/null 2>&1 || fail "awk is required."

mkdir -p -- "$STATE_DIR"

if [[ -n "$ONLY_INSTALLER" ]]; then
    [[ "$REPAIR" == false ]] || fail "--repair cannot be combined with --only."
    [[ "$RESET_PROGRESS" == false ]] || fail "--reset-progress cannot be combined with --only."
    if [[ "$FORCE_REFRESH" == true ]] || ! cache_matches_manifest "$ONLY_INSTALLER"; then
        download_installers "$ONLY_INSTALLER"
    fi
    ensure_sudo_session
    run_cached_installer "$ONLY_INSTALLER" false
    exit 0
fi

if [[ "$REPAIR" == true ]]; then
    FORCE_REFRESH=true
    RESET_PROGRESS=true
fi

if [[ "$FORCE_REFRESH" == true ]] || ! cache_matches_manifest "${INSTALLERS[@]}"; then
    download_installers "${INSTALLERS[@]}"
fi

if [[ "$RESET_PROGRESS" == true ]]; then
    rm -f -- "$STAGE_FILE"
fi

start_index=0
if [[ -s "$STAGE_FILE" ]]; then
    completed_stage="$(<"$STAGE_FILE")"
    if ! is_known_installer "$completed_stage"; then
        fail "Progress file contains an unknown stage: $completed_stage. Use --reset-progress to start over."
    fi
    for index in "${!INSTALLERS[@]}"; do
        if [[ "${INSTALLERS[$index]}" == "$completed_stage" ]]; then
            start_index=$((index + 1))
            break
        fi
    done
    printf 'Resuming after %s\n' "$completed_stage"
fi

if ((start_index < ${#INSTALLERS[@]})); then
    ensure_sudo_session
fi

for ((index = start_index; index < ${#INSTALLERS[@]}; index++)); do
    run_cached_installer "${INSTALLERS[$index]}"
done

printf '\nAll Looper Pi installer stages completed. Reboot manually only if an installer requested it.\n'