"""Browse and persist complete arrangements from the consolidated MIDI database."""

from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
from typing import Any

DEFAULT_MIDI_LIBRARY_ROOT = Path.home() / "MIDI" / "MIDIDrumLoop"
MIDI_LIBRARY_ROOT = Path(
    os.environ.get("LOOPER_PI_MIDI_ROOT", str(DEFAULT_MIDI_LIBRARY_ROOT))
).expanduser()
MIDI_DATABASE_PATH = Path(
    os.environ.get(
        "LOOPER_PI_MIDI_DATABASE",
        str(MIDI_LIBRARY_ROOT.parent / "MasterMidiDB.sqlite"),
    )
).expanduser()
MIDI_SELECTION_PATH = (
    Path.home() / ".config" / "looper-pi" / "midi-library.json"
)
TEMPO_TOLERANCE_BPM = 5.0
SUPPORTED_TIME_SIGNATURES = frozenset(
    (
        "2/4",
        "3/4",
        "4/4",
        "5/4",
        "6/4",
        "7/4",
        "3/8",
        "5/8",
        "6/8",
        "7/8",
        "9/8",
        "12/8",
    )
)
REQUIRED_SECTIONS = ("INTRO", "VERSE", "CHORUS", "OUTRO")
CATALOG_SECTIONS = (*REQUIRED_SECTIONS, "FILL")
SELECTION_SECTIONS = {
    "intro": "INTRO",
    "verse_1": "VERSE",
    "chorus": "CHORUS",
    "verse_2": "VERSE",
    "outro": "OUTRO",
    "fill": "FILL",
}
SECTION_FOLDER_PATTERN = re.compile(
    r"^\d{2,3}-S(?P<series>\d+)@",
    re.IGNORECASE,
)
_cache_lock = threading.Lock()
_database_cache_key: tuple[str, int, int] | None = None
_arrangement_cache: tuple[dict[str, Any], ...] = ()
VARIATION_PATTERN = re.compile(
    r"(?:variation|var)[ _-]*(\d+)",
    re.IGNORECASE,
)


class MidiLibraryError(RuntimeError):
    """Raised when MIDI library data cannot be loaded or saved."""


class MidiSelectionError(MidiLibraryError):
    """Raised when a requested arrangement selection is invalid."""


def _catalog_file_id(path: str) -> tuple[str, str] | None:
    parts = path.split("/")
    for index, part in enumerate(parts[:-1]):
        match = SECTION_FOLDER_PATTERN.match(part)
        if match is None:
            continue
        series = match.group("series")
        if len(series) < 3:
            return None
        parent = "/".join(parts[:index])
        return parent, series[:-1]
    return None


def _clean_label(value: str) -> str:
    label = value.split("@", 1)[-1] if "@" in value else value
    label = re.sub(r"^\d+", "", label).strip(" _-")
    return label.replace("#", "/").replace("_", " ").strip()


