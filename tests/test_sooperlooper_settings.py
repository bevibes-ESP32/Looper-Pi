import json
import tempfile
import unittest
from pathlib import Path

from looper.sooperlooper_settings import (
    SooperLooperSettingsError,
    eighths_per_cycle,
    load_sooperlooper_settings,
    save_loop_settings,
    save_sooperlooper_options,
)


class SooperLooperSettingsTests(unittest.TestCase):
    def test_missing_settings_default_to_jack_transport(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = load_sooperlooper_settings(
                Path(directory) / "sooperlooper.json"
            )

        self.assertEqual(settings["global"]["sync_source"], -1)

    def test_time_signature_maps_to_sooperlooper_cycle_length(self):
        self.assertEqual(eighths_per_cycle("4/4"), 8)
        self.assertEqual(eighths_per_cycle("3/4"), 6)
        self.assertEqual(eighths_per_cycle("9/8"), 9)

        with self.assertRaises(SooperLooperSettingsError):
            eighths_per_cycle("13/4")

    def test_saves_and_merges_settings_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sooperlooper.json"
            save_loop_settings(path, 0, {"wet": 0.6, "pan": 0.3})
            save_sooperlooper_options(
                path,
                {"tempo": 128, "sync_source": -1, "time_signature": "3/4"},
                1,
                {
                    "quantize": 2,
                    "round": False,
                    "sync": True,
                    "playback_sync": True,
                    "overdub_quantized": False,
                    "relative_sync": True,
                    "feedback": 0.9,
                    "input_gain": 0.7,
                },
            )

            settings = load_sooperlooper_settings(path)

            self.assertEqual(
                settings["global"],
                {"tempo": 128.0, "sync_source": -1, "time_signature": "3/4"},
            )
            self.assertEqual(settings["loops"]["0"], {"wet": 0.6, "pan": 0.3})
            self.assertEqual(
                settings["loops"]["1"],
                {
                    "quantize": 2,
                    "round": False,
                    "sync": True,
                    "playback_sync": True,
                    "overdub_quantized": False,
                    "relative_sync": True,
                    "feedback": 0.9,
                    "input_gain": 0.7,
                },
            )
            self.assertEqual(list(path.parent.iterdir()), [path])
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), settings)

    def test_rejects_malformed_or_unsupported_saved_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sooperlooper.json"
            path.write_text(
                json.dumps(
                    {
                        "global": {"tempo": 120, "sync_source": 0},
                        "loops": {"0": {"feedback": 1.5}},
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaises(SooperLooperSettingsError):
                load_sooperlooper_settings(path)

    def test_migrates_legacy_rel_sync_key(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sooperlooper.json"
            path.write_text(
                json.dumps(
                    {
                        "global": {
                            "tempo": 120,
                            "sync_source": -1,
                            "time_signature": "4/4",
                        },
                        "loops": {"0": {"rel_sync": True}},
                    }
                ),
                encoding="utf-8",
            )

            settings = load_sooperlooper_settings(path)

        self.assertEqual(
            settings["loops"]["0"],
            {"relative_sync": True},
        )

    def test_rejects_invalid_values_before_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sooperlooper.json"

            with self.assertRaises(SooperLooperSettingsError):
                save_sooperlooper_options(
                    path,
                    {
                        "tempo": 120,
                        "sync_source": -1,
                        "time_signature": "4/4",
                    },
                    0,
                    {"quantize": 4},
                )

            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
