import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from looper.sooperlooper_settings import load_sooperlooper_settings
from looper import shared_tempo


class SharedTempoTests(unittest.TestCase):
    def test_set_shared_tempo_updates_both_engines_and_persists(self):
        sooperlooper = Mock()
        sooperlooper.get_global_parameter.side_effect = (-3.0, 142.5)
        hydrogen = Mock()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sooperlooper.json"
            with (
                patch.object(shared_tempo, "SOOPERLOOPER_SETTINGS_PATH", path),
                patch.object(
                    shared_tempo,
                    "SooperLooperOscClient",
                    return_value=sooperlooper,
                ),
                patch("drummer.hydrogen.HydrogenOscClient", return_value=hydrogen),
            ):
                shared_tempo.set_shared_tempo(142.5)

            settings = load_sooperlooper_settings(path)

        self.assertEqual(
            sooperlooper.set_global_parameter.call_args_list,
            [
                unittest.mock.call("sync_source", -3),
                unittest.mock.call("tempo", 142.5),
            ],
        )
        self.assertEqual(
            sooperlooper.get_global_parameter.call_args_list,
            [
                unittest.mock.call("sync_source", timeout=0.2),
                unittest.mock.call("tempo", timeout=0.2),
            ],
        )
        sooperlooper.close.assert_called_once_with()
        hydrogen.set_tempo.assert_called_once_with(142.5)
        hydrogen.close.assert_called_once_with()
        self.assertEqual(
            settings["global"],
            {"tempo": 142.5, "sync_source": -3, "time_signature": "4/4"},
        )

    def test_tap_tempo_uses_sooperlooper_then_synchronizes_hydrogen(self):
        tap_client = Mock()
        tap_client.get_global_parameter.return_value = 128.5
        tempo_client = Mock()
        tempo_client.get_global_parameter.side_effect = (-3.0, 128.5)
        hydrogen = Mock()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sooperlooper.json"
            with (
                patch.object(shared_tempo, "SOOPERLOOPER_SETTINGS_PATH", path),
                patch.object(
                    shared_tempo,
                    "SooperLooperOscClient",
                    side_effect=(tap_client, tempo_client),
                ),
                patch.object(shared_tempo.time, "monotonic", return_value=42.0),
                patch("drummer.hydrogen.HydrogenOscClient", return_value=hydrogen),
            ):
                tempo = shared_tempo.tap_shared_tempo()

            settings = load_sooperlooper_settings(path)

        self.assertEqual(tempo, 128.5)
        self.assertEqual(
            tap_client.set_global_parameter.call_args_list,
            [
                unittest.mock.call("sync_source", -3),
                unittest.mock.call("tap_tempo", 42.0),
            ],
        )
        tap_client.get_global_parameter.assert_called_once_with("tempo", timeout=0.2)
        tap_client.close.assert_called_once_with()
        self.assertEqual(
            tempo_client.set_global_parameter.call_args_list,
            [
                unittest.mock.call("sync_source", -3),
                unittest.mock.call("tempo", 128.5),
            ],
        )
        tempo_client.close.assert_called_once_with()
        hydrogen.set_tempo.assert_called_once_with(128.5)
        self.assertEqual(settings["global"]["tempo"], 128.5)

    def test_set_shared_tempo_rejects_out_of_range_values(self):
        with patch.object(shared_tempo, "SooperLooperOscClient") as client:
            with self.assertRaises(ValueError):
                shared_tempo.set_shared_tempo(301)
        client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
