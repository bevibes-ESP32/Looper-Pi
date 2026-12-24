import sys
import threading
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "audio"))

import loop_timing


def loop(
    *,
    index=0,
    sync=True,
    playback_sync=True,
    length=2.5,
    position=0.0,
    cycle=2.5,
    state=4,
    waiting=False,
):
    return {
        "index": index,
        "sync": sync,
        "playback_sync": playback_sync,
        "loop_length": length,
        "loop_position": position,
        "cycle_len": cycle,
        "has_loop": True,
        "state": state,
        "waiting": waiting,
    }


def transport(
    *,
    tempo=120.0,
    beats_per_bar=4.0,
    beat_type=4.0,
    meter="4/4",
    bar=1,
    beat=1,
    tick=0,
    frame=0,
    running=True,
    state="rolling",
):
    return {
        "tempo": tempo,
        "beats_per_bar": beats_per_bar,
        "beat_type": beat_type,
        "meter": meter,
        "ticks_per_beat": 1920.0,
        "bar": bar,
        "beat": beat,
        "tick": tick,
        "frame": frame,
        "running": running,
        "state": state,
    }


class LoopTimingTests(unittest.TestCase):
    def make_tracker(self):
        return loop_timing.LoopTimingTracker()

    def test_free_loop_uses_seconds_fallback(self):
        tracker = self.make_tracker()
        result = tracker.analyze(
            loop(sync=True, playback_sync=False),
            transport(),
            -1.0,
            now=0.0,
        )

        self.assertEqual(result["mode"], "seconds")
        self.assertFalse(result["musical_sync"])
        self.assertEqual(result["fallback_reason"], "playback_sync_not_effective")

    def test_sync_disabled_uses_seconds_fallback(self):
        tracker = self.make_tracker()
        result = tracker.analyze(
            loop(sync=False, playback_sync=True),
            transport(),
            -1.0,
            now=0.0,
        )

        self.assertEqual(result["fallback_reason"], "sync_not_effective")

    def test_initial_nonzero_phase_is_rebased_and_confirmed_when_stable(self):
        tracker = self.make_tracker()
        initial = tracker.analyze(
            loop(position=1.0),
            transport(),
            -1.0,
            now=0.0,
        )
        stable = tracker.analyze(
            loop(position=1.0),
            transport(),
            -1.0,
            now=1.0,
        )

        self.assertEqual(initial["fallback_reason"], "phase_initializing")
        self.assertAlmostEqual(initial["phase_offset_seconds"], 1.0)
        self.assertEqual(stable["mode"], "musical")
        self.assertTrue(stable["phase_confirmed"])
        self.assertAlmostEqual(stable["phase_offset_seconds"], 0.0)

    def test_source_midi_internal_and_none_do_not_use_jack_phase(self):
        tracker = self.make_tracker()
        for source in (-3.0, -2.0, 0.0):
            with self.subTest(source=source):
                result = tracker.analyze(
                    loop(),
                    transport(),
                    source,
                    now=0.0,
                )
                self.assertEqual(result["mode"], "seconds")
                self.assertEqual(result["fallback_reason"], "sync_source_not_jack")

    def test_missing_bbt_is_distinguished_from_a_free_loop(self):
        tracker = self.make_tracker()
        result = tracker.analyze(
            loop(),
            transport() | {"beat_type": None},
            -1.0,
            now=0.0,
        )

        self.assertEqual(result["mode"], "seconds")
        self.assertEqual(result["fallback_reason"], "transport_bbt_unavailable")

    def test_bbt_loss_invalidates_the_existing_reference(self):
        tracker = self.make_tracker()
        tracker.analyze(loop(), transport(), -1.0, now=0.0)
        tracker.analyze(loop(), transport(), -1.0, now=1.0)
        lost = tracker.analyze(loop(), None, -1.0, now=2.0)
        restored = tracker.analyze(loop(), transport(), -1.0, now=3.0)

        self.assertEqual(lost["fallback_reason"], "transport_bbt_unavailable")
        self.assertEqual(restored["fallback_reason"], "phase_initializing")

    def test_stopped_transport_is_distinguished_from_missing_bbt(self):
        tracker = self.make_tracker()
        result = tracker.analyze(
            loop(),
            transport(running=False, state="stopped"),
            -1.0,
            now=0.0,
        )

        self.assertEqual(result["fallback_reason"], "transport_stopped")

    def test_pending_meter_change_invalidates_the_reference(self):
        tracker = self.make_tracker()
        tracker.analyze(loop(), transport(), -1.0, now=0.0)
        result = tracker.analyze(
            loop(),
            transport() | {
                "pending": {"meter": "3/4", "target_bar": 2}
            },
            -1.0,
            now=1.0,
        )

        self.assertEqual(result["fallback_reason"], "tempo_or_meter_pending")

    def test_progressive_drift_prevents_musical_confirmation(self):
        tracker = self.make_tracker()
        tracker.analyze(loop(position=0.0), transport(), -1.0, now=0.0)
        result = tracker.analyze(
            loop(position=0.1),
            transport(),
            -1.0,
            now=1.0,
        )

        self.assertEqual(result["mode"], "seconds")
        self.assertEqual(result["fallback_reason"], "phase_drift")
        self.assertAlmostEqual(result["drift_per_second"], 0.1)

    def test_drift_requires_a_minimum_observation_period(self):
        tracker = self.make_tracker()
        tracker.analyze(loop(position=0.0), transport(), -1.0, now=0.0)
        result = tracker.analyze(
            loop(position=0.1),
            transport(),
            -1.0,
            now=0.5,
        )

        self.assertEqual(result["mode"], "seconds")
        self.assertIsNone(result.get("drift_per_second"))

    def test_drift_window_works_with_frequent_polling(self):
        tracker = self.make_tracker()
        tracker.analyze(loop(position=0.0), transport(), -1.0, now=0.0)
        for sample in range(1, 10):
            tracker.analyze(
                loop(position=sample * 0.01),
                transport(),
                -1.0,
                now=sample * 0.1,
            )
        result = tracker.analyze(
            loop(position=0.1),
            transport(),
            -1.0,
            now=1.0,
        )

        self.assertEqual(result["fallback_reason"], "phase_drift")
        self.assertAlmostEqual(result["drift_per_second"], 0.1)

    def test_cyclic_phase_difference_wraps_at_half_cycle(self):
        self.assertAlmostEqual(
            loop_timing._phase_difference(2.49, 0.01, 2.5),
            -0.02,
        )

    def test_phase_lost_is_reported_after_a_large_discontinuity(self):
        tracker = self.make_tracker()
        tracker.analyze(loop(position=0.0), transport(), -1.0, now=0.0)
        result = tracker.analyze(
            loop(position=1.0),
            transport(),
            -1.0,
            now=1.0,
        )

        self.assertEqual(result["mode"], "seconds")
        self.assertEqual(result["fallback_reason"], "phase_lost")

    def test_tempo_change_invalidates_reference_and_waits_for_stability(self):
        tracker = self.make_tracker()
        tracker.analyze(loop(), transport(), -1.0, now=0.0)
        tracker.analyze(loop(), transport(), -1.0, now=1.0)
        changed = tracker.analyze(
            loop(length=2.6666667, cycle=2.6666667),
            transport(tempo=90.0, meter="4/4"),
            -1.0,
            now=2.0,
        )
        waiting = tracker.analyze(
            loop(length=2.6666667, cycle=2.6666667),
            transport(tempo=90.0, meter="4/4"),
            -1.0,
            now=2.1,
        )
        initializing = tracker.analyze(
            loop(length=2.6666667, cycle=2.6666667),
            transport(tempo=90.0, meter="4/4"),
            -1.0,
            now=2.6,
        )
        stable = tracker.analyze(
            loop(length=2.6666667, cycle=2.6666667),
            transport(tempo=90.0, meter="4/4"),
            -1.0,
            now=3.2,
        )

        self.assertEqual(changed["fallback_reason"], "tempo_or_meter_changed")
        self.assertEqual(waiting["fallback_reason"], "tempo_or_meter_changed")
        self.assertEqual(initializing["fallback_reason"], "phase_initializing")
        self.assertEqual(stable["mode"], "musical")

    def test_transport_restart_rebases_the_loop_reference(self):
        tracker = self.make_tracker()
        tracker.analyze(loop(), transport(frame=100), -1.0, now=0.0)
        restarted = tracker.analyze(
            loop(),
            transport(frame=0),
            -1.0,
            now=1.0,
        )

        self.assertEqual(restarted["fallback_reason"], "transport_restarted")

    def test_sync_change_hot_invalidates_the_reference(self):
        tracker = self.make_tracker()
        tracker.analyze(loop(), transport(), -1.0, now=0.0)
        changed = tracker.analyze(
            loop(),
            transport(),
            -2.0,
            now=1.0,
        )

        self.assertEqual(changed["fallback_reason"], "sync_source_not_jack")

    def test_four_loops_are_timed_independently(self):
        tracker = self.make_tracker()
        loops = [
            loop(index=0, length=2.5, cycle=2.5),
            loop(index=1, length=4.0, cycle=4.0),
            loop(index=2, length=1.25, cycle=1.25),
            loop(index=3, length=2.5, cycle=2.5),
        ]
        for item in loops:
            tracker.analyze(item, transport(), -1.0, now=0.0)
        results = [
            tracker.analyze(item, transport(), -1.0, now=1.0)
            for item in loops
        ]

        self.assertEqual(
            [item["mode"] for item in results],
            ["musical", "musical", "seconds", "musical"],
        )
        self.assertEqual(results[1]["duration_bars"], 2)

    def test_confirmed_position_and_length_use_the_active_meter(self):
        cases = (
            (
                "4/4",
                4.0,
                4.0,
                2.0,
                1.0,
                1,
                3,
            ),
            (
                "6/8",
                6.0,
                8.0,
                3.0,
                1.5,
                1,
                4,
            ),
        )
        for meter, beats_per_bar, beat_type, length, position, bar, beat in cases:
            with self.subTest(meter=meter):
                tracker = self.make_tracker()
                item = loop(length=length, position=position, cycle=length)
                active_transport = transport(
                    meter=meter,
                    beats_per_bar=beats_per_bar,
                    beat_type=beat_type,
                )
                tracker.analyze(item, active_transport, -1.0, now=0.0)
                timing = tracker.analyze(
                    item,
                    active_transport,
                    -1.0,
                    now=1.0,
                )
                self.assertEqual(timing["meter"], meter)
                self.assertEqual(timing["beats_per_bar"], beats_per_bar)
                self.assertEqual(timing["duration_bars"], 1)
                self.assertEqual(timing["position_bar"], bar)
                self.assertEqual(timing["position_beat"], beat)

    def test_concurrent_web_status_updates_are_serialized(self):
        tracker = loop_timing.LoopTimingTracker()
        barrier = threading.Barrier(5)
        failures = []

        def worker(index):
            try:
                barrier.wait(timeout=2)
                for _ in range(20):
                    tracker.analyze(
                        loop(index=index),
                        transport(),
                        -1.0,
                        now=0.0,
                    )
            except Exception as exc:
                failures.append(exc)

        threads = [
            threading.Thread(target=worker, args=(index,))
            for index in range(4)
        ]
        for thread in threads:
            thread.start()
        barrier.wait(timeout=2)
        for thread in threads:
            thread.join(timeout=3)

        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(failures, [])


if __name__ == "__main__":
    unittest.main()
