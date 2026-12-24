"""Shared validation and socket-path rules for the JACK transport service."""

from __future__ import annotations

import math
import os
from pathlib import Path

DEFAULT_TEMPO = 120.0
DEFAULT_METER = "4/4"
MIN_TEMPO = 0.1
MAX_TEMPO = 300.0
SUPPORTED_METERS = ("2/4", "3/4", "4/4", "5/4", "6/8", "7/8", "9/8", "12/8")


class TransportValidationError(ValueError):
    """Raised when a requested transport setting is not supported."""


def validate_tempo(value: object) -> float:
    if isinstance(value, bool):
        raise TransportValidationError("Le tempo doit être un nombre.")
    try:
        tempo = float(value)
    except (TypeError, ValueError) as exc:
        raise TransportValidationError("Le tempo doit être un nombre.") from exc
    if not math.isfinite(tempo) or not MIN_TEMPO <= tempo <= MAX_TEMPO:
        raise TransportValidationError(
            f"Le tempo doit être compris entre {MIN_TEMPO:g} et {MAX_TEMPO:g} BPM."
        )
    return tempo


def validate_meter(value: object) -> str:
    if not isinstance(value, str) or value not in SUPPORTED_METERS:
        choices = ", ".join(SUPPORTED_METERS)
        raise TransportValidationError(
            f"Signature rythmique non prise en charge. Choix : {choices}."
        )
    return value


def meter_parts(value: str) -> tuple[int, int]:
    numerator, denominator = validate_meter(value).split("/", 1)
    return int(numerator), int(denominator)


def eighths_per_bar(value: str) -> int:
    beats_per_bar, beat_type = meter_parts(value)
    return beats_per_bar * 8 // beat_type


def transport_socket_path() -> Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime_dir:
        raise RuntimeError("XDG_RUNTIME_DIR n'est pas défini pour le service transport.")
    return Path(runtime_dir) / "looper-pi-transport.sock"
