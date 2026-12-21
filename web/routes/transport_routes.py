from __future__ import annotations

from transport_client import TransportClientError, request_transport
from transport_protocol import (
    TransportValidationError,
    validate_meter,
    validate_tempo,
)


def _field(form: dict[str, list[str]], name: str) -> str:
    values = form.get(name, [])
    if len(values) != 1:
        raise ValueError(f"Expected exactly one {name} field.")
    return values[0]


def handle_post(handler: object, path: str, transport_request=request_transport) -> bool:
    if path not in {"/transport/play", "/transport/stop", "/transport/settings"}:
        return False
    try:
        form = handler.read_secure_form()
    except (UnicodeDecodeError, ValueError, RuntimeError) as exc:
        handler.send_json(400, {"error": str(exc)})
        return True
    try:
        if path == "/transport/settings":
            tempo = validate_tempo(_field(form, "tempo"))
            meter = validate_meter(_field(form, "meter"))
            result = transport_request("set_settings", tempo=tempo, meter=meter)
        else:
            command = "play" if path == "/transport/play" else "stop"
            result = transport_request(command)
    except (TransportValidationError, ValueError) as exc:
        handler.send_json(400, {"error": str(exc)})
        return True
    except TransportClientError as exc:
        handler.send_json(503, {"error": str(exc)})
        return True
    except RuntimeError as exc:
        handler.send_json(400, {"error": str(exc)})
        return True
    handler.send_json(200, result)
    return True
