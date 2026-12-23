"""Validation and persistence for the JACK metronome."""

from __future__ import annotations

import json
import math
import os
import socket
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path


MAX_REQUEST_SIZE = 4096
SUPPORTED_SUBDIVISIONS = frozenset({1, 2, 4})
SUPPORTED_SOUNDS = frozenset({"woodblock", "digital_beep"})


class MetronomeValidationError(ValueError):
    """Raised when a metronome setting or request is invalid."""


@dataclass(frozen=True)
class MetronomeSettings:
    enabled: bool
    volume: float
    subdivision: int
    accent_first: bool
    sound: str

    @classmethod
    def create(
        cls,
        enabled: object,
        volume: object,
        subdivision: object,
        accent_first: object,
        sound: object = "woodblock",
    ) -> "MetronomeSettings":
        if type(enabled) is not bool:
            raise MetronomeValidationError("Metronome enabled must be a boolean.")
        if type(accent_first) is not bool:
            raise MetronomeValidationError(
                "Metronome first-beat accent must be a boolean."
            )
        try:
            normalized_volume = float(volume)
        except (TypeError, ValueError) as exc:
            raise MetronomeValidationError(
                "Metronome volume must be a number."
            ) from exc
        if not math.isfinite(normalized_volume) or not 0.0 <= normalized_volume <= 1.0:
            raise MetronomeValidationError(
                "Metronome volume must be between 0 and 1."
            )
        if type(subdivision) is not int or subdivision not in SUPPORTED_SUBDIVISIONS:
            raise MetronomeValidationError(
                "Metronome subdivision must be 1, 2, or 4."
            )
        if not isinstance(sound, str) or sound not in SUPPORTED_SOUNDS:
            raise MetronomeValidationError(
                "Metronome sound must be woodblock or digital_beep."
            )
        return cls(enabled, normalized_volume, subdivision, accent_first, sound)


def default_settings_path() -> Path:
    return Path.home() / ".config" / "looper-pi" / "metronome.json"


def metronome_socket_path() -> Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime_dir:
        raise RuntimeError("XDG_RUNTIME_DIR n'est pas défini pour le métronome.")
    return Path(runtime_dir) / "looper-pi-metronome.sock"


def load_settings(path: Path) -> MetronomeSettings:
    if not path.exists():
        return MetronomeSettings.create(False, 0.35, 1, True)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MetronomeValidationError(
            f"Impossible de lire la configuration du métronome {path}: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise MetronomeValidationError(
            f"La configuration du métronome {path} doit contenir un objet JSON."
        )
    return MetronomeSettings.create(
        data.get("enabled"),
        data.get("volume"),
        data.get("subdivision"),
        data.get("accent_first"),
        data.get("sound", "woodblock"),
    )


def save_settings(path: Path, settings: MetronomeSettings) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        dir=path.parent,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as temporary:
            json.dump(
                {
                    "enabled": settings.enabled,
                    "volume": settings.volume,
                    "subdivision": settings.subdivision,
                    "accent_first": settings.accent_first,
                    "sound": settings.sound,
                },
                temporary,
                separators=(",", ":"),
            )
            temporary.write("\n")
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_name, path)
    except OSError:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def read_request(connection: socket.socket) -> object:
    received = bytearray()
    while b"\n" not in received:
        chunk = connection.recv(1024)
        if not chunk:
            raise ValueError("La requête métronome est incomplète.")
        received.extend(chunk)
        if len(received) > MAX_REQUEST_SIZE:
            raise ValueError("La requête métronome dépasse la taille autorisée.")
    try:
        return json.loads(received.split(b"\n", 1)[0].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("La requête métronome est invalide.") from exc


def send_response(connection: socket.socket, response: dict[str, object]) -> None:
    connection.sendall(
        json.dumps(response, separators=(",", ":")).encode("utf-8") + b"\n"
    )


def prepare_socket(path: Path) -> socket.socket:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        existing = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISSOCK(existing.st_mode):
            raise RuntimeError(f"Le chemin de socket métronome existe déjà : {path}")
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.settimeout(0.2)
            probe.connect(str(path))
        except (ConnectionRefusedError, FileNotFoundError):
            path.unlink()
        else:
            raise RuntimeError(f"Un service métronome écoute déjà sur {path}.")
        finally:
            probe.close()
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    os.chmod(path, 0o600)
    server.listen(8)
    server.settimeout(0.2)
    return server
