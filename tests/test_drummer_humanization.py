import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from tempfile import TemporaryDirectory

from drummer.humanization import (
    GENERATED_SONGS_DIR,
    prepare_hydrogen_song,
    validate_humanization,
)


class DrummerHumanizationTests(unittest.TestCase):
    def test_generated_songs_are_under_the_service_writable_config_directory(self):
        writable_config = Path.home() / ".config" / "looper-pi"
        self.assertEqual(GENERATED_SONGS_DIR.parent, writable_config)

    def test_prepares_independent_song_with_saved_settings_and_keeps_notes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source_dir = root / "source"
            source_dir.mkdir()
            sample = source_dir / "samples" / "kick.wav"
            sample.parent.mkdir()
            sample.write_bytes(b"sample")
            source = source_dir / "demo.h2song"
            source.write_text(
                "<song><swing_factor>0.1</swing_factor>"
                "<humanize_time>0</humanize_time>"
                "<humanize_velocity>0</humanize_velocity>"
                "<instrumentList><instrument><layer>"
                "<filename>samples/kick.wav</filename>"
                "</layer></instrument></instrumentList>"
                "<patternList><pattern><noteList><note>"
                "<velocity>0.72</velocity><leadlag>0.15</leadlag>"
                "</note></noteList></pattern></patternList></song>",
                encoding="utf-8",
            )
            output_dir = root / "prepared"

            prepared = prepare_hydrogen_song(
                source,
                {"swing": 64, "timing": 32, "velocity": 127},
                output_dir,
            )

            prepared_root = ET.parse(prepared).getroot()
            original_root = ET.parse(source).getroot()

        self.assertNotEqual(prepared, source)
        self.assertAlmostEqual(
            float(prepared_root.findtext("swing_factor")),
            64 / 127,
            places=7,
        )
        self.assertEqual(prepared_root.findtext("humanize_time"), "0.2519685")
        self.assertEqual(prepared_root.findtext("humanize_velocity"), "1")
        self.assertEqual(prepared_root.findtext(".//velocity"), "0.72")
        self.assertEqual(prepared_root.findtext(".//leadlag"), "0.15")
        self.assertEqual(prepared_root.findtext(".//filename"), str(sample.resolve()))
        self.assertEqual(original_root.findtext("swing_factor"), "0.1")

    def test_rejects_invalid_humanization_settings(self):
        for value in (
            {"swing": 0, "timing": 0},
            {"swing": True, "timing": 0, "velocity": 0},
            {"swing": 0, "timing": 128, "velocity": 0},
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_humanization(value)

    def test_rejects_non_song_xml(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "not-a-song.h2song"
            source.write_text("<not_song />", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                prepare_hydrogen_song(
                    source,
                    {"swing": 0, "timing": 0, "velocity": 0},
                    Path(directory) / "prepared",
                )


if __name__ == "__main__":
    unittest.main()
