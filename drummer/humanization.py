"""Prepare Hydrogen songs with saved, per-song humanization settings."""

from __future__ import annotations

import hashlib
import os
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

HUMANIZATION_FIELDS = {
    "swing": "swing_factor",
    "timing": "humanize_time",
    "velocity": "humanize_velocity",
}
HUMANIZATION_MAX = 127
GENERATED_SONGS_DIR = Path.home() / ".config" / "looper-pi" / "drummer"


def validate_humanization(settings: Any) -> dict[str, int]:
    if not isinstance(settings, dict) or set(settings) != set(HUMANIZATION_FIELDS):
        raise ValueError("Humanization requires swing, timing, and velocity values.")

    validated: dict[str, int] = {}
    for name, value in settings.items():
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 0 <= value <= HUMANIZATION_MAX
        ):
            raise ValueError(
                f"{name} must be an integer from 0 to {HUMANIZATION_MAX}."
            )
        validated[name] = value
    return validated


def _rebase_relative_sample_paths(root: ET.Element, source_path: Path) -> None:
    for element in root.iter():
        if element.tag not in ("filename", "playbackTrackFilename") or not element.text:
            continue
        sample_path = Path(element.text)
        if sample_path.is_absolute():
            continue
        original_sample = source_path.parent / sample_path
        if original_sample.is_file():
            element.text = str(original_sample.resolve())


def prepare_hydrogen_song(
    source_path: Path,
    humanization: dict[str, int],
    output_dir: Path = GENERATED_SONGS_DIR,
) -> Path:
    settings = validate_humanization(humanization)
    source_path = source_path.resolve(strict=True)
    if not source_path.is_file():
        raise ValueError(f"Hydrogen song is not a regular file: {source_path}")

    try:
        tree = ET.parse(source_path)
    except (OSError, ET.ParseError) as exc:
        raise RuntimeError(f"Could not read Hydrogen song {source_path}: {exc}") from exc

    root = tree.getroot()
    if root.tag != "song":
        raise RuntimeError(f"Hydrogen song has an unexpected XML root: {root.tag}")

    for setting, field in HUMANIZATION_FIELDS.items():
        node = root.find(field)
        if node is None:
            node = ET.SubElement(root, field)
        node.text = format(settings[setting] / HUMANIZATION_MAX, ".8g")

    _rebase_relative_sample_paths(root, source_path)
    digest = hashlib.sha256(str(source_path).encode("utf-8")).hexdigest()[:12]
    target_path = output_dir / f"{source_path.stem}-{digest}.h2song"
    temporary_path: Path | None = None
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=output_dir,
            prefix=f".{target_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            tree.write(stream, encoding="utf-8", xml_declaration=True)
        os.replace(temporary_path, target_path)
    except OSError as exc:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                raise RuntimeError(
                    f"Could not write prepared Hydrogen song: {exc}; "
                    f"temporary file cleanup failed: {cleanup_exc}"
                ) from exc
        raise RuntimeError(f"Could not write prepared Hydrogen song: {exc}") from exc
    return target_path
