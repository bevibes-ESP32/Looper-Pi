"""ALSA device discovery and validated JACK/SooperLooper settings."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

DEFAULT_SETTINGS: dict[str, Any] = {
    "alsa_card_id": "",
    "alsa_device": 0,
    "alsa_output_device": 0,
    "sample_rate": 44100,
    "period_frames": 1024,
    "periods": 2,
    "channels": 2,
    "loop_count": 4,
    "mixer_control": "",
    "mixer_value": "",
    "direct_monitor": False,
}

SAMPLE_RATES = (22050, 32000, 44100, 48000, 88200, 96000)
PERIOD_FRAMES = (64, 128, 256, 512, 1024, 2048)
PERIOD_COUNTS = (2, 3)
_CARD_LINE = re.compile(r"^\s*(\d+)\s+\[([^\]]+)\]:\s*(.*)$")
_PCM_LINE = re.compile(
    r"^\s*card\s+(\d+):.*?,\s*device\s+(\d+):\s*(.*)$",
    re.IGNORECASE,
)
_CONTROL_LINE = re.compile(r"^\s*Simple mixer control '((?:[^']|'')+)',\d+\s*$")


class AudioSettingsError(RuntimeError):
    """Raised when an audio operation fails or a setting is unsupported."""


def _run(arguments: list[str], timeout: float = 5.0) -> str:
    try:
        result = subprocess.run(
            arguments,
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise AudioSettingsError(f"Required command not found: {arguments[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise AudioSettingsError(f"Command timed out: {' '.join(arguments)}") from exc
    except subprocess.CalledProcessError as exc:
        details = (exc.stderr or exc.stdout or "").strip()
        message = f"Command failed: {' '.join(arguments)}"
        if details:
            message = f"{message}: {details}"
        raise AudioSettingsError(message) from exc
    return result.stdout


def discover_alsa_devices(
    cards_path: Path = Path("/proc/asound/cards"),
) -> list[dict[str, Any]]:
    try:
        cards_text = cards_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AudioSettingsError(f"Cannot read ALSA cards from {cards_path}: {exc}") from exc

    cards: dict[int, dict[str, Any]] = {}
    for line in cards_text.splitlines():
        match = _CARD_LINE.match(line)
        if match:
            number, card_id, description = match.groups()
            cards[int(number)] = {
                "number": int(number),
                "id": card_id.strip(),
                "name": description.strip(),
                "playback_devices": [],
                "capture_devices": [],
                "devices": [],
            }

    if not cards:
        return []

    for command, direction in (("aplay", "playback_devices"), ("arecord", "capture_devices")):
        listing = _run([command, "-l"])
        for line in listing.splitlines():
            match = _PCM_LINE.match(line)
            if not match:
                continue
            card_number, device_number, description = match.groups()
            card = cards.get(int(card_number))
            if card is not None:
                card[direction].append(
                    {"number": int(device_number), "name": description.strip()}
                )

    for card in cards.values():
        playback = {item["number"] for item in card["playback_devices"]}
        capture = {item["number"] for item in card["capture_devices"]}
        card["devices"] = sorted(playback & capture)

    return list(cards.values())


def _validate_card_id(card_id: str) -> None:
    if not isinstance(card_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", card_id):
        raise AudioSettingsError("ALSA card ID is invalid.")


def list_mixer_controls(card_id: str) -> list[dict[str, Any]]:
    _validate_card_id(card_id)
    controls_text = _run(["amixer", "-c", card_id, "scontrols"])
    controls: list[dict[str, Any]] = []

    for line in controls_text.splitlines():
        match = _CONTROL_LINE.match(line)
        if not match:
            continue
        name = match.group(1).replace("''", "'")
        details = _run(["amixer", "-c", card_id, "sget", name])
        item_line = next(
            (line.strip() for line in details.splitlines() if line.strip().startswith("Items:")),
            "",
        )
        if item_line:
            options = re.findall(r"'((?:[^']|'')*)'", item_line.partition(":")[2])
            current_match = re.search(r"Item\d+:\s*'((?:[^']|'')*)'", details)
            controls.append(
                {
                    "name": name,
                    "kind": "enum",
                    "options": [item.replace("''", "'") for item in options],
                    "value": current_match.group(1).replace("''", "'") if current_match else "",
                }
            )
            continue

        capabilities = next(
            (
                line.partition(":")[2].strip().lower()
                for line in details.splitlines()
                if line.strip().startswith("Capabilities:")
            ),
            "",
        )
        if "cvolume" in capabilities or "pvolume" in capabilities:
            current = re.search(r"\[\s*(\d{1,3})%\]", details)
            controls.append(
                {
                    "name": name,
                    "kind": "volume",
                    "minimum": 0,
                    "maximum": 100,
                    "value": int(current.group(1)) if current else 0,
                }
            )
        elif "cswitch" in capabilities or "pswitch" in capabilities:
            current = re.search(r"\[(on|off)\]", details, re.IGNORECASE)
            controls.append(
                {
                    "name": name,
                    "kind": "switch",
                    "options": ["on", "off"],
                    "value": current.group(1).lower() if current else "off",
                }
            )

    return controls


def validate_settings(settings: dict[str, Any], require_device: bool = True) -> dict[str, Any]:
    if not isinstance(settings, dict):
        raise AudioSettingsError("Audio settings must be a JSON object.")
    unknown_keys = set(settings) - set(DEFAULT_SETTINGS)
    if unknown_keys:
        raise AudioSettingsError(f"Unknown audio setting(s): {', '.join(sorted(unknown_keys))}")

    result = dict(DEFAULT_SETTINGS)
    result.update(settings)
    card_id = result["alsa_card_id"]
    if require_device or card_id:
        _validate_card_id(card_id)

    for key, allowed in (
        ("sample_rate", SAMPLE_RATES),
        ("period_frames", PERIOD_FRAMES),
        ("periods", PERIOD_COUNTS),
        ("channels", (1, 2)),
    ):
        value = result[key]
        if isinstance(value, bool) or not isinstance(value, int) or value not in allowed:
            raise AudioSettingsError(f"Unsupported audio setting: {key}={value!r}")

    device = result["alsa_device"]
    if isinstance(device, bool) or not isinstance(device, int) or not 0 <= device <= 31:
        raise AudioSettingsError("ALSA device number must be between 0 and 31.")

    for key, minimum, maximum in (("loop_count", 1, 16),):
        value = result[key]
        if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
            raise AudioSettingsError(f"{key} must be between {minimum} and {maximum}.")

    for key in ("mixer_control", "mixer_value"):
        value = result[key]
        if not isinstance(value, str) or "\0" in value or len(value) > 128:
            raise AudioSettingsError(f"{key} must be a string of at most 128 characters.")

    output_device = result["alsa_output_device"]
    if (
        isinstance(output_device, bool)
        or not isinstance(output_device, int)
        or not 0 <= output_device <= 31
    ):
        raise AudioSettingsError("ALSA output device number must be between 0 and 31.")

    if not isinstance(result["direct_monitor"], bool):
        raise AudioSettingsError("Direct monitoring must be a boolean.")

    if bool(result["mixer_control"]) != bool(result["mixer_value"]):
        raise AudioSettingsError("Select both an ALSA mixer control and its value.")
    return result


def load_settings(path: Path) -> dict[str, Any]:
    if not path.exists():
        return dict(DEFAULT_SETTINGS)
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AudioSettingsError(f"Cannot load audio settings from {path}: {exc}") from exc
    return validate_settings(settings, require_device=False)


def save_settings(path: Path, settings: dict[str, Any]) -> dict[str, Any]:
    validated = validate_settings(settings, require_device=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f"{path.name}.",
        dir=path.parent,
        text=True,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as settings_file:
            settings_file.write(json.dumps(validated, indent=2, sort_keys=True) + "\n")
        os.chmod(temporary_name, 0o600)
        os.replace(temporary_name, path)
    except OSError as exc:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)
        raise AudioSettingsError(f"Cannot save audio settings to {path}: {exc}") from exc
    return validated


def validate_mixer_setting(card_id: str, control_name: str, value: str) -> None:
    if not isinstance(control_name, str) or not control_name or "\0" in control_name:
        raise AudioSettingsError("ALSA mixer control name is invalid.")
    if not isinstance(value, str) or "\0" in value or len(value) > 128:
        raise AudioSettingsError("ALSA mixer value must be a string of at most 128 characters.")
    controls = list_mixer_controls(card_id)
    control = next((item for item in controls if item["name"] == control_name), None)
    if control is None:
        raise AudioSettingsError(f"ALSA mixer control is not available: {control_name}")

    if control["kind"] == "enum":
        if value not in control["options"]:
            raise AudioSettingsError(f"Unsupported value for ALSA mixer control {control_name}.")
    elif control["kind"] == "volume":
        if not re.fullmatch(r"(?:100|[1-9]?\d)%", value):
            raise AudioSettingsError("ALSA mixer volume must be a percentage from 0% to 100%.")
    elif control["kind"] == "switch":
        if value not in control["options"]:
            raise AudioSettingsError(f"Unsupported value for ALSA mixer control {control_name}.")
    else:
        raise AudioSettingsError(f"Unsupported ALSA mixer control type: {control['kind']}")


def apply_mixer_setting(card_id: str, control_name: str, value: str) -> None:
    validate_mixer_setting(card_id, control_name, value)
    _run(["amixer", "-c", card_id, "sset", control_name, value])


def configure_jack(settings: dict[str, Any]) -> None:
    validated = validate_settings(settings)
    devices = discover_alsa_devices()
    card = next(
        (item for item in devices if item["id"] == validated["alsa_card_id"]),
        None,
    )
    if card is None or validated["alsa_device"] not in card["devices"]:
        raise AudioSettingsError(
            "The selected ALSA device is not currently available for full-duplex JACK."
        )

    if validated["alsa_output_device"] not in {
        item["number"] for item in card["playback_devices"]
    }:
        raise AudioSettingsError(
            "The selected ALSA output device is not currently available."
        )

    capture_device = f"hw:{validated['alsa_card_id']},{validated['alsa_device']}"
    playback_device = (
        f"hw:{validated['alsa_card_id']},{validated['alsa_output_device']}"
    )
    for arguments in (
        ["jack_control", "ds", "alsa"],
        ["jack_control", "dps", "capture", capture_device],
        ["jack_control", "dps", "playback", playback_device],
        ["jack_control", "dps", "duplex", "false"],
        ["jack_control", "dps", "rate", str(validated["sample_rate"])],
        ["jack_control", "dps", "period", str(validated["period_frames"])],
        ["jack_control", "dps", "nperiods", str(validated["periods"])],
    ):
        _run(arguments)
