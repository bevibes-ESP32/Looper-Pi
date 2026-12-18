import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from drummer.options import (
    DrummerOptionsError,
    discover_drummer_options,
    load_drummer_selection,
    public_drummer_options,
    save_drummer_selection,
)


class DrummerOptionsTests(unittest.TestCase):
    def test_discovers_only_hydrogen_demo_songs_and_valid_drumkits(self):
        with TemporaryDirectory() as directory:
            data_dir = Path(directory)
            demos = data_dir / "demo_songs"
            demos.mkdir()
            (demos / "Starter_Groove.h2song").write_text("", encoding="utf-8")
            (demos / "ignore.txt").write_text("", encoding="utf-8")
            kits = data_dir / "drumkits"
            (kits / "RockKit").mkdir(parents=True)
            (kits / "RockKit" / "drumkit.xml").write_text("", encoding="utf-8")
            (kits / "broken").mkdir()

            options = discover_drummer_options((data_dir,))

        self.assertEqual(options["songs"][0]["id"], "Starter_Groove.h2song")
        self.assertEqual(options["songs"][0]["name"], "Starter Groove")
        self.assertEqual(options["kits"][0]["id"], "RockKit")
        self.assertEqual(len(options["kits"]), 1)

    def test_defaults_fall_back_to_available_demo_song_and_kit(self):
        options = {
            "songs": [{"id": "Demo.h2song", "name": "Demo", "path": "/demo"}],
            "kits": [{"id": "Kit", "name": "Kit", "path": "/kit"}],
        }

        self.assertEqual(
            load_drummer_selection(options, Path("missing.json")),
            {
                "song": "Demo.h2song",
                "kit": "Kit",
                "loop": True,
                "humanization": {"swing": 0, "timing": 0, "velocity": 0},
            },
        )

    def test_selection_persists_and_public_options_hide_filesystem_paths(self):
        options = {
            "songs": [{"id": "Demo.h2song", "name": "Demo", "path": "/private/demo"}],
            "kits": [{"id": "Kit", "name": "Kit", "path": "/private/kit"}],
        }
        selection = {
            "song": "Demo.h2song",
            "kit": "Kit",
            "loop": False,
            "humanization": {"swing": 40, "timing": 64, "velocity": 127},
        }
        with TemporaryDirectory() as directory:
            settings_path = Path(directory) / "drummer.json"
            save_drummer_selection(selection, options, settings_path)
            self.assertEqual(load_drummer_selection(options, settings_path), selection)

        public = public_drummer_options(options, selection)
        self.assertNotIn("/private", json.dumps(public))
        self.assertEqual(public["selection"], selection)

    def test_rejects_stale_saved_selection_and_invalid_loop_type(self):
        options = {
            "songs": [{"id": "Demo.h2song", "name": "Demo", "path": "/demo"}],
            "kits": [{"id": "Kit", "name": "Kit", "path": "/kit"}],
        }
        with TemporaryDirectory() as directory:
            settings_path = Path(directory) / "drummer.json"
            settings_path.write_text(
                json.dumps({"song": "removed.h2song", "kit": "Kit", "loop": True}),
                encoding="utf-8",
            )
            with self.assertRaises(DrummerOptionsError):
                load_drummer_selection(options, settings_path)

            with self.assertRaises(DrummerOptionsError):
                save_drummer_selection(
                    {"song": "Demo.h2song", "kit": "Kit", "loop": 1},
                    options,
                    settings_path,
                )

            settings_path.write_text(
                json.dumps(
                    {
                        "song": "Demo.h2song",
                        "kit": "Kit",
                        "loop": True,
                        "humanization": {"swing": 128, "timing": 0, "velocity": 0},
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(DrummerOptionsError):
                load_drummer_selection(options, settings_path)


if __name__ == "__main__":
    unittest.main()