def _build_arrangements(records: list[Any]) -> tuple[dict[str, Any], ...]:
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        section = record.get("section")
        if not isinstance(section, str) or section.upper() not in CATALOG_SECTIONS:
            continue
        if "error" in record:
            continue
        path = record.get("path")
        if not isinstance(path, str) or not path:
            continue
        identity = _catalog_file_id(path)
        if identity is None:
            continue
        group_key = identity
        group = groups.get(group_key)
        if group is None:
            parts = path.split("/")
            section_index = next(
                index
                for index, part in enumerate(parts[:-1])
                if SECTION_FOLDER_PATTERN.match(part)
            )
            parent_parts = parts[:section_index]
            library = record.get("library") or (
                _clean_label(parent_parts[0]) if parent_parts else "Unknown library"
            )
            context = [
                _clean_label(part)
                for part in parent_parts[1:]
                if _clean_label(part)
            ]
            series = identity[1]
            title_parts = [str(library), *context, f"Groove {series}"]
            group = {
                "id": hashlib.sha256("\0".join(identity).encode("utf-8")).hexdigest()[:20],
                "name": " · ".join(title_parts),
                "library": str(library),
                "style_tags": set(),
                "feel": None,
                "sections": {section: [] for section in CATALOG_SECTIONS},
            }
            groups[group_key] = group

        style_tags = record.get("style_tags")
        if isinstance(style_tags, list):
            group["style_tags"].update(
                tag for tag in style_tags if isinstance(tag, str) and tag
            )
        feel = record.get("feel")
        if isinstance(feel, str) and feel:
            group["feel"] = feel
        signature = record.get("time_signature")

        variation = record.get("variation")
        if isinstance(variation, bool) or not isinstance(variation, int):
            variation = None
        bars = record.get("bar_count")
        if isinstance(bars, bool) or not isinstance(bars, int) or bars < 0:
            bars = None
        group["sections"][section.upper()].append(
            {
                "id": path,
                "name": Path(path).stem,
                "variation": variation,
                "bars": bars,
                "intensity": record.get("intensity"),
                "intensity2": record.get("intensity2"),
                "tempo_bpm": record.get("tempo_bpm"),
                "time_signature": signature,
            }
        )

    arrangements = []
    for group in groups.values():
        for section in group["sections"].values():
            section.sort(
                key=lambda variation: (
                    variation["variation"] is None,
                    variation["variation"] or 0,
                    variation["name"].casefold(),
                    variation["id"],
                )
            )
        if not all(group["sections"][section] for section in REQUIRED_SECTIONS):
            continue
        group["style_tags"] = sorted(group["style_tags"])
        arrangements.append(group)
    return tuple(sorted(arrangements, key=lambda group: group["name"].casefold()))


def _load_arrangements(database_path: Path) -> tuple[dict[str, Any], ...]:
    database_path = database_path.expanduser()
    try:
        stat = database_path.stat()
    except OSError as exc:
        raise MidiLibraryError(
            f"MIDI database is unavailable at {database_path}. Copy "
            "MasterMidiDB.sqlite into ~/MIDI. Details: "
            f"{exc}"
        ) from exc
    cache_key = (str(database_path.resolve()), stat.st_mtime_ns, stat.st_size)
    global _database_cache_key, _arrangement_cache
    with _cache_lock:
        if cache_key == _database_cache_key:
            return _arrangement_cache
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(
                database_path.resolve().as_uri() + "?mode=ro",
                uri=True,
            )
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                """
                SELECT
                    RelativePath,
                    FileName,
                    EntryName,
                    LibraryName,
                    LibraryFormattedName,
                    TempoBPM,
                    TimeSignature,
                    BarCount,
                    Intensity,
                    Intensity2,
                    Section,
                    Feel,
                    FolderStyleTags,
                    Genre
                FROM MasterMidiFiles
                WHERE Section IN ('INTRO', 'VERSE', 'CHORUS', 'OUTRO', 'FILL')
                ORDER BY FileID
                """
            ).fetchall()
        except (OSError, sqlite3.Error) as exc:
            raise MidiLibraryError(
                f"Could not read MIDI database at {database_path}: {exc}"
            ) from exc
        finally:
            if connection is not None:
                connection.close()

        records = []
        for row in rows:
            style_tags = []
            raw_style_tags = row["FolderStyleTags"]
            if isinstance(raw_style_tags, str):
                try:
                    parsed_style_tags = json.loads(raw_style_tags)
                except json.JSONDecodeError as exc:
                    raise MidiLibraryError(
                        f"Invalid style tags in MIDI database for "
                        f"{row['RelativePath']}: {exc}"
                    ) from exc
                if isinstance(parsed_style_tags, list):
                    style_tags = [
                        tag
                        for tag in parsed_style_tags
                        if isinstance(tag, str) and tag
                    ]
            if not style_tags and isinstance(row["Genre"], str) and row["Genre"]:
                style_tags = [row["Genre"].casefold()]
            variation_match = VARIATION_PATTERN.search(
                row["FileName"] or row["EntryName"] or row["RelativePath"]
            )
            records.append(
                {
                    "path": row["RelativePath"],
                    "library": (
                        row["LibraryFormattedName"]
                        or row["LibraryName"]
                        or "Unknown library"
                    ),
                    "style_tags": style_tags,
                    "feel": row["Feel"],
                    "section": row["Section"],
                    "variation": (
                        int(variation_match.group(1))
                        if variation_match is not None
                        else None
                    ),
                    "bar_count": row["BarCount"],
                    "intensity": row["Intensity"],
                    "intensity2": row["Intensity2"],
                    "tempo_bpm": row["TempoBPM"],
                    "time_signature": row["TimeSignature"],
                }
            )

        arrangements = _build_arrangements(records)
        _arrangement_cache = arrangements
        _database_cache_key = cache_key
        return arrangements


