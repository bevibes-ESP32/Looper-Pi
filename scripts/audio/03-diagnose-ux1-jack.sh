#!/usr/bin/env bash
set -Eeuo pipefail

CARD_ID="PODStudioUX1"
MIXER_CONTROL="PCM Capture Source"
JACK_DEVICE="hw:${CARD_ID},0"
JACK_SAMPLE_RATE="44100"
failures=0

pass() {
    printf 'PASS: %s\n' "$1"
}

fail() {
    printf 'FAIL: %s\n' "$1" >&2
    failures=$((failures + 1))
}

info() {
    printf 'INFO: %s\n' "$1"
}

if [[ $EUID -eq 0 ]]; then
    echo "Run this diagnostic as your regular user, without sudo." >&2
    exit 2
fi

for command_name in amixer aplay arecord awk grep jack_control; do
    if ! command -v "$command_name" >/dev/null 2>&1; then
        echo "Required command not found: $command_name" >&2
        exit 2
    fi
done

if [[ ! -r /proc/asound/cards ]]; then
    echo "ALSA card list is unavailable; is ALSA running?" >&2
    exit 2
fi

card_index="$(
    awk -v id="$CARD_ID" '
        $2 ~ /^\[/ {
            card_id = $2
            sub(/^\[/, "", card_id)
            if (card_id == id) {
                print $1
                exit
            }
        }
    ' /proc/asound/cards
)"

if [[ -z "$card_index" ]]; then
    fail "Line 6 POD Studio UX1 not detected (ALSA ID: $CARD_ID)."
else
    pass "POD Studio UX1 detected as ALSA card $card_index ($CARD_ID)."
fi

playback_devices="$(aplay -l 2>&1)"
capture_devices="$(arecord -l 2>&1)"

if grep -Fq "card ${card_index}:" <<<"$playback_devices"; then
    pass "UX1 playback device is listed:"
    grep -F "card ${card_index}:" <<<"$playback_devices"
else
    fail "UX1 playback device is not listed by aplay."
fi

if grep -Fq "card ${card_index}:" <<<"$capture_devices"; then
    pass "UX1 capture device is listed:"
    grep -F "card ${card_index}:" <<<"$capture_devices"
else
    fail "UX1 capture device is not listed by arecord."
fi

if capture_state="$(amixer -c "$CARD_ID" cget name="$MIXER_CONTROL" 2>&1)"; then
    if grep -Eq 'values=(Line|1)' <<<"$capture_state"; then
        pass "UX1 capture source is set to Line."
    else
        fail "UX1 capture source is not set to Line."
        printf '%s\n' "$capture_state"
    fi
else
    fail "UX1 mixer control '$MIXER_CONTROL' could not be read."
    printf '%s\n' "$capture_state"
fi

if ! jack_drivers="$(jack_control dl 2>&1)"; then
    echo "Cannot query JACK2 drivers:" >&2
    printf '%s\n' "$jack_drivers" >&2
    exit 2
fi

if grep -Fxq alsa <<<"$jack_drivers"; then
    pass "JACK2 ALSA driver is available."
else
    fail "JACK2 ALSA driver is unavailable."
fi

if jack_status="$(jack_control status 2>&1)"; then
    jack_running=true
elif grep -Eiq 'stopped' <<<"$jack_status"; then
    jack_running=false
    info "JACK server is stopped; this diagnostic will not start it."
else
    jack_running=unknown
    fail "Could not determine JACK server status."
    printf '%s\n' "$jack_status"
fi

if ! jack_driver="$(jack_control dg 2>&1 | awk 'END { print }')"; then
    fail "Could not read the selected JACK driver."
else
    if [[ "$jack_driver" == "alsa" ]]; then
        pass "JACK2 is configured to use the ALSA driver."
    else
        fail "JACK2 selected driver is '$jack_driver', expected 'alsa'."
    fi
fi

if ! jack_parameters="$(jack_control dp 2>&1)"; then
    fail "Could not read JACK2 ALSA parameters."
    printf '%s\n' "$jack_parameters"
else
    jack_device_line="$(awk '$1 == "device:" { print; exit }' <<<"$jack_parameters")"
    jack_duplex_line="$(awk '$1 == "duplex:" { print; exit }' <<<"$jack_parameters")"
    jack_rate_line="$(awk '$1 == "rate:" { print; exit }' <<<"$jack_parameters")"

    if [[ "$jack_device_line" == *":${JACK_DEVICE})" ]]; then
        pass "JACK2 device is set to $JACK_DEVICE."
    else
        fail "JACK2 device is not set to $JACK_DEVICE."
        printf '%s\n' "$jack_device_line"
    fi

    if [[ "$jack_duplex_line" == *":True:True)" ]]; then
        pass "JACK2 duplex capture/playback is enabled."
    else
        fail "JACK2 duplex capture/playback is not enabled."
        printf '%s\n' "$jack_duplex_line"
    fi

    if [[ "$jack_rate_line" == *":${JACK_SAMPLE_RATE})"* ]]; then
        pass "JACK2 sample rate is set to ${JACK_SAMPLE_RATE} Hz."
    else
        fail "JACK2 sample rate is not set to ${JACK_SAMPLE_RATE} Hz."
        printf '%s\n' "$jack_rate_line"
    fi
fi

if [[ "$jack_running" == true ]]; then
    if command -v jack_lsp >/dev/null 2>&1; then
        if jack_ports="$(jack_lsp -c 2>&1)"; then
            pass "JACK ports and current connections:"
            printf '%s\n' "$jack_ports"
        else
            fail "Could not query JACK ports and connections."
            printf '%s\n' "$jack_ports"
        fi
    else
        fail "JACK is running, but jack_lsp is unavailable."
    fi
fi

if (( failures > 0 )); then
    printf 'Diagnostic finished with %s failure(s).\n' "$failures" >&2
    exit 1
fi

echo "Configuration checks passed."
echo "This diagnostic does not capture or play audio, measure signal levels, or count xruns."
