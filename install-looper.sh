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

download_runtime_file() {
    local remote_path="$1"
    local destination="$2"
    local url="${RUNTIME_SOURCE_BASE%/}/${remote_path#/}"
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
        fail "curl or wget is required to download the SooperLooper service runtime."
    fi
}

install_looper_runtime() {
    local user="$1"
    local user_group
    local user_home
    local app_dir
    local unit_dir

    user_group="$(id -gn "$user")"
    user_home="$(getent passwd "$user" | cut -d: -f6)"
    [[ -n "$user_home" && -n "$user_group" ]] ||
        fail "Could not resolve the installing user's home directory or primary group."
    app_dir="$user_home/.local/share/looper-pi/audio"
    unit_dir="$user_home/.config/systemd/user"
    [[ -s "$unit_dir/looper-pi-audio.service" ]] ||
        fail "Run install-audio.sh before installing the SooperLooper service."

    RUNTIME_DIR="$(mktemp -d "${TMPDIR:-/tmp}/looper-pi-looper.XXXXXX")"
    download_runtime_file "audio/run_sooperlooper.py" "$RUNTIME_DIR/run_sooperlooper.py"
    download_runtime_file "audio/sooperlooper_control.py" \
        "$RUNTIME_DIR/sooperlooper_control.py"
    download_runtime_file "systemd/looper-pi-sooperlooper.service" \
        "$RUNTIME_DIR/looper-pi-sooperlooper.service"
    [[ -s "$RUNTIME_DIR/run_sooperlooper.py" &&
        -s "$RUNTIME_DIR/sooperlooper_control.py" &&
        -s "$RUNTIME_DIR/looper-pi-sooperlooper.service" ]] ||
        fail "One or more downloaded SooperLooper runtime files are empty."
    python3 -m py_compile \
        "$RUNTIME_DIR/run_sooperlooper.py" "$RUNTIME_DIR/sooperlooper_control.py" ||
        fail "The downloaded SooperLooper runtime did not pass syntax validation."

    as_root install -d -o "$user" -g "$user_group" -m 0755 "$app_dir" "$unit_dir"
    as_root install -o "$user" -g "$user_group" -m 0644 \
        "$RUNTIME_DIR/run_sooperlooper.py" "$app_dir/run_sooperlooper.py"
    as_root install -o "$user" -g "$user_group" -m 0644 \
        "$RUNTIME_DIR/sooperlooper_control.py" "$app_dir/sooperlooper_control.py"
    as_root install -o "$user" -g "$user_group" -m 0644 \
        "$RUNTIME_DIR/looper-pi-sooperlooper.service" \
        "$unit_dir/looper-pi-sooperlooper.service"
    systemctl --user daemon-reload
    systemctl --user enable looper-pi-sooperlooper.service
    if systemctl --user is-active --quiet looper-pi-audio.service; then
        if ! systemctl --user start looper-pi-sooperlooper.service; then
            systemctl --user --no-pager --full status looper-pi-sooperlooper.service >&2 || true
            journalctl --user -u looper-pi-sooperlooper.service --no-pager -n 30 >&2 || true
            fail "Could not start the SooperLooper service."
        fi
        if ! systemctl --user is-active --quiet looper-pi-sooperlooper.service; then
            systemctl --user --no-pager --full status looper-pi-sooperlooper.service >&2 || true
            journalctl --user -u looper-pi-sooperlooper.service --no-pager -n 30 >&2 || true
            fail "The SooperLooper service did not become active."
        fi
        printf 'Started the four-loop SooperLooper service without restarting JACK.\n'
    else
        printf 'Enabled SooperLooper; it will start when the JACK audio service starts.\n'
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

main() {
    local candidate
    local user

    [[ "$EUID" -ne 0 ]] || fail "Run this installer as the regular Raspberry Pi user, without sudo."
    command -v apt-get >/dev/null 2>&1 || fail "apt-get is required."
    command -v dpkg-query >/dev/null 2>&1 || fail "dpkg-query is required."
    command -v sudo >/dev/null 2>&1 || fail "sudo is required to install SooperLooper."
    command -v systemctl >/dev/null 2>&1 || fail "systemctl is required."
    command -v getent >/dev/null 2>&1 || fail "getent is required to resolve the operator account."
    validate_source_branch

    user="$(id -un)"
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
    install_looper_runtime "$user"
    printf 'SooperLooper is available at %s.\n' "$(command -v sooperlooper)"
    printf 'Four stereo loops are routed to JACK; no transport synchronization is configured.\n'
}

main "$@"