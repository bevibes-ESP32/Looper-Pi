import sys
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "audio"))

import callback_timing


class CallbackTimingTests(unittest.TestCase):
    def test_disabled_wrappers_do_not_read_clock(self):
        timing = callback_timing.CallbackTiming()
        audio_callback = timing.wrap_audio(lambda _frames: None)
        timebase_callback = timing.wrap_timebase(
            lambda _state, _frames, _position, _new_position: None
        )

        with mock.patch(
            "callback_timing.time.perf_counter_ns",
            side_effect=AssertionError("clock read while disabled"),
        ):
            audio_callback(64)
            timebase_callback(0, 64, object(), False)

        snapshot = timing.snapshot()
        self.assertFalse(snapshot["enabled"])
        self.assertEqual(snapshot["samples_recorded"]["audio"], 0)

    def test_enabled_wrappers_capture_callback_and_combined_durations(self):
        timing = callback_timing.CallbackTiming()
        observed = []
        with mock.patch(
            "callback_timing.time.perf_counter_ns",
            side_effect=[100, 700, 800, 1600],
        ), mock.patch.object(
            callback_timing, "CALLBACK_BUDGET_NS", 1000
        ), mock.patch.object(
            callback_timing, "HISTOGRAM_RESOLUTION_NS", 100
        ):
            audio_callback = timing.wrap_audio(
                lambda frames: observed.append(frames)
            )
            timebase_callback = timing.wrap_timebase(
                lambda state, frames, position, new_position: observed.append(
                    (state, frames, position, new_position)
                )
            )
            timing.handle_signal(10, None)
            audio_callback(64)
            timebase_callback(1, 64, "position", True)
            timing.handle_signal(10, None)
            snapshot = timing.snapshot()
        series = snapshot["series"]

        self.assertEqual(observed, [64, (1, 64, "position", True)])
        self.assertEqual(series["audio"]["mean_ns"], 600)
        self.assertEqual(series["audio"]["max_ns"], 600)
        self.assertEqual(series["audio"]["p95_ns"], 600)
        self.assertEqual(series["audio"]["over_50_percent"], 1)
        self.assertEqual(series["audio"]["over_75_percent"], 0)
        self.assertEqual(series["timebase"]["mean_ns"], 800)
        self.assertEqual(series["timebase"]["over_75_percent"], 1)
        self.assertEqual(series["timebase"]["over_100_percent"], 0)
        self.assertEqual(series["combined"]["mean_ns"], 1400)
        self.assertEqual(series["combined"]["over_100_percent"], 1)

    def test_full_ring_reports_dropped_samples(self):
        with mock.patch.object(callback_timing, "RING_CAPACITY", 1):
            timing = callback_timing.CallbackTiming()
            with mock.patch(
                "callback_timing.time.perf_counter_ns",
                side_effect=[100, 200, 300, 500],
            ):
                audio_callback = timing.wrap_audio(lambda _frames: None)
                timing.handle_signal(10, None)
                audio_callback(64)
                audio_callback(64)
                timing.handle_signal(10, None)
                snapshot = timing.snapshot()

        self.assertEqual(snapshot["series"]["audio"]["samples"], 1)
        self.assertEqual(snapshot["series"]["audio"]["dropped_samples"], 1)


if __name__ == "__main__":
    unittest.main()
