"""Index a local MIDI drum library without changing its source files."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any

CATALOG_SCHEMA_VERSION = 1
STYLE_KEYWORDS = {
    "aor": ("aor",),
    "ballad": ("ballad",),
    "blues": ("blues",),
    "country": ("country",),
    "disco": ("disco",),
    "electronic": ("electronic", "edm"),
    "folk": ("folk",),
    "funk": ("funk",),
    "fusion": ("fusion",),
    "gospel": ("gospel",),
    "hip-hop": ("hip hop", "hip-hop"),
    "indie": ("indie",),
    "jazz": ("jazz",),
    "latin": ("latin",),
    "metal": ("metal",),
    "orchestral": ("orchestral",),
    "pop": ("pop",),
    "punk": ("punk",),
    "r&b": ("r&b", "r and b"),
    "reggae": ("reggae",),
    "rock": ("rock",),
    "soul": ("soul",),
}
SECTION_KEYWORDS = (
    ("PRE_CHORUS", ("pre chorus", "pre-chorus", "prechorus")),
    ("INTRO", ("intro", "introduction")),
    ("VERSE", ("verse", "couplet")),
    ("CHORUS", ("chorus", "refrain")),
    ("BRIDGE", ("bridge",)),
    ("FILL", ("fill", "fills", "fill pack", "fillpack")),
    ("OUTRO", ("outro", "ending", "end")),
    ("BREAKDOWN", ("breakdown",)),
    ("BREAK", ("break",)),
    ("BUILD", ("build",)),
    ("TRANSITION", ("transition",)),
    ("SOLO", ("solo",)),
    ("TURNAROUND", ("turnaround", "turn around")),
    ("COUNT_IN", ("count in", "count-in", "countin")),
    ("JAM", ("jam track", "jam")),
)
FEEL_KEYWORDS = {
    "HALF_TIME": ("half time", "half-time", "halftime"),
    "SHUFFLE": ("shuffle",),
    "SWING": ("swing",),
    "STRAIGHT": ("straight",),
}
TEMPO_FOLDER_PATTERN = re.compile(r"(?<!\d)(\d{2,3})-S\d{2,5}(?:@|$)", re.IGNORECASE)
TEMPO_BPM_PATTERN = re.compile(r"(?<!\d)(\d{2,3})[\s_-]*BPM", re.IGNORECASE)
METER_FOLDER_PATTERN = re.compile(r"(?<!\d)([2-9]|1[0-2])#(2|4|8|16)(?!\d)")
VARIATION_PATTERN = re.compile(r"(?:variation|var)[ _-]*(\d+)", re.IGNORECASE)
TOKEN_SPLIT_PATTERN = re.compile(r"[^a-z0-9&]+")
INSTRUMENT_KEYWORDS = (
    "hat",
    "hats",
    "cymbal",
    "cymbals",
    "snare",
    "kick",
    "tom",
    "toms",
    "ride",
    "crash",
    "brush",
    "brushes",
    "stick",
    "sticks",
)
TECHNIQUE_KEYWORDS = (
    "roll",
    "rolls",
    "paradiddle",
    "rudiment",
    "flam",
    "drag",
)


class MidiCatalogError(RuntimeError):
    """Raised when a MIDI library cannot be indexed safely."""


def _read_vlq(data: bytes, offset: int) -> tuple[int, int]:
    value = 0
    for _ in range(4):
        if offset >= len(data):
            raise MidiCatalogError("Truncated MIDI variable-length value.")
        byte = data[offset]
        offset += 1
        value = (value << 7) | (byte & 0x7F)
        if byte & 0x80 == 0:
            return value, offset
    raise MidiCatalogError("MIDI variable-length value exceeds four bytes.")


def _midi_text(value: bytes) -> str:
    return value.decode("utf-8", errors="replace").strip("\0 ")


def parse_midi(data: bytes) -> dict[str, Any]:
    if len(data) < 14 or data[:4] != b"MThd":
        raise MidiCatalogError("Missing or truncated MIDI header.")

    header_length = int.from_bytes(data[4:8], "big")
    if header_length < 6 or 8 + header_length > len(data):
        raise MidiCatalogError("Invalid MIDI header length.")
    midi_format, track_count, division = (
        int.from_bytes(data[8:10], "big"),
        int.from_bytes(data[10:12], "big"),
        int.from_bytes(data[12:14], "big"),
    )
    if track_count == 0:
        raise MidiCatalogError("MIDI file has no tracks.")

    offset = 8 + header_length
    track_end_ticks: list[int] = []
    tempo_events: list[tuple[int, float]] = []
    meter_events: list[tuple[int, int, int]] = []
    markers: list[str] = []
    track_names: list[str] = []
    note_on_count = 0
    channels: set[int] = set()

    for _track_number in range(track_count):
        if offset + 8 > len(data) or data[offset : offset + 4] != b"MTrk":
            raise MidiCatalogError("Missing or truncated MIDI track chunk.")
        chunk_length = int.from_bytes(data[offset + 4 : offset + 8], "big")
        track_start = offset + 8
        track_end = track_start + chunk_length
        if track_end > len(data):
            raise MidiCatalogError("MIDI track chunk extends past end of file.")
        track = data[track_start:track_end]
        offset = track_end

        cursor = 0
        absolute_tick = 0
        running_status: int | None = None
        while cursor < len(track):
            delta, cursor = _read_vlq(track, cursor)
            absolute_tick += delta
            if cursor >= len(track):
                raise MidiCatalogError("MIDI event is missing its status byte.")

            first_byte = track[cursor]
            if first_byte & 0x80:
                status = first_byte
                cursor += 1
                if 0x80 <= status <= 0xEF:
                    running_status = status
            else:
                if running_status is None:
                    raise MidiCatalogError("MIDI running status has no prior status.")
                status = running_status

            if status == 0xFF:
                if cursor >= len(track):
                    raise MidiCatalogError("Truncated MIDI meta event.")
                meta_type = track[cursor]
                cursor += 1
                length, cursor = _read_vlq(track, cursor)
                payload_end = cursor + length
                if payload_end > len(track):
                    raise MidiCatalogError("MIDI meta event extends past its track.")
                payload = track[cursor:payload_end]
                cursor = payload_end
                if meta_type == 0x51 and length == 3:
                    microseconds = int.from_bytes(payload, "big")
                    if microseconds:
                        tempo_events.append(
                            (absolute_tick, 60_000_000 / microseconds)
                        )
                elif meta_type == 0x58 and length >= 2:
                    if payload[1] > 7 or payload[0] == 0:
                        continue
                    denominator = 1 << payload[1]
                    meter_events.append((absolute_tick, payload[0], denominator))
                elif meta_type == 0x03:
                    name = _midi_text(payload)
                    if name:
                        track_names.append(name)
                elif meta_type == 0x06:
                    marker = _midi_text(payload)
                    if marker:
                        markers.append(marker)
                if meta_type == 0x2F:
                    break
                continue

            if status in (0xF0, 0xF7):
                length, cursor = _read_vlq(track, cursor)
                cursor += length
                if cursor > len(track):
                    raise MidiCatalogError("MIDI SysEx event extends past its track.")
                continue
            if status >= 0xF0:
                system_data_lengths = {
                    0xF1: 1,
                    0xF2: 2,
                    0xF3: 1,
                    0xF6: 0,
                    0xF8: 0,
                    0xF9: 0,
                    0xFA: 0,
                    0xFB: 0,
                    0xFC: 0,
                    0xFD: 0,
                    0xFE: 0,
                }
                data_length = system_data_lengths.get(status)
                if data_length is None:
                    raise MidiCatalogError(f"Unsupported MIDI status 0x{status:02X}.")
                cursor += data_length
                if cursor > len(track):
                    raise MidiCatalogError("Truncated MIDI system event.")
                continue

            message_type = status & 0xF0
            data_length = 1 if message_type in (0xC0, 0xD0) else 2
            if cursor + data_length > len(track):
                raise MidiCatalogError("Truncated MIDI channel event.")
            if message_type == 0x90 and track[cursor + 1] > 0:
                note_on_count += 1
                channels.add(status & 0x0F)
            cursor += data_length

        track_end_ticks.append(absolute_tick)

    if division & 0x8000:
        ticks_per_quarter = None
    else:
        ticks_per_quarter = division
        if ticks_per_quarter == 0:
            raise MidiCatalogError("MIDI ticks-per-quarter value is zero.")

    tempo_events.sort(key=lambda event: event[0])
    meter_events.sort(key=lambda event: event[0])
    first_meter = next(
        (event for event in meter_events if event[0] == 0),
        meter_events[0] if meter_events else None,
    )
    time_signature = (
        f"{first_meter[1]}/{first_meter[2]}" if first_meter is not None else None
    )
    duration_ticks = max(track_end_ticks, default=0)
    duration_bars: float | None = None
    bar_count: int | None = None
    if ticks_per_quarter is not None and first_meter is not None:
        ticks_per_bar = (
            ticks_per_quarter * first_meter[1] * 4 / first_meter[2]
        )
        if ticks_per_bar > 0:
            duration_bars = duration_ticks / ticks_per_bar
            bar_count = math.ceil(duration_bars) if duration_ticks else 0

    return {
        "format": midi_format,
        "track_count": track_count,
        "ticks_per_quarter": ticks_per_quarter,
        "duration_ticks": duration_ticks,
        "duration_bars": round(duration_bars, 4) if duration_bars is not None else None,
        "bar_count": bar_count,
        "tempo_bpm": round(tempo_events[0][1], 3) if tempo_events else None,
        "tempo_event_count": len(tempo_events),
        "time_signature": time_signature,
        "note_on_count": note_on_count,
        "channels": sorted(channel + 1 for channel in channels),
        "track_names": track_names,
        "markers": markers,
    }


def _normalized_words(value: str) -> str:
    return " ".join(
        word for word in TOKEN_SPLIT_PATTERN.split(value.casefold()) if word
    )


def _has_keyword(value: str, keyword: str) -> bool:
    words = _normalized_words(value)
    phrase = _normalized_words(keyword)
    return bool(phrase and f" {phrase} " in f" {words} ")


def _clean_folder_name(value: str) -> str:
    label = value.split("@", 1)[-1] if "@" in value else value
    return re.sub(r"^\d+", "", label).strip(" _-")


def _classify_path(relative_path: Path) -> dict[str, Any]:
    directories = list(relative_path.parts[:-1])
    cleaned = [_clean_folder_name(part) for part in directories]
    all_directory_text = " ".join(cleaned)
    library = cleaned[0] if cleaned else None

    style_tags = sorted(
        style
        for style, keywords in STYLE_KEYWORDS.items()
        if any(_has_keyword(all_directory_text, keyword) for keyword in keywords)
    )
    feel = next(
        (
            label
            for label, keywords in FEEL_KEYWORDS.items()
            if any(_has_keyword(all_directory_text, keyword) for keyword in keywords)
        ),
        None,
    )

    tempo_from_path: int | None = None
    meter_from_path: str | None = None
    for part in reversed(directories):
        if tempo_from_path is None:
            match = TEMPO_FOLDER_PATTERN.search(part)
            if match:
                bpm = int(match.group(1))
                if 20 <= bpm <= 300:
                    tempo_from_path = bpm
        if tempo_from_path is None:
            match = TEMPO_BPM_PATTERN.search(part)
            if match:
                bpm = int(match.group(1))
                if 20 <= bpm <= 300:
                    tempo_from_path = bpm
        if meter_from_path is None:
            match = METER_FOLDER_PATTERN.search(part)
            if match:
                meter_from_path = f"{match.group(1)}/{match.group(2)}"

    section: str | None = None
    section_source = "unknown"
    for part in reversed(cleaned):
        for label, keywords in SECTION_KEYWORDS:
            if any(_has_keyword(part, keyword) for keyword in keywords):
                section = label
                section_source = "folder"
                break
        if section:
            break
    variation_match = VARIATION_PATTERN.search(relative_path.stem)

    return {
        "library": library or "Unclassified",
        "style_tags": style_tags,
        "feel": feel,
        "tempo_from_path": tempo_from_path,
        "meter_from_path": meter_from_path,
        "section": section,
        "section_source": section_source,
        "variation": int(variation_match.group(1)) if variation_match else None,
    }


def _classify_item_type(relative_path: Path, section: str | None) -> str:
    if section is not None:
        return "fill" if section == "FILL" else "song_section"

    content_parts = relative_path.parts[1:]
    content_text = " ".join(content_parts).casefold()
    if any(_has_keyword(content_text, keyword) for keyword in TECHNIQUE_KEYWORDS):
        return "technique"
    if any(_has_keyword(content_text, keyword) for keyword in INSTRUMENT_KEYWORDS):
        return "instrument_variation"
    if any(_has_keyword(content_text, keyword) for keyword in ("groove", "grooves", "beat", "beats", "jam")):
        return "groove"
    if VARIATION_PATTERN.search(relative_path.stem):
        return "variation"
    return "unclassified"


def _section_from_markers(markers: list[str]) -> str | None:
    for marker in markers:
        for label, keywords in SECTION_KEYWORDS:
            if any(_has_keyword(marker, keyword) for keyword in keywords):
                return label
    return None


def _catalog_record(path: Path, root: Path) -> dict[str, Any]:
    relative_path = path.relative_to(root)
    classification = _classify_path(relative_path)
    try:
        midi = parse_midi(path.read_bytes())
    except (OSError, MidiCatalogError) as exc:
        classification["item_type"] = _classify_item_type(
            relative_path,
            classification["section"],
        )
        return {
            "path": relative_path.as_posix(),
            **classification,
            "error": str(exc),
        }

    if classification["section"] is None:
        filename_section = _section_from_markers([relative_path.stem])
        marker_section = filename_section
        if marker_section is None:
            marker_section = _section_from_markers(midi["markers"])
        if marker_section is None:
            marker_section = _section_from_markers(midi["track_names"])
        if marker_section is not None:
            classification["section"] = marker_section
            classification["section_source"] = (
                "filename" if filename_section else "midi_metadata"
            )
    classification["item_type"] = _classify_item_type(
        relative_path,
        classification["section"],
    )

    midi_tempo = midi["tempo_bpm"]
    path_tempo = classification["tempo_from_path"]
    if midi_tempo is not None:
        tempo_bpm = midi_tempo
        tempo_source = "midi"
    elif path_tempo is not None:
        tempo_bpm = float(path_tempo)
        tempo_source = "folder_name"
    else:
        tempo_bpm = None
        tempo_source = "unknown"

    if midi["time_signature"] is not None:
        time_signature = midi["time_signature"]
        meter_source = "midi"
    else:
        time_signature = classification["meter_from_path"]
        meter_source = "folder_name" if time_signature else "unknown"

    return {
        "path": relative_path.as_posix(),
        **classification,
        "tempo_bpm": tempo_bpm,
        "tempo_source": tempo_source,
        "time_signature": time_signature,
        "meter_source": meter_source,
        "bar_count": midi["bar_count"],
        "duration_bars": midi["duration_bars"],
        "note_on_count": midi["note_on_count"],
        "track_count": midi["track_count"],
        "track_names": midi["track_names"],
        "markers": midi["markers"],
    }


def _walk_midi_files(root: Path):
    for directory, child_directories, file_names in os.walk(root):
        child_directories.sort(key=str.casefold)
        for file_name in sorted(file_names, key=str.casefold):
            if Path(file_name).suffix.casefold() == ".mid":
                yield Path(directory) / file_name


def build_catalog(
    root: Path,
    output: Path,
    limit: int | None = None,
) -> dict[str, Any]:
    root = root.resolve()
    output = output.resolve()
    if not root.is_dir():
        raise MidiCatalogError(f"MIDI library directory does not exist: {root}")
    if output == root or root in output.parents:
        raise MidiCatalogError("Catalog output must be outside the MIDI source library.")
    if limit is not None and limit < 1:
        raise MidiCatalogError("Limit must be a positive integer.")

    output.parent.mkdir(parents=True, exist_ok=True)
    file_count = 0
    error_count = 0
    libraries: Counter[str] = Counter()
    sections: Counter[str] = Counter()
    styles: Counter[str] = Counter()
    feels: Counter[str] = Counter()
    item_types: Counter[str] = Counter()
    tempos: Counter[str] = Counter()
    meters: Counter[str] = Counter()
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f"{output.name}.",
        suffix=".tmp",
        dir=output.parent,
        text=True,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as catalog_file:
            catalog_file.write(
                json.dumps(
                    {
                        "schema_version": CATALOG_SCHEMA_VERSION,
                        "source_root": str(root),
                        "generated_at": datetime.now(timezone.utc).isoformat(),
                    },
                    ensure_ascii=False,
                )[:-1]
            )
            catalog_file.write(',\n  "files": [\n')
            first_record = True
            for path in _walk_midi_files(root):
                if limit is not None and file_count >= limit:
                    break
                record = _catalog_record(path, root)
                if not first_record:
                    catalog_file.write(",\n")
                catalog_file.write("    ")
                json.dump(record, catalog_file, ensure_ascii=False, separators=(",", ":"))
                first_record = False
                file_count += 1

                if "error" in record:
                    error_count += 1
                libraries[record["library"]] += 1
                section = record.get("section") or "UNKNOWN"
                sections[section] += 1
                item_types[record["item_type"]] += 1
                for style in record["style_tags"]:
                    styles[style] += 1
                if record.get("feel"):
                    feels[record["feel"]] += 1
                if record.get("tempo_bpm") is not None:
                    tempos[str(round(record["tempo_bpm"]))] += 1
                if record.get("time_signature"):
                    meters[record["time_signature"]] += 1
            summary = {
                "file_count": file_count,
                "parse_error_count": error_count,
                "by_library": dict(sorted(libraries.items())),
                "by_section": dict(sorted(sections.items())),
                "by_item_type": dict(sorted(item_types.items())),
                "by_style_tag": dict(sorted(styles.items())),
                "by_feel": dict(sorted(feels.items())),
                "by_rounded_tempo": dict(sorted(tempos.items(), key=lambda item: int(item[0]))),
                "by_time_signature": dict(sorted(meters.items())),
            }
            catalog_file.write("\n  ],\n  \"summary\": ")
            json.dump(summary, catalog_file, ensure_ascii=False, separators=(",", ":"))
            catalog_file.write("\n}\n")
            catalog_file.flush()
            os.fsync(catalog_file.fileno())
        os.replace(temporary_name, output)
    except Exception:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("midi_root", type=Path, help="Root folder of the MIDI library")
    parser.add_argument(
        "--output",
        type=Path,
        help="Output catalog JSON (default: <library>_midi_catalog.json beside the library)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        help="Index only the first N files (useful for a quick classification preview)",
    )
    args = parser.parse_args()
    output = args.output or args.midi_root.parent / f"{args.midi_root.name}_midi_catalog.json"
    try:
        summary = build_catalog(args.midi_root, output, args.limit)
    except (MidiCatalogError, OSError) as exc:
        parser.error(str(exc))
    tempo_bins = summary["by_rounded_tempo"]
    tempo_values = [int(value) for value in tempo_bins]
    print(
        json.dumps(
            {
                "output": str(output),
                "file_count": summary["file_count"],
                "parse_error_count": summary["parse_error_count"],
                "library_count": len(summary["by_library"]),
                "tempo_range_bpm": (
                    [min(tempo_values), max(tempo_values)] if tempo_values else None
                ),
                "by_section": summary["by_section"],
                "by_item_type": summary["by_item_type"],
                "by_style_tag": summary["by_style_tag"],
                "by_feel": summary["by_feel"],
                "by_time_signature": summary["by_time_signature"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
