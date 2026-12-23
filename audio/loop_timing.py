"""Adapt SooperLooper duration display to observed musical synchronization."""

from __future__ import annotations

import math
from typing import Any


BEAT_TOLERANCE = 0.02
PHASE_TOLERANCE_SECONDS = 0.05


def _finite_number(value: object) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _seconds_fallback(
    loop: dict[str, object],
    reason: str,
    phase_offset: float | None = None,
) -> dict[str, object]:
    length = _finite_number(loop.get("loop_length")) or 0.0
    position = _finite_number(loop.get("loop_position")) or 0.0
    result = {
        "mode": "seconds",
        "duration_seconds": max(0.0, length),
        "position_seconds": max(0.0, position),
        "musical_sync": False,
        "fallback_reason": reason,
    }
    if phase_offset is not None:
        result["phase_offset_seconds"] = phase_offset
        result["phase_confirmed"] = False
    return result


def analyze_loop_timing(
    loop: dict[str, object],
    transport: dict[str, object] | None,
    sync_source: object,
) -> dict[str, object]:
    length = _finite_number(loop.get("loop_length"))
    position = _finite_number(loop.get("loop_position"))
    cycle_length = _finite_number(loop.get("cycle_len"))
    if (
        length is None
        or position is None
        or cycle_length is None
        or length <= 0.0
        or cycle_length <= 0.0
    ):
        return _seconds_fallback(loop, "loop_length_unavailable")
    if not bool(loop.get("sync")) or not bool(loop.get("playback_sync")):
        return _seconds_fallback(loop, "playback_sync_not_effective")
    try:
        source = float(sync_source)
    except (TypeError, ValueError):
        return _seconds_fallback(loop, "sync_source_unavailable")
    if source == 0.0:
        return _seconds_fallback(loop, "sync_source_none")
    if transport is None:
        return _seconds_fallback(loop, "transport_bbt_unavailable")

    tempo = _finite_number(transport.get("tempo"))
    beats_per_bar = _finite_number(transport.get("beats_per_bar"))
    beat_type = _finite_number(transport.get("beat_type"))
    ticks_per_beat = _finite_number(transport.get("ticks_per_beat"))
    bar = _finite_number(transport.get("bar"))
    beat = _finite_number(transport.get("beat"))
    tick = _finite_number(transport.get("tick"))
    if (
        tempo is None
        or beats_per_bar is None
        or beat_type is None
        or ticks_per_beat is None
        or bar is None
        or beat is None
        or tick is None
        or tempo <= 0.0
        or beats_per_bar <= 0.0
        or ticks_per_beat <= 0.0
    ):
        return _seconds_fallback(loop, "transport_bbt_unavailable")
    if abs(length - cycle_length) > max(0.02, cycle_length * 0.01):
        return _seconds_fallback(loop, "cycle_length_mismatch")

    seconds_per_beat = 60.0 / tempo
    duration_beats = length / seconds_per_beat
    nearest_duration_beats = round(duration_beats)
    if abs(duration_beats - nearest_duration_beats) > BEAT_TOLERANCE:
        return _seconds_fallback(loop, "duration_not_musical")

    bar_count, remainder_beats = divmod(
        nearest_duration_beats,
        int(beats_per_bar),
    )
    position_beats = position / seconds_per_beat
    position_bar = int(position_beats // beats_per_bar) + 1
    position_beat = int(position_beats % beats_per_bar) + 1

    absolute_beats = (
        (bar - 1.0) * beats_per_bar
        + (beat - 1.0)
        + tick / ticks_per_beat
    )
    jack_phase_seconds = (
        absolute_beats * seconds_per_beat
    ) % cycle_length
    phase_offset = position - jack_phase_seconds
    half_cycle = cycle_length / 2.0
    if phase_offset > half_cycle:
        phase_offset -= cycle_length
    elif phase_offset < -half_cycle:
        phase_offset += cycle_length
    phase_tolerance = max(
        PHASE_TOLERANCE_SECONDS,
        cycle_length * 0.02,
    )
    phase_confirmed = abs(phase_offset) <= phase_tolerance
    if not phase_confirmed:
        return _seconds_fallback(
            loop,
            "phase_mismatch",
            phase_offset=phase_offset,
        )

    return {
        "mode": "musical",
        "duration_seconds": length,
        "position_seconds": position,
        "musical_sync": True,
        "duration_beats": nearest_duration_beats,
        "duration_bars": bar_count,
        "duration_remainder_beats": remainder_beats,
        "position_beats": position_beats,
        "position_bar": position_bar,
        "position_beat": position_beat,
        "tempo": tempo,
        "beats_per_bar": beats_per_bar,
        "beat_type": beat_type,
        "phase_offset_seconds": phase_offset,
        "phase_confirmed": True,
        "fallback_reason": None,
    }
