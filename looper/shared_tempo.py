"""Synchronize SooperLooper and Hydrogen to one persisted tempo."""

from __future__ import annotations

import math
import time
from pathlib import Path

from looper.sooperlooper import SooperLooperOscClient
from looper.sooperlooper_settings import (
    SooperLooperSettingsError,
    save_sooperlooper_global_settings,
)

SOOPERLOOPER_SETTINGS_PATH = (
    Path.home() / ".config" / "looper-pi" / "sooperlooper.json"
)


def _validate_tempo(tempo: float) -> float:
    if (
        isinstance(tempo, bool)
        or not isinstance(tempo, (int, float))
        or not math.isfinite(tempo)
        or not 20 <= tempo <= 300
    ):
        raise ValueError("Shared tempo must be from 20 to 300 BPM.")
    return float(tempo)


def set_shared_tempo(tempo: float) -> None:
    tempo = _validate_tempo(tempo)
    client = SooperLooperOscClient()
    try:
        client.set_global_parameter("sync_source", -3)
        sync_source = client.get_global_parameter("sync_source", timeout=0.2)
        if sync_source != -3:
            raise RuntimeError(
                f"SooperLooper did not select its internal clock: {sync_source}."
            )
        client.set_global_parameter("tempo", tempo)
        applied_tempo = _validate_tempo(
            client.get_global_parameter("tempo", timeout=0.2)
        )
        if not math.isclose(applied_tempo, tempo, rel_tol=0, abs_tol=0.05):
            raise RuntimeError(
                f"SooperLooper applied {applied_tempo} BPM instead of {tempo} BPM."
            )
    finally:
        client.close()

    from drummer.hydrogen import HydrogenOscClient

    hydrogen = HydrogenOscClient()
    try:
        hydrogen.set_tempo(tempo)
    finally:
        hydrogen.close()

    try:
        save_sooperlooper_global_settings(
            SOOPERLOOPER_SETTINGS_PATH,
            {"tempo": tempo, "sync_source": -3},
        )
    except SooperLooperSettingsError as exc:
        raise RuntimeError(
            f"Tempo was applied, but could not be saved for next startup: {exc}"
        ) from exc


def tap_shared_tempo() -> float:
    client = SooperLooperOscClient()
    try:
        client.set_global_parameter("sync_source", -3)
        client.set_global_parameter("tap_tempo", time.monotonic())
        tempo = client.get_global_parameter("tempo", timeout=0.2)
    finally:
        client.close()

    tempo = _validate_tempo(tempo)
    set_shared_tempo(tempo)
    return tempo
