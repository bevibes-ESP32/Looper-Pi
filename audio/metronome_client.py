"""Local JSON-line client for the JACK metronome service."""

from __future__ import annotations

import json
import socket
import time
from typing import Any

from metronome_protocol import metronome_socket_path


SOCKET_TIMEOUT = 1.0
SOCKET_RETRIES = 3
SOCKET_RETRY_DELAY = 0.1


class MetronomeClientError(RuntimeError):
    """Raised when the local metronome service cannot complete a request."""


class MetronomeSocketMissingError(MetronomeClientError):
    """Raised when the metronome Unix socket does not exist."""


class MetronomeConnectionRefusedError(MetronomeClientError):
    """Raised when a stale or stopped metronome socket refuses connection."""


class MetronomeTimeoutError(MetronomeClientError):
    """Raised when the metronome service does not answer before timeout."""


class MetronomeInvalidResponseError(MetronomeClientError):
    """Raised when the metronome service returns malformed JSON."""


def request_metronome(command: str, **parameters: object) -> dict[str, Any]:
    request = {"command": command, **parameters}
    try:
        socket_path = metronome_socket_path()
    except RuntimeError as exc:
        raise MetronomeClientError(
            f"Configuration du socket métronome indisponible : {exc}"
        ) from exc
    last_error: MetronomeClientError | None = None
    for attempt in range(SOCKET_RETRIES):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(SOCKET_TIMEOUT)
                connection.connect(str(socket_path))
                connection.sendall(
                    json.dumps(request, separators=(",", ":")).encode("utf-8")
                    + b"\n"
                )
                received = bytearray()
                while b"\n" not in received:
                    chunk = connection.recv(4096)
                    if not chunk:
                        raise MetronomeClientError(
                            "Le service métronome a fermé la connexion."
                        )
                    received.extend(chunk)
            break
        except FileNotFoundError as exc:
            last_error = MetronomeSocketMissingError(
                f"Socket métronome absent : {socket_path}"
            )
        except ConnectionRefusedError as exc:
            last_error = MetronomeConnectionRefusedError(
                f"Connexion refusée par le service métronome : {socket_path}"
            )
        except socket.timeout as exc:
            last_error = MetronomeTimeoutError(
                "Le service métronome n'a pas répondu avant le timeout."
            )
        except OSError as exc:
            last_error = MetronomeClientError(
                f"Connexion au service métronome impossible : {exc}"
            )
        if attempt + 1 < SOCKET_RETRIES:
            time.sleep(SOCKET_RETRY_DELAY)
    else:
        assert last_error is not None
        raise last_error
    try:
        response = json.loads(received.split(b"\n", 1)[0].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MetronomeInvalidResponseError(
            "Le service métronome a renvoyé une réponse invalide."
        ) from exc
    if not isinstance(response, dict):
        raise MetronomeInvalidResponseError(
            "Le service métronome a renvoyé une réponse invalide."
        )
    if not response.get("ok"):
        raise MetronomeClientError(
            str(response.get("error") or "Commande métronome impossible.")
        )
    return response
