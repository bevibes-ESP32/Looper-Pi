"""Audio-device discovery and validated JACK configuration."""

from __future__ import annotations

import ctypes
import ctypes.util
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

DEVICE_LINE = re.compile(
    r"^card\s+(\d+):\s+([A-Za-z0-9_-]+)\s+\[(.*?)\],\s*"
    r"device\s+(\d+):\s+(.*?)\s+\[(.*?)\]\s*$"
)
ALSA_DEVICE = re.compile(r"^(?:hw|plughw):CARD=([A-Za-z0-9_-]+),DEV=(\d+)$")
SUPPORTED_SAMPLE_RATE_CANDIDATES = (
    8000,
    11025,
    16000,
    22050,
    32000,
    44100,
    48000,
    64000,
    88200,
    96000,
    128000,
    176400,
    192000,
    256000,
    352800,
    384000,
)
SUPPORTED_SAMPLE_RATES = frozenset(SUPPORTED_SAMPLE_RATE_CANDIDATES)
SUPPORTED_BUFFER_SIZES = frozenset((64, 128, 256, 512, 1024, 2048))
SUPPORTED_PERIOD_COUNTS = frozenset((2, 3))
REQUIRED_JACK_STEREO_PORTS = frozenset(
    ("system:capture_1", "system:capture_2", "system:playback_1", "system:playback_2")
)


class AudioSettingsError(RuntimeError):
    """Raised when audio configuration is invalid or cannot be persisted."""


def parse_capture_source_controls(output: str) -> list[dict[str, Any]]:
    source_controls = []
    for block in re.split(r"(?m)(?=^numid=\d+,)", output):
        header = re.search(r"(?m)^numid=(\d+),.*?name='([^']+)'", block)
        if not header:
            continue
        control = header.group(2)
        if not re.search(r"\b(?:capture|input) source\b", control, re.IGNORECASE):
            continue
        if "type=ENUMERATED" not in block:
            continue

        items = [
            {"index": int(index), "label": label}
            for index, label in re.findall(r"(?m)^\s*;\s*Item #(\d+) '([^']*)'", block)
        ]
        if not items:
            continue
        current = re.search(r"(?m)^\s*:\s*values=(\d+)", block)
        source_controls.append(
            {
                "numid": int(header.group(1)),
                "control": control,
                "items": items,
                "current": int(current.group(1)) if current else None,
            }
        )
    return source_controls


def parse_monitor_playback_volume(output: str) -> dict[str, int] | None:
    for block in re.split(r"(?m)(?=^numid=\d+,)", output):
        header = re.search(r"(?m)^numid=(\d+),.*?name='([^']+)'", block)
        if not header or header.group(2) != "Monitor Playback Volume":
            continue
        details = re.search(
            r"\btype=INTEGER,access=([^,;]+),values=(\d+),min=(-?\d+),max=(-?\d+)",
            block,
        )
        current = re.search(r"(?m)^\s*:\s*values=(-?\d+)\s*$", block)
        if (
            not details
            or not details.group(1).startswith("rw")
            or details.group(2) != "1"
            or not current
        ):
            raise AudioSettingsError(
                "ALSA Monitor Playback Volume is not a writable scalar integer control."
            )
        control = {
            "numid": int(header.group(1)),
            "value": int(current.group(1)),
            "min": int(details.group(3)),
            "max": int(details.group(4)),
        }
        if (
            control["min"] > control["max"]
            or control["value"] < control["min"]
            or control["value"] > control["max"]
        ):
            raise AudioSettingsError("ALSA Monitor Playback Volume reported an invalid range.")
        return control
    return None


