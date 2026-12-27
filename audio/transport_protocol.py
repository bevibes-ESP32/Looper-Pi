"""Shared validation and socket-path rules for the JACK transport service."""

from __future__ import annotations

import math
import os
import re
from pathlib import Path

DEFAULT_TEMPO = 120.0
DEFAULT_METER = "4/4"
MIN_TEMPO = 0.1
MAX_TEMPO = 300.0
MIN_METRONOME_VOLUME = 0
MAX_METRONOME_VOLUME = 100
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


def validate_metronome_volume(value: object) -> int:
    if isinstance(value, bool):
        raise TransportValidationError("Le volume du métronome doit être un entier.")
    if isinstance(value, str) and re.fullmatch(r"(?:0|[1-9][0-9]*)", value):
        volume = int(value)
    elif isinstance(value, int):
        volume = value
    else:
        raise TransportValidationError("Le volume du métronome doit être un entier.")
    if not MIN_METRONOME_VOLUME <= volume <= MAX_METRONOME_VOLUME:
        raise TransportValidationError(
            f"Le volume du métronome doit être compris entre "
            f"{MIN_METRONOME_VOLUME} et {MAX_METRONOME_VOLUME} %."
        )
    return volume


def meter_parts(value: str) -> tuple[int, int]:
    numerator, denominator = validate_meter(value).split("/", 1)
    return int(numerator), int(denominator)


def transport_socket_path() -> Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime_dir:
        raise RuntimeError("XDG_RUNTIME_DIR n'est pas défini pour le service transport.")
    return Path(runtime_dir) / "looper-pi-transport.sock"
