import json
import tempfile
import unittest
from pathlib import Path

from drummer.catalog import build_catalog, parse_midi


def _vlq(value):
    encoded = [value & 0x7F]
    value >>= 7
    while value:
        encoded.insert(0, (value & 0x7F) | 0x80)
        value >>= 7
    return bytes(encoded)


def _midi_file():
    track = b"".join(
        (
            b"\x00\xff\x51\x03\x07\xa1\x20",
            b"\x00\xff\x58\x04\x04\x02\x18\x08",
            b"\x00\x90\x24\x64",
            _vlq(60) + b"\x80\x24\x00",
            b"\x00\xff\x2f\x00",
        )
    )
    header = b"MThd" + (6).to_bytes(4, "big") + b"\x00\x00\x00\x01\x01\xe0"
    return header + b"MTrk" + len(track).to_bytes(4, "big") + track


class MidiCatalogTests(unittest.TestCase):
    def test_reads_embedded_tempo_meter_and_duration_from_midi(self):
        parsed = parse_midi(_midi_file())

        self.assertEqual(parsed["tempo_bpm"], 120.0)
        self.assertEqual(parsed["time_signature"], "4/4")
        self.assertEqual(parsed["note_on_count"], 1)
        self.assertEqual(parsed["duration_ticks"], 60)
        self.assertEqual(parsed["bar_count"], 1)

    def test_catalog_classifies_path_and_keeps_malformed_files_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            root = parent / "MIDI"
            sample_dir = (
                root
                / "000329@ROCK_SONGS"
                / "205@STRAIGHT_4#4"
                / "080-S061@PRE_CHORUS"
            )
            sample_dir.mkdir(parents=True)
            valid = sample_dir / "Variation_03.mid"
            valid.write_bytes(_midi_file())
            malformed = root / "bad.mid"
            malformed.write_bytes(b"not midi")
            output = parent / "catalog.json"

            summary = build_catalog(root, output)
            catalog = json.loads(output.read_text(encoding="utf-8"))

        self.assertEqual(summary["file_count"], 2)
        self.assertEqual(summary["parse_error_count"], 1)
        valid_record = next(item for item in catalog["files"] if item["path"].endswith("Variation_03.mid"))
        self.assertEqual(valid_record["section"], "PRE_CHORUS")
        self.assertEqual(valid_record["section_source"], "folder")
        self.assertEqual(valid_record["item_type"], "song_section")
        self.assertEqual(valid_record["style_tags"], ["rock"])
        self.assertEqual(valid_record["feel"], "STRAIGHT")
        self.assertEqual(valid_record["tempo_bpm"], 120.0)
        self.assertEqual(valid_record["tempo_from_path"], 80)
        self.assertEqual(valid_record["tempo_source"], "midi")
        self.assertEqual(valid_record["time_signature"], "4/4")
        self.assertEqual(valid_record["variation"], 3)
        self.assertTrue(any("error" in item for item in catalog["files"]))
        self.assertEqual(
            next(item for item in catalog["files"] if "error" in item)["item_type"],
            "unclassified",
        )


if __name__ == "__main__":
    unittest.main()
