"""Discover Hydrogen demo songs and drumkits and persist Drummer selections."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

SYSTEM_DATA_DIR = Path("/usr/share/hydrogen/data")
USER_DATA_DIR = Path.home() / ".hydrogen" / "data"
DRUMMER_SETTINGS_PATH = Path.home() / ".config" / "looper-pi" / "drummer.json"
DEFAULT_SONG_ID = "GM_kit_demo1.h2song"
DEFAULT_KIT_ID = "GMRockKit"
DEFAULT_HUMANIZATION = {"swing": 0, "timing": 0, "velocity": 0}
HUMANIZATION_MAX = 127


class DrummerOptionsError(RuntimeError):
    pass


def discover_drummer_options(
    data_dirs: tuple[Path, ...] = (SYSTEM_DATA_DIR, USER_DATA_DIR),
) -> dict[str, list[dict[str, str]]]:
    songs: dict[str, dict[str, str]] = {}
    kits: dict[str, dict[str, str]] = {}

    for data_dir in data_dirs:
        demo_dir = data_dir / "demo_songs"
        if demo_dir.is_dir():
            for path in sorted(demo_dir.glob("*.h2song")):
                if path.is_symlink() or not path.is_file():
                    continue
                songs.setdefault(
                    path.name,
                    {
                        "id": path.name,
                        "name": path.stem.replace("_", " "),
                        "path": str(path),
                    },
                )

        kit_dir = data_dir / "drumkits"
        if kit_dir.is_dir():
            for path in sorted(kit_dir.iterdir()):
                if (
                    not path.is_symlink()
                    and path.is_dir()
                    and (path / "drumkit.xml").is_file()
                    and not (path / "drumkit.xml").is_symlink()
                ):
                    kits.setdefault(
                        path.name,
                        {
                            "id": path.name,
                            "name": path.name,
                            "path": str(path),
                        },
                    )

    return {"songs": list(songs.values()), "kits": list(kits.values())}


def load_drummer_selection(
    options: dict[str, list[dict[str, str]]],
    settings_path: Path = DRUMMER_SETTINGS_PATH,
) -> dict[str, Any]:
    try:
        saved = json.loads(settings_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        saved = {}
    except (OSError, json.JSONDecodeError) as exc:
        raise DrummerOptionsError(f"Could not read Drummer settings: {exc}") from exc

    if not isinstance(saved, dict):
        raise DrummerOptionsError("Drummer settings must contain a JSON object.")

    defaults = {
        "song": DEFAULT_SONG_ID,
        "kit": DEFAULT_KIT_ID,
        "loop": True,
    }
    selection: dict[str, Any] = {}
    for key in ("song", "kit"):
        available = {option["id"] for option in options[key + "s"]}
        if key in saved:
            value = saved[key]
            if value is not None and (
                not isinstance(value, str) or value not in available
            ):
                raise DrummerOptionsError(
                    f"The saved Hydrogen {key} is no longer installed: {value}"
                )
            if value is None and key == "song":
                raise DrummerOptionsError("No Hydrogen demo songs are installed.")
            selection[key] = value
        elif defaults[key] in available:
            selection[key] = defaults[key]
        elif options[key + "s"]:
            selection[key] = options[key + "s"][0]["id"]
        else:
            selection[key] = None

    if selection["song"] is None:
        raise DrummerOptionsError("No Hydrogen demo songs are installed.")

    loop = saved.get("loop", True)
    if not isinstance(loop, bool):
        raise DrummerOptionsError("The saved Hydrogen loop setting is invalid.")
    selection["loop"] = loop

    humanization = saved.get("humanization", dict(DEFAULT_HUMANIZATION))
    if not isinstance(humanization, dict) or set(humanization) != set(
        DEFAULT_HUMANIZATION
    ):
        raise DrummerOptionsError("The saved Hydrogen humanization settings are invalid.")
    for key, value in humanization.items():
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 0 <= value <= HUMANIZATION_MAX
        ):
            raise DrummerOptionsError(
                f"The saved Hydrogen {key} humanization value must be an integer "
                f"from 0 to {HUMANIZATION_MAX}."
            )
    selection["humanization"] = humanization
    return selection


def save_drummer_selection(
    selection: dict[str, Any],
    options: dict[str, list[dict[str, str]]],
    settings_path: Path = DRUMMER_SETTINGS_PATH,
) -> None:
    for key in ("song", "kit"):
        value = selection.get(key)
        available = {option["id"] for option in options[key + "s"]}
        if value is not None and (not isinstance(value, str) or value not in available):
            raise DrummerOptionsError(f"Unsupported Hydrogen {key}: {value}")
        if key == "song" and value is None:
            raise DrummerOptionsError("A Hydrogen demo song must be selected.")
    if not isinstance(selection.get("loop"), bool):
        raise DrummerOptionsError("The Hydrogen loop setting must be a boolean.")
    humanization = selection.get("humanization")
    if not isinstance(humanization, dict) or set(humanization) != set(
        DEFAULT_HUMANIZATION
    ):
        raise DrummerOptionsError("Hydrogen humanization settings are required.")
    for key, value in humanization.items():
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 0 <= value <= HUMANIZATION_MAX
        ):
            raise DrummerOptionsError(
                f"Hydrogen {key} humanization must be an integer "
                f"from 0 to {HUMANIZATION_MAX}."
            )

    temporary_path: Path | None = None
    try:
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=settings_path.parent,
            prefix=f".{settings_path.name}.",
            delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            json.dump(selection, stream, indent=2)
            stream.write("\n")
        os.replace(temporary_path, settings_path)
    except OSError as exc:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                raise DrummerOptionsError(
                    f"Could not save Drummer settings: {exc}; temporary file cleanup failed: {cleanup_exc}"
                ) from exc
        raise DrummerOptionsError(f"Could not save Drummer settings: {exc}") from exc


def option_by_id(
    options: dict[str, list[dict[str, str]]], group: str, option_id: str
) -> dict[str, str] | None:
    return next(
        (option for option in options[group] if option["id"] == option_id),
        None,
    )


def public_drummer_options(
    options: dict[str, list[dict[str, str]]],
    selection: dict[str, Any],
) -> dict[str, Any]:
    return {
        group: [
            {"id": option["id"], "name": option["name"]}
            for option in options[group]
        ]
        for group in ("songs", "kits")
    } | {"selection": selection}
