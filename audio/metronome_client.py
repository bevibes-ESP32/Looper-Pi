"""Local JSON-line client for the JACK metronome service."""

from __future__ import annotations

import json
import socket
from typing import Any

from metronome_protocol import metronome_socket_path


SOCKET_TIMEOUT = 1.0


class MetronomeClientError(RuntimeError):
    """Raised when the local metronome service cannot complete a request."""


def request_metronome(command: str, **parameters: object) -> dict[str, Any]:
    request = {"command": command, **parameters}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(SOCKET_TIMEOUT)
            connection.connect(str(metronome_socket_path()))
            connection.sendall(
                json.dumps(request, separators=(",", ":")).encode("utf-8") + b"\n"
            )
            received = bytearray()
            while b"\n" not in received:
                chunk = connection.recv(4096)
                if not chunk:
                    raise MetronomeClientError(
                        "Le service métronome a fermé la connexion."
                    )
                received.extend(chunk)
    except (OSError, RuntimeError) as exc:
        raise MetronomeClientError(
            f"Service métronome indisponible : {exc}"
        ) from exc
    try:
        response = json.loads(received.split(b"\n", 1)[0].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MetronomeClientError(
            "Le service métronome a renvoyé une réponse invalide."
        ) from exc
    if not isinstance(response, dict):
        raise MetronomeClientError(
            "Le service métronome a renvoyé une réponse invalide."
        )
    if not response.get("ok"):
        raise MetronomeClientError(
            str(response.get("error") or "Commande métronome impossible.")
        )
    return response
