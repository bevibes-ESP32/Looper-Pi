from __future__ import annotations

import re
import threading
import time
from typing import Callable

from sooperlooper_control import (
    SooperLooperClient,
    SooperLooperError,
    load_sooperlooper_settings,
    save_sooperlooper_settings,
    validate_control_value,
)


MODE_TRANSITION_LOCK = threading.RLock()
PENDING_TRANSITION_LOCK = threading.RLock()
PENDING_TRANSITION: dict[str, object] | None = None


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


def reconcile_pending_phrase(factory) -> None:
    global PENDING_TRANSITION
    with PENDING_TRANSITION_LOCK:
        transition = PENDING_TRANSITION
        if transition is None:
            return
        transition = dict(transition)
    try:
        status = factory().status()
    except (SooperLooperError, OSError):
        return
    with PENDING_TRANSITION_LOCK:
        current = PENDING_TRANSITION
    if (
        current is None
        or current["target"] != transition["target"]
        or current["source"] != transition["source"]
    ):
        return
    loops = status.get("loops", [])
    target = int(transition["target"])
    source = int(transition["source"])
    target_loop = next((loop for loop in loops if loop["index"] == target), None)
    source_loop = next((loop for loop in loops if loop["index"] == source), None)
    if target_loop is None or not target_loop["has_loop"]:
        with PENDING_TRANSITION_LOCK:
            if PENDING_TRANSITION is not None:
                PENDING_TRANSITION = None
        return
    if source_loop is None:
        with PENDING_TRANSITION_LOCK:
            if PENDING_TRANSITION is not None:
                PENDING_TRANSITION = None
        return
    if not transition["sent"]:
        cycle_len = float(source_loop.get("cycle_len", 0.0))
        position = float(source_loop["loop_position"])
        last_position = float(transition["last_position"])
        boundary_reached = (
            cycle_len > 0 and position >= cycle_len
        ) or (
            cycle_len > 0
            and last_position >= cycle_len * 0.5
            and last_position > position
            and position <= 0.02
        )
        transition["last_position"] = position
        if not boundary_reached:
            with PENDING_TRANSITION_LOCK:
                if PENDING_TRANSITION is not None:
                    PENDING_TRANSITION["last_position"] = position
            return
        try:
            client = factory()
            client.hit(source, "mute_on")
            client.hit(target, "mute_off")
        except (SooperLooperError, OSError):
            return
        with PENDING_TRANSITION_LOCK:
            if PENDING_TRANSITION is not None:
                PENDING_TRANSITION["sent"] = True
        return
    if (
        int(target_loop["state"]) in (4, 5, 6, 7, 8, 12)
        and int(source_loop["state"]) in (10, 20, 0)
    ):
        with PENDING_TRANSITION_LOCK:
            PENDING_TRANSITION = None


