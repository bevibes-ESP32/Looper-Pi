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


if __name__ == "__main__":
    unittest.main()
