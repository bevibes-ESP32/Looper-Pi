from __future__ import annotations

import re
import time
from typing import Callable

from sooperlooper_control import (
    SooperLooperClient,
    SooperLooperError,
    SUPPORTED_SYNC_SOURCES,
    load_sooperlooper_settings,
    save_sooperlooper_settings,
    validate_control_value,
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


def _confirm_global(factory, predicate) -> bool:
    for attempt in range(6):
        try:
            status = factory().status()
            if predicate(status):
                return True
        except (SooperLooperError, OSError):
            pass
        if attempt + 1 < 6:
            time.sleep(0.05)
    return False


PENDING_PHRASE: int | None = None


def reconcile_pending_phrase(factory) -> None:
    global PENDING_PHRASE
    if PENDING_PHRASE is None:
        return
    try:
        status = factory().status()
    except (SooperLooperError, OSError):
        return
    target = PENDING_PHRASE
    playing = [
        loop
        for loop in status.get("loops", [])
        if loop["state"] in (4, 5, 6, 7, 8, 12)
    ]
    should_change = not playing
    for loop in playing:
        length = float(loop["loop_length"])
        position = float(loop["loop_position"])
        if length > 0 and position / length >= 0.95:
            should_change = True
    if not should_change:
        return
    client = factory()
    for loop in status.get("loops", []):
        if loop["index"] != target:
            client.hit(loop["index"], "mute_on")
    client.hit(target, "mute_off")
    PENDING_PHRASE = None


def handle_post(
    handler: object,
    path: str,
    confirm_status: Callable[[int, Callable[[dict[str, object]], bool]], bool],
    sooperlooper_factory,
) -> bool:
    if path in {
        "/sooperlooper/play_mode",
        "/sooperlooper/phrase_change",
        "/sooperlooper/loop_sync",
    }:
        try:
            form = handler.read_secure_form()
            settings = load_sooperlooper_settings()
            status = sooperlooper_factory().status()
            if path == "/sooperlooper/play_mode":
                value = _strict_choice(
                    _field(form, "value"), {"single", "multi"}, "Play mode"
                )
                if any(loop["state"] in (1, 2, 3, 5) for loop in status["loops"]):
                    handler.send_json(
                        409,
                        {"error": "Le mode ne peut pas être changé pendant un enregistrement ou overdub."},
                    )
                    return True
                settings["play_mode"] = value
            elif path == "/sooperlooper/phrase_change":
                value = _strict_choice(
                    _field(form, "value"),
                    {"immediate", "loop_end"},
                    "Phrase change",
                )
                settings["phrase_change"] = value
            else:
                value = _strict_choice(_field(form, "value"), {"0", "1"}, "Loop sync")
                settings["loop_sync"] = value == "1"
                if settings["loop_sync"]:
                    client = sooperlooper_factory()
                    for loop_index in range(len(status["loops"])):
                        client.set_sync(loop_index, True)
            save_sooperlooper_settings(settings)
        except (UnicodeDecodeError, ValueError) as exc:
            handler.send_json(400, {"error": str(exc)})
            return True
        except (SooperLooperError, OSError) as exc:
            handler.send_json(503, {"error": str(exc)})
            return True
        handler.send_json(200, {"status": "observed", "observed": True, "message": "Réglage appliqué."})
        return True
    if path == "/sooperlooper/settings":
        try:
            form = handler.read_secure_form()
            sync_source_text = _strict_choice(
                _field(form, "sync_source"),
                {"-3", "-2", "-1", "0"},
                "Sync source",
            )
            sync_source = float(sync_source_text)
            sooperlooper_factory().set_global("sync_source", sync_source)
        except (UnicodeDecodeError, ValueError) as exc:
            handler.send_json(400, {"error": str(exc)})
            return True
        except SooperLooperError as exc:
            handler.send_json(503, {"error": str(exc)})
            return True
        except RuntimeError as exc:
            handler.send_json(400, {"error": str(exc)})
            return True
        confirmed = _confirm_global(
            sooperlooper_factory,
            lambda status: abs(float(status["sync_source"]) - sync_source) < 0.01,
        )
        if confirmed:
            settings = load_sooperlooper_settings()
            settings["sync_source"] = sync_source
            save_sooperlooper_settings(settings)
        else:
            try:
                sooperlooper_factory().status()
            except (SooperLooperError, OSError) as exc:
                handler.send_json(503, {"error": str(exc)})
                return True
        handler.send_json(
            200,
            {
                "status": "observed" if confirmed else "sent",
                "observed": confirmed,
                "message": (
                    "Source de synchronisation confirmée."
                    if confirmed
                    else "Source envoyée; confirmation OSC indisponible."
                ),
            },
        )
        return True
    sync_control = re.fullmatch(
        r"/sooperlooper/(\d+)/(sync|playback_sync|quantize|round|relative_sync)",
        path,
    )
    if sync_control:
        try:
            form = handler.read_secure_form()
            loop_index = int(sync_control.group(1))
            control = sync_control.group(2)
            raw_value = _field(form, "value")
            if control in {"sync", "playback_sync", "round", "relative_sync"}:
                raw_value = _strict_choice(raw_value, {"0", "1"}, control)
                value = float(raw_value)
            else:
                raw_value = _strict_choice(raw_value, {"0", "1", "2", "3"}, "Quantize")
                value = float(raw_value)
            client = sooperlooper_factory()
            if control == "sync":
                client.set_sync(loop_index, value != 0)
            elif control == "playback_sync":
                client.set_playback_sync(loop_index, value != 0)
            elif control == "round":
                client.set_round(loop_index, value != 0)
            elif control == "relative_sync":
                client.set_relative_sync(loop_index, value != 0)
            else:
                client.set_quantize(loop_index, int(value))
        except (UnicodeDecodeError, ValueError) as exc:
            handler.send_json(400, {"error": str(exc)})
            return True
        except SooperLooperError as exc:
            handler.send_json(503, {"error": str(exc)})
            return True
        except RuntimeError as exc:
            handler.send_json(400, {"error": str(exc)})
            return True
        if control == "quantize":
            confirmed = confirm_status(
                loop_index,
                lambda loop: int(loop["quantize"]) == int(value),
            )
        elif control == "sync":
            confirmed = confirm_status(
                loop_index,
                lambda loop: bool(loop["sync"]) == (value != 0),
            )
        elif control == "round":
            confirmed = confirm_status(
                loop_index,
                lambda loop: bool(loop["round"]) == (value != 0),
            )
        elif control == "relative_sync":
            confirmed = confirm_status(
                loop_index,
                lambda loop: bool(loop["relative_sync"]) == (value != 0),
            )
        else:
            confirmed = confirm_status(
                loop_index,
                lambda loop: bool(loop["playback_sync"]) == (value != 0),
            )
        if not confirmed:
            try:
                sooperlooper_factory().status()
            except (SooperLooperError, OSError) as exc:
                handler.send_json(503, {"error": str(exc)})
                return True
        if confirmed:
            settings = load_sooperlooper_settings()
            loop_settings = settings["loops"][loop_index]
            if control == "sync":
                loop_settings["sync"] = value != 0
            elif control == "playback_sync":
                loop_settings["playback_sync"] = value != 0
            elif control == "round":
                loop_settings["round"] = value != 0
            elif control == "relative_sync":
                loop_settings["relative_sync"] = value != 0
            else:
                loop_settings["quantize"] = int(value)
            save_sooperlooper_settings(settings)
        handler.send_json(
            200,
            {
                "status": "observed" if confirmed else "sent",
                "observed": confirmed,
                "message": (
                    "Réglage SooperLooper confirmé."
                    if confirmed
                    else "Réglage envoyé; confirmation OSC indisponible."
                ),
            },
        )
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
            settings = load_sooperlooper_settings()
            if action == "play" and settings["play_mode"] == "single":
                if settings["phrase_change"] == "loop_end":
                    global PENDING_PHRASE
                    PENDING_PHRASE = loop_index
                    handler.send_json(
                        200,
                        {"status": "pending", "observed": False, "message": "Changement prévu à la fin de la boucle."},
                    )
                    return True
                for loop in client.status()["loops"]:
                    if loop["index"] != loop_index:
                        client.hit(loop["index"], "mute_on")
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
