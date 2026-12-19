"""Persist validated SooperLooper parameters across audio-engine restarts."""

from __future__ import annotations

import json
import math
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

MAX_LOOP_COUNT = 16
DEFAULT_TEMPO = 120.0
JACK_SYNC_SOURCE = -1
DEFAULT_SYNC_SOURCE = JACK_SYNC_SOURCE
DEFAULT_TIME_SIGNATURE = "4/4"
TIME_SIGNATURE_EIGHTHS = {
    "2/4": 4,
    "3/4": 6,
    "4/4": 8,
    "5/4": 10,
    "6/4": 12,
    "7/4": 14,
    "3/8": 3,
    "5/8": 5,
    "6/8": 6,
    "7/8": 7,
    "9/8": 9,
    "12/8": 12,
}
BAR_QUANTIZATION_SETTINGS = {"quantize": 1, "round": True, "sync": True}
GLOBAL_CONTROLS = frozenset(("tempo", "sync_source", "time_signature"))
TRACK_CONTROLS = frozenset(
    (
        "quantize",
        "round",
        "sync",
        "playback_sync",
        "overdub_quantized",
        "relative_sync",
        "feedback",
        "input_gain",
        "wet",
        "pan",
    )
)
_settings_lock = threading.Lock()


class SooperLooperSettingsError(RuntimeError):
    """Raised when persisted SooperLooper parameters are invalid or unavailable."""


