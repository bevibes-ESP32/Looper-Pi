#!/usr/bin/env bash
set -Eeuo pipefail

readonly SOURCE_BASE="https://deb.debian.org/debian/pool/main/s/sooperlooper"
readonly SOURCE_BRANCH="${LOOPER_PI_SOURCE_BRANCH:-transport-baseline}"
readonly RUNTIME_SOURCE_BASE="https://raw.githubusercontent.com/bevibes-ESP32/Looper-Pi/${SOURCE_BRANCH}"
readonly SOOPERLOOPER_VERSION="1.7.8~dfsg0-2"
readonly SOURCE_VERSION="1.7.8~dfsg0"
readonly ORIG_SHA256="939697795b9c635d63700ef9631f7028f2a00d7b5d1a791162d6c03b1b8bb15e"
readonly DEBIAN_SHA256="0a4b74f62b8e98bb138c17fbe877aec1931fba695381bd3d9bcac29c65538471"
BUILD_DIR=""
RUNTIME_DIR=""

cleanup() {
    if [[ -n "$BUILD_DIR" && -d "$BUILD_DIR" ]]; then
        rm -rf -- "$BUILD_DIR"
    fi
    if [[ -n "$RUNTIME_DIR" && -d "$RUNTIME_DIR" ]]; then
        rm -rf -- "$RUNTIME_DIR"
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
    local url="$1"
    local destination="$2"
    if command -v curl >/dev/null 2>&1; then
        curl --fail --location --silent --show-error --connect-timeout 15 \
            --max-time 180 --retry 2 --output "$destination" "$url"
    elif command -v wget >/dev/null 2>&1; then
        wget --https-only --quiet --tries=3 --timeout=180 \
            --output-document="$destination" "$url"
    else
        fail "curl or wget is required to download the pinned Debian source package."
    fi
}

patch_liblo_callback_types() {
    local source_dir="$1"
    local file
    local files=(
        "$source_dir/src/control_osc.cpp"
        "$source_dir/src/control_osc.hpp"
        "$source_dir/src/slconsole.cpp"
        "$source_dir/src/gui/loop_control.cpp"
        "$source_dir/src/gui/loop_control.hpp"
    )

    if ! pkg-config --atleast-version=0.32 liblo; then
        printf 'liblo is older than 0.32; keeping the Debian source callback signatures.\n'
        return
    fi

    for file in "${files[@]}"; do
        [[ -s "$file" ]] || fail "Expected SooperLooper OSC source file is missing: $file"
        grep -Fq 'void *data' "$file" ||
            fail "SooperLooper OSC source layout changed; refusing an unverified liblo compatibility edit."
    done
    sed -i 's/void \*data/lo_message data/g' "${files[@]}"
    for file in "${files[@]}"; do
        if grep -Fq 'void *data' "$file"; then
            fail "Could not update the SooperLooper callback signatures for liblo 0.32."
        fi
    done
    printf 'Adjusted SooperLooper OSC callback signatures for liblo 0.32 or newer.\n'
}

install_from_source() {
    local source_archive="$BUILD_DIR/sooperlooper_${SOURCE_VERSION}.orig.tar.xz"
    local debian_archive="$BUILD_DIR/sooperlooper_${SOOPERLOOPER_VERSION}.debian.tar.xz"
    local source_dir="$BUILD_DIR/sooperlooper-$SOURCE_VERSION"
    local package_file="$BUILD_DIR/sooperlooper_${SOOPERLOOPER_VERSION}_$(dpkg --print-architecture).deb"
    local build_packages=(
        autoconf-archive
        automake
        build-essential
        debhelper
        dpkg-dev
        fakeroot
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
        libwxgtk3.2-dev
        libxml2-dev
        pkg-config
    )

    printf 'SooperLooper is not available as an installable package; preparing a single-job Debian source build.\n'
    as_root apt-get update
    as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y "${build_packages[@]}"
    mkdir -p -- "$source_dir"
    download "$SOURCE_BASE/sooperlooper_${SOURCE_VERSION}.orig.tar.xz" "$source_archive"
    download "$SOURCE_BASE/sooperlooper_${SOOPERLOOPER_VERSION}.debian.tar.xz" "$debian_archive"
    printf '%s  %s\n' "$ORIG_SHA256" "$source_archive" "$DEBIAN_SHA256" "$debian_archive" |
        sha256sum --check --status ||
        fail "Downloaded SooperLooper source did not match the pinned Debian SHA-256 checksums."

    tar -xf "$source_archive" --strip-components=1 -C "$source_dir"
    tar -xf "$debian_archive" -C "$source_dir"
    patch_liblo_callback_types "$source_dir"
    (
        cd "$source_dir"
        DEB_BUILD_OPTIONS="parallel=1" dpkg-buildpackage -us -uc -b -j1
    )
    [[ -s "$package_file" ]] || fail "SooperLooper source build completed without producing $package_file."
    printf 'Installing locally built package %s\n' "$package_file"
    as_root apt-get install -y "$package_file"
}

