import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "audio"))

import looper_mode_manager
import sooperlooper_control


class LooperModeManagerTests(unittest.TestCase):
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
                {"index": index, "state": 0, "next_state": -1, "has_loop": True}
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
                {"index": index, "state": 4 if index == 2 else 0,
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
        for call in client.hit.call_args_list:
            if call.args[1] == "mute_on":
                self.assertLess(client.hit.call_args_list.index(call), overdub_position)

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

    def test_loop_end_short_loop_wrap_executes_once(self):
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
        )
        manager.request_phrase_change(0, 1)
        manager.reconcile_pending_phrase()
        status["loops"][0]["loop_position"] = 0.05
        result = manager.reconcile_pending_phrase()
        self.assertEqual(result["status"], "runtime_applied")
        self.assertEqual(
            sum(call.args == (0, "mute_on") for call in client.hit.call_args_list),
            1,
        )
        self.assertEqual(
            sum(call.args == (1, "mute_off") for call in client.hit.call_args_list),
            1,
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
