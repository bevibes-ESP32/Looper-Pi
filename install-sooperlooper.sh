#!/usr/bin/env bash
set -Eeuo pipefail

SOURCE_REPOSITORY="https://github.com/essej/sooperlooper.git"
SOURCE_TAG="v1.7.9"
SOURCE_COMMIT="92515b21cba27b7db29b06d3afc8396c43a031d4"
BUILD_ROOT="${HOME:-}/.cache/looper-pi-sooperlooper"
BUILD_DIR=""
AUTO_CONFIRM=false
BUILD_PACKAGES=(
    autoconf
    autoconf-archive
    automake
    autopoint
    build-essential
    gettext
    jackd2
    libasound2-dev
    libfftw3-dev
    libjack-jackd2-dev
    liblo-dev
    libncurses-dev
    librubberband-dev
    libsamplerate0-dev
    libsigc++-2.0-dev
    libsndfile1-dev
    libtool
    libtool-bin
    libxml2-dev
)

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
        y|Y|yes|YES) return 0 ;;
        *) return 1 ;;
    esac
}

cleanup() {
    local status=$?
    if [[ -n "$BUILD_DIR" && -d "$BUILD_DIR" ]]; then
        if [[ $status -eq 0 ]]; then
            rm -rf -- "$BUILD_DIR"
        else
            printf 'Build files retained for diagnosis: %s\n' "$BUILD_DIR" >&2
        fi
    fi
}
trap cleanup EXIT

while (($#)); do
    case "$1" in
        --yes)
            AUTO_CONFIRM=true
            ;;
        -h|--help)
            echo "Usage: bash install-sooperlooper.sh [--yes]"
            exit 0
            ;;
        *)
            fail "Unknown option: $1"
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
    fail "Run this installer from an interactive Raspberry Pi terminal."
fi

for command_name in bash git grep make mkdir mktemp pkg-config python3 rm sudo; do
    if ! command -v "$command_name" >/dev/null 2>&1; then
        fail "Required command not found: $command_name"
    fi
done

if ! confirm "Build and install headless SooperLooper v1.7.9 and its development dependencies? JACK settings and services will not be changed."; then
    echo "Cancelled; no packages or files were changed."
    exit 0
fi

sudo -v
sudo apt-get update
if ! package_plan="$(
    sudo env DEBIAN_FRONTEND=noninteractive apt-get --simulate install -y \
        "${BUILD_PACKAGES[@]}" 2>&1
)"; then
    printf '%s\n' "$package_plan" >&2
    fail "Could not safely simulate the SooperLooper build dependencies."
fi

if grep -Eq '^(Remv (jackd2|libjack-jackd2-0|libjack-jackd2-dev)|Inst (jackd1|libjack0|libjack-dev))([[:space:]]|$)' \
    <<<"$package_plan"; then
    printf '%s\n' "$package_plan" >&2
    fail "APT would replace JACK2 with JACK1. No build dependencies were installed."
fi

sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y \
    "${BUILD_PACKAGES[@]}"

if [[ -x /usr/local/bin/sooperlooper ]]; then
    if version_output="$(/usr/local/bin/sooperlooper -V 2>&1)"; then
        if grep -Fxq "SooperLooper 1.7.9" <<<"$version_output"; then
            echo "SooperLooper 1.7.9 is already installed; skipping the source build."
            exit 0
        fi
        printf 'Replacing existing SooperLooper binary with pinned v1.7.9.\n' >&2
    else
        printf 'Existing SooperLooper binary failed its version check; rebuilding v1.7.9.\n' >&2
        printf '%s\n' "$version_output" >&2
    fi
fi

mkdir -p "$BUILD_ROOT"
BUILD_DIR="$(mktemp -d "$BUILD_ROOT/build.XXXXXX")"
git clone --quiet --depth 1 --branch "$SOURCE_TAG" \
    "$SOURCE_REPOSITORY" "$BUILD_DIR/source"

actual_commit="$(git -C "$BUILD_DIR/source" rev-parse HEAD)"
if [[ "$actual_commit" != "$SOURCE_COMMIT" ]]; then
    fail "Unexpected SooperLooper source commit: $actual_commit"
fi

python3 - \
    "$BUILD_DIR/source/src/control_osc.hpp" \
    "$BUILD_DIR/source/src/control_osc.cpp" \
    "$BUILD_DIR/source/src/slconsole.cpp" <<'PY'
from pathlib import Path
import sys

old = b"void *data, void *user_data"
new = b"lo_message data, void *user_data"

for filename in sys.argv[1:]:
    path = Path(filename)
    source = path.read_bytes()
    replacements = source.count(old)
    if replacements == 0:
        raise SystemExit(f"Expected liblo callback signatures not found in {path}")
    path.write_bytes(source.replace(old, new))
    print(f"Updated {replacements} liblo callback signatures in {path.name}")
PY

cd "$BUILD_DIR/source"
bash ./autogen.sh
./configure --prefix=/usr/local --without-gui
make -j1
sudo make install
sudo ldconfig

if [[ ! -x /usr/local/bin/sooperlooper ]]; then
    fail "Expected executable not found: /usr/local/bin/sooperlooper"
fi
/usr/local/bin/sooperlooper -V
echo "SooperLooper installed. JACK was not started or reconfigured."