def handle_post(
    handler: object,
    path: str,
    confirm_status: Callable[[int, Callable[[dict[str, object]], bool]], bool],
    sooperlooper_factory,
) -> bool:
    global PENDING_TRANSITION
    if path in {
        "/sooperlooper/play_mode",
        "/sooperlooper/phrase_change",
        "/sooperlooper/loop_sync",
        "/sooperlooper/phrase_cancel",
    }:
        try:
            form = handler.read_secure_form()
            with MODE_TRANSITION_LOCK:
                settings = load_sooperlooper_settings()
                if path == "/sooperlooper/phrase_cancel":
                    global PENDING_TRANSITION
                    with PENDING_TRANSITION_LOCK:
                        PENDING_TRANSITION = None
                    handler.send_json(
                        200,
                        {"status": "observed", "observed": True, "message": "Transition annulée."},
                    )
                    return True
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
                    if value == "single":
                        playing = [
                            loop for loop in status["loops"]
                            if loop["state"] in (4, 5, 6, 7, 8, 12)
                        ]
                        keep = min(
                            (loop["index"] for loop in playing),
                            default=None,
                        )
                        client = sooperlooper_factory()
                        for loop in status["loops"]:
                            if keep is not None and loop["index"] != keep:
                                client.hit(loop["index"], "mute_on")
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
                    enabled = value == "1"
                    settings["loop_sync"] = enabled
                    client = sooperlooper_factory()
                    if enabled:
                        before = [bool(loop["sync"]) for loop in status["loops"]]
                        settings["loop_sync_before"] = before
                        for loop_index in range(len(status["loops"])):
                            client.set_sync(loop_index, True)
                    else:
                        before = settings.get("loop_sync_before")
                        if not isinstance(before, list) or len(before) != len(status["loops"]):
                            before = [
                                bool(loop_settings["sync"])
                                for loop_settings in settings["loops"]
                            ]
                        for loop_index, sync in enumerate(before):
                            client.set_sync(loop_index, sync)
                        settings["loop_sync_before"] = None
                try:
                    try:
                        save_sooperlooper_settings(settings)
                    except OSError as exc:
                        handler.send_json(
                            200,
                            {
                                "status": "runtime_applied",
                                "persisted": False,
                                "observed": True,
                                "error": f"Réglage appliqué mais persistance impossible: {exc}",
                            },
                        )
                        return True
                except OSError as exc:
                    handler.send_json(
                        200,
                        {
                            "status": "runtime_applied",
                            "persisted": False,
                            "observed": True,
                            "error": f"Réglage appliqué mais persistance impossible: {exc}",
                        },
                    )
                    return True
        except (UnicodeDecodeError, ValueError) as exc:
            handler.send_json(400, {"error": str(exc)})
            return True
        except (SooperLooperError, OSError) as exc:
            handler.send_json(503, {"error": str(exc)})
            return True
        handler.send_json(
            200,
            {"status": "observed", "observed": True, "message": "Réglage appliqué."},
        )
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
        confirmed = _confirm_global(
            sooperlooper_factory,
            lambda status: abs(float(status["sync_source"]) - sync_source) < 0.01,
        )
        if confirmed:
            settings = load_sooperlooper_settings()
            settings["sync_source"] = sync_source
            try:
                save_sooperlooper_settings(settings)
            except OSError as exc:
                handler.send_json(
                    200,
                    {
                        "status": "runtime_applied",
                        "persisted": False,
                        "observed": True,
                        "error": f"Source appliquée mais persistance impossible: {exc}",
                    },
                )
                return True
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
        except (SooperLooperError, OSError) as exc:
            handler.send_json(503, {"error": str(exc)})
            return True
        if control == "quantize":
            confirmed = confirm_status(loop_index, lambda loop: int(loop["quantize"]) == int(value))
        elif control == "sync":
            confirmed = confirm_status(loop_index, lambda loop: bool(loop["sync"]) == (value != 0))
        elif control == "playback_sync":
            confirmed = confirm_status(loop_index, lambda loop: bool(loop["playback_sync"]) == (value != 0))
        elif control == "round":
            confirmed = confirm_status(loop_index, lambda loop: bool(loop["round"]) == (value != 0))
        else:
            confirmed = confirm_status(loop_index, lambda loop: bool(loop["relative_sync"]) == (value != 0))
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
            try:
                save_sooperlooper_settings(settings)
            except OSError as exc:
                handler.send_json(
                    200,
                    {
                        "status": "runtime_applied",
                        "persisted": False,
                        "observed": True,
                        "error": f"Réglage appliqué mais persistance impossible: {exc}",
                    },
                )
                return True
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
        r"/sooperlooper/(\d+)/(record|play|overdub|mute|clear|stop|volume|pan|select)",
        path,
    )
    if not match:
        return False
    try:
        form = handler.read_secure_form()
        loop_index = int(match.group(1))
        action = match.group(2)
        with MODE_TRANSITION_LOCK:
            client = sooperlooper_factory()
            settings = load_sooperlooper_settings()
            if action == "select":
                status = client.status()
                available = [loop for loop in status["loops"] if loop["index"] == loop_index]
                if not available:
                    handler.send_json(400, {"error": "Piste SooperLooper indisponible."})
                    return True
                if settings["play_mode"] == "single":
                    for loop in status["loops"]:
                        if loop["index"] != loop_index:
                            client.hit(loop["index"], "mute_on")
                client.hit(loop_index, "mute_off")
                handler.send_json(
                    200,
                    {
                        "status": "observed",
                        "observed": True,
                        "message": "Piste sélectionnée.",
                    },
                )
                return True
            if action in {"record", "overdub", "play", "stop"} and settings["play_mode"] == "single":
                status = client.status()
                available = [loop for loop in status["loops"] if loop["index"] == loop_index]
                if not available:
                    handler.send_json(400, {"error": "Piste SooperLooper indisponible."})
                    return True
                if action == "play" and settings["phrase_change"] == "loop_end":
                    playing = [
                        loop for loop in status["loops"]
                        if loop["state"] in (4, 5, 6, 7, 8, 12)
                    ]
                    source_loop = min(
                        playing,
                        key=lambda loop: loop["index"],
                        default=None,
                    )
                    if source_loop is not None and source_loop["index"] != loop_index:
                        with PENDING_TRANSITION_LOCK:
                            if PENDING_TRANSITION is not None:
                                if PENDING_TRANSITION["target"] != loop_index:
                                    handler.send_json(
                                        409,
                                        {"error": "Une transition de phrase est déjà en attente."},
                                    )
                                    return True
                            else:
                                PENDING_TRANSITION = {
                                    "target": loop_index,
                                    "source": source_loop["index"],
                                    "last_position": float(source_loop["loop_position"]),
                                    "sent": False,
                                }
                        handler.send_json(
                            200,
                            {"status": "pending", "observed": False, "message": "Changement prévu à la fin de la boucle."},
                        )
                        return True
                for loop in status["loops"]:
                    if loop["index"] != loop_index:
                        client.hit(loop["index"], "mute_on")
            if action in {"record", "overdub", "mute", "clear", "play", "stop"}:
                command = {
                    "record": "record",
                    "play": "mute_off",
                    "overdub": "overdub",
                    "mute": "mute",
                    "clear": "undo_all",
                    "stop": "pause",
                }[action]
                client.hit(loop_index, command)
                expected_states = {
                    "record": (2,),
                    "mute_off": (4,),
                    "overdub": (5,),
                    "mute": (10,),
                    "pause": (14,),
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
