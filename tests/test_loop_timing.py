import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "audio"))

import loop_timing


def loop(
    *,
    sync=True,
    playback_sync=True,
    length=2.5,
    position=0.0,
    cycle=2.5,
):
    return {
        "index": 0,
        "sync": sync,
        "playback_sync": playback_sync,
        "loop_length": length,
        "loop_position": position,
        "cycle_len": cycle,
        "has_loop": True,
    }


def transport(
    *,
    tempo=120.0,
    beats_per_bar=4.0,
    beat_type=4.0,
    bar=1,
    beat=1,
    tick=0,
):
    return {
        "tempo": tempo,
        "beats_per_bar": beats_per_bar,
        "beat_type": beat_type,
        "ticks_per_beat": 1920.0,
        "bar": bar,
        "beat": beat,
        "tick": tick,
    }


class LoopTimingTests(unittest.TestCase):
    def test_free_loop_uses_seconds_fallback(self):
        result = loop_timing.analyze_loop_timing(
            loop(sync=True, playback_sync=False),
            transport(),
            -1.0,
        )

        self.assertEqual(result["mode"], "seconds")
        self.assertFalse(result["musical_sync"])
        self.assertEqual(result["fallback_reason"], "playback_sync_not_effective")

    def test_effective_sync_displays_musical_duration_and_position(self):
        result = loop_timing.analyze_loop_timing(
            loop(position=0.0),
            transport(),
            -1.0,
        )

        self.assertEqual(result["mode"], "musical")
        self.assertTrue(result["musical_sync"])
        self.assertEqual(result["duration_beats"], 5)
        self.assertEqual(result["duration_bars"], 1)
        self.assertEqual(result["duration_remainder_beats"], 1)
        self.assertEqual(result["position_bar"], 1)
        self.assertEqual(result["position_beat"], 1)

    def test_quantize_without_playback_sync_does_not_force_musical_mode(self):
        result = loop_timing.analyze_loop_timing(
            loop(sync=True, playback_sync=False),
            transport(),
            -1.0,
        )

        self.assertEqual(result["mode"], "seconds")

    def test_phase_mismatch_falls_back_to_seconds(self):
        result = loop_timing.analyze_loop_timing(
            loop(position=1.0),
            transport(),
            -1.0,
        )

        self.assertEqual(result["mode"], "seconds")
        self.assertEqual(result["fallback_reason"], "phase_mismatch")
        self.assertAlmostEqual(result["phase_offset_seconds"], 1.0)

    def test_tempo_and_meter_changes_use_the_observed_bbt(self):
        result = loop_timing.analyze_loop_timing(
            loop(length=1.5, cycle=1.5, position=0.0),
            transport(tempo=120.0, beats_per_bar=3.0, beat_type=4.0),
            -1.0,
        )

        self.assertEqual(result["mode"], "musical")
        self.assertEqual(result["duration_bars"], 1)
        self.assertEqual(result["duration_remainder_beats"], 0)
        self.assertEqual(result["beats_per_bar"], 3.0)

    def test_non_musical_duration_falls_back_to_seconds(self):
        result = loop_timing.analyze_loop_timing(
            loop(length=2.6, cycle=2.6),
            transport(),
            -1.0,
        )

        self.assertEqual(result["mode"], "seconds")
        self.assertEqual(result["fallback_reason"], "duration_not_musical")

    def test_cycle_length_change_falls_back_to_seconds(self):
        result = loop_timing.analyze_loop_timing(
            loop(length=2.5, cycle=2.0),
            transport(),
            -1.0,
        )

        self.assertEqual(result["mode"], "seconds")
        self.assertEqual(result["fallback_reason"], "cycle_length_mismatch")

    def test_four_loops_are_timed_independently(self):
        loops = [
            loop(length=2.5, cycle=2.5),
            loop(length=4.0, cycle=4.0),
            loop(length=1.25, cycle=1.25),
            loop(length=2.5, cycle=2.5),
        ]

        results = [
            loop_timing.analyze_loop_timing(item, transport(), -1.0)
            for item in loops
        ]

        self.assertEqual(
            [item["mode"] for item in results],
            ["musical", "musical", "seconds", "musical"],
        )
        self.assertEqual(results[1]["duration_bars"], 2)
        self.assertEqual(results[1]["duration_remainder_beats"], 0)


if __name__ == "__main__":
    unittest.main()
