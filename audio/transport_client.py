"""Small client for the local JACK transport coordinator socket."""

from __future__ import annotations

import json
import socket
from typing import Any

from transport_protocol import transport_socket_path

MAX_RESPONSE_SIZE = 8192
SOCKET_TIMEOUT = 1.5


class TransportClientError(RuntimeError):
    """Raised when the local transport service cannot complete a request."""


def request_transport(command: str, **parameters: object) -> dict[str, Any]:
    request = {"command": command, **parameters}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(SOCKET_TIMEOUT)
            connection.connect(str(transport_socket_path()))
            connection.sendall(
                json.dumps(request, separators=(",", ":")).encode("utf-8") + b"\n"
            )
            response_bytes = bytearray()
            while b"\n" not in response_bytes:
                chunk = connection.recv(1024)
                if not chunk:
                    raise TransportClientError(
                        "Le service transport a fermé la connexion sans réponse."
                    )
                response_bytes.extend(chunk)
                if len(response_bytes) > MAX_RESPONSE_SIZE:
                    raise TransportClientError(
                        "La réponse du service transport dépasse la limite autorisée."
                    )
    except (OSError, RuntimeError, TimeoutError) as exc:
        raise TransportClientError(
            f"Service transport JACK indisponible : {exc}"
        ) from exc

    try:
        response = json.loads(response_bytes.split(b"\n", 1)[0].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TransportClientError(
            "Le service transport a renvoyé une réponse invalide."
        ) from exc
    if not isinstance(response, dict):
        raise TransportClientError("Le service transport a renvoyé une réponse invalide.")
    if not response.get("ok"):
        raise TransportClientError(
            str(response.get("error") or "La commande de transport a échoué.")
        )
    return response
