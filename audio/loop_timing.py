"""Observed phase tracking for SooperLooper loop timing."""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from typing import Callable


BEAT_TOLERANCE = 0.02
MIN_PHASE_STABLE_SECONDS = 0.5
MIN_DRIFT_OBSERVATION_SECONDS = 1.0
MIN_SETTINGS_STABLE_SECONDS = 0.5
START_STATES = frozenset({1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 13})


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
    drift_per_second: float | None = None,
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
    if drift_per_second is not None:
        result["drift_per_second"] = drift_per_second
    return result


def _phase_difference(current: float, reference: float, cycle: float) -> float:
    difference = current - reference
    half_cycle = cycle / 2.0
    while difference > half_cycle:
        difference -= cycle
    while difference < -half_cycle:
        difference += cycle
    return difference


@dataclass
class LoopTimingReference:
    loop_index: int
    sync_source: float
    sync: bool
    playback_sync: bool
    loop_length: float
    cycle_length: float
    tempo: float
    meter: str
    transport_state: str
    transport_frame: int
    loop_state: int
    waiting: bool
    last_loop_position: float | None = None
    reference_offset: float | None = None
    reference_observed_at: float | None = None
    last_offset: float | None = None
    last_observed_at: float | None = None
    drift_reference_offset: float | None = None
    drift_reference_observed_at: float | None = None
    stable_since: float | None = None
    settings_changed_at: float | None = None
    phase_confirmed: bool = False
    drift_per_second: float | None = None


