"""Synchronize SooperLooper and Hydrogen to one persisted tempo."""

from __future__ import annotations

import math
from pathlib import Path

from looper.sooperlooper import SooperLooperOscClient
from looper.sooperlooper_settings import (
    JACK_SYNC_SOURCE,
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
    from drummer.hydrogen import HydrogenOscClient

    hydrogen = HydrogenOscClient()
    try:
        hydrogen.set_tempo(tempo)
    finally:
        hydrogen.close()

    client = SooperLooperOscClient()
    try:
        client.set_global_parameter("sync_source", JACK_SYNC_SOURCE)
        sync_source = client.get_global_parameter("sync_source", timeout=0.2)
        if sync_source != JACK_SYNC_SOURCE:
            raise RuntimeError(
                f"SooperLooper did not select JACK transport: {sync_source}."
            )
        applied_tempo = _validate_tempo(
            client.get_global_parameter("tempo", timeout=0.2)
        )
        if not math.isclose(applied_tempo, tempo, rel_tol=0, abs_tol=0.05):
            raise RuntimeError(
                f"JACK timebase reports {applied_tempo} BPM instead of {tempo} BPM."
            )
    finally:
        client.close()

    try:
        save_sooperlooper_global_settings(
            SOOPERLOOPER_SETTINGS_PATH,
            {"tempo": tempo, "sync_source": JACK_SYNC_SOURCE},
        )
    except SooperLooperSettingsError as exc:
        raise RuntimeError(
            f"Tempo was applied, but could not be saved for next startup: {exc}"
        ) from exc


def tap_shared_tempo() -> float:
    from drummer.hydrogen import HydrogenOscClient

    hydrogen = HydrogenOscClient()
    try:
        hydrogen.tap_tempo()
    finally:
        hydrogen.close()

    client = SooperLooperOscClient()
    try:
        client.set_global_parameter("sync_source", JACK_SYNC_SOURCE)
        sync_source = client.get_global_parameter("sync_source", timeout=0.2)
        if sync_source != JACK_SYNC_SOURCE:
            raise RuntimeError(
                f"SooperLooper did not select JACK transport: {sync_source}."
            )
        tempo = _validate_tempo(
            client.get_global_parameter("tempo", timeout=0.2)
        )
    finally:
        client.close()

    try:
        save_sooperlooper_global_settings(
            SOOPERLOOPER_SETTINGS_PATH,
            {"tempo": tempo, "sync_source": JACK_SYNC_SOURCE},
        )
    except SooperLooperSettingsError as exc:
        raise RuntimeError(
            f"Tap tempo was applied, but could not be saved for next startup: {exc}"
        ) from exc
    return tempo
