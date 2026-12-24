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
        runtime = [
            {
                "index": index,
                "state": 0,
                "next_state": -1,
                "waiting": False,
                "has_loop": False,
                **settings["loops"][index],
                "sync": runtime_sync[index],
            }
            for index in range(len(runtime_sync))
        ]
        globals_state = {"sync_source": -1.0, "eighth_per_cycle": 8}
        client = mock.Mock()
        client.status.side_effect = lambda: {
            "loop_count": len(runtime),
            **globals_state,
            "loops": [dict(loop) for loop in runtime],
        }

        def set_control(control):
            def update(index, value):
                runtime[index][control] = value
            return update

        for control in (
            "sync",
            "playback_sync",
            "quantize",
            "overdub_quantized",
            "round",
            "relative_sync",
            "mute_quantized",
        ):
            getattr(client, f"set_{control}").side_effect = set_control(control)

        def set_global(control, value):
            globals_state[control] = value

        client.set_global.side_effect = set_global
        client.set_eighth_per_cycle.side_effect = (
            lambda value: globals_state.__setitem__("eighth_per_cycle", value)
        )
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: settings.update(value),
            factory=lambda: client,
            transport_status=lambda: {"meter": "4/4"},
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

    def make_recording_play_manager(self, state, play_mode="multi", now=None):
        now = now if now is not None else [0.0]
        loops = [
            {
                "index": index,
                "state": state if index == 0 else 0,
                "next_state": -1,
                "waiting": state == 1 if index == 0 else False,
                "has_loop": state in {2, 3, 4} if index == 0 else False,
            }
            for index in range(4)
        ]
        status = {"loop_count": 4, "loops": loops}
        client = mock.Mock()
        client.status.return_value = status
        settings = sooperlooper_control.default_sooperlooper_settings()
        settings["play_mode"] = play_mode
        transport = {
            "running": True,
            "tempo": 120.0,
            "beat": 1,
            "tick": 0,
            "ticks_per_beat": 1920.0,
            "beats_per_bar": 4,
        }
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: settings.update(value),
            factory=lambda: client,
            clock=lambda: now[0],
            transport_status=lambda: transport,
        )
        return manager, status, client, settings, now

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
        self.assertEqual(result["audible_tracks"], [2])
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
        self.assertEqual(result["status"], "recovery_required")
        self.assertNotIn(mock.call(2, "record"), client.hit.call_args_list)

    def test_record_pending_operation_returns_pending_without_resending(self):
        loops = [
            {
                "index": index,
                "state": 1 if index == 0 else 0,
                "next_state": 2 if index == 0 else -1,
                "waiting": index == 0,
                "has_loop": True,
            }
            for index in range(4)
        ]
        client = mock.Mock()
        client.status.return_value = {"loop_count": 4, "loops": loops}
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
        )

        result = manager.record(0)

        self.assertEqual(result["status"], "pending")
        self.assertTrue(result["pending"])
        client.hit.assert_not_called()

    def test_overdub_pending_operation_returns_pending_without_resending(self):
        loops = [
            {
                "index": index,
                "state": 10 if index == 0 else 0,
                "next_state": 5 if index == 0 else -1,
                "waiting": index == 0,
                "has_loop": True,
            }
            for index in range(4)
        ]
        client = mock.Mock()
        client.status.return_value = {"loop_count": 4, "loops": loops}
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
        )

        result = manager.overdub(0)

        self.assertEqual(result["status"], "pending")
        self.assertTrue(result["pending"])
        client.hit.assert_not_called()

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
        self.assertEqual(result["audible_tracks"], [2])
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
        self.assertEqual(result["audible_tracks"], [2])
        self.assertLess(
            client.hit.call_args_list.index(mock.call(0, "mute_on")),
            client.hit.call_args_list.index(mock.call(2, "trigger")),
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
        self.assertEqual(result["status"], "recovery_required")
        self.assertEqual(result["failed_tracks"], [0])
        self.assertNotIn(mock.call(2, "trigger"), client.hit.call_args_list)

    def test_play_from_stopped_loop_uses_trigger(self):
        status = {
            "loops": [
                {"index": 0, "state": 0, "next_state": -1,
                 "waiting": False, "has_loop": True}
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        client.hit.side_effect = lambda index, command: status["loops"][0].update(
            state=4
        )
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
        )

        result = manager.play(0)

        self.assertTrue(result["confirmed"])
        client.hit.assert_called_once_with(0, "trigger")

    def test_play_from_muted_loop_uses_mute_off(self):
        status = {
            "loops": [
                {"index": 0, "state": 10, "next_state": -1,
                 "waiting": False, "has_loop": True}
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        client.hit.side_effect = lambda index, command: status["loops"][0].update(
            state=4
        )
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
        )

        result = manager.play(0)

        self.assertTrue(result["confirmed"])
        client.hit.assert_called_once_with(0, "mute_off")

    def test_play_from_paused_loop_uses_pause_toggle(self):
        status = {
            "loops": [
                {"index": 0, "state": 14, "next_state": -1,
                 "waiting": False, "has_loop": True}
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        client.hit.side_effect = lambda index, command: status["loops"][0].update(
            state=4
        )
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
        )

        result = manager.play(0)

        self.assertTrue(result["confirmed"])
        client.hit.assert_called_once_with(0, "pause")

    def test_play_from_active_loop_does_not_send_a_command(self):
        status = {
            "loops": [
                {"index": 0, "state": 4, "next_state": -1,
                 "waiting": False, "has_loop": True}
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
        )

        result = manager.play(0)

        self.assertTrue(result["confirmed"])
        client.hit.assert_not_called()

    def test_play_pending_operation_returns_pending_without_resending(self):
        status = {
            "loops": [
                {"index": 0, "state": 10, "next_state": 4,
                 "waiting": True, "has_loop": True}
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
        )

        result = manager.play(0)

        self.assertEqual(result["status"], "pending")
        self.assertTrue(result["pending"])
        client.hit.assert_not_called()

    def test_play_during_recording_sends_record_and_confirms_playback(self):
        manager, status, client, _, _ = self.make_recording_play_manager(2)
        target = status["loops"][0]

        def finish_recording(index, command):
            target.update(state=3, next_state=4, waiting=True)

        client.hit.side_effect = finish_recording

        result = manager.play(0)
        self.assertEqual(result["status"], "pending")
        self.assertEqual(result["phase"], "waiting_for_playing")
        client.hit.assert_called_once_with(0, "record")

        target.update(state=4, next_state=-1, waiting=False, has_loop=True)
        manager.reconcile_pending_recording_plays()

        self.assertEqual(
            manager.recording_play_status()["last"]["status"],
            "runtime_applied",
        )
        self.assertEqual(client.hit.call_args_list, [mock.call(0, "record")])
        self.assertEqual(
            [loop["state"] for loop in status["loops"][1:]],
            [0, 0, 0],
        )

    def test_play_during_wait_start_is_deferred_and_sends_record_once(self):
        manager, status, client, _, _ = self.make_recording_play_manager(1)
        target = status["loops"][0]
        client.hit.side_effect = lambda index, command: target.update(
            state=3,
            next_state=4,
            waiting=True,
        )

        first = manager.play(0)
        repeated = manager.play(0)
        self.assertEqual(first["status"], "pending")
        self.assertEqual(repeated["status"], "pending")
        client.hit.assert_not_called()

        target.update(state=2, next_state=-1, waiting=False)
        manager.reconcile_pending_recording_plays()
        self.assertEqual(client.hit.call_args_list, [mock.call(0, "record")])
        self.assertEqual(
            manager.recording_play_status()["pending"][0]["phase"],
            "waiting_for_playing",
        )

        target.update(state=4, next_state=-1, waiting=False, has_loop=True)
        manager.reconcile_pending_recording_plays()
        self.assertEqual(
            manager.recording_play_status()["last"]["status"],
            "runtime_applied",
        )
        self.assertEqual(client.hit.call_args_list, [mock.call(0, "record")])

    def test_wait_start_times_out_without_sending_record_again(self):
        manager, status, client, _, now = self.make_recording_play_manager(1)
        result = manager.play(0)
        self.assertEqual(result["status"], "pending")

        now[0] += 10.0
        manager.reconcile_pending_recording_plays()

        self.assertEqual(
            manager.recording_play_status()["last"]["status"],
            "recovery_required",
        )
        client.hit.assert_not_called()

    def test_record_hit_error_after_execution_is_confirmed_by_readback(self):
        manager, status, client, _, _ = self.make_recording_play_manager(2)
        target = status["loops"][0]

        def hit_then_raise(index, command):
            target.update(state=3, next_state=4, waiting=True)
            raise OSError("OSC response lost after execution")

        client.hit.side_effect = hit_then_raise
        pending = manager.play(0)
        self.assertEqual(pending["status"], "pending")
        self.assertIn("OSC record command outcome is uncertain", pending["error"])
        client.hit.assert_called_once_with(0, "record")

        target.update(state=4, next_state=-1, waiting=False, has_loop=True)
        manager.reconcile_pending_recording_plays()
        result = manager.recording_play_status()["last"]
        self.assertEqual(result["status"], "runtime_applied")
        self.assertIn("OSC response lost after execution", result["error"])

    def test_record_hit_error_without_transition_requires_recovery(self):
        manager, _, client, _, _ = self.make_recording_play_manager(2)
        client.hit.side_effect = OSError("OSC command failed")

        result = manager.play(0)

        self.assertEqual(result["status"], "recovery_required")
        self.assertFalse(result["pending"])
        self.assertIn("OSC record command failed", result["error"])
        client.hit.assert_called_once_with(0, "record")

    def test_record_hit_without_transition_times_out_without_resending(self):
        manager, _, client, _, now = self.make_recording_play_manager(2)

        result = manager.play(0)
        self.assertEqual(result["status"], "pending")

        now[0] += 10.0
        manager.reconcile_pending_recording_plays()

        self.assertEqual(
            manager.recording_play_status()["last"]["status"],
            "recovery_required",
        )
        client.hit.assert_called_once_with(0, "record")

    def test_play_during_recording_requires_valid_running_jack_bbt(self):
        manager, _, client, _, _ = self.make_recording_play_manager(2)
        manager._transport_status = lambda: {
            "running": False,
            "tempo": 120.0,
            "beat": 1,
            "tick": 0,
            "ticks_per_beat": 1920.0,
            "beats_per_bar": 4,
        }

        result = manager.play(0)

        self.assertEqual(result["status"], "recovery_required")
        self.assertIn("JACK BBT is unavailable or invalid", result["error"])
        client.hit.assert_not_called()

    def test_single_mode_is_enforced_after_recording_playback_is_confirmed(self):
        manager, status, client, _, _ = self.make_recording_play_manager(
            2,
            play_mode="single",
        )
        status["loops"][1].update(state=4, has_loop=True)
        target = status["loops"][0]

        def hit(index, command):
            if command == "record":
                target.update(state=3, next_state=4, waiting=True)
            elif command == "mute_on":
                status["loops"][index].update(state=10, waiting=False)

        client.hit.side_effect = hit
        self.assertEqual(manager.play(0)["status"], "pending")
        target.update(state=4, next_state=-1, waiting=False, has_loop=True)

        manager.reconcile_pending_recording_plays()

        self.assertIn(mock.call(0, "record"), client.hit.call_args_list)
        self.assertIn(mock.call(1, "mute_on"), client.hit.call_args_list)
        self.assertEqual(
            manager.recording_play_status()["last"]["status"],
            "runtime_applied",
        )

    def test_play_during_overdub_remains_protected(self):
        manager, status, _, _, _ = self.make_recording_play_manager(0)
        status["loops"][0].update(state=5, has_loop=True)

        with self.assertRaises(RuntimeError):
            manager.play(0)

    def test_play_hit_exception_before_execution_returns_recovery_required(self):
        status = {
            "loops": [
                {"index": 0, "state": 0, "next_state": -1,
                 "waiting": False, "has_loop": True}
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        client.hit.side_effect = OSError("OSC command failed")
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
        )

        with mock.patch.object(looper_mode_manager.time, "sleep"):
            result = manager.play(0)

        self.assertEqual(result["status"], "recovery_required")
        self.assertFalse(result["pending"])
        self.assertIn("OSC play command failed", result["error"])

    def test_play_hit_exception_after_execution_is_confirmed_by_readback(self):
        status = {
            "loops": [
                {"index": 0, "state": 0, "next_state": -1,
                 "waiting": False, "has_loop": True}
            ]
        }
        client = mock.Mock()
        client.status.return_value = status

        def hit(index, command):
            status["loops"][0].update(
                state=4,
                next_state=-1,
                waiting=False,
            )
            raise OSError("OSC reply lost after execution")

        client.hit.side_effect = hit
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
        )

        result = manager.play(0)

        self.assertEqual(result["status"], "runtime_applied")
        self.assertTrue(result["confirmed"])

    def test_play_hit_exception_with_pending_replay_returns_recovery_required(self):
        status = {
            "loops": [
                {"index": 0, "state": 0, "next_state": -1,
                 "waiting": False, "has_loop": True}
            ]
        }
        client = mock.Mock()
        client.status.return_value = status

        def hit(index, command):
            status["loops"][0].update(
                state=10,
                next_state=4,
                waiting=True,
            )
            raise OSError("OSC reply lost after execution")

        client.hit.side_effect = hit
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
        )

        with mock.patch.object(looper_mode_manager.time, "sleep"):
            result = manager.play(0)

        self.assertEqual(result["status"], "recovery_required")
        self.assertFalse(result["pending"])
        self.assertIn("OSC play command failed", result["error"])

    def test_play_hit_success_with_pending_replay_returns_pending(self):
        status = {
            "loops": [
                {"index": 0, "state": 0, "next_state": -1,
                 "waiting": False, "has_loop": True}
            ]
        }
        client = mock.Mock()
        client.status.return_value = status

        def hit(index, command):
            status["loops"][0].update(
                state=10,
                next_state=4,
                waiting=True,
            )

        client.hit.side_effect = hit
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
        )

        with mock.patch.object(looper_mode_manager.time, "sleep"):
            result = manager.play(0)

        self.assertEqual(result["status"], "pending")
        self.assertTrue(result["pending"])

    def test_play_hit_exception_with_unavailable_replay_returns_recovery_required(self):
        status = {
            "loops": [
                {"index": 0, "state": 0, "next_state": -1,
                 "waiting": False, "has_loop": True}
            ]
        }
        client = mock.Mock()
        client.status.side_effect = [
            status,
            OSError("OSC unavailable"),
            OSError("OSC unavailable"),
            OSError("OSC unavailable"),
            OSError("OSC unavailable"),
            OSError("OSC unavailable"),
            OSError("OSC unavailable"),
        ]
        client.hit.side_effect = OSError("OSC command failed")
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
        )

        with mock.patch.object(looper_mode_manager.time, "sleep"):
            result = manager.play(0)

        self.assertEqual(result["status"], "recovery_required")
        self.assertFalse(result["pending"])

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

        self.assertEqual(result["status"], "recovery_required")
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
        self.assertEqual(
            [loop["index"] for loop in status["loops"] if manager._is_audible(loop)],
            [0],
        )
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
            "loop_count": 4,
            "sync_source": settings["sync_source"],
            "eighth_per_cycle": 8,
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
                    "mute_quantized": False,
                    "overdub_quantized": True,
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
        client.set_eighth_per_cycle.side_effect = lambda value: status.update(
            eighth_per_cycle=value
        )
        for control in (
            "playback_sync",
            "overdub_quantized",
            "round",
            "relative_sync",
            "mute_quantized",
        ):
            getattr(client, f"set_{control}").side_effect = (
                lambda index, value, control=control: status["loops"][index].update(
                    **{control: value}
                )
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
            transport_status=lambda: {"meter": "4/4"},
        )

        self.assertTrue(manager.set_play_mode("single")["persisted"])
        self.assertTrue(manager.set_phrase_change("loop_end")["persisted"])
        self.assertTrue(manager.set_sync_source(-1.0)["persisted"])
        self.assertTrue(manager.set_sync_control(0, "quantize", 2)["persisted"])
        self.assertTrue(manager.set_loop_sync(True)["persisted"])

        self.assertEqual(len(updates), 5)
        self.assertEqual(settings["play_mode"], "single")
        self.assertEqual(settings["phrase_change"], "loop_end")
        self.assertEqual(settings["sync_source"], -1.0)
        self.assertEqual(settings["loops"][0]["quantize"], 1)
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

        result = manager.set_sync_source(-1.0)

        self.assertEqual(result["status"], "recovery_required")
        self.assertFalse(result["observed"])
        self.assertIn("OSC offline", result["error"])
        self.assertEqual(settings["sync_source"], -1.0)

    def test_sync_source_rejects_non_jack_sources(self):
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda _value: None,
            factory=mock.Mock,
        )

        with self.assertRaisesRegex(ValueError, "JACK Transport"):
            manager.set_sync_source(-2.0)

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
        self.assertEqual(
            [loop["index"] for loop in status["loops"] if manager._is_audible(loop)],
            [1],
        )
        self.assertEqual(manager.reconcile_pending_phrase()["status"], "idle")
        self.assertEqual(
            sum(call.args == (0, "mute_on") for call in client.hit.call_args_list),
            1,
        )
        self.assertEqual(
            sum(call.args == (1, "mute_off") for call in client.hit.call_args_list),
            1,
        )

    def test_loop_end_boundary_detection_scales_across_loop_durations(self):
        for cycle_len in (2.0, 8.0, 30.0, 60.0):
            with self.subTest(cycle_len=cycle_len):
                now = [0.0]
                source_position = cycle_len * 0.9
                status = {
                    "sync_source": 0.0,
                    "loops": [
                        {
                            "index": 0,
                            "state": 4,
                            "loop_position": source_position,
                            "cycle_len": cycle_len,
                            "has_loop": True,
                        },
                        {
                            "index": 1,
                            "state": 0,
                            "loop_position": 0.0,
                            "cycle_len": cycle_len,
                            "has_loop": True,
                        },
                    ],
                }
                client = mock.Mock()
                client.status.return_value = status
                manager = self.make_phrase_manager(now, status, client)
                manager.request_phrase_change(0, 1)

                elapsed = cycle_len * 0.11
                now[0] = elapsed
                status["loops"][0]["loop_position"] = cycle_len * 0.01

                result = manager.reconcile_pending_phrase()

                self.assertEqual(result["reason"], "source_mute_sent")
                client.hit.assert_called_once_with(0, "mute_on")

    def test_duplicate_loop_end_request_does_not_resend_transition_commands(self):
        now = [0.0]
        status = {
            "sync_source": 0.0,
            "loops": [
                {"index": 0, "state": 4, "loop_position": 0.9,
                 "cycle_len": 1.0, "has_loop": True},
                {"index": 1, "state": 0, "loop_position": 0.0,
                 "cycle_len": 1.0, "has_loop": True},
            ],
        }
        client = mock.Mock()
        client.status.return_value = status

        def hit(index, command):
            if command == "mute_on":
                status["loops"][index]["state"] = 10

        client.hit.side_effect = hit
        manager = self.make_phrase_manager(now, status, client)
        manager.request_phrase_change(0, 1)
        now[0] = 0.2
        status["loops"][0]["loop_position"] = 0.1
        self.assertEqual(
            manager.reconcile_pending_phrase()["reason"],
            "source_mute_sent",
        )

        duplicate = manager.request_phrase_change(0, 1)

        self.assertEqual(duplicate["status"], "pending")
        self.assertEqual(duplicate["phase"], "source_mute_sent")
        self.assertEqual(client.hit.call_count, 1)

    def test_loop_end_is_cancelled_when_source_stops_before_boundary(self):
        now = [0.0]
        status = {
            "sync_source": 0.0,
            "loops": [
                {"index": 0, "state": 4, "loop_position": 1.0,
                 "cycle_len": 10.0, "has_loop": True},
                {"index": 1, "state": 0, "loop_position": 0.0,
                 "cycle_len": 10.0, "has_loop": True},
            ],
        }
        client = mock.Mock()
        client.status.return_value = status
        manager = self.make_phrase_manager(now, status, client)
        manager.request_phrase_change(0, 1)
        status["loops"][0]["state"] = 14

        result = manager.reconcile_pending_phrase()

        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["reason"], "source_stopped")
        self.assertIsNone(manager.pending_phrase())
        client.hit.assert_not_called()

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
        result = manager.reconcile_pending_phrase()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["reason"], "boundary_timeout")
        self.assertIsNone(manager.pending_phrase())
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
        self.assertEqual(result["status"], "recovery_required")
        self.assertEqual(result["reason"], "source_mute_not_observed")
        self.assertTrue(result["pending"])
        self.assertIsNotNone(manager.pending_phrase())
        self.assertEqual(
            manager.reconcile_pending_phrase()["reason"],
            "source_mute_not_observed",
        )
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

    def test_sync_profiles_apply_explicit_values_to_all_tracks(self):
        preferences = [False, True, False, True]
        manager, settings, runtime, client = self.make_sync_manager(
            preferences,
            False,
            [False, False, False, False],
        )
        enabled = manager.set_loop_sync(True)
        self.assertTrue(enabled["confirmed"])
        self.assertTrue(enabled["effective"])
        self.assertEqual(
            [loop["sync"] for loop in runtime],
            [True, True, True, True],
        )
        for loop in runtime:
            self.assertTrue(loop["playback_sync"])
            self.assertEqual(loop["quantize"], 1)
            self.assertTrue(loop["overdub_quantized"])
            self.assertFalse(loop["round"])
            self.assertFalse(loop["relative_sync"])
            self.assertFalse(loop["mute_quantized"])

        disabled = manager.set_loop_sync(False)
        self.assertTrue(disabled["confirmed"])
        self.assertFalse(disabled["effective"])
        self.assertEqual(
            [loop["sync"] for loop in runtime],
            [False, False, False, False],
        )
        for loop in runtime:
            self.assertFalse(loop["playback_sync"])
            self.assertEqual(loop["quantize"], 0)
            self.assertFalse(loop["overdub_quantized"])
            self.assertFalse(loop["round"])
            self.assertFalse(loop["relative_sync"])
            self.assertFalse(loop["mute_quantized"])
        self.assertEqual([loop["sync"] for loop in settings["loops"]], [False] * 4)
        self.assertEqual(settings["sync_source"], -1.0)

    def test_sync_profile_waits_for_all_tracks_to_be_off_or_paused(self):
        manager, settings, runtime, client = self.make_sync_manager(
            [True] * 4,
            True,
            [True] * 4,
        )
        runtime[2]["state"] = 4

        pending = manager.set_loop_sync(False)

        self.assertEqual(pending["status"], "pending")
        self.assertFalse(pending["confirmed"])
        client.set_sync.assert_not_called()
        runtime[2]["state"] = 14
        applied = manager.reconcile_pending_sync_profile()
        self.assertEqual(applied["status"], "runtime_applied")
        self.assertTrue(applied["confirmed"])
        self.assertEqual([loop["sync"] for loop in runtime], [False] * 4)

    def test_sync_profile_blocks_active_unknown_and_waiting_tracks(self):
        unsafe_states = (1, 2, 3, 4, 5, 6, 10, -1)
        for state in unsafe_states:
            with self.subTest(state=state):
                manager, _settings, runtime, client = self.make_sync_manager(
                    [True] * 4,
                    True,
                    [True] * 4,
                )
                runtime[2]["state"] = state

                result = manager.set_loop_sync(False)

                self.assertEqual(result["status"], "pending")
                self.assertTrue(manager.has_pending_sync_profile())
                client.set_global.assert_not_called()
                client.set_sync.assert_not_called()
                client.set_playback_sync.assert_not_called()
                client.set_quantize.assert_not_called()
                client.set_overdub_quantized.assert_not_called()
                self.assertEqual(runtime[2]["state"], state)

        manager, _settings, runtime, client = self.make_sync_manager(
            [True] * 4,
            True,
            [True] * 4,
        )
        runtime[1]["state"] = 14
        runtime[1]["waiting"] = True

        result = manager.set_loop_sync(False)

        self.assertEqual(result["status"], "pending")
        client.set_sync.assert_not_called()
        client.set_playback_sync.assert_not_called()

    def test_sync_profile_accepts_four_off_tracks(self):
        manager, _settings, runtime, _client = self.make_sync_manager(
            [True] * 4,
            True,
            [True] * 4,
        )

        result = manager.set_loop_sync(False)

        self.assertEqual(result["status"], "runtime_applied")
        self.assertTrue(result["confirmed"])
        self.assertEqual([loop["state"] for loop in runtime], [0] * 4)

    def test_sync_profile_accepts_four_paused_tracks_with_retained_target(self):
        manager, _settings, runtime, client = self.make_sync_manager(
            [True] * 4,
            True,
            [True] * 4,
        )
        for loop in runtime:
            loop.update(state=14, next_state=14, waiting=False)

        result = manager.set_loop_sync(False)

        self.assertEqual(result["status"], "runtime_applied")
        self.assertTrue(result["confirmed"])
        self.assertEqual([loop["state"] for loop in runtime], [14] * 4)

    def test_sync_profile_accepts_mixed_inactive_tracks_and_known_stale_targets(self):
        manager, _settings, runtime, _client = self.make_sync_manager(
            [True] * 4,
            True,
            [True] * 4,
        )
        for loop, state, next_state in zip(
            runtime,
            (0, 14, 0, 14),
            (-1, 14, 4, -1),
        ):
            loop.update(state=state, next_state=next_state, waiting=False)

        result = manager.set_loop_sync(False)

        self.assertEqual(result["status"], "runtime_applied")
        self.assertTrue(result["confirmed"])

    def test_sync_profile_rejects_unknown_next_state_or_inactive_transition(self):
        for state, next_state, waiting in (
            (0, 0, False),
            (14, 0, False),
            (14, 99, False),
            (14, 14, True),
            (3, 14, True),
            (99, -1, False),
        ):
            with self.subTest(
                state=state,
                next_state=next_state,
                waiting=waiting,
            ):
                manager, _settings, runtime, client = self.make_sync_manager(
                    [True] * 4,
                    True,
                    [True] * 4,
                )
                runtime[2].update(
                    state=state,
                    next_state=next_state,
                    waiting=waiting,
                )

                result = manager.set_loop_sync(False)

                self.assertEqual(result["status"], "pending")
                self.assertTrue(manager.has_pending_sync_profile())
                for setter in (
                    "set_global",
                    "set_eighth_per_cycle",
                    "set_sync",
                    "set_playback_sync",
                    "set_quantize",
                    "set_overdub_quantized",
                    "set_round",
                    "set_relative_sync",
                    "set_mute_quantized",
                ):
                    getattr(client, setter).assert_not_called()

    def test_sync_profile_rejects_one_invalid_track_without_any_writes(self):
        manager, _settings, runtime, client = self.make_sync_manager(
            [True] * 4,
            True,
            [True] * 4,
        )
        runtime[3].update(state=14, next_state=19, waiting=False)

        result = manager.set_loop_sync(False)

        self.assertEqual(result["status"], "pending")
        for setter in (
            "set_global",
            "set_eighth_per_cycle",
            "set_sync",
            "set_playback_sync",
            "set_quantize",
            "set_overdub_quantized",
            "set_round",
            "set_relative_sync",
            "set_mute_quantized",
        ):
            getattr(client, setter).assert_not_called()

    def test_sync_profile_rechecks_safety_immediately_before_writes(self):
        manager, _settings, runtime, client = self.make_sync_manager(
            [True] * 4,
            True,
            [True] * 4,
        )
        original_status = client.status.side_effect
        status_reads = 0

        def transition_between_reads():
            nonlocal status_reads
            status_reads += 1
            status = original_status()
            if status_reads == 2:
                status["loops"][3].update(state=4, next_state=-1)
            return status

        client.status.side_effect = transition_between_reads

        result = manager.set_loop_sync(False)

        self.assertEqual(result["status"], "pending")
        self.assertEqual(status_reads, 2)
        client.set_global.assert_not_called()
        client.set_sync.assert_not_called()
        client.set_playback_sync.assert_not_called()
        client.set_quantize.assert_not_called()
        client.set_overdub_quantized.assert_not_called()

    def test_sync_profile_rejects_incomplete_safety_reply_without_writes(self):
        manager, _settings, runtime, client = self.make_sync_manager(
            [True] * 4,
            True,
            [True] * 4,
        )
        runtime[3].pop("next_state")

        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            manager.set_loop_sync(False)

        client.set_global.assert_not_called()
        client.set_sync.assert_not_called()
        client.set_playback_sync.assert_not_called()
        client.set_quantize.assert_not_called()
        client.set_overdub_quantized.assert_not_called()

    def test_sync_profile_reconciliation_serializes_with_track_operations(self):
        manager, _settings, runtime, client = self.make_sync_manager(
            [True] * 4,
            True,
            [True] * 4,
        )
        runtime[1]["state"] = 4
        manager.set_loop_sync(False)
        client.status.reset_mock()
        started = threading.Event()
        result = []

        def reconcile():
            started.set()
            result.append(manager.reconcile_pending_sync_profile())

        with manager.operation_lock():
            worker = threading.Thread(target=reconcile)
            worker.start()
            self.assertTrue(started.wait(1))
            self.assertFalse(client.status.called)

        worker.join(timeout=1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["status"], "pending")
        self.assertEqual(client.status.call_count, 1)

    def test_pending_unsafe_profile_uses_only_minimal_state_reads(self):
        settings = sooperlooper_control.default_sooperlooper_settings()

        class SafetyClient:
            def __init__(self):
                self.status_calls = 0
                self.safety_calls = 0

            def status(self):
                self.status_calls += 1
                return {
                    "loop_count": 4,
                    "sync_source": -1.0,
                    "eighth_per_cycle": 8,
                    "loops": [
                        {
                            "index": index,
                            "state": 4,
                            "next_state": -1,
                            "waiting": False,
                            **loop_settings,
                        }
                        for index, loop_settings in enumerate(settings["loops"])
                    ],
                }

            def sync_safety_status(self):
                self.safety_calls += 1
                return {
                    "loop_count": 4,
                    "loops": [
                        {
                            "index": index,
                            "state": 4,
                            "next_state": -1,
                            "waiting": False,
                        }
                        for index in range(4)
                    ],
                }

        client = SafetyClient()
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: settings.update(value),
            factory=lambda: client,
        )
        manager.set_loop_sync(False)
        client.status_calls = 0

        result = manager.reconcile_pending_sync_profile()

        self.assertEqual(result["status"], "pending")
        self.assertEqual(client.safety_calls, 1)
        self.assertEqual(client.status_calls, 0)

    def test_sync_profile_status_exposes_requested_effective_and_persistence(self):
        manager, _settings, runtime, _client = self.make_sync_manager(
            [True] * 4,
            True,
            [True] * 4,
        )
        runtime[0]["state"] = 4
        manager.set_loop_sync(False)

        profile = manager.sync_profile_status(
            {
                "sync_source": -1.0,
                "eighth_per_cycle": 8,
                "loops": runtime,
            },
            {"meter": "4/4"},
        )

        self.assertFalse(profile["requested"])
        self.assertTrue(profile["effective"])
        self.assertTrue(profile["pending"])
        self.assertFalse(profile["last_requested"])
        self.assertFalse(profile["persisted"])
        self.assertEqual(
            profile["last_error"],
            "SYNC profile waits until all four tracks are Off or Paused.",
        )

    def test_sync_profile_uses_cycle_length_for_active_jack_meter(self):
        manager, _settings, runtime, client = self.make_sync_manager(
            [True] * 4,
            True,
            [True] * 4,
        )
        manager._transport_status = lambda: {"meter": "6/8"}

        result = manager.set_loop_sync(True)

        self.assertTrue(result["confirmed"])
        self.assertEqual(result["eighth_per_cycle"], 6)
        client.set_eighth_per_cycle.assert_called_once_with(6)

    def test_individual_sync_changes_are_saved_without_disabling_loop_sync(self):
        preferences = [True, True, False, True]
        manager, settings, runtime, client = self.make_sync_manager(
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
        client.set_sync.assert_not_called()
        self.assertEqual(
            [loop["sync"] for loop in settings["loops"]],
            [False, False, False, True],
        )
        self.assertEqual([loop["sync"] for loop in runtime], [True] * 4)

        manager.set_loop_sync(False)
        self.assertEqual([loop["sync"] for loop in runtime], [False] * 4)

    def test_sync_profile_requires_exactly_four_tracks_before_changes(self):
        manager, settings, runtime, client = self.make_sync_manager(
            [True, True, True, True],
            False,
            [False, False, False],
        )

        with self.assertRaisesRegex(RuntimeError, "exactly 4"):
            manager.set_loop_sync(True)
        self.assertEqual(settings["loop_sync"], False)
        self.assertEqual([loop["sync"] for loop in runtime], [False] * 3)
        client.set_sync.assert_not_called()

    def test_sync_profile_rolls_back_a_failed_write(self):
        manager, settings, runtime, client = self.make_sync_manager(
            [True] * 4,
            True,
            [True] * 4,
        )

        def fail_quantize(index, value):
            if index == 2 and value == 0:
                raise OSError("OSC command failed")
            runtime[index]["quantize"] = value

        client.set_quantize.side_effect = fail_quantize
        result = manager.set_loop_sync(False)

        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["rollback_confirmed"])
        self.assertTrue(settings["loop_sync"])
        self.assertTrue(all(loop["sync"] for loop in runtime))
        self.assertTrue(all(loop["playback_sync"] for loop in runtime))
        self.assertTrue(all(loop["quantize"] == 1 for loop in runtime))

    def test_sync_profile_rolls_back_when_confirmation_reads_fail(self):
        manager, settings, runtime, client = self.make_sync_manager(
            [True] * 4,
            True,
            [True] * 4,
        )
        original_status = client.status.side_effect
        read_count = 0

        def fail_confirmation_reads():
            nonlocal read_count
            read_count += 1
            if 3 <= read_count <= 8:
                raise OSError("confirmation read failed")
            return original_status()

        client.status.side_effect = fail_confirmation_reads

        result = manager.set_loop_sync(False)

        self.assertEqual(read_count, 9)
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["rollback_confirmed"])
        self.assertTrue(settings["loop_sync"])
        self.assertEqual([loop["sync"] for loop in runtime], [True] * 4)

    def test_sync_rollback_attempts_all_setters_and_marks_partial_recovery(self):
        manager, settings, runtime, client = self.make_sync_manager(
            [True] * 4,
            True,
            [True] * 4,
        )

        def fail_profile_write(index, value):
            if index == 2 and value == 0:
                raise OSError("profile write failed")
            runtime[index]["quantize"] = value

        def fail_two_restores(index, value):
            if value is True and index == 0:
                raise OSError("first restore failed")
            runtime[index]["sync"] = value

        def fail_another_restore(index, value):
            if value is True and index == 1:
                raise OSError("second restore failed")
            runtime[index]["overdub_quantized"] = value

        client.set_quantize.side_effect = fail_profile_write
        client.set_sync.side_effect = fail_two_restores
        client.set_overdub_quantized.side_effect = fail_another_restore

        result = manager.set_loop_sync(False)

        self.assertEqual(result["status"], "recovery_required")
        self.assertFalse(result["rollback_confirmed"])
        self.assertEqual(
            result["rollback_not_restored"],
            ["loop 1 sync", "loop 2 overdub_quantized"],
        )
        self.assertTrue(settings["sync_recovery_required"])
        self.assertTrue(client.set_playback_sync.call_count >= 4)
        self.assertTrue(client.set_mute_quantized.call_count >= 4)
        self.assertTrue(manager.sync_profile_status(None, None)["recovery_required"])
        prior_calls = client.set_sync.call_count
        rejected = manager.set_loop_sync(True)
        self.assertEqual(rejected["status"], "recovery_required")
        self.assertEqual(client.set_sync.call_count, prior_calls)
        restarted_manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: settings.update(value),
            factory=lambda: client,
        )
        status_reads = client.status.call_count
        restarted_result = restarted_manager.set_loop_sync(True)
        self.assertEqual(restarted_result["status"], "recovery_required")
        self.assertEqual(client.status.call_count, status_reads)

    def test_sync_recovery_marker_persistence_failure_is_reported(self):
        manager, _settings, runtime, client = self.make_sync_manager(
            [True] * 4,
            True,
            [True] * 4,
        )

        def fail_profile_write(index, value):
            if index == 2 and value == 0:
                raise OSError("profile write failed")
            runtime[index]["quantize"] = value

        def fail_restore(index, value):
            if value is True and index == 0:
                raise OSError("restore failed")
            runtime[index]["sync"] = value

        client.set_quantize.side_effect = fail_profile_write
        client.set_sync.side_effect = fail_restore
        manager._update_settings_callback = lambda _mutator: (_ for _ in ()).throw(
            OSError("configuration is read-only")
        )

        result = manager.set_loop_sync(False)

        self.assertEqual(result["status"], "recovery_required")
        self.assertFalse(result["recovery_persisted"])
        self.assertIn("configuration is read-only", result["recovery_persistence_error"])
        self.assertTrue(manager.sync_profile_status(None, None)["recovery_required"])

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

    def test_sync_profile_noop_does_not_send_redundant_osc_writes(self):
        manager, settings, runtime, client = self.make_sync_manager(
            [True, True, True, True],
            True,
            [True, True, True, True],
        )

        result = manager.set_loop_sync(True)

        self.assertEqual(result["status"], "runtime_applied")
        self.assertTrue(result["confirmed"])
        self.assertEqual(settings["loop_sync"], True)
        self.assertEqual([loop["sync"] for loop in runtime], [True] * 4)
        client.set_sync.assert_not_called()
        client.set_playback_sync.assert_not_called()
        client.set_quantize.assert_not_called()

    def test_custom_cycle_policy_applies_and_persists(self):
        settings = sooperlooper_control.default_sooperlooper_settings()
        client = mock.Mock()
        client.status.return_value = {"eighth_per_cycle": 10}
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: settings.update(value),
            factory=lambda: client,
        )

        result = manager.set_cycle_policy("custom", 10)

        self.assertTrue(result["confirmed"])
        self.assertTrue(result["persisted"])
        self.assertEqual(settings["cycle_mode"], "custom")
        self.assertEqual(settings["eighth_per_cycle"], 10)
        client.set_eighth_per_cycle.assert_called_once_with(10)

    def test_measure_cycle_policy_waits_for_pending_meter_change(self):
        settings = sooperlooper_control.default_sooperlooper_settings()
        client = mock.Mock()
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: settings.update(value),
            factory=lambda: client,
            transport_status=lambda: {
                "meter": "4/4",
                "pending": {"meter": "3/4", "target_bar": 5},
            },
        )

        result = manager.set_cycle_policy("measure")

        self.assertEqual(result["status"], "pending")
        self.assertTrue(result["pending"])
        self.assertEqual(settings["eighth_per_cycle"], 6)
        self.assertTrue(settings["eighth_per_cycle_pending"])
        client.set_eighth_per_cycle.assert_not_called()

    def test_cycle_policy_reconciles_after_pending_meter_change(self):
        settings = sooperlooper_control.default_sooperlooper_settings()
        settings["cycle_mode"] = "measure"
        settings["eighth_per_cycle"] = 6
        settings["eighth_per_cycle_pending"] = True
        client = mock.Mock()
        client.status.return_value = {"eighth_per_cycle": 6}
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: settings.update(value),
            factory=lambda: client,
            transport_status=lambda: {"meter": "3/4"},
        )

        result = manager.reconcile_cycle_policy()

        self.assertTrue(result["confirmed"])
        self.assertFalse(settings["eighth_per_cycle_pending"])
        client.set_eighth_per_cycle.assert_called_once_with(6)

    def test_sync_profile_reports_runtime_success_when_persistence_fails(self):
        manager, settings, runtime, client = self.make_sync_manager(
            [True] * 4,
            True,
            [True] * 4,
        )
        manager._update_settings_callback = lambda _mutator: (_ for _ in ()).throw(
            OSError("settings are read-only")
        )

        result = manager.set_loop_sync(False)

        self.assertEqual(result["status"], "runtime_applied")
        self.assertTrue(result["confirmed"])
        self.assertFalse(result["persisted"])
        self.assertFalse(result["effective"])
        self.assertEqual([loop["sync"] for loop in runtime], [False] * 4)
        self.assertTrue(settings["loop_sync"])
        profile = manager.sync_profile_status(client.status(), {"meter": "4/4"})
        self.assertFalse(profile["requested"])
        self.assertFalse(profile["effective"])
        self.assertTrue(profile["persisted_profile"])
        self.assertFalse(profile["persisted"])
        self.assertEqual(profile["transaction_status"], "runtime_applied")

    def test_sync_profile_status_does_not_claim_mixed_values(self):
        manager, _settings, runtime, client = self.make_sync_manager(
            [True] * 4,
            True,
            [True] * 4,
        )
        status = client.status()
        confirmed = manager.sync_profile_status(status, {"meter": "4/4"})
        self.assertTrue(confirmed["confirmed"])
        self.assertTrue(confirmed["effective"])

        runtime[2]["sync"] = False
        mixed = manager.sync_profile_status(client.status(), {"meter": "4/4"})
        self.assertFalse(mixed["confirmed"])
        self.assertIsNone(mixed["effective"])

    def test_sync_profile_remains_pending_when_transport_meter_is_unavailable(self):
        manager, _settings, runtime, client = self.make_sync_manager(
            [False] * 4,
            False,
            [False] * 4,
        )
        manager._transport_status = lambda: (_ for _ in ()).throw(
            OSError("transport socket unavailable")
        )

        result = manager.set_loop_sync(True)

        self.assertEqual(result["status"], "pending")
        self.assertTrue(result["pending"])
        self.assertFalse(result["confirmed"])
        client.set_sync.assert_not_called()
        self.assertEqual([loop["sync"] for loop in runtime], [False] * 4)

    def test_contextual_button_matrix_disables_transition_states(self):
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda _value: None,
            factory=mock.Mock,
        )
        cases = (
            (0, False, "REC", None),
            (0, True, "PLAY", None),
            (2, True, "PLAY", "STOP"),
            (4, True, "OVERDUB", "MUTE"),
            (5, True, "PLAY", "STOP"),
            (10, True, "UNMUTE", None),
            (14, True, "PLAY", "UNDO"),
        )
        for state, has_loop, primary, secondary in cases:
            with self.subTest(state=state, has_loop=has_loop):
                buttons = manager.contextual_buttons(
                    {
                        "state": state,
                        "next_state": -1,
                        "waiting": False,
                        "has_loop": has_loop,
                    }
                )
                self.assertEqual(buttons["primary"]["label"], primary)
                self.assertEqual(
                    buttons["secondary"]["label"],
                    secondary or "—",
                )
                self.assertEqual(
                    buttons["secondary"]["enabled"],
                    secondary is not None,
                )
        waiting = manager.contextual_buttons(
            {
                "state": 1,
                "next_state": 2,
                "waiting": True,
                "has_loop": False,
            }
        )
        self.assertFalse(waiting["primary"]["enabled"])
        self.assertFalse(waiting["secondary"]["enabled"])
        wait_stop = manager.contextual_buttons(
            {
                "state": 3,
                "next_state": 4,
                "waiting": True,
                "has_loop": True,
            }
        )
        self.assertFalse(wait_stop["primary"]["enabled"])
        self.assertFalse(wait_stop["secondary"]["enabled"])

    def test_contextual_record_during_waitstart_is_reported_pending_once(self):
        status = {
            "loop_count": 4,
            "loops": [
                {
                    "index": index,
                    "state": 0,
                    "next_state": -1,
                    "waiting": False,
                    "has_loop": False,
                    "loop_length": 0.0,
                }
                for index in range(4)
            ],
        }
        client = mock.Mock()
        client.status.return_value = status

        def hit(index, command):
            self.assertEqual(command, "record")
            status["loops"][index].update(state=1, waiting=False)

        client.hit.side_effect = hit
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda _value: None,
            factory=lambda: client,
        )

        result = manager.perform_contextual_action(0, "primary")

        self.assertEqual(result["status"], "pending")
        self.assertFalse(result["confirmed"])
        client.hit.assert_called_once_with(0, "record")

    def test_contextual_overdub_and_undo_use_native_single_commands(self):
        status = {
            "loop_count": 4,
            "loops": [
                {
                    "index": index,
                    "state": 5 if index == 0 else 14 if index == 1 else 0,
                    "next_state": -1,
                    "waiting": False,
                    "has_loop": index < 2,
                    "loop_length": 2.0 if index < 2 else 0.0,
                }
                for index in range(4)
            ],
        }
        client = mock.Mock()
        client.status.return_value = status

        def hit(index, command):
            status["loops"][index]["state"] = (
                4 if command in {"overdub", "undo"} else status["loops"][index]["state"]
            )

        client.hit.side_effect = hit
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda _value: None,
            factory=lambda: client,
        )

        overdub_end = manager.perform_contextual_action(0, "primary")
        undo = manager.perform_contextual_action(1, "secondary")

        self.assertEqual(overdub_end["status"], "runtime_applied")
        self.assertEqual(undo["status"], "runtime_applied")
        self.assertEqual(
            client.hit.call_args_list,
            [mock.call(0, "overdub"), mock.call(1, "undo")],
        )

    def test_uncertain_undo_disables_repeat_until_track_is_inspected(self):
        loops = [
            {
                "index": index,
                "state": 14 if index == 0 else 0,
                "next_state": -1,
                "waiting": False,
                "has_loop": index == 0,
                "loop_length": 2.0 if index == 0 else 0.0,
            }
            for index in range(4)
        ]
        client = mock.Mock()
        client.status.return_value = {"loop_count": 4, "loops": loops}
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda _value: None,
            factory=lambda: client,
        )

        with mock.patch.object(looper_mode_manager.time, "sleep"):
            result = manager.perform_contextual_action(0, "secondary")

        self.assertEqual(result["status"], "recovery_required")
        self.assertEqual(manager.undo_uncertain_loops(), {0})
        buttons = manager.contextual_buttons(loops[0], undo_uncertain=True)
        self.assertFalse(buttons["secondary"]["enabled"])
        client.hit.assert_called_once_with(0, "undo")

    def test_contextual_stop_uses_pause_without_clearing_loop_content(self):
        loops = [
            {
                "index": index,
                "state": 2 if index == 0 else 0,
                "next_state": -1,
                "waiting": False,
                "has_loop": index == 0,
                "loop_length": 2.0 if index == 0 else 0.0,
            }
            for index in range(4)
        ]
        client = mock.Mock()
        client.status.return_value = {"loop_count": 4, "loops": loops}
        client.hit.side_effect = lambda index, command: loops[index].update(
            state=14 if command == "pause" else loops[index]["state"]
        )
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda _value: None,
            factory=lambda: client,
        )

        result = manager.perform_contextual_action(0, "secondary")

        self.assertEqual(result["status"], "runtime_applied")
        self.assertTrue(loops[0]["has_loop"])
        client.hit.assert_called_once_with(0, "pause")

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


