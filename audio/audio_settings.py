"""Audio-device discovery and validated JACK configuration."""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

DEVICE_LINE = re.compile(
    r"^card\s+(\d+):\s+([A-Za-z0-9_-]+)\s+\[(.*?)\],\s*"
    r"device\s+(\d+):\s+(.*?)\s+\[(.*?)\]\s*$"
)
CONTROL_LINE = re.compile(r"^Simple mixer control '(.+)',\d+$")
ALSA_DEVICE = re.compile(r"^(?:hw|plughw):CARD=([A-Za-z0-9_-]+),DEV=(\d+)$")
SUPPORTED_SAMPLE_RATES = frozenset((44100, 48000))
SUPPORTED_BUFFER_SIZES = frozenset((16, 32, 64, 128, 256, 512, 1024, 2048))
SUPPORTED_PERIOD_COUNTS = frozenset((2, 3))


class AudioSettingsError(RuntimeError):
    """Raised when audio configuration is invalid or cannot be persisted."""


def parse_udev_properties(output: str) -> dict[str, str]:
    properties = {}
    for line in output.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            properties[key] = value
    return properties


def friendly_alsa_label(
    device: dict[str, Any], properties: dict[str, str] | None = None
) -> str:
    metadata = properties or {}
    model = (
        metadata.get("ID_MODEL_FROM_DATABASE")
        or metadata.get("ID_MODEL")
        or ""
    ).replace("_", " ").strip()
    vendor = (
        metadata.get("ID_VENDOR_FROM_DATABASE")
        or metadata.get("ID_VENDOR")
        or ""
    ).replace("_", " ").strip()
    alsa_name = str(
        device.get("device_description")
        or device.get("device_name")
        or device.get("card_name")
        or device.get("card_id")
        or "Audio device"
    ).replace("_", " ").strip()

    labels = [model] if model else []
    if alsa_name and alsa_name.casefold() not in {label.casefold() for label in labels}:
        labels.append(alsa_name)
    if vendor and all(vendor.casefold() not in label.casefold() for label in labels):
        labels.insert(0, vendor)
    return " — ".join(labels)


def parse_alsa_devices(output: str) -> list[dict[str, Any]]:
    devices = []
    for line in output.splitlines():
        match = DEVICE_LINE.match(line.strip())
        if not match:
            continue
        card_number, card_id, card_name, device_number, device_name, device_description = (
            match.groups()
        )
        alsa_name = f"hw:CARD={card_id},DEV={device_number}"
        device = {
            "alsa_name": alsa_name,
            "card_id": card_id,
            "card_name": card_name,
            "card_number": int(card_number),
            "device_name": device_name,
            "device_description": device_description,
            "device_number": int(device_number),
            "label": "",
        }
        device["label"] = friendly_alsa_label(device)
        devices.append(device)
    return devices


def parse_simple_controls(output: str) -> list[str]:
    controls = []
    for line in output.splitlines():
        match = CONTROL_LINE.match(line.strip())
        if match:
            name = match.group(1)
            if name not in controls:
                controls.append(name)
    return controls


def alsa_card_id(device_name: str) -> str:
    match = ALSA_DEVICE.fullmatch(device_name)
    if not match:
        raise AudioSettingsError(f"Unsupported ALSA device name: {device_name!r}")
    return match.group(1)


