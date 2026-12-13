#!/usr/bin/env bash
set -Eeuo pipefail

CARD_ID="PODStudioUX1"
MIXER_CONTROL="PCM Capture Source"
JACK_DEVICE="hw:${CARD_ID},0"
JACK_SAMPLE_RATE="44100"

if [[ $EUID -eq 0 ]]; then
    echo "Run this script as your regular user, without sudo." >&2
    echo "It will request sudo only to save the ALSA state." >&2
    exit 1
fi

for command_name in amixer awk grep jack_control sudo; do
    if ! command -v "$command_name" >/dev/null 2>&1; then
        echo "Required command not found: $command_name" >&2
        exit 1
    fi
done

if [[ ! -r /proc/asound/cards ]]; then
    echo "ALSA card list is unavailable; is ALSA running?" >&2
    exit 1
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
    echo "Line 6 POD Studio UX1 not found (ALSA ID: $CARD_ID)." >&2
    exit 1
fi

if ! amixer -c "$CARD_ID" sget "$MIXER_CONTROL" >/dev/null 2>&1; then
    echo "The UX1 mixer control '$MIXER_CONTROL' is unavailable." >&2
    exit 1
fi

if ! jack_control dl 2>/dev/null | grep -Fxq alsa; then
    echo "JACK2's ALSA driver is unavailable." >&2
    exit 1
fi

if jack_control status >/dev/null 2>&1; then
    echo "JACK is running. Stop it before changing its device configuration." >&2
    exit 1
fi

echo "Sudo may prompt for your Raspberry Pi password to save the ALSA setting."
sudo -v

jack_control ds alsa
jack_control dps device "$JACK_DEVICE"
jack_control dps duplex true
jack_control dps rate "$JACK_SAMPLE_RATE"

amixer -c "$CARD_ID" cset name="$MIXER_CONTROL" Line
sudo alsactl store "$card_index"

jack_driver="$(jack_control dg | awk 'END { print }')"
jack_parameters="$(jack_control dp)"
jack_device_line="$(awk '$1 == "device:" { print; exit }' <<<"$jack_parameters")"
jack_duplex_line="$(awk '$1 == "duplex:" { print; exit }' <<<"$jack_parameters")"
jack_rate_line="$(awk '$1 == "rate:" { print; exit }' <<<"$jack_parameters")"
capture_state="$(amixer -c "$CARD_ID" cget name="$MIXER_CONTROL")"

if [[ "$jack_driver" != "alsa" || "$jack_device_line" != *":${JACK_DEVICE})" || "$jack_duplex_line" != *":True:True)" || "$jack_rate_line" != *":${JACK_SAMPLE_RATE})"* ]]; then
    echo "JACK settings did not verify as expected." >&2
    printf '%s\n' "$jack_parameters" >&2
    exit 1
fi

if ! grep -Eq 'values=(Line|1)' <<<"$capture_state"; then
    echo "UX1 capture source did not verify as Line." >&2
    printf '%s\n' "$capture_state" >&2
    exit 1
fi

echo "UX1 capture source: Line (saved with alsactl)."
echo "JACK2: ALSA driver, $JACK_DEVICE, duplex capture/playback, ${JACK_SAMPLE_RATE} Hz."
echo "JACK server was not started."