def get_monitor_playback_volume(card_id: str) -> dict[str, int] | None:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", card_id):
        raise AudioSettingsError(f"Unsupported ALSA card ID: {card_id!r}")
    try:
        contents = subprocess.run(
            ["amixer", "-c", card_id, "contents"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AudioSettingsError(
            f"Could not inspect ALSA hardware monitoring control: {exc}"
        ) from exc
    if contents.returncode != 0:
        detail = contents.stderr.strip() or contents.stdout.strip() or contents.returncode
        raise AudioSettingsError(
            f"Could not inspect ALSA hardware monitoring control: {detail}"
        )
    return parse_monitor_playback_volume(contents.stdout)


def set_monitor_playback_volume(card_id: str, numid: int, value: int) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", card_id):
        raise AudioSettingsError(f"Unsupported ALSA card ID: {card_id!r}")
    if isinstance(numid, bool) or not isinstance(numid, int) or numid < 1:
        raise AudioSettingsError("Invalid ALSA hardware monitoring control number.")
    if isinstance(value, bool) or not isinstance(value, int):
        raise AudioSettingsError("Invalid ALSA hardware monitoring volume.")
    try:
        result = subprocess.run(
            ["amixer", "-c", card_id, "cset", f"numid={numid}", str(value)],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AudioSettingsError(f"Could not set ALSA hardware monitoring volume: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or result.returncode
        raise AudioSettingsError(f"Could not set ALSA hardware monitoring volume: {detail}")


def get_capture_source(card_id: str, control: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", card_id):
        raise AudioSettingsError(f"Unsupported ALSA card ID: {card_id!r}")
    if not isinstance(control, str) or not control or "\x00" in control:
        raise AudioSettingsError("Invalid ALSA capture source control.")
    try:
        contents = subprocess.run(
            ["amixer", "-c", card_id, "contents"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AudioSettingsError(f"Could not inspect ALSA capture sources: {exc}") from exc
    if contents.returncode != 0:
        detail = contents.stderr.strip() or contents.stdout.strip() or contents.returncode
        raise AudioSettingsError(f"Could not inspect ALSA capture sources: {detail}")

    match = next(
        (
            item
            for item in parse_capture_source_controls(contents.stdout)
            if item["control"] == control
        ),
        None,
    )
    if match is None:
        raise AudioSettingsError(f"ALSA capture source control is unavailable: {control}")
    selected = next(
        (item for item in match["items"] if item["index"] == match["current"]),
        None,
    )
    if selected is None:
        raise AudioSettingsError(
            f"Current ALSA capture source is unavailable on control {control!r}."
        )
    return str(selected["label"])


def set_capture_source(card_id: str, control: str, source: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", card_id):
        raise AudioSettingsError(f"Unsupported ALSA card ID: {card_id!r}")
    try:
        contents = subprocess.run(
            ["amixer", "-c", card_id, "contents"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AudioSettingsError(f"Could not inspect ALSA capture sources: {exc}") from exc
    if contents.returncode != 0:
        detail = contents.stderr.strip() or contents.stdout.strip() or contents.returncode
        raise AudioSettingsError(f"Could not inspect ALSA capture sources: {detail}")

    match = next(
        (
            item
            for item in parse_capture_source_controls(contents.stdout)
            if item["control"] == control
        ),
        None,
    )
    if match is None:
        raise AudioSettingsError(f"ALSA capture source control is unavailable: {control}")
    selected = next(
        (item for item in match["items"] if item["label"] == source),
        None,
    )
    if selected is None:
        raise AudioSettingsError(
            f"ALSA capture source {source!r} is unavailable on control {control!r}."
        )

    try:
        result = subprocess.run(
            ["amixer", "-c", card_id, "cset", f"numid={match['numid']}", str(selected["index"])],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AudioSettingsError(f"Could not set ALSA capture source: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or result.returncode
        raise AudioSettingsError(f"Could not set ALSA capture source: {detail}")


def probe_alsa_sample_rates(device: str, direction: str, channels: int) -> list[int]:
    if not ALSA_DEVICE.fullmatch(device):
        raise AudioSettingsError(f"Unsupported ALSA device name: {device!r}")
    if direction not in ("capture", "playback"):
        raise AudioSettingsError(f"Unsupported ALSA stream direction: {direction!r}")
    if channels not in (1, 2):
        raise AudioSettingsError(f"Unsupported ALSA channel count: {channels!r}")

    library_name = ctypes.util.find_library("asound")
    if not library_name:
        raise AudioSettingsError("ALSA library libasound could not be located.")
    try:
        library = ctypes.CDLL(library_name)
    except OSError as exc:
        raise AudioSettingsError(f"Could not load ALSA library {library_name}: {exc}") from exc

    pcm_open = library.snd_pcm_open
    pcm_open.argtypes = (
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_int,
    )
    pcm_open.restype = ctypes.c_int
    params_malloc = library.snd_pcm_hw_params_malloc
    params_malloc.argtypes = (ctypes.POINTER(ctypes.c_void_p),)
    params_malloc.restype = ctypes.c_int
    params_any = library.snd_pcm_hw_params_any
    params_any.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    params_any.restype = ctypes.c_int
    params_set_channels = library.snd_pcm_hw_params_set_channels
    params_set_channels.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint)
    params_set_channels.restype = ctypes.c_int
    params_test_rate = library.snd_pcm_hw_params_test_rate
    params_test_rate.argtypes = (
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.c_int,
    )
    params_test_rate.restype = ctypes.c_int
    params_free = library.snd_pcm_hw_params_free
    params_free.argtypes = (ctypes.c_void_p,)
    close_pcm = library.snd_pcm_close
    close_pcm.argtypes = (ctypes.c_void_p,)
    strerror = library.snd_strerror
    strerror.argtypes = (ctypes.c_int,)
    strerror.restype = ctypes.c_char_p

    pcm = ctypes.c_void_p()
    params = ctypes.c_void_p()
    stream = 1 if direction == "capture" else 0

    def check(result: int, operation: str) -> None:
        if result < 0:
            detail = strerror(result)
            message = detail.decode("utf-8", errors="replace") if detail else str(result)
            raise AudioSettingsError(f"ALSA {operation} failed for {device}: {message}")

    try:
        check(pcm_open(ctypes.byref(pcm), device.encode("ascii"), stream, 0), "open")
        check(params_malloc(ctypes.byref(params)), "allocate hardware parameters")
        check(params_any(pcm, params), "read hardware parameters")
        check(
            params_set_channels(pcm, params, channels),
            f"select {channels} channel(s)",
        )
        return [
            rate
            for rate in SUPPORTED_SAMPLE_RATE_CANDIDATES
            if params_test_rate(pcm, params, rate, 0) == 0
        ]
    finally:
        if params.value:
            params_free(params)
        if pcm.value:
            close_pcm(pcm)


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


def alsa_card_id(device_name: str) -> str:
    match = ALSA_DEVICE.fullmatch(device_name)
    if not match:
        raise AudioSettingsError(f"Unsupported ALSA device name: {device_name!r}")
    return match.group(1)


def validate_saved_settings(settings: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(settings, dict):
        raise AudioSettingsError("Saved audio settings must be a JSON object.")
    settings.setdefault("input_source_control", "")
    settings.setdefault("input_source", "")
    settings.setdefault("hardware_monitor_volumes", {})
    required = {
        "capture_device",
        "playback_device",
        "input_channels",
        "output_channels",
        "sample_rate",
        "buffer_size",
        "periods",
        "software_monitor",
        "input_source_control",
        "input_source",
    }
    if not required.issubset(settings):
        raise AudioSettingsError("Saved audio settings are missing required fields.")
    if not ALSA_DEVICE.fullmatch(str(settings["capture_device"])) or not ALSA_DEVICE.fullmatch(
        str(settings["playback_device"])
    ):
        raise AudioSettingsError("Saved capture or playback device is not a valid ALSA hardware device.")

    integer_ranges = {
        "input_channels": frozenset((2,)),
        "output_channels": frozenset((2,)),
        "sample_rate": SUPPORTED_SAMPLE_RATES,
        "buffer_size": SUPPORTED_BUFFER_SIZES,
        "periods": SUPPORTED_PERIOD_COUNTS,
    }
    for field, allowed in integer_ranges.items():
        value = settings[field]
        if isinstance(value, bool) or not isinstance(value, int) or value not in allowed:
            raise AudioSettingsError(f"Saved {field} is outside the supported range.")

    for field in ("input_source_control", "input_source"):
        value = settings[field]
        if value is not None and (not isinstance(value, str) or len(value) > 128 or "\x00" in value):
            raise AudioSettingsError(f"Saved {field} is invalid.")
    if bool(settings["input_source_control"]) != bool(settings["input_source"]):
        raise AudioSettingsError("Saved ALSA capture source is incomplete.")
    if not isinstance(settings["software_monitor"], bool):
        raise AudioSettingsError("Saved software_monitor must be a boolean.")
    monitor_volumes = settings["hardware_monitor_volumes"]
    if not isinstance(monitor_volumes, dict):
        raise AudioSettingsError("Saved hardware monitor volumes must be an object.")
    for card_id, volume in monitor_volumes.items():
        if not isinstance(card_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", card_id):
            raise AudioSettingsError("Saved hardware monitor card ID is invalid.")
        if (
            isinstance(volume, bool)
            or not isinstance(volume, int)
            or volume < 0
            or volume > 1_000_000
        ):
            raise AudioSettingsError("Saved hardware monitor volume is invalid.")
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