class LoopTimingTracker:
    """Keep an observed phase reference for each SooperLooper loop."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._references: dict[int, LoopTimingReference] = {}
        self._lock = threading.RLock()

    def reset(self) -> None:
        with self._lock:
            self._references.clear()

    def analyze(
        self,
        loop: dict[str, object],
        transport: dict[str, object] | None,
        sync_source: object,
        now: float | None = None,
    ) -> dict[str, object]:
        with self._lock:
            return self._analyze(loop, transport, sync_source, now)

    def _analyze(
        self,
        loop: dict[str, object],
        transport: dict[str, object] | None,
        sync_source: object,
        now: float | None,
    ) -> dict[str, object]:
        observed_at = self._clock() if now is None else now
        length = _finite_number(loop.get("loop_length"))
        position = _finite_number(loop.get("loop_position"))
        cycle_length = _finite_number(loop.get("cycle_len"))
        loop_index = int(loop.get("index", -1))
        if (
            length is None
            or position is None
            or cycle_length is None
            or length <= 0.0
            or cycle_length <= 0.0
        ):
            self._reset_loop_reference(loop_index)
            return _seconds_fallback(loop, "loop_length_unavailable")
        if not bool(loop.get("sync")):
            self._reset_loop_reference(loop_index)
            return _seconds_fallback(loop, "sync_not_effective")
        if not bool(loop.get("playback_sync")):
            self._reset_loop_reference(loop_index)
            return _seconds_fallback(loop, "playback_sync_not_effective")
        try:
            source = float(sync_source)
        except (TypeError, ValueError):
            self._reset_loop_reference(loop_index)
            return _seconds_fallback(loop, "sync_source_unavailable")
        if source != -1.0:
            self._reset_loop_reference(loop_index)
            return _seconds_fallback(loop, "sync_source_not_jack")
        if transport is None:
            self._reset_loop_reference(loop_index)
            return _seconds_fallback(loop, "transport_bbt_unavailable")
        if not bool(transport.get("running", True)):
            self._reset_loop_reference(loop_index)
            return _seconds_fallback(loop, "transport_stopped")
        if isinstance(transport.get("pending"), dict):
            self._reset_loop_reference(loop_index)
            return _seconds_fallback(loop, "tempo_or_meter_pending")

        tempo = _finite_number(transport.get("tempo"))
        beats_per_bar = _finite_number(transport.get("beats_per_bar"))
        beat_type = _finite_number(transport.get("beat_type"))
        ticks_per_beat = _finite_number(transport.get("ticks_per_beat"))
        bar = _finite_number(transport.get("bar"))
        beat = _finite_number(transport.get("beat"))
        tick = _finite_number(transport.get("tick"))
        frame = _finite_number(transport.get("frame"))
        meter = str(transport.get("meter", ""))
        if (
            tempo is None
            or beats_per_bar is None
            or beat_type is None
            or ticks_per_beat is None
            or bar is None
            or beat is None
            or tick is None
            or frame is None
            or tempo <= 0.0
            or beats_per_bar <= 0.0
            or ticks_per_beat <= 0.0
        ):
            self._reset_loop_reference(loop_index)
            return _seconds_fallback(loop, "transport_bbt_unavailable")
        if abs(length - cycle_length) > max(0.02, cycle_length * 0.01):
            self._reset_loop_reference(loop_index)
            return _seconds_fallback(loop, "cycle_length_mismatch")

        seconds_per_beat = 60.0 / tempo
        duration_beats = length / seconds_per_beat
        nearest_duration_beats = round(duration_beats)
        if abs(duration_beats - nearest_duration_beats) > BEAT_TOLERANCE:
            self._reset_loop_reference(loop_index)
            return _seconds_fallback(loop, "duration_not_musical")

        absolute_beats = (
            (bar - 1.0) * beats_per_bar
            + (beat - 1.0)
            + tick / ticks_per_beat
        )
        transport_phase = (
            absolute_beats * seconds_per_beat
        ) % cycle_length
        current_offset = _phase_difference(
            position,
            transport_phase,
            cycle_length,
        )
        loop_state = int(loop.get("state", -1))
        waiting = bool(loop.get("waiting", False))
        transport_state = str(transport.get("state", "unknown"))
        reference = self._references.get(loop_index)
        if reference is None:
            reference = LoopTimingReference(
                loop_index=loop_index,
                sync_source=source,
                sync=True,
                playback_sync=True,
                loop_length=length,
                cycle_length=cycle_length,
                tempo=tempo,
                meter=meter,
                transport_state=transport_state,
                transport_frame=int(frame),
                loop_state=loop_state,
                waiting=waiting,
            )
            self._references[loop_index] = reference
        invalidated = self._invalidate_reference(
            reference,
            source,
            length,
            cycle_length,
            tempo,
            meter,
            transport_state,
            int(frame),
            loop_state,
            waiting,
            position,
            observed_at,
        )
        if invalidated:
            return _seconds_fallback(
                loop,
                invalidated,
                phase_offset=current_offset,
            )

        if (
            reference.settings_changed_at is not None
            and observed_at - reference.settings_changed_at
            < MIN_SETTINGS_STABLE_SECONDS
        ):
            return _seconds_fallback(
                loop,
                "tempo_or_meter_changed",
                phase_offset=current_offset,
            )
        if reference.reference_offset is None:
            reference.reference_offset = current_offset
            reference.reference_observed_at = observed_at
            reference.stable_since = observed_at
            reference.last_offset = current_offset
            reference.last_observed_at = observed_at
            reference.drift_reference_offset = current_offset
            reference.drift_reference_observed_at = observed_at
            reference.last_loop_position = position
            reference.phase_confirmed = False
            reference.drift_per_second = None
            return _seconds_fallback(
                loop,
                "phase_initializing",
                phase_offset=current_offset,
            )
        relative_offset = _phase_difference(
            current_offset,
            reference.reference_offset,
            cycle_length,
        )
        phase_tolerance = max(
            0.05,
            cycle_length * 0.02,
        )
        loss_tolerance = max(
            0.25,
            cycle_length * 0.1,
        )
        elapsed = 0.0
        drift = None
        if (
            reference.drift_reference_offset is not None
            and reference.drift_reference_observed_at is not None
        ):
            elapsed = (
                observed_at - reference.drift_reference_observed_at
            )
            if elapsed >= MIN_DRIFT_OBSERVATION_SECONDS:
                phase_delta = _phase_difference(
                    current_offset,
                    reference.drift_reference_offset,
                    cycle_length,
                )
                drift = phase_delta / elapsed
                reference.drift_per_second = drift
                reference.drift_reference_offset = current_offset
                reference.drift_reference_observed_at = observed_at
        reference.last_offset = current_offset
        reference.last_observed_at = observed_at
        reference.last_loop_position = position

        if abs(relative_offset) > loss_tolerance:
            return _seconds_fallback(
                loop,
                "phase_lost",
                phase_offset=relative_offset,
                drift_per_second=drift,
            )
        if (
            drift is not None
            and abs(drift) >= 0.01
            and elapsed >= MIN_DRIFT_OBSERVATION_SECONDS
        ):
            reference.phase_confirmed = False
            return _seconds_fallback(
                loop,
                "phase_drift",
                phase_offset=relative_offset,
                drift_per_second=drift,
            )

        stable_elapsed = (
            observed_at - reference.reference_observed_at
            if reference.reference_observed_at is not None
            else 0.0
        )
        if (
            abs(relative_offset) <= phase_tolerance
            and stable_elapsed >= MIN_PHASE_STABLE_SECONDS
        ):
            reference.phase_confirmed = True
        if not reference.phase_confirmed:
            return _seconds_fallback(
                loop,
                "phase_initializing",
                phase_offset=relative_offset,
                drift_per_second=drift,
            )

        bar_count, remainder_beats = divmod(
            nearest_duration_beats,
            int(beats_per_bar),
        )
        position_beats = position / seconds_per_beat
        position_bar = int(position_beats // beats_per_bar) + 1
        position_beat = int(position_beats % beats_per_bar) + 1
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
            "meter": meter,
            "beats_per_bar": beats_per_bar,
            "beat_type": beat_type,
            "phase_offset_seconds": relative_offset,
            "phase_confirmed": True,
            "drift_per_second": drift,
            "fallback_reason": None,
        }

    def _invalidate_reference(
        self,
        reference: LoopTimingReference,
        source: float,
        length: float,
        cycle_length: float,
        tempo: float,
        meter: str,
        transport_state: str,
        frame: int,
        loop_state: int,
        waiting: bool,
        position: float,
        now: float,
    ) -> str | None:
        if source != reference.sync_source:
            self._reset_reference(reference)
            self._update_reference_metadata(
                reference,
                source,
                length,
                cycle_length,
                tempo,
                meter,
                transport_state,
                frame,
                loop_state,
                waiting,
                position,
            )
            return "sync_source_changed"
        if tempo != reference.tempo or meter != reference.meter:
            self._reset_reference(reference)
            reference.settings_changed_at = now
            self._update_reference_metadata(
                reference,
                source,
                length,
                cycle_length,
                tempo,
                meter,
                transport_state,
                frame,
                loop_state,
                waiting,
                position,
            )
            return "tempo_or_meter_changed"
        if (
            abs(length - reference.loop_length) > 0.02
            or abs(cycle_length - reference.cycle_length) > 0.02
        ):
            self._reset_reference(reference)
            self._update_reference_metadata(
                reference,
                source,
                length,
                cycle_length,
                tempo,
                meter,
                transport_state,
                frame,
                loop_state,
                waiting,
                position,
            )
            return "loop_length_changed"
        if (
            reference.transport_state != "stopped"
            and transport_state == "stopped"
        ):
            self._reset_reference(reference)
            self._update_reference_metadata(
                reference,
                source,
                length,
                cycle_length,
                tempo,
                meter,
                transport_state,
                frame,
                loop_state,
                waiting,
                position,
            )
            return "transport_stopped"
        if (
            reference.transport_state == "stopped"
            and transport_state != "stopped"
        ):
            self._reset_reference(reference)
            self._update_reference_metadata(
                reference,
                source,
                length,
                cycle_length,
                tempo,
                meter,
                transport_state,
                frame,
                loop_state,
                waiting,
                position,
            )
            return "transport_restarted"
        if frame < reference.transport_frame:
            self._reset_reference(reference)
            self._update_reference_metadata(
                reference,
                source,
                length,
                cycle_length,
                tempo,
                meter,
                transport_state,
                frame,
                loop_state,
                waiting,
                position,
            )
            return "transport_restarted"
        if (
            loop_state in START_STATES
            and loop_state != reference.loop_state
        ):
            self._reset_reference(reference)
            self._update_reference_metadata(
                reference,
                source,
                length,
                cycle_length,
                tempo,
                meter,
                transport_state,
                frame,
                loop_state,
                waiting,
                position,
            )
            return "loop_started"
        if reference.waiting and not waiting:
            self._reset_reference(reference)
            self._update_reference_metadata(
                reference,
                source,
                length,
                cycle_length,
                tempo,
                meter,
                transport_state,
                frame,
                loop_state,
                waiting,
                position,
            )
            return "loop_operation_started"
        if reference.last_loop_position is not None:
            previous_position = reference.last_loop_position
            if (
                position < previous_position
                and not (
                    previous_position >= cycle_length * 0.8
                    and position <= cycle_length * 0.2
                )
            ):
                self._reset_reference(reference)
                self._update_reference_metadata(
                    reference,
                    source,
                    length,
                    cycle_length,
                    tempo,
                    meter,
                    transport_state,
                    frame,
                    loop_state,
                    waiting,
                    position,
                )
                return "loop_position_reset"
        self._update_reference_metadata(
            reference,
            source,
            length,
            cycle_length,
            tempo,
            meter,
            transport_state,
            frame,
            loop_state,
            waiting,
            position,
        )
        return None

    def _reset_loop_reference(self, loop_index: int) -> None:
        reference = self._references.get(loop_index)
        if reference is not None:
            self._reset_reference(reference)

    @staticmethod
    def _update_reference_metadata(
        reference: LoopTimingReference,
        source: float,
        length: float,
        cycle_length: float,
        tempo: float,
        meter: str,
        transport_state: str,
        frame: int,
        loop_state: int,
        waiting: bool,
        position: float,
    ) -> None:
        reference.sync_source = source
        reference.loop_length = length
        reference.cycle_length = cycle_length
        reference.tempo = tempo
        reference.meter = meter
        reference.transport_state = transport_state
        reference.transport_frame = frame
        reference.loop_state = loop_state
        reference.waiting = waiting
        reference.last_loop_position = position

    @staticmethod
    def _reset_reference(reference: LoopTimingReference) -> None:
        reference.reference_offset = None
        reference.reference_observed_at = None
        reference.last_offset = None
        reference.last_observed_at = None
        reference.drift_reference_offset = None
        reference.drift_reference_observed_at = None
        reference.stable_since = None
        reference.phase_confirmed = False
        reference.drift_per_second = None
        reference.settings_changed_at = None


def analyze_loop_timing(
    loop: dict[str, object],
    transport: dict[str, object] | None,
    sync_source: object,
) -> dict[str, object]:
    """Compatibility wrapper for a single observed timing sample."""
    tracker = LoopTimingTracker()
    return tracker.analyze(loop, transport, sync_source, now=0.0)