def _number(value: Any, name: str, minimum: float, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SooperLooperSettingsError(f"Saved {name} must be a number.")
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise SooperLooperSettingsError(f"Saved {name} is outside the supported range.") from exc
    if not math.isfinite(numeric) or not minimum <= numeric <= maximum:
        raise SooperLooperSettingsError(f"Saved {name} must be from {minimum} to {maximum}.")
    return numeric


def _validate_global(values: Any, partial: bool = False) -> dict[str, Any]:
    if not isinstance(values, dict) or set(values) - GLOBAL_CONTROLS:
        raise SooperLooperSettingsError("Saved global SooperLooper settings are invalid.")
    if not partial and set(values) != GLOBAL_CONTROLS:
        raise SooperLooperSettingsError(
            "Global SooperLooper settings require tempo, sync_source, and time_signature."
        )

    normalized: dict[str, Any] = {}
    if "tempo" in values:
        normalized["tempo"] = _number(values["tempo"], "tempo", 20, 300)
    if "sync_source" in values:
        source = values["sync_source"]
        if (
            isinstance(source, bool)
            or not isinstance(source, int)
            or (source not in (-3, -2, -1, 0) and not 1 <= source <= MAX_LOOP_COUNT)
        ):
            raise SooperLooperSettingsError("Saved sync_source is invalid.")
        normalized["sync_source"] = source
    if "time_signature" in values:
        time_signature = values["time_signature"]
        if (
            not isinstance(time_signature, str)
            or time_signature not in TIME_SIGNATURE_EIGHTHS
        ):
            raise SooperLooperSettingsError("Saved time_signature is unsupported.")
        normalized["time_signature"] = time_signature
    return normalized


def eighths_per_cycle(time_signature: str) -> int:
    try:
        return TIME_SIGNATURE_EIGHTHS[time_signature]
    except (KeyError, TypeError) as exc:
        raise SooperLooperSettingsError(
            f"Unsupported time signature: {time_signature!r}"
        ) from exc


def _validate_track(values: Any, partial: bool = False) -> dict[str, Any]:
    legacy_rel_sync = "rel_sync" in values if isinstance(values, dict) else False
    if (
        not isinstance(values, dict)
        or set(values) - TRACK_CONTROLS - {"rel_sync"}
    ):
        raise SooperLooperSettingsError("Saved per-loop SooperLooper settings are invalid.")
    if not partial and not values:
        raise SooperLooperSettingsError("Per-loop settings cannot be empty.")

    normalized: dict[str, Any] = {}
    if "quantize" in values:
        quantize = values["quantize"]
        if isinstance(quantize, bool) or not isinstance(quantize, int) or quantize not in range(4):
            raise SooperLooperSettingsError("Saved quantize setting is invalid.")
        normalized["quantize"] = quantize
    for name in (
        "round",
        "sync",
        "playback_sync",
        "overdub_quantized",
        "relative_sync",
    ):
        if name in values:
            if not isinstance(values[name], bool):
                raise SooperLooperSettingsError(f"Saved {name} setting must be a boolean.")
            normalized[name] = values[name]
    if legacy_rel_sync:
        if "relative_sync" in values:
            raise SooperLooperSettingsError(
                "Saved per-loop settings contain both rel_sync and relative_sync."
            )
        if not isinstance(values["rel_sync"], bool):
            raise SooperLooperSettingsError(
                "Saved rel_sync setting must be a boolean."
            )
        normalized["relative_sync"] = values["rel_sync"]
    for name in ("feedback", "input_gain", "pan"):
        if name in values:
            normalized[name] = _number(values[name], name, 0, 1)
    if "wet" in values:
        normalized["wet"] = _number(values["wet"], "wet", 0, 2)
    return normalized


def _normalize(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or set(payload) != {"global", "loops"}:
        raise SooperLooperSettingsError("Saved SooperLooper settings have an invalid structure.")
    global_values = _validate_global(payload["global"], partial=True)
    raw_loops = payload["loops"]
    if not isinstance(raw_loops, dict):
        raise SooperLooperSettingsError("Saved SooperLooper loops must be an object.")

    loops: dict[str, dict[str, Any]] = {}
    for raw_index, values in raw_loops.items():
        try:
            loop_index = int(raw_index)
        except (TypeError, ValueError) as exc:
            raise SooperLooperSettingsError("Saved loop index is invalid.") from exc
        if str(loop_index) != raw_index or not 0 <= loop_index < MAX_LOOP_COUNT:
            raise SooperLooperSettingsError("Saved loop index is outside the supported range.")
        loops[raw_index] = _validate_track(values, partial=True)
    global_values.setdefault("tempo", DEFAULT_TEMPO)
    global_values.setdefault("sync_source", DEFAULT_SYNC_SOURCE)
    global_values.setdefault("time_signature", DEFAULT_TIME_SIGNATURE)
    return {"global": global_values, "loops": loops}


def load_sooperlooper_settings(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {
            "global": {
                "tempo": DEFAULT_TEMPO,
                "sync_source": DEFAULT_SYNC_SOURCE,
                "time_signature": DEFAULT_TIME_SIGNATURE,
            },
            "loops": {},
        }
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SooperLooperSettingsError(
            f"Cannot load SooperLooper settings from {path}: {exc}"
        ) from exc
    return _normalize(payload)


def _write_settings(path: Path, settings: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f"{path.name}.",
        dir=path.parent,
        text=True,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as settings_file:
            settings_file.write(json.dumps(settings, indent=2, sort_keys=True) + "\n")
        os.chmod(temporary_name, 0o600)
        os.replace(temporary_name, path)
    except OSError as exc:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)
        raise SooperLooperSettingsError(
            f"Cannot save SooperLooper settings to {path}: {exc}"
        ) from exc


def save_sooperlooper_options(
    path: Path,
    global_values: dict[str, Any],
    loop_index: int,
    track_values: dict[str, Any],
) -> dict[str, Any]:
    normalized_global = _validate_global(global_values)
    if isinstance(loop_index, bool) or not isinstance(loop_index, int):
        raise SooperLooperSettingsError("Loop index must be an integer.")
    if not 0 <= loop_index < MAX_LOOP_COUNT:
        raise SooperLooperSettingsError("Loop index is outside the supported range.")
    normalized_track = _validate_track(track_values)
    with _settings_lock:
        settings = load_sooperlooper_settings(path)
        settings["global"].update(normalized_global)
        saved_loop = settings["loops"].setdefault(str(loop_index), {})
        saved_loop.update(normalized_track)
        _write_settings(path, settings)
    return settings


def save_sooperlooper_global_settings(
    path: Path,
    global_values: dict[str, Any],
) -> dict[str, Any]:
    normalized_global = _validate_global(global_values, partial=True)
    if not normalized_global:
        raise SooperLooperSettingsError("At least one global setting is required.")
    with _settings_lock:
        settings = load_sooperlooper_settings(path)
        settings["global"].update(normalized_global)
        _write_settings(path, settings)
    return settings


def save_loop_settings(
    path: Path,
    loop_index: int,
    values: dict[str, Any],
) -> dict[str, Any]:
    if isinstance(loop_index, bool) or not isinstance(loop_index, int):
        raise SooperLooperSettingsError("Loop index must be an integer.")
    if not 0 <= loop_index < MAX_LOOP_COUNT:
        raise SooperLooperSettingsError("Loop index is outside the supported range.")
    normalized = _validate_track(values)
    with _settings_lock:
        settings = load_sooperlooper_settings(path)
        saved_loop = settings["loops"].setdefault(str(loop_index), {})
        saved_loop.update(normalized)
        _write_settings(path, settings)
    return settings