def _style_keys(group: dict[str, Any]) -> list[tuple[str, str]]:
    if group["style_tags"]:
        return [
            (f"genre:{tag}", tag.replace("-", " ").title())
            for tag in group["style_tags"]
        ]
    if group["feel"]:
        feel = group["feel"].replace("_", " ").title()
        return [(f"feel:{group['feel']}", feel)]
    return [(f"library:{group['library']}", group["library"].replace("_", " ").title())]


def _eligible_arrangements(
    arrangements: tuple[dict[str, Any], ...],
    tempo_bpm: float,
    time_signature: str,
) -> list[dict[str, Any]]:
    eligible = []
    for group in arrangements:
        sections: dict[str, list[dict[str, Any]]] = {}
        for section, variations in group["sections"].items():
            matched = [
                variation
                for variation in variations
                if variation["time_signature"] == time_signature
                and isinstance(variation["tempo_bpm"], (int, float))
                and not isinstance(variation["tempo_bpm"], bool)
                and math.isfinite(variation["tempo_bpm"])
                and abs(variation["tempo_bpm"] - tempo_bpm) <= TEMPO_TOLERANCE_BPM
            ]
            if matched:
                sections[section] = matched
        if not all(sections.get(section) for section in REQUIRED_SECTIONS):
            continue

        style_options = _style_keys(group)
        candidate_tempos = [
            variation["tempo_bpm"]
            for variations in sections.values()
            for variation in variations
        ]
        tempo = round(sum(candidate_tempos) / len(candidate_tempos), 1)
        eligible.append(
            {
                "id": group["id"],
                "name": group["name"],
                "library": group["library"],
                "styles": [
                    {"id": style_id, "name": style_name}
                    for style_id, style_name in style_options
                ],
                "tempo_bpm": tempo,
                "time_signature": time_signature,
                "sections": sections,
            }
        )
    return eligible


def _selection_file(path: Path) -> dict[str, Any] | None:
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        raise MidiLibraryError(f"Could not read saved MIDI selection: {exc}") from exc
    if not isinstance(saved, dict):
        raise MidiLibraryError("Saved MIDI selection must be a JSON object.")
    return saved


