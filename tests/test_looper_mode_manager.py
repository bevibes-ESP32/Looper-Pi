import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "audio"))

import looper_mode_manager
import sooperlooper_control


class LooperModeManagerTests(unittest.TestCase):
    def make_sync_manager(self, preferences, loop_sync, runtime_sync):
        settings = sooperlooper_control.default_sooperlooper_settings()
        settings["loop_sync"] = loop_sync
        for index, preference in enumerate(preferences):
            settings["loops"][index]["sync"] = preference
        runtime = list(runtime_sync)
        client = mock.Mock()
        client.status.side_effect = lambda: {
            "loops": [
                {"index": index, "sync": runtime[index]}
                for index in range(len(runtime))
            ]
        }

        def set_sync(index, enabled):
            runtime[index] = enabled

        client.set_sync.side_effect = set_sync
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: settings.update(value),
            factory=lambda: client,
        )
        return manager, settings, runtime, client

    def make_phrase_manager(self, now, status, client):
        client.status.return_value = status
        return looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
            clock=lambda: now[0],
        )

    def test_switching_to_single_keeps_lowest_playing_track(self):
        status = {
            "loops": [
                {"index": 0, "state": 4},
                {"index": 1, "state": 4},
                {"index": 2, "state": 0},
                {"index": 3, "state": 0},
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        def mute(index, command):
            if command == "mute_on":
                next(loop for loop in status["loops"] if loop["index"] == index)["state"] = 10
        client.hit.side_effect = mute
        settings = sooperlooper_control.default_sooperlooper_settings()
        with tempfile.TemporaryDirectory() as directory:
            manager = looper_mode_manager.LooperModeManager(
                load_settings=lambda: settings,
                save_settings=lambda value: None,
                factory=lambda: client,
            )
            result = manager.set_play_mode("single")

        self.assertTrue(result["confirmed"])
        client.hit.assert_any_call(1, "mute_on")
        self.assertFalse(any(call.args == (0, "mute_on") for call in client.hit.call_args_list))

    def test_mode_change_during_recording_is_rejected(self):
        client = mock.Mock()
        client.status.return_value = {
            "loops": [{"index": 0, "state": 2}] + [
                {"index": index, "state": 0} for index in range(1, 4)
            ]
        }
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
        )
        with self.assertRaises(RuntimeError):
            manager.set_play_mode("single")

    def test_record_confirms_other_track_mutes_before_recording(self):
        status = {
            "loops": [
                {"index": index, "state": 4 if index == 0 else 0,
                 "next_state": -1, "has_loop": True}
                for index in range(4)
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        def hit(index, command):
            loop = status["loops"][index]
            if command == "mute_on":
                loop["state"] = 10
            elif command == "record":
                loop["state"] = 2
        client.hit.side_effect = hit
        settings = sooperlooper_control.default_sooperlooper_settings()
        settings["play_mode"] = "single"
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: None,
            factory=lambda: client,
        )
        result = manager.record(2)
        self.assertTrue(result["confirmed"])
        mute_positions = [call for call in client.hit.call_args_list if call.args[1] == "mute_on"]
        record_position = client.hit.call_args_list.index(mock.call(2, "record"))
        self.assertGreaterEqual(record_position, len(mute_positions))

    def test_record_stops_when_another_track_cannot_be_muted(self):
        status = {
            "loops": [
                {"index": index, "state": 4 if index == 0 else 0,
                 "next_state": -1, "has_loop": True}
                for index in range(4)
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        client.hit.return_value = None
        settings = sooperlooper_control.default_sooperlooper_settings()
        settings["play_mode"] = "single"
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: None,
            factory=lambda: client,
        )
        result = manager.record(2)
        self.assertFalse(result["confirmed"])
        self.assertEqual(result["status"], "partial_failure")
        self.assertNotIn(mock.call(2, "record"), client.hit.call_args_list)

    def test_overdub_confirms_other_track_mutes_before_overdub(self):
        status = {
            "loops": [
                {"index": index, "state": 4 if index in {0, 2} else 0,
                 "next_state": -1, "has_loop": True}
                for index in range(4)
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        def hit(index, command):
            if command == "mute_on":
                status["loops"][index]["state"] = 10
            elif command == "overdub":
                status["loops"][index]["state"] = 5
        client.hit.side_effect = hit
        settings = sooperlooper_control.default_sooperlooper_settings()
        settings["play_mode"] = "single"
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: None,
            factory=lambda: client,
        )
        result = manager.overdub(2)
        self.assertTrue(result["confirmed"])
        overdub_position = client.hit.call_args_list.index(mock.call(2, "overdub"))
        self.assertLess(
            client.hit.call_args_list.index(mock.call(0, "mute_on")),
            overdub_position,
        )

    def test_play_mutes_and_confirms_other_active_track_before_starting(self):
        status = {
            "loops": [
                {"index": index, "state": 4 if index == 0 else 0,
                 "next_state": -1, "waiting": False, "has_loop": True}
                for index in range(4)
            ]
        }
        client = mock.Mock()
        client.status.return_value = status

        def hit(index, command):
            status["loops"][index]["state"] = 10 if command == "mute_on" else 4

        client.hit.side_effect = hit
        settings = sooperlooper_control.default_sooperlooper_settings()
        settings["play_mode"] = "single"
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: settings.update(value),
            factory=lambda: client,
        )

        result = manager.play(2)

        self.assertTrue(result["confirmed"])
        self.assertLess(
            client.hit.call_args_list.index(mock.call(0, "mute_on")),
            client.hit.call_args_list.index(mock.call(2, "mute_off")),
        )
        self.assertEqual(
            [loop["index"] for loop in status["loops"] if loop["state"] == 4],
            [2],
        )

    def test_single_play_does_not_start_when_another_loop_has_pending_playback(self):
        status = {
            "loops": [
                {"index": index, "state": 10 if index == 0 else 0,
                 "next_state": 4 if index == 0 else -1,
                 "waiting": index == 0, "has_loop": True}
                for index in range(4)
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        settings = sooperlooper_control.default_sooperlooper_settings()
        settings["play_mode"] = "single"
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: settings.update(value),
            factory=lambda: client,
        )

        result = manager.play(2)

        self.assertFalse(result["confirmed"])
        self.assertEqual(result["status"], "partial_failure")
        self.assertEqual(result["failed_tracks"], [0])
        self.assertNotIn(mock.call(2, "mute_off"), client.hit.call_args_list)

    def test_record_refuses_to_start_while_another_loop_is_recording(self):
        status = {
            "loops": [
                {"index": index, "state": 2 if index == 0 else 0,
                 "next_state": -1, "waiting": False, "has_loop": True}
                for index in range(4)
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        settings = sooperlooper_control.default_sooperlooper_settings()
        settings["play_mode"] = "single"
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: settings.update(value),
            factory=lambda: client,
        )

        result = manager.record(2)

        self.assertEqual(result["status"], "partial_failure")
        self.assertEqual(result["failed_tracks"], [0])
        self.assertNotIn(mock.call(2, "record"), client.hit.call_args_list)

    def test_single_to_multi_preserves_playback_without_muting_loops(self):
        status = {
            "loops": [
                {"index": index, "state": 4 if index == 0 else 0,
                 "next_state": -1, "waiting": False, "has_loop": True}
                for index in range(4)
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        settings = sooperlooper_control.default_sooperlooper_settings()
        settings["play_mode"] = "single"
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: settings.update(value),
            factory=lambda: client,
        )

        result = manager.set_play_mode("multi")

        self.assertTrue(result["confirmed"])
        self.assertEqual(settings["play_mode"], "multi")
        client.hit.assert_not_called()

    def test_stopping_an_inactive_single_loop_preserves_active_playback(self):
        status = {
            "loops": [
                {"index": index, "state": 4 if index == 0 else 0,
                 "next_state": -1, "waiting": False, "has_loop": True}
                for index in range(4)
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        client.hit.side_effect = lambda index, command: (
            status["loops"][index].update(state=14)
            if command == "pause"
            else None
        )
        settings = sooperlooper_control.default_sooperlooper_settings()
        settings["play_mode"] = "single"
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: settings.update(value),
            factory=lambda: client,
        )

        result = manager.stop(2)

        self.assertTrue(result["confirmed"])
        self.assertNotIn(mock.call(0, "mute_on"), client.hit.call_args_list)
        self.assertEqual(status["loops"][0]["state"], 4)
        client.hit.assert_called_once_with(2, "pause")

    def test_multi_to_single_mutes_pending_playback_before_confirming_mode(self):
        status = {
            "loops": [
                {"index": 0, "state": 4, "next_state": -1,
                 "waiting": False, "has_loop": True},
                {"index": 1, "state": 10, "next_state": 4,
                 "waiting": True, "has_loop": True},
                {"index": 2, "state": 0, "next_state": -1,
                 "waiting": False, "has_loop": True},
                {"index": 3, "state": 0, "next_state": -1,
                 "waiting": False, "has_loop": True},
            ]
        }
        client = mock.Mock()
        client.status.return_value = status

        def hit(index, command):
            if command == "mute_on":
                status["loops"][index].update(
                    state=10, next_state=-1, waiting=False
                )

        client.hit.side_effect = hit
        settings = sooperlooper_control.default_sooperlooper_settings()
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: settings.update(value),
            factory=lambda: client,
        )

        result = manager.set_play_mode("single")

        self.assertTrue(result["confirmed"])
        self.assertEqual(settings["play_mode"], "single")
        client.hit.assert_called_once_with(1, "mute_on")
        self.assertEqual(
            [loop["index"] for loop in status["loops"] if loop["state"] == 4],
            [0],
        )

    def test_play_mode_cannot_change_during_pending_phrase_transition(self):
        status = {
            "loops": [
                {"index": 0, "state": 4, "next_state": -1,
                 "waiting": False, "loop_position": 0.0,
                 "cycle_len": 1.0, "has_loop": True},
                {"index": 1, "state": 0, "next_state": -1,
                 "waiting": False, "loop_position": 0.0,
                 "cycle_len": 1.0, "has_loop": True},
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        settings = sooperlooper_control.default_sooperlooper_settings()
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: settings.update(value),
            factory=lambda: client,
        )
        manager.request_phrase_change(0, 1)

        with self.assertRaises(RuntimeError):
            manager.set_play_mode("single")

        self.assertEqual(settings["play_mode"], "multi")
        client.hit.assert_not_called()

    def test_concurrent_single_play_requests_never_leave_two_loops_active(self):
        status = {
            "loops": [
                {"index": index, "state": 0, "next_state": -1,
                 "waiting": False, "has_loop": True}
                for index in range(4)
            ]
        }
        client = mock.Mock()
        client.status.return_value = status

        def hit(index, command):
            status["loops"][index]["state"] = 10 if command == "mute_on" else 4

        client.hit.side_effect = hit
        settings = sooperlooper_control.default_sooperlooper_settings()
        settings["play_mode"] = "single"
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: settings.update(value),
            factory=lambda: client,
        )
        barrier = threading.Barrier(3)
        results = []

        def play(index):
            barrier.wait()
            results.append(manager.play(index))

        threads = [
            threading.Thread(target=play, args=(index,))
            for index in (0, 1)
        ]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join(timeout=2)

        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertTrue(all(result["confirmed"] for result in results))
        self.assertEqual(
            [loop["index"] for loop in status["loops"] if loop["state"] == 4],
            [results[-1]["playing"]],
        )

    def test_configuration_changes_use_the_transactional_settings_callback(self):
        settings = sooperlooper_control.default_sooperlooper_settings()
        status = {
            "sync_source": settings["sync_source"],
            "loops": [
                {
                    "index": index,
                    "state": 0,
                    "next_state": -1,
                    "waiting": False,
                    "sync": False,
                    "playback_sync": False,
                    "quantize": 0,
                    "round": False,
                    "relative_sync": False,
                    "has_loop": True,
                }
                for index in range(4)
            ],
        }
        client = mock.Mock()
        client.status.return_value = status
        client.set_global.side_effect = lambda name, value: status.update({name: value})
        client.set_quantize.side_effect = (
            lambda index, value: status["loops"][index].update(quantize=value)
        )
        client.set_sync.side_effect = (
            lambda index, value: status["loops"][index].update(sync=value)
        )
        updates = []

        def update_settings(mutator):
            updated = mutator(settings)
            settings.update(updated)
            updates.append(dict(settings))
            return settings

        legacy_save = mock.Mock()
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=legacy_save,
            factory=lambda: client,
            update_settings=update_settings,
        )

        self.assertTrue(manager.set_play_mode("single")["persisted"])
        self.assertTrue(manager.set_phrase_change("loop_end")["persisted"])
        self.assertTrue(manager.set_sync_source(-2.0)["persisted"])
        self.assertTrue(manager.set_sync_control(0, "quantize", 2)["persisted"])
        self.assertTrue(manager.set_loop_sync(True)["persisted"])

        self.assertGreaterEqual(len(updates), 5)
        self.assertEqual(settings["play_mode"], "single")
        self.assertEqual(settings["phrase_change"], "loop_end")
        self.assertEqual(settings["sync_source"], -2.0)
        self.assertEqual(settings["loops"][0]["quantize"], 2)
        self.assertTrue(settings["loop_sync"])
        legacy_save.assert_not_called()

    def test_sync_source_reports_uncertain_runtime_when_readback_is_unavailable(self):
        settings = sooperlooper_control.default_sooperlooper_settings()
        client = mock.Mock()
        client.status.side_effect = sooperlooper_control.SooperLooperError("OSC offline")
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: settings.update(value),
            factory=lambda: client,
        )

        result = manager.set_sync_source(-2.0)

        self.assertEqual(result["status"], "recovery_required")
        self.assertFalse(result["observed"])
        self.assertIn("OSC offline", result["error"])
        self.assertEqual(settings["sync_source"], -1.0)

    def test_loop_end_is_cancelled_before_execution(self):
        client = mock.Mock()
        status = {
            "loops": [
                {"index": 0, "state": 4, "loop_position": 0.0,
                 "cycle_len": 1.0, "has_loop": True},
                {"index": 1, "state": 0, "loop_position": 0.0,
                 "cycle_len": 1.0, "has_loop": True},
            ]
        }
        client.status.return_value = status
        settings = sooperlooper_control.default_sooperlooper_settings()
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: None,
            factory=lambda: client,
        )
        pending = manager.request_phrase_change(0, 1)
        self.assertEqual(pending["status"], "pending")
        cancelled = manager.cancel_phrase_change()
        self.assertTrue(cancelled["observed"])
        manager.reconcile_pending_phrase()
        client.hit.assert_not_called()

    def test_loop_end_can_be_cancelled_immediately_before_boundary(self):
        now = [0.0]
        status = {
            "loops": [
                {"index": 0, "state": 4, "loop_position": 0.0,
                 "cycle_len": 1.0, "has_loop": True},
                {"index": 1, "state": 0, "loop_position": 0.0,
                 "cycle_len": 1.0, "has_loop": True},
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
            clock=lambda: now[0],
        )
        manager.request_phrase_change(0, 1)
        now[0] = 0.99
        self.assertEqual(
            manager.cancel_phrase_change()["status"],
            "cancelled",
        )
        now[0] = 1.0
        self.assertEqual(manager.reconcile_pending_phrase()["status"], "idle")
        client.hit.assert_not_called()

    def test_loop_end_short_loop_wrap_executes_once(self):
        now = [0.0]
        status = {
            "loops": [
                {"index": 0, "state": 4, "next_state": -1,
                 "loop_position": 0.35, "cycle_len": 0.40, "has_loop": True},
                {"index": 1, "state": 0, "next_state": -1,
                 "loop_position": 0.0, "cycle_len": 0.40, "has_loop": True},
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        def hit(index, command):
            if command == "mute_on":
                status["loops"][index]["state"] = 10
            elif command == "mute_off":
                status["loops"][index]["state"] = 4
        client.hit.side_effect = hit
        settings = sooperlooper_control.default_sooperlooper_settings()
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: None,
            factory=lambda: client,
            clock=lambda: now[0],
        )
        manager.request_phrase_change(0, 1)
        self.assertEqual(manager.reconcile_pending_phrase()["reason"], "waiting_boundary")
        now[0] = 0.2
        status["loops"][0]["loop_position"] = 0.05
        self.assertEqual(manager.reconcile_pending_phrase()["reason"], "source_mute_sent")
        self.assertEqual(manager.reconcile_pending_phrase()["reason"], "target_unmute_sent")
        result = manager.reconcile_pending_phrase()
        self.assertEqual(result["status"], "runtime_applied")
        self.assertEqual(manager.reconcile_pending_phrase()["status"], "idle")
        self.assertEqual(
            sum(call.args == (0, "mute_on") for call in client.hit.call_args_list),
            1,
        )
        self.assertEqual(
            sum(call.args == (1, "mute_off") for call in client.hit.call_args_list),
            1,
        )

    def test_loop_end_long_cycle_does_not_use_eight_second_timeout(self):
        now = [0.0]
        status = {
            "loops": [
                {"index": 0, "state": 4, "loop_position": 1.0,
                 "cycle_len": 60.0, "has_loop": True},
                {"index": 1, "state": 0, "loop_position": 0.0,
                 "cycle_len": 60.0, "has_loop": True},
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
            clock=lambda: now[0],
        )
        manager.request_phrase_change(0, 1)
        now[0] = 9.0
        status["loops"][0]["loop_position"] = 10.0
        self.assertEqual(
            manager.reconcile_pending_phrase()["reason"],
            "waiting_boundary",
        )
        now[0] = 60.0
        status["loops"][0]["loop_position"] = 1.0
        self.assertEqual(
            manager.reconcile_pending_phrase()["reason"],
            "source_mute_sent",
        )
        client.hit.assert_called_once_with(0, "mute_on")

    def test_loop_end_shorter_than_poll_interval_uses_elapsed_boundary(self):
        now = [0.0]
        status = {
            "loops": [
                {"index": 0, "state": 4, "loop_position": 0.0,
                 "cycle_len": 0.02, "has_loop": True},
                {"index": 1, "state": 0, "loop_position": 0.0,
                 "cycle_len": 0.02, "has_loop": True},
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
            clock=lambda: now[0],
        )
        manager.request_phrase_change(0, 1)
        now[0] = 0.05
        self.assertEqual(
            manager.reconcile_pending_phrase()["reason"],
            "source_mute_sent",
        )
        client.hit.assert_called_once_with(0, "mute_on")

    def test_loop_end_delayed_poll_detects_complete_cycle(self):
        now = [0.0]
        status = {
            "loops": [
                {"index": 0, "state": 4, "loop_position": 4.0,
                 "cycle_len": 40.0, "has_loop": True},
                {"index": 1, "state": 0, "loop_position": 0.0,
                 "cycle_len": 40.0, "has_loop": True},
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
            clock=lambda: now[0],
        )
        manager.request_phrase_change(0, 1)
        now[0] = 40.0
        self.assertEqual(
            manager.reconcile_pending_phrase()["reason"],
            "source_mute_sent",
        )
        client.hit.assert_called_once_with(0, "mute_on")

    def test_loop_end_rebases_after_cycle_length_change_and_position_reset(self):
        now = [0.0]
        status = {
            "loops": [
                {"index": 0, "state": 4, "loop_position": 3.0,
                 "cycle_len": 10.0, "has_loop": True},
                {"index": 1, "state": 0, "loop_position": 0.0,
                 "cycle_len": 10.0, "has_loop": True},
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
            clock=lambda: now[0],
        )
        manager.request_phrase_change(0, 1)
        now[0] = 1.0
        status["loops"][0]["loop_position"] = 0.0
        self.assertEqual(
            manager.reconcile_pending_phrase()["reason"],
            "position_discontinuity",
        )
        status["loops"][0]["cycle_len"] = 20.0
        self.assertEqual(
            manager.reconcile_pending_phrase()["reason"],
            "cycle_changed",
        )
        self.assertEqual(manager.status()["settings"]["play_mode"], "multi")
        client.hit.assert_not_called()

    def test_loop_end_pauses_timeout_during_osc_outage(self):
        now = [0.0]
        status = {
            "loops": [
                {"index": 0, "state": 4, "loop_position": 0.0,
                 "cycle_len": 30.0, "has_loop": True},
                {"index": 1, "state": 0, "loop_position": 0.0,
                 "cycle_len": 30.0, "has_loop": True},
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
            clock=lambda: now[0],
        )
        manager.request_phrase_change(0, 1)
        now[0] = 10.0
        client.status.side_effect = OSError("OSC unavailable")
        self.assertEqual(manager.reconcile_pending_phrase()["reason"], "unavailable")
        now[0] = 50.0
        client.status.side_effect = None
        client.status.return_value = status
        self.assertEqual(
            manager.reconcile_pending_phrase()["reason"],
            "recovered_after_outage",
        )
        client.hit.assert_not_called()

    def test_loop_end_times_out_when_source_position_stays_frozen(self):
        now = [0.0]
        status = {
            "loops": [
                {"index": 0, "state": 4, "loop_position": 0.0,
                 "cycle_len": 1.0, "has_loop": True},
                {"index": 1, "state": 0, "loop_position": 0.0,
                 "cycle_len": 1.0, "has_loop": True},
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
            clock=lambda: now[0],
        )
        manager.request_phrase_change(0, 1)
        now[0] = 0.5
        manager.reconcile_pending_phrase()
        now[0] = 1.1
        manager.reconcile_pending_phrase()
        now[0] = 1.7
        manager.reconcile_pending_phrase()
        now[0] = 2.3
        manager.reconcile_pending_phrase()
        now[0] = 2.9
        manager.reconcile_pending_phrase()
        now[0] = 3.1
        result = manager.reconcile_pending_phrase()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "boundary_timeout")
        client.hit.assert_not_called()

    def test_loop_end_waits_through_transport_stop_and_rebases_on_restart(self):
        now = [0.0]
        transport = [{"running": True}]
        status = {
            "sync_source": -1.0,
            "loops": [
                {"index": 0, "state": 4, "loop_position": 0.0,
                 "cycle_len": 20.0, "has_loop": True},
                {"index": 1, "state": 0, "loop_position": 0.0,
                 "cycle_len": 20.0, "has_loop": True},
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
            clock=lambda: now[0],
            transport_status=lambda: transport[0],
        )
        manager.request_phrase_change(0, 1)
        transport[0] = {"running": False}
        now[0] = 15.0
        self.assertEqual(
            manager.reconcile_pending_phrase()["reason"],
            "transport_stopped",
        )
        transport[0] = {"running": True}
        status["loops"][0]["loop_position"] = 15.0
        now[0] = 30.0
        self.assertEqual(
            manager.reconcile_pending_phrase()["reason"],
            "transport_resumed",
        )
        self.assertEqual(
            manager.pending_phrase()["phase"],
            "waiting_boundary",
        )
        client.hit.assert_not_called()

    def test_loop_end_cannot_be_cancelled_after_source_mute_is_sent(self):
        now = [0.0]
        status = {
            "sync_source": 0.0,
            "loops": [
                {"index": 0, "state": 4, "loop_position": 0.9,
                 "cycle_len": 1.0, "has_loop": True},
                {"index": 1, "state": 0, "loop_position": 0.0,
                 "cycle_len": 1.0, "has_loop": True},
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        def hit(index, command):
            if command == "mute_on":
                status["loops"][index]["state"] = 10
        client.hit.side_effect = hit
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
            clock=lambda: now[0],
        )
        manager.request_phrase_change(0, 1)
        now[0] = 0.2
        status["loops"][0]["loop_position"] = 0.1
        self.assertEqual(
            manager.reconcile_pending_phrase()["reason"],
            "source_mute_sent",
        )
        cancelled = manager.cancel_phrase_change()
        self.assertEqual(cancelled["status"], "recovery_required")
        self.assertTrue(manager.pending_phrase())
        self.assertEqual(manager.reconcile_pending_phrase()["reason"], "target_unmute_sent")
        self.assertEqual(
            sum(call.args == (0, "mute_on") for call in client.hit.call_args_list),
            1,
        )

    def test_loop_end_recovers_when_source_mute_error_happens_after_execution(self):
        now = [0.0]
        status = {
            "sync_source": 0.0,
            "loops": [
                {"index": 0, "state": 4, "loop_position": 0.15,
                 "cycle_len": 0.2, "has_loop": True},
                {"index": 1, "state": 0, "loop_position": 0.0,
                 "cycle_len": 0.2, "has_loop": True},
            ]
        }
        client = mock.Mock()

        def hit(index, command):
            if command == "mute_on":
                status["loops"][index]["state"] = 10
                raise OSError("OSC reply lost after execution")
            if command == "mute_off":
                status["loops"][index]["state"] = 4

        client.hit.side_effect = hit
        manager = self.make_phrase_manager(now, status, client)
        manager.request_phrase_change(0, 1)
        now[0] = 0.1
        status["loops"][0]["loop_position"] = 0.05
        self.assertEqual(
            manager.reconcile_pending_phrase()["status"],
            "recovery_required",
        )
        self.assertEqual(
            manager.reconcile_pending_phrase()["reason"],
            "target_unmute_sent",
        )
        self.assertEqual(
            manager.reconcile_pending_phrase()["status"],
            "runtime_applied",
        )
        self.assertEqual(
            sum(call.args == (0, "mute_on") for call in client.hit.call_args_list),
            1,
        )

    def test_loop_end_does_not_retry_unobserved_source_mute_command(self):
        now = [0.0]
        status = {
            "sync_source": 0.0,
            "loops": [
                {"index": 0, "state": 4, "loop_position": 0.15,
                 "cycle_len": 0.2, "has_loop": True},
                {"index": 1, "state": 0, "loop_position": 0.0,
                 "cycle_len": 0.2, "has_loop": True},
            ]
        }
        client = mock.Mock()
        client.hit.side_effect = OSError("OSC outcome uncertain")
        manager = self.make_phrase_manager(now, status, client)
        manager.request_phrase_change(0, 1)
        now[0] = 0.1
        status["loops"][0]["loop_position"] = 0.05
        self.assertEqual(
            manager.reconcile_pending_phrase()["status"],
            "recovery_required",
        )
        now[0] = 1.2
        result = manager.reconcile_pending_phrase()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "source_mute_not_observed")
        self.assertEqual(client.hit.call_count, 1)

    def test_loop_end_confirms_target_after_uncertain_unmute_execution(self):
        now = [0.0]
        status = {
            "sync_source": 0.0,
            "loops": [
                {"index": 0, "state": 4, "loop_position": 0.15,
                 "cycle_len": 0.2, "has_loop": True},
                {"index": 1, "state": 0, "loop_position": 0.0,
                 "cycle_len": 0.2, "has_loop": True},
            ]
        }
        client = mock.Mock()

        def hit(index, command):
            if command == "mute_on":
                status["loops"][index]["state"] = 10
            elif command == "mute_off":
                status["loops"][index]["state"] = 4
                raise OSError("OSC reply lost after execution")

        client.hit.side_effect = hit
        manager = self.make_phrase_manager(now, status, client)
        manager.request_phrase_change(0, 1)
        now[0] = 0.1
        status["loops"][0]["loop_position"] = 0.05
        manager.reconcile_pending_phrase()
        self.assertEqual(
            manager.reconcile_pending_phrase()["status"],
            "recovery_required",
        )
        self.assertEqual(
            manager.reconcile_pending_phrase()["status"],
            "runtime_applied",
        )
        self.assertEqual(
            sum(call.args == (1, "mute_off") for call in client.hit.call_args_list),
            1,
        )

    def test_loop_end_restores_source_after_unconfirmed_target_then_reports_partial(self):
        now = [0.0]
        status = {
            "sync_source": 0.0,
            "loops": [
                {"index": 0, "state": 4, "loop_position": 0.15,
                 "cycle_len": 0.2, "has_loop": True},
                {"index": 1, "state": 0, "loop_position": 0.0,
                 "cycle_len": 0.2, "has_loop": True},
            ]
        }
        client = mock.Mock()

        def hit(index, command):
            if command == "mute_on" and index == 0:
                status["loops"][0]["state"] = 10
            elif command == "mute_off" and index == 0:
                status["loops"][0]["state"] = 4
            elif command == "mute_off" and index == 1:
                raise OSError("target did not accept unmute")

        client.hit.side_effect = hit
        manager = self.make_phrase_manager(now, status, client)
        manager.request_phrase_change(0, 1)
        now[0] = 0.1
        status["loops"][0]["loop_position"] = 0.05
        manager.reconcile_pending_phrase()
        manager.reconcile_pending_phrase()
        now[0] = 1.2
        self.assertEqual(
            manager.reconcile_pending_phrase()["reason"],
            "restoring_source_after_target_failure",
        )
        result = manager.reconcile_pending_phrase()
        self.assertEqual(result["status"], "partial_failure")
        self.assertEqual(result["reason"], "target_play_not_observed_source_restored")
        self.assertEqual(
            sum(call.args == (1, "mute_off") for call in client.hit.call_args_list),
            1,
        )
        self.assertEqual(
            sum(call.args == (0, "mute_off") for call in client.hit.call_args_list),
            1,
        )

    def test_loop_end_waits_for_pending_source_mute_state(self):
        now = [0.0]
        status = {
            "sync_source": 0.0,
            "loops": [
                {"index": 0, "state": 4, "next_state": -1, "waiting": False,
                 "loop_position": 0.15, "cycle_len": 0.2, "has_loop": True},
                {"index": 1, "state": 0, "next_state": -1, "waiting": False,
                 "loop_position": 0.0, "cycle_len": 0.2, "has_loop": True},
            ]
        }
        client = mock.Mock()

        def hit(index, command):
            if command == "mute_on":
                status["loops"][index].update(
                    state=4,
                    next_state=10,
                    waiting=True,
                )
            elif command == "mute_off":
                status["loops"][index].update(
                    state=4,
                    next_state=-1,
                    waiting=False,
                )

        client.hit.side_effect = hit
        manager = self.make_phrase_manager(now, status, client)
        manager.request_phrase_change(0, 1)
        now[0] = 0.1
        status["loops"][0]["loop_position"] = 0.05
        manager.reconcile_pending_phrase()
        self.assertEqual(
            manager.reconcile_pending_phrase()["reason"],
            "awaiting_source_mute_confirmation",
        )
        self.assertNotIn(mock.call(1, "mute_off"), client.hit.call_args_list)
        status["loops"][0].update(state=10, next_state=-1, waiting=False)
        self.assertEqual(
            manager.reconcile_pending_phrase()["reason"],
            "target_unmute_sent",
        )

    def test_loop_sync_preserves_individual_sync_preferences(self):
        settings = sooperlooper_control.default_sooperlooper_settings()
        settings["loops"][0]["sync"] = False
        settings["loops"][1]["sync"] = True
        client = mock.Mock()
        client.status.return_value = {
            "loops": [
                {"index": index, "sync": True}
                for index in range(4)
            ]
        }
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: None,
            factory=lambda: client,
        )
        manager.set_loop_sync(True)
        self.assertFalse(settings["loops"][0]["sync"])
        self.assertTrue(settings["loops"][1]["sync"])

    def test_loop_sync_enable_disable_restores_individual_preferences(self):
        preferences = [False, True, False, True]
        manager, settings, runtime, client = self.make_sync_manager(
            preferences,
            False,
            [False, False, False, False],
        )
        enabled = manager.set_loop_sync(True)
        self.assertTrue(enabled["confirmed"])
        self.assertTrue(enabled["loop_sync"])
        self.assertEqual(runtime, [True, True, True, True])
        self.assertEqual(
            [loop["sync"] for loop in settings["loops"]],
            preferences,
        )

        disabled = manager.set_loop_sync(False)
        self.assertTrue(disabled["confirmed"])
        self.assertFalse(disabled["loop_sync"])
        self.assertEqual(runtime, preferences)
        self.assertEqual(
            [call.args[1] for call in client.set_sync.call_args_list[-4:]],
            preferences,
        )

    def test_individual_sync_changes_are_saved_without_disabling_loop_sync(self):
        preferences = [True, True, False, True]
        manager, settings, runtime, _ = self.make_sync_manager(
            preferences,
            True,
            [True, True, True, True],
        )
        first = manager.set_sync_control(0, "sync", False)
        second = manager.set_sync_control(1, "sync", False)

        self.assertTrue(first["confirmed"])
        self.assertTrue(second["confirmed"])
        self.assertFalse(first["individual_sync_preference"])
        self.assertFalse(second["individual_sync_preference"])
        self.assertTrue(settings["loop_sync"])
        self.assertEqual(
            [loop["sync"] for loop in settings["loops"]],
            [False, False, False, True],
        )
        self.assertEqual(runtime, [True, True, True, True])

        manager.set_loop_sync(False)
        self.assertEqual(runtime, [False, False, False, True])

    def test_loop_sync_requires_exactly_four_tracks_before_changes(self):
        manager, settings, runtime, client = self.make_sync_manager(
            [True, True, True, True],
            False,
            [False, False, False],
        )
        result = manager.set_loop_sync(True)

        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["confirmed"])
        self.assertEqual(settings["loop_sync"], False)
        self.assertEqual(runtime, [False, False, False])
        client.set_sync.assert_not_called()

    def test_loop_sync_rolls_back_failures_on_each_track(self):
        for failing_index in range(4):
            with self.subTest(failing_index=failing_index):
                manager, settings, runtime, client = self.make_sync_manager(
                    [False, False, False, False],
                    False,
                    [False, False, False, False],
                )

                def fail_one_target(index, enabled):
                    if index == failing_index and enabled:
                        raise OSError("OSC outcome uncertain")
                    runtime[index] = enabled

                client.set_sync.side_effect = fail_one_target
                result = manager.set_loop_sync(True)

                self.assertEqual(result["status"], "failed")
                self.assertTrue(result["rollback_confirmed"])
                self.assertFalse(settings["loop_sync"])
                self.assertEqual(runtime, [False, False, False, False])

    def test_loop_sync_reports_recovery_required_after_partial_rollback(self):
        manager, settings, runtime, client = self.make_sync_manager(
            [False, False, False, False],
            False,
            [False, False, False, False],
        )

        def fail_target_and_rollback(index, enabled):
            if (index == 2 and enabled) or (index == 1 and not enabled):
                raise OSError("OSC command failed")
            runtime[index] = enabled

        client.set_sync.side_effect = fail_target_and_rollback
        result = manager.set_loop_sync(True)

        self.assertEqual(result["status"], "recovery_required")
        self.assertFalse(result["rollback_confirmed"])
        self.assertFalse(settings["loop_sync"])
        self.assertTrue(result["effective_sync_state"][1])

    def test_sync_preference_survives_settings_reload(self):
        import os

        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            os.environ,
            {"XDG_CONFIG_HOME": directory},
        ):
            settings = sooperlooper_control.default_sooperlooper_settings()
            settings["loop_sync"] = True
            sooperlooper_control.save_sooperlooper_settings(settings)
            runtime = [True, True, True, True]
            client = mock.Mock()
            client.status.side_effect = lambda: {
                "loops": [
                    {"index": index, "sync": runtime[index]}
                    for index in range(4)
                ]
            }
            client.set_sync.side_effect = lambda index, enabled: runtime.__setitem__(
                index,
                enabled,
            )
            manager = looper_mode_manager.LooperModeManager(
                load_settings=sooperlooper_control.load_sooperlooper_settings,
                save_settings=sooperlooper_control.save_sooperlooper_settings,
                factory=lambda: client,
                update_settings=sooperlooper_control.update_sooperlooper_settings,
            )
            manager.set_sync_control(0, "sync", False)
            manager.set_sync_control(1, "sync", False)
            sooperlooper_control.load_sooperlooper_settings()
            reloaded = sooperlooper_control.load_sooperlooper_settings()

        self.assertEqual(
            [loop["sync"] for loop in reloaded["loops"]],
            [False, False, True, True],
        )
        self.assertTrue(reloaded["loop_sync"])

    def test_stop_pause_and_mute_use_distinct_commands_and_states(self):
        status = {
            "loops": [
                {"index": index, "state": 4, "next_state": -1,
                 "has_loop": True}
                for index in range(4)
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        def hit(index, command):
            if command == "pause":
                status["loops"][index]["state"] = 14
            elif command == "mute_on":
                status["loops"][index]["state"] = 10
        client.hit.side_effect = hit
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
        )
        stop_result = manager.stop(0)
        mute_result = manager.mute(1)
        self.assertTrue(stop_result["confirmed"])
        self.assertTrue(mute_result["confirmed"])
        client.hit.assert_any_call(0, "pause")
        client.hit.assert_any_call(1, "mute_on")


if __name__ == "__main__":
    unittest.main()
