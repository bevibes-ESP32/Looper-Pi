from __future__ import annotations

import re
from typing import Callable

from sooperlooper_control import (
    SooperLooperClient,
    SooperLooperError,
    validate_control_value,
)


def _field(form: dict[str, list[str]], name: str) -> str:
    values = form.get(name, [])
    if len(values) != 1:
        raise ValueError(f"Expected exactly one {name} field.")
    return values[0]


def handle_post(
    handler: object,
    path: str,
    confirm_status: Callable[[int, Callable[[dict[str, object]], bool]], bool],
    sooperlooper_factory,
) -> bool:
    if path == "/sooperlooper/settings":
        try:
            form = handler.read_secure_form()
            sync_source = float(_field(form, "sync_source"))
            if sync_source not in {-3.0, -2.0, -1.0, 0.0}:
                raise ValueError("Unsupported SooperLooper sync source.")
            sooperlooper_factory().set_global("sync_source", sync_source)
        except (UnicodeDecodeError, ValueError, RuntimeError) as exc:
            handler.send_json(400 if not isinstance(exc, RuntimeError) else 503, {"error": str(exc)})
            return True
        handler.send_json(200, {"status": "sent", "message": "Source de synchronisation envoyée."})
        return True
    sync_control = re.fullmatch(
        r"/sooperlooper/(\d+)/(sync|playback_sync|quantize)",
        path,
    )
    if sync_control:
        try:
            form = handler.read_secure_form()
            loop_index = int(sync_control.group(1))
            control = sync_control.group(2)
            value = float(_field(form, "value"))
            client = sooperlooper_factory()
            if control == "sync":
                client.set_sync(loop_index, value != 0)
            elif control == "playback_sync":
                client.set_playback_sync(loop_index, value != 0)
            else:
                client.set_quantize(loop_index, int(value))
        except (UnicodeDecodeError, ValueError, RuntimeError) as exc:
            handler.send_json(400, {"error": str(exc)})
            return True
        handler.send_json(200, {"status": "sent", "message": "Réglage SooperLooper envoyé."})
        return True
    match = re.fullmatch(
        r"/sooperlooper/(\d+)/(record|play|overdub|mute|clear|volume|pan)",
        path,
    )
    if not match:
        return False
    try:
        form = handler.read_secure_form()
        loop_index = int(match.group(1))
        action = match.group(2)
        client = sooperlooper_factory()
        if action in {"record", "overdub", "mute", "clear", "play"}:
            command = {
                "record": "record",
                "play": "mute_off",
                "overdub": "overdub",
                "mute": "mute",
                "clear": "undo_all",
            }[action]
            client.hit(loop_index, command)
            expected_states = {
                "record": (2,),
                "mute_off": (4,),
                "overdub": (5,),
                "mute": (10,),
            }
            observed = action != "clear" and confirm_status(
                loop_index,
                lambda loop: loop["state"] in expected_states.get(command, ())
                or loop["next_state"] in expected_states.get(command, ())
            )
            result = {
                "status": "observed" if observed else "sent",
                "observed": observed,
                "message": (
                    "Commande transmise et état SooperLooper confirmé."
                    if observed
                    else "Commande envoyée; l'état attendu n'a pas pu être confirmé."
                ),
            }
        elif action == "volume":
            value = validate_control_value(
                _field(form, "value"), 0.0, 1.0, "Volume"
            )
            client.set_volume(loop_index, value)
            observed = confirm_status(
                loop_index,
                lambda loop: abs(float(loop["volume"]) - value) <= 0.02,
            )
            result = {
                "status": "observed" if observed else "sent",
                "observed": observed,
                "message": (
                    "Volume modifié et confirmé par SooperLooper."
                    if observed
                    else "Volume envoyé; la confirmation OSC a échoué."
                ),
            }
        else:
            value = validate_control_value(
                _field(form, "value"), -1.0, 1.0, "Panoramique"
            )
            client.set_pan(loop_index, value)
            observed = confirm_status(
                loop_index,
                lambda loop: abs(float(loop["pan"]) - value) <= 0.02,
            )
            result = {
                "status": "observed" if observed else "sent",
                "observed": observed,
                "message": (
                    "Panoramique modifié et confirmé par SooperLooper."
                    if observed
                    else "Panoramique envoyé; la confirmation OSC a échoué."
                ),
            }
    except (UnicodeDecodeError, ValueError) as exc:
        handler.send_json(400, {"error": str(exc)})
        return True
    except SooperLooperError as exc:
        handler.send_json(503, {"error": str(exc)})
        return True
    except RuntimeError as exc:
        handler.send_json(400, {"error": str(exc)})
        return True
    handler.send_json(200, result)
    return True
