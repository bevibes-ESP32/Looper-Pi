from __future__ import annotations

from metronome_client import MetronomeClientError, request_metronome
from metronome_protocol import (
    MetronomeSettings,
    MetronomeValidationError,
)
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


def _strict_choice(raw: str, allowed: set[str], name: str) -> str:
    if raw not in allowed:
        raise ValueError(f"{name} must be one of {', '.join(sorted(allowed))}.")
    return raw


def handle_post(
    handler: object,
    path: str,
    transport_request=request_transport,
    metronome_request=request_metronome,
) -> bool:
    if path not in {
        "/transport/play",
        "/transport/stop",
        "/transport/settings",
        "/transport/metronome",
    }:
        return False
    try:
        form = handler.read_secure_form()
    except (UnicodeDecodeError, ValueError, RuntimeError) as exc:
        handler.send_json(400, {"error": str(exc)})
        return True
    try:
        if path == "/transport/metronome":
            enabled = _strict_choice(
                _field(form, "enabled"),
                {"0", "1"},
                "Metronome enabled",
            )
            accent_first = _strict_choice(
                _field(form, "accent_first"),
                {"0", "1"},
                "Metronome accent",
            )
            subdivision = _strict_choice(
                _field(form, "subdivision"),
                {"1", "2", "4"},
                "Metronome subdivision",
            )
            settings = MetronomeSettings.create(
                enabled == "1",
                _field(form, "volume"),
                int(subdivision),
                accent_first == "1",
            )
            result = metronome_request(
                "set_settings",
                enabled=settings.enabled,
                volume=settings.volume,
                subdivision=settings.subdivision,
                accent_first=settings.accent_first,
            )
        elif path == "/transport/settings":
            tempo = validate_tempo(_field(form, "tempo"))
            meter = validate_meter(_field(form, "meter"))
            result = transport_request("set_settings", tempo=tempo, meter=meter)
        else:
            command = "play" if path == "/transport/play" else "stop"
            result = transport_request(command)
    except (
        TransportValidationError,
        MetronomeValidationError,
        ValueError,
    ) as exc:
        handler.send_json(400, {"error": str(exc)})
        return True
    except (TransportClientError, MetronomeClientError) as exc:
        handler.send_json(503, {"error": str(exc)})
        return True
    except RuntimeError as exc:
        handler.send_json(400, {"error": str(exc)})
        return True
    handler.send_json(200, result)
    return True