def get_midi_library(
    tempo_bpm: float,
    time_signature: str,
    style_id: str | None = None,
    database_path: Path = MIDI_DATABASE_PATH,
    selection_path: Path = MIDI_SELECTION_PATH,
) -> dict[str, Any]:
    if (
        isinstance(tempo_bpm, bool)
        or not isinstance(tempo_bpm, (int, float))
        or not math.isfinite(tempo_bpm)
        or not 20 <= tempo_bpm <= 300
    ):
        raise MidiLibraryError("Current session tempo is invalid.")
    if (
        not isinstance(time_signature, str)
        or time_signature not in SUPPORTED_TIME_SIGNATURES
    ):
        raise MidiLibraryError("Current session time signature is unsupported.")

    arrangements = _eligible_arrangements(
        _load_arrangements(database_path),
        float(tempo_bpm),
        time_signature,
    )
    styles_by_id: dict[str, dict[str, Any]] = {}
    for group in arrangements:
        for style in group["styles"]:
            entry = styles_by_id.setdefault(
                style["id"],
                {"id": style["id"], "name": style["name"], "count": 0},
            )
            entry["count"] += 1
    styles = sorted(
        styles_by_id.values(),
        key=lambda style: (style["name"].casefold(), style["id"]),
    )
    if style_id is not None:
        if not isinstance(style_id, str) or style_id not in styles_by_id:
            raise MidiSelectionError(
                "The selected style is not available at this tempo and meter."
            )
        arrangements = [
            group
            for group in arrangements
            if any(style["id"] == style_id for style in group["styles"])
        ]

    return {
        "available": True,
        "tempo_bpm": float(tempo_bpm),
        "tempo_tolerance_bpm": TEMPO_TOLERANCE_BPM,
        "time_signature": time_signature,
        "styles": styles,
        "arrangements": arrangements,
        "saved_selection": _selection_file(selection_path),
    }


def save_midi_selection(
    payload: dict[str, Any],
    tempo_bpm: float,
    time_signature: str,
    database_path: Path = MIDI_DATABASE_PATH,
    selection_path: Path = MIDI_SELECTION_PATH,
) -> dict[str, Any]:
    if set(payload) != {"arrangement_id", "style_id", "sections"}:
        raise MidiSelectionError(
            "MIDI selection requires arrangement_id, style_id, and sections."
        )
    style_id = payload["style_id"]
    library = get_midi_library(
        tempo_bpm,
        time_signature,
        style_id=style_id,
        database_path=database_path,
        selection_path=selection_path,
    )
    arrangement = next(
        (
            group
            for group in library["arrangements"]
            if group["id"] == payload["arrangement_id"]
        ),
        None,
    )
    if arrangement is None:
        raise MidiSelectionError(
            "The selected arrangement no longer matches the current tempo, meter, and style."
        )

    raw_sections = payload["sections"]
    if not isinstance(raw_sections, dict) or set(raw_sections) != set(SELECTION_SECTIONS):
        raise MidiSelectionError("MIDI selection contains unsupported sections.")
    normalized_sections: dict[str, list[str]] = {}
    for selection_name, catalog_section in SELECTION_SECTIONS.items():
        selected_ids = raw_sections[selection_name]
        if not isinstance(selected_ids, list) or any(
            not isinstance(item, str) for item in selected_ids
        ):
            raise MidiSelectionError(
                f"Selected variations for {selection_name} must be a list of IDs."
            )
        if len(selected_ids) != len(set(selected_ids)):
            raise MidiSelectionError(
                f"Selected variations for {selection_name} must not contain duplicates."
            )
        available_ids = {
            variation["id"]
            for variation in arrangement["sections"].get(catalog_section, [])
        }
        if not set(selected_ids) <= available_ids:
            raise MidiSelectionError(
                f"Selected variations for {selection_name} are not in this arrangement."
            )
        if selection_name != "fill" and not selected_ids:
            raise MidiSelectionError(
                f"Choose at least one variation for {selection_name.replace('_', ' ')}."
            )
        normalized_sections[selection_name] = selected_ids

    saved = {
        "arrangement_id": arrangement["id"],
        "arrangement_name": arrangement["name"],
        "style_id": style_id,
        "tempo_bpm": float(tempo_bpm),
        "time_signature": time_signature,
        "sections": normalized_sections,
        "random_each_loop": any(
            len(selected_ids) > 1 for selected_ids in normalized_sections.values()
        ),
    }
    _write_selection(selection_path, saved)
    return saved


def _write_selection(path: Path, payload: dict[str, Any]) -> None:
    temporary_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            json.dump(payload, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, path)
    except OSError as exc:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                raise MidiLibraryError(
                    f"Could not save MIDI selection: {exc}; temporary file cleanup failed: {cleanup_exc}"
                ) from exc
        raise MidiLibraryError(f"Could not save MIDI selection: {exc}") from exc