class SingleAudibilityReliabilityTests(unittest.TestCase):
    @staticmethod
    def make_loops(states):
        return [
            {
                "index": index,
                "state": state,
                "next_state": -1,
                "waiting": False,
                "has_loop": True,
            }
            for index, state in enumerate(states)
        ]

    def make_manager(self, loops, hit=None):
        status = {"loop_count": 4, "loops": loops}
        settings = sooperlooper_control.default_sooperlooper_settings()
        settings["play_mode"] = "single"
        client = mock.Mock()
        client.status.return_value = status
        client.hit.side_effect = hit or self.update_loop_state(status)
        manager = looper_mode_manager.LooperModeManager(
            load_settings=lambda: settings,
            save_settings=lambda value: settings.update(value),
            factory=lambda: client,
        )
        return manager, settings, status, client

    @staticmethod
    def update_loop_state(status):
        def hit(index, command):
            loop = status["loops"][index]
            if command == "mute_on":
                loop.update(state=10, next_state=-1, waiting=False)
            elif command == "mute_off":
                loop.update(state=4, next_state=-1, waiting=False)
            elif command == "pause":
                loop.update(state=14, next_state=-1, waiting=False)
            elif command == "trigger":
                loop.update(state=4, next_state=-1, waiting=False)
            elif command == "record":
                loop.update(state=2, next_state=-1, waiting=False)
            elif command == "overdub":
                loop.update(state=5, next_state=-1, waiting=False)
        return hit

    @staticmethod
    def audible_indices(manager, loops):
        return [
            int(loop["index"])
            for loop in loops
            if manager._is_audible(loop)
        ]

    def test_runtime_state_distinguishes_muted_playback_from_audibility(self):
        manager, _, status, _ = self.make_manager(self.make_loops([4, 10, 0, 14]))

        runtime = [
            manager.loop_runtime_state(loop)
            for loop in status["loops"]
        ]

        self.assertTrue(runtime[0]["playing"])
        self.assertFalse(runtime[0]["muted"])
        self.assertTrue(runtime[0]["audible"])
        self.assertTrue(runtime[1]["playing"])
        self.assertTrue(runtime[1]["muted"])
        self.assertFalse(runtime[1]["audible"])
        self.assertEqual(self.audible_indices(manager, status["loops"]), [0])

    def test_documented_playback_modes_and_unknown_states_are_not_assumed_silent(self):
        manager, _, _, _ = self.make_manager(self.make_loops([9, 11, 13, -1]))

        runtime = [
            manager.loop_runtime_state(loop)
            for loop in self.make_loops([9, 11, 13, -1])
        ]

        for state in runtime[:3]:
            self.assertTrue(state["playing"])
            self.assertTrue(state["audible"])
            self.assertTrue(state["audibility_known"])
        self.assertFalse(runtime[3]["playing"])
        self.assertTrue(runtime[3]["audible"])
        self.assertFalse(runtime[3]["audibility_known"])

    def test_multi_to_single_confirms_only_one_audible_track(self):
        manager, _, status, _ = self.make_manager(self.make_loops([4, 4, 0, 0]))

        result = manager.set_play_mode("single")

        self.assertTrue(result["confirmed"])
        self.assertEqual(result["audible_tracks"], [0])
        self.assertEqual(self.audible_indices(manager, status["loops"]), [0])

    def test_pending_unmute_is_counted_as_audible_and_blocks_new_play(self):
        loops = self.make_loops([10, 4, 0, 0])
        loops[0].update(next_state=4, waiting=True)
        manager, _, status, client = self.make_manager(loops, lambda index, command: None)

        with mock.patch.object(looper_mode_manager.time, "sleep"):
            result = manager.play(2)

        self.assertEqual(result["status"], "recovery_required")
        self.assertEqual(result["audible_tracks"], [0, 1])
        self.assertNotIn(mock.call(2, "mute_off"), client.hit.call_args_list)
        self.assertEqual(self.audible_indices(manager, status["loops"]), [0, 1])

    def test_pending_mute_is_not_accepted_as_a_confirmed_mute(self):
        loops = self.make_loops([4, 0, 0, 0])
        loops[0].update(next_state=10, waiting=True)
        manager, _, status, client = self.make_manager(loops, lambda index, command: None)

        with mock.patch.object(looper_mode_manager.time, "sleep"):
            result = manager.play(2)

        self.assertEqual(result["status"], "pending")
        self.assertTrue(result["pending"])
        self.assertEqual(result["audible_tracks"], [0])
        self.assertNotIn(mock.call(2, "mute_off"), client.hit.call_args_list)
        self.assertEqual(self.audible_indices(manager, status["loops"]), [0])

    def test_mute_timeout_before_effect_exposes_unsafe_observed_state(self):
        loops = self.make_loops([4, 0, 0, 0])

        def timeout_before_effect(index, command):
            if command == "mute_on":
                raise OSError("OSC timed out")

        manager, _, _, client = self.make_manager(loops, timeout_before_effect)

        with mock.patch.object(looper_mode_manager.time, "sleep"):
            result = manager.play(1)

        self.assertEqual(result["status"], "recovery_required")
        self.assertEqual(result["audible_tracks"], [0])
        self.assertTrue(result["observed_loops"])
        self.assertNotIn(mock.call(1, "mute_off"), client.hit.call_args_list)

    def test_mute_timeout_after_effect_is_confirmed_by_readback(self):
        loops = self.make_loops([4, 0, 0, 0])
        status = {"loop_count": 4, "loops": loops}

        def timeout_after_effect(index, command):
            if command == "mute_on":
                loops[index].update(state=10, next_state=-1, waiting=False)
                raise OSError("OSC reply lost after execution")
            self.update_loop_state(status)(index, command)

        manager, _, status, client = self.make_manager(loops, timeout_after_effect)

        result = manager.play(1)

        self.assertTrue(result["confirmed"])
        self.assertEqual(result["status"], "runtime_applied")
        self.assertEqual(result["audible_tracks"], [1])
        self.assertEqual(self.audible_indices(manager, status["loops"]), [1])

    def test_uncertain_mute_recovers_on_next_readback_without_duplicate_hit(self):
        loops = self.make_loops([4, 0, 0, 0])

        def timeout_before_effect(index, command):
            if command == "mute_on":
                raise OSError("OSC timed out")
            self.update_loop_state(status)(index, command)

        manager, _, status, client = self.make_manager(loops, timeout_before_effect)

        with mock.patch.object(looper_mode_manager.time, "sleep"):
            first = manager.play(1)
        self.assertEqual(first["status"], "recovery_required")

        loops[0].update(state=10, next_state=-1, waiting=False)
        second = manager.play(1)

        self.assertTrue(second["confirmed"])
        self.assertEqual(second["audible_tracks"], [1])
        self.assertEqual(
            sum(call.args == (0, "mute_on") for call in client.hit.call_args_list),
            1,
        )
        self.assertEqual(self.audible_indices(manager, status["loops"]), [1])

    def test_select_stop_and_mute_preserve_single_audibility(self):
        for action in ("select", "stop", "mute"):
            with self.subTest(action=action):
                loops = self.make_loops([4, 0, 0, 0])
                manager, _, status, _ = self.make_manager(loops)
                result = getattr(manager, action)(1)
                self.assertTrue(result["confirmed"])
                self.assertLessEqual(
                    len(self.audible_indices(manager, status["loops"])),
                    1,
                )


if __name__ == "__main__":
    unittest.main()
