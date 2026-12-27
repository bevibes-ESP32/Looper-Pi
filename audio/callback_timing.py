"""Opt-in, preallocated timing capture for JACK callbacks."""

from __future__ import annotations

import time
from array import array
from collections.abc import Callable
from typing import Any

AUDIO = 0
TIMEBASE = 1
COMBINED = 2
SERIES_COUNT = 3
SERIES_NAMES = ("audio", "timebase", "combined")
RING_CAPACITY = 262144
HISTOGRAM_RESOLUTION_NS = 1000
HISTOGRAM_MAX_NS = 50_000_000
HISTOGRAM_MAX_BUCKET = HISTOGRAM_MAX_NS // HISTOGRAM_RESOLUTION_NS
HISTOGRAM_OVERFLOW_BUCKET = HISTOGRAM_MAX_BUCKET + 1
HISTOGRAM_BUCKET_COUNT = HISTOGRAM_OVERFLOW_BUCKET + 1
CALLBACK_BUDGET_NS = round(64 * 1_000_000_000 / 44_100)


class CallbackTiming:
    def __init__(self) -> None:
        self._enabled = False
        self._started = False
        self._finalized = False
        self._audio_duration_ns = 0
        self._audio_sequence = array("Q", [0])
        self._last_timebase_sequence = array("Q", [0])
        self._rings = tuple(
            array("Q", [0]) * RING_CAPACITY
            for _ in range(SERIES_COUNT)
        )
        self._write_indexes = array("Q", [0]) * SERIES_COUNT
        self._dropped = array("Q", [0]) * SERIES_COUNT
        self._summary: dict[str, object] | None = None

    def handle_signal(self, _signum: int, _frame: Any) -> None:
        if self._enabled:
            self._enabled = False
            return
        if not self._started:
            self._started = True
            self._enabled = True

    def wrap_audio(self, callback: Callable[[int], None]) -> Callable[[int], None]:
        record = self._record
        clock = time.perf_counter_ns

        def measured(frame_count: int) -> None:
            if not self._enabled:
                callback(frame_count)
                return

            start_ns = clock()
            self._audio_sequence[0] += 1
            try:
                callback(frame_count)
            finally:
                duration_ns = clock() - start_ns
                self._audio_duration_ns = duration_ns
                record(AUDIO, duration_ns)

        return measured

    def wrap_timebase(
        self,
        callback: Callable[[int, int, Any, bool], None],
    ) -> Callable[[int, int, Any, bool], None]:
        record = self._record
        clock = time.perf_counter_ns

        def measured(
            state: int,
            nframes: int,
            position: Any,
            new_position: bool,
        ) -> None:
            if not self._enabled:
                callback(state, nframes, position, new_position)
                return

            audio_sequence = self._audio_sequence[0]
            start_ns = clock()
            try:
                callback(state, nframes, position, new_position)
            finally:
                end_ns = clock()
                duration_ns = end_ns - start_ns
                record(TIMEBASE, duration_ns)
                if audio_sequence != self._last_timebase_sequence[0]:
                    record(COMBINED, self._audio_duration_ns + duration_ns)
                self._last_timebase_sequence[0] = audio_sequence

        return measured

    def _record(self, series: int, duration_ns: int) -> None:
        write_index = self._write_indexes[series]
        if write_index >= RING_CAPACITY:
            self._dropped[series] += 1
            return
        self._rings[series][write_index] = duration_ns
        self._write_indexes[series] = write_index + 1

    def snapshot(self) -> dict[str, object]:
        if self._enabled:
            return {
                "enabled": True,
                "complete": False,
                "budget_ns": CALLBACK_BUDGET_NS,
                "samples_recorded": {
                    SERIES_NAMES[index]: self._write_indexes[index]
                    for index in range(SERIES_COUNT)
                },
                "dropped_samples": {
                    SERIES_NAMES[index]: self._dropped[index]
                    for index in range(SERIES_COUNT)
                },
            }

        if not self._started:
            return {
                "enabled": False,
                "complete": False,
                "budget_ns": CALLBACK_BUDGET_NS,
                "samples_recorded": {
                    name: 0 for name in SERIES_NAMES
                },
            }

        if not self._finalized:
            self._summary = self._build_summary()
            self._finalized = True
        assert self._summary is not None
        return self._summary

    def _build_summary(self) -> dict[str, object]:
        series_results: dict[str, object] = {}
        for index, name in enumerate(SERIES_NAMES):
            count = self._write_indexes[index]
            histogram = array("Q", [0]) * HISTOGRAM_BUCKET_COUNT
            total_ns = 0
            max_ns = 0
            over_50_percent = 0
            over_75_percent = 0
            over_100_percent = 0
            ring = self._rings[index]
            for sample_index in range(count):
                duration_ns = ring[sample_index]
                total_ns += duration_ns
                if duration_ns > max_ns:
                    max_ns = duration_ns
                if duration_ns > CALLBACK_BUDGET_NS // 2:
                    over_50_percent += 1
                if duration_ns > CALLBACK_BUDGET_NS * 3 // 4:
                    over_75_percent += 1
                if duration_ns > CALLBACK_BUDGET_NS:
                    over_100_percent += 1
                bucket = duration_ns // HISTOGRAM_RESOLUTION_NS
                if bucket > HISTOGRAM_MAX_BUCKET:
                    bucket = HISTOGRAM_OVERFLOW_BUCKET
                histogram[bucket] += 1
            p95_ns, p95_overflow = self._percentile_result(histogram, count, 95)
            p99_ns, p99_overflow = self._percentile_result(histogram, count, 99)
            series_results[name] = {
                "samples": count,
                "dropped_samples": self._dropped[index],
                "mean_ns": total_ns / count if count else None,
                "max_ns": max_ns if count else None,
                "p95_ns": p95_ns,
                "p95_overflow": p95_overflow,
                "p99_ns": p99_ns,
                "p99_overflow": p99_overflow,
                "percentile_resolution_ns": HISTOGRAM_RESOLUTION_NS,
                "over_50_percent": over_50_percent,
                "over_75_percent": over_75_percent,
                "over_100_percent": over_100_percent,
            }
        return {
            "enabled": False,
            "complete": True,
            "budget_ns": CALLBACK_BUDGET_NS,
            "series": series_results,
        }

    @staticmethod
    def _percentile_result(
        histogram: array,
        count: int,
        percentile: int,
    ) -> tuple[int | None, bool]:
        if count == 0:
            return None, False
        target = (count * percentile + 99) // 100
        cumulative = 0
        for bucket in range(HISTOGRAM_BUCKET_COUNT):
            cumulative += histogram[bucket]
            if cumulative >= target:
                if bucket == HISTOGRAM_OVERFLOW_BUCKET:
                    return HISTOGRAM_MAX_NS, True
                return bucket * HISTOGRAM_RESOLUTION_NS, False
        return None, False
