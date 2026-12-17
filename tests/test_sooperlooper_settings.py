import json
import tempfile
import unittest
from pathlib import Path

from looper.sooperlooper_settings import (
    SooperLooperSettingsError,
    load_sooperlooper_settings,
    save_loop_settings,
    save_sooperlooper_options,
)


class SooperLooperSettingsTests(unittest.TestCase):
    def test_saves_and_merges_settings_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sooperlooper.json"
            save_loop_settings(path, 0, {"wet": 0.6, "pan": 0.3})
            save_sooperlooper_options(
                path,
                {"tempo": 128, "sync_source": -1},
                1,
                {
                    "quantize": 2,
                    "round": False,
                    "sync": True,
                    "playback_sync": True,
                    "overdub_quantized": False,
                    "feedback": 0.9,
                    "input_gain": 0.7,
                },
            )

            settings = load_sooperlooper_settings(path)

            self.assertEqual(settings["global"], {"tempo": 128.0, "sync_source": -1})
            self.assertEqual(settings["loops"]["0"], {"wet": 0.6, "pan": 0.3})
            self.assertEqual(
                settings["loops"]["1"],
                {
                    "quantize": 2,
                    "round": False,
                    "sync": True,
                    "playback_sync": True,
                    "overdub_quantized": False,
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

    def test_rejects_invalid_values_before_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sooperlooper.json"

            with self.assertRaises(SooperLooperSettingsError):
                save_sooperlooper_options(
                    path,
                    {"tempo": 120, "sync_source": 0},
                    0,
                    {"quantize": 4},
                )

            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
