import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from drummer.midi_library import (
    MidiSelectionError,
    get_midi_library,
    save_midi_selection,
)


def _record(
    sequence,
    section,
    tempo=120.0,
    meter="4/4",
    variation=1,
    bars=2,
    folder_tempo=80,
    intensity=5,
    intensity2=7,
):
    return {
        "path": (
            "000329@ROCK_SONGS/205@STRAIGHT_4#4/"
            f"{folder_tempo:03d}-S{sequence}@{section}/Variation_{variation:02d}.mid"
        ),
        "library": "Rock Songs",
        "style_tags": ["rock"],
        "feel": "STRAIGHT",
        "section": section,
        "variation": variation,
        "bar_count": bars,
        "intensity": intensity,
        "intensity2": intensity2,
        "tempo_bpm": tempo,
        "time_signature": meter,
    }


def _complete_records():
    records = [
        _record("061", "INTRO", variation=1),
        _record("061", "INTRO", tempo=125.0, variation=2, bars=4),
        _record("062", "VERSE"),
        _record("062", "VERSE", tempo=125.0, variation=2, folder_tempo=125),
        _record("064", "CHORUS"),
        _record("067", "OUTRO"),
        _record("066", "FILL", variation=1),
        _record("061", "INTRO", meter="6/8"),
    ]
    return records


def _database_path(directory, records):
    database_path = Path(directory) / "MasterMidiDB.sqlite"
    connection = sqlite3.connect(database_path)
    connection.execute(
        """
        CREATE TABLE MasterMidiFiles (
            FileID INTEGER PRIMARY KEY,
            RelativePath TEXT NOT NULL,
            FileName TEXT,
            EntryName TEXT,
            LibraryName TEXT,
            LibraryFormattedName TEXT,
            TempoBPM REAL,
            TimeSignature TEXT,
            BarCount INTEGER,
            Intensity INTEGER,
            Intensity2 INTEGER,
            Section TEXT,
            Feel TEXT,
            FolderStyleTags TEXT,
            Genre TEXT
        )
        """
    )
    for file_id, record in enumerate(records, start=1):
        path = record["path"]
        connection.execute(
            """
            INSERT INTO MasterMidiFiles (
                FileID, RelativePath, FileName, EntryName, LibraryName,
                LibraryFormattedName, TempoBPM, TimeSignature, BarCount,
                Intensity, Intensity2,
                Section, Feel, FolderStyleTags, Genre
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                file_id,
                path,
                Path(path).name,
                Path(path).stem,
                record.get("library"),
                record.get("library"),
                record.get("tempo_bpm"),
                record.get("time_signature"),
                record.get("bar_count"),
                record.get("intensity"),
                record.get("intensity2"),
                record.get("section"),
                record.get("feel"),
                json.dumps(record.get("style_tags", [])),
                None,
            ),
        )
    connection.commit()
    connection.close()
    return database_path


class MidiLibraryTests(unittest.TestCase):
    def test_filters_complete_arrangements_by_meter_and_inclusive_tempo_range(self):
        records = _complete_records()
        records.extend(
            [
                _record("071", "INTRO"),
                _record("072", "VERSE", tempo=125.1),
                _record("074", "CHORUS"),
                _record("077", "OUTRO"),
            ]
        )
        with tempfile.TemporaryDirectory() as directory:
            database_path = _database_path(directory, records)

            result = get_midi_library(120, "4/4", database_path=database_path)

        self.assertEqual(len(result["arrangements"]), 1)
        arrangement = result["arrangements"][0]
        self.assertEqual(arrangement["sections"]["INTRO"][1]["tempo_bpm"], 125.0)
        self.assertEqual(arrangement["sections"]["INTRO"][1]["bars"], 4)
        self.assertEqual(arrangement["sections"]["INTRO"][0]["intensity"], 5)
        self.assertEqual(arrangement["sections"]["INTRO"][0]["intensity2"], 7)
        self.assertEqual(len(arrangement["sections"]["VERSE"]), 2)
        self.assertEqual(arrangement["sections"]["FILL"][0]["name"], "Variation_01")
        self.assertEqual(result["styles"][0]["id"], "genre:rock")

    def test_saves_valid_multi_variation_selection_with_random_policy(self):
        records = _complete_records()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database_path = _database_path(root, records)
            selection_path = root / "settings" / "selection.json"
            arrangement = get_midi_library(
                120,
                "4/4",
                database_path=database_path,
            )["arrangements"][0]
            intro_ids = [item["id"] for item in arrangement["sections"]["INTRO"]]
            verse_id = arrangement["sections"]["VERSE"][0]["id"]
            selection = save_midi_selection(
                {
                    "arrangement_id": arrangement["id"],
                    "style_id": "genre:rock",
                    "sections": {
                        "intro": intro_ids,
                        "verse_1": [verse_id],
                        "chorus": [arrangement["sections"]["CHORUS"][0]["id"]],
                        "verse_2": [verse_id],
                        "outro": [arrangement["sections"]["OUTRO"][0]["id"]],
                        "fill": [],
                    },
                },
                120,
                "4/4",
                database_path=database_path,
                selection_path=selection_path,
            )
            saved = json.loads(selection_path.read_text(encoding="utf-8"))

        self.assertTrue(selection["random_each_loop"])
        self.assertEqual(saved, selection)
        self.assertEqual(selection["sections"]["verse_1"], selection["sections"]["verse_2"])

    def test_rejects_ids_that_do_not_belong_to_the_chosen_arrangement(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = _database_path(directory, _complete_records())
            arrangement = get_midi_library(
                120,
                "4/4",
                database_path=database_path,
            )["arrangements"][0]
            with self.assertRaises(MidiSelectionError):
                save_midi_selection(
                    {
                        "arrangement_id": arrangement["id"],
                        "style_id": "genre:rock",
                        "sections": {
                            "intro": ["../../outside.mid"],
                            "verse_1": [arrangement["sections"]["VERSE"][0]["id"]],
                            "chorus": [arrangement["sections"]["CHORUS"][0]["id"]],
                            "verse_2": [arrangement["sections"]["VERSE"][0]["id"]],
                            "outro": [arrangement["sections"]["OUTRO"][0]["id"]],
                            "fill": [],
                        },
                    },
                    120,
                    "4/4",
                    database_path=database_path,
                    selection_path=Path(directory) / "selection.json",
                )

    def test_reports_missing_database_instead_of_returning_empty_library(self):
        with tempfile.TemporaryDirectory() as directory:
            missing_database = Path(directory) / "missing.sqlite"
            with self.assertRaisesRegex(RuntimeError, "MIDI database is unavailable"):
                get_midi_library(120, "4/4", database_path=missing_database)


if __name__ == "__main__":
    unittest.main()