def validate_saved_settings(settings: dict[str, Any]) -> dict[str, Any]:
    required = {
        "capture_device",
        "playback_device",
        "input_channels",
        "output_channels",
        "sample_rate",
        "buffer_size",
        "periods",
        "input_mixer_control",
        "input_level",
        "output_mixer_control",
        "output_level",
        "software_monitor",
        "hardware_monitor_control",
        "hardware_monitor_side",
        "hardware_monitor_enabled",
    }
    if not isinstance(settings, dict) or not required.issubset(settings):
        raise AudioSettingsError("Saved audio settings are missing required fields.")
    if not ALSA_DEVICE.fullmatch(str(settings["capture_device"])) or not ALSA_DEVICE.fullmatch(
        str(settings["playback_device"])
    ):
        raise AudioSettingsError("Saved capture or playback device is not a valid ALSA hardware device.")

    integer_ranges = {
        "input_channels": frozenset((1, 2)),
        "output_channels": frozenset((1, 2)),
        "sample_rate": SUPPORTED_SAMPLE_RATES,
        "buffer_size": SUPPORTED_BUFFER_SIZES,
        "periods": SUPPORTED_PERIOD_COUNTS,
        "input_level": frozenset(range(101)),
        "output_level": frozenset(range(101)),
    }
    for field, allowed in integer_ranges.items():
        value = settings[field]
        if isinstance(value, bool) or not isinstance(value, int) or value not in allowed:
            raise AudioSettingsError(f"Saved {field} is outside the supported range.")

    for field in ("input_mixer_control", "output_mixer_control", "hardware_monitor_control"):
        value = settings[field]
        if value is not None and (not isinstance(value, str) or len(value) > 128 or "\x00" in value):
            raise AudioSettingsError(f"Saved {field} is invalid.")
    if settings["hardware_monitor_side"] not in ("capture", "playback"):
        raise AudioSettingsError("Saved hardware monitor device side is invalid.")
    for field in ("software_monitor", "hardware_monitor_enabled"):
        if not isinstance(settings[field], bool):
            raise AudioSettingsError(f"Saved {field} must be a boolean.")
    if settings["hardware_monitor_enabled"] and not settings["hardware_monitor_control"]:
        raise AudioSettingsError("Hardware monitoring is enabled without an ALSA mixer switch.")
    return settings


def build_jack_command(settings: dict[str, Any], jackd: str = "/usr/bin/jackd") -> list[str]:
    validate_saved_settings(settings)
    capture = settings["capture_device"]
    playback = settings["playback_device"]
    if not ALSA_DEVICE.fullmatch(capture) or not ALSA_DEVICE.fullmatch(playback):
        raise AudioSettingsError("Capture and playback must be discovered ALSA hardware devices.")

    return [
        jackd,
        "-R",
        "-d",
        "alsa",
        "-C",
        capture,
        "-P",
        playback,
        "-r",
        str(settings["sample_rate"]),
        "-p",
        str(settings["buffer_size"]),
        "-n",
        str(settings["periods"]),
        "-i",
        str(settings["input_channels"]),
        "-o",
        str(settings["output_channels"]),
    ]


def settings_path() -> Path:
    return Path.home() / ".config" / "looper-pi" / "audio.json"


def save_settings(settings: dict[str, Any], path: Path | None = None) -> Path:
    destination = path or settings_path()
    try:
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        handle, temporary_name = tempfile.mkstemp(
            prefix=".audio.", suffix=".json", dir=str(destination.parent)
        )
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as output:
                json.dump(settings, output, indent=2, sort_keys=True)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            os.chmod(temporary_name, 0o600)
            os.replace(temporary_name, destination)
        except Exception:
            if os.path.exists(temporary_name):
                os.unlink(temporary_name)
            raise
    except OSError as exc:
        raise AudioSettingsError(f"Could not save audio settings to {destination}: {exc}") from exc
    return destination


def load_settings(path: Path | None = None) -> dict[str, Any]:
    source = path or settings_path()
    try:
        with source.open("r", encoding="utf-8") as audio_file:
            settings = json.load(audio_file)
    except FileNotFoundError as exc:
        raise AudioSettingsError(
            "Audio is not configured yet. Open the Looper Pi web page and save audio settings."
        ) from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise AudioSettingsError(f"Could not read audio settings from {source}: {exc}") from exc
    if not isinstance(settings, dict):
        raise AudioSettingsError("Saved audio settings must be a JSON object.")
    return validate_saved_settings(settings)