install_service_runtime() {
    local user="$1"
    local user_home="$2"
    local app_dir="$user_home/.local/share/looper-pi/audio"
    local unit_dir="$user_home/.config/systemd/user"
    local file
    local files=(
        "sooperlooper_service_guard.py"
        "sooperlooper_client.py"
        "looper_controller.py"
    )

    [[ -s "$app_dir/audio_settings.py" ]] ||
        fail "Run install-audio.sh before installing the SooperLooper service."
    [[ -s "$app_dir/transport_client.py" &&
       -s "$app_dir/transport_protocol.py" ]] ||
        fail "Run install-transport.sh before installing the SooperLooper service."

    RUNTIME_DIR="$(mktemp -d "${TMPDIR:-/tmp}/looper-pi-sooperlooper-runtime.XXXXXX")"
    for file in "${files[@]}"; do
        download "${RUNTIME_SOURCE_BASE}/audio/${file}" "$RUNTIME_DIR/$file"
        [[ -s "$RUNTIME_DIR/$file" ]] ||
            fail "Downloaded $file is empty."
    done
    download \
        "${RUNTIME_SOURCE_BASE}/systemd/looper-pi-sooperlooper.service" \
        "$RUNTIME_DIR/looper-pi-sooperlooper.service"
    [[ -s "$RUNTIME_DIR/looper-pi-sooperlooper.service" ]] ||
        fail "Downloaded SooperLooper service unit is empty."
    python3 -m py_compile \
        "$RUNTIME_DIR/sooperlooper_service_guard.py" \
        "$RUNTIME_DIR/sooperlooper_client.py" \
        "$RUNTIME_DIR/looper_controller.py" ||
        fail "Downloaded SooperLooper runtime did not pass syntax validation."

    install -d -m 0755 "$app_dir" "$unit_dir"
    install -m 0644 \
        "$RUNTIME_DIR/sooperlooper_service_guard.py" \
        "$app_dir/sooperlooper_service_guard.py"
    install -m 0644 \
        "$RUNTIME_DIR/sooperlooper_client.py" \
        "$app_dir/sooperlooper_client.py"
    install -m 0644 \
        "$RUNTIME_DIR/looper_controller.py" \
        "$app_dir/looper_controller.py"
    install -m 0644 \
        "$RUNTIME_DIR/looper-pi-sooperlooper.service" \
        "$unit_dir/looper-pi-sooperlooper.service"
    systemctl --user daemon-reload
    systemctl --user enable looper-pi-sooperlooper.service
    if systemctl --user is-active --quiet looper-pi-audio.service; then
        systemctl --user restart looper-pi-sooperlooper.service
    fi
    printf 'Installed and enabled the SooperLooper backend service for %s.\n' "$user"
}

main() {
    local candidate
    local user

    [[ "$EUID" -ne 0 ]] || fail "Run this installer as the regular Raspberry Pi user, without sudo."
    command -v apt-get >/dev/null 2>&1 || fail "apt-get is required."
    command -v dpkg-query >/dev/null 2>&1 || fail "dpkg-query is required."
    command -v sudo >/dev/null 2>&1 || fail "sudo is required to install SooperLooper."
    validate_source_branch

    if command -v sooperlooper >/dev/null 2>&1; then
        printf 'SooperLooper is already available at %s.\n' "$(command -v sooperlooper)"
    else
        as_root apt-get update
        candidate="$(apt-cache policy sooperlooper 2>/dev/null | awk '/Candidate:/ { print $2; exit }')"
        if [[ -n "$candidate" && "$candidate" != "(none)" ]]; then
            printf 'Installing SooperLooper package candidate %s.\n' "$candidate"
            as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y sooperlooper
        else
            BUILD_DIR="$(mktemp -d "${TMPDIR:-/tmp}/looper-pi-sooperlooper.XXXXXX")"
            install_from_source
        fi
    fi

    command -v sooperlooper >/dev/null 2>&1 ||
        fail "SooperLooper installation finished, but its executable is not available."
    printf 'SooperLooper is available at %s.\n' "$(command -v sooperlooper)"
    user="$(id -un)"
    install_service_runtime "$user" "$HOME"
}

main "$@"