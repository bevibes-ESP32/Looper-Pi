from __future__ import annotations

import re
import time
from typing import Callable
from looper_mode_manager import LooperModeManager

from sooperlooper_control import (
    SooperLooperClient,
    SooperLooperError,
    load_sooperlooper_settings,
    save_sooperlooper_settings,
    update_sooperlooper_settings,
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


def handle_post(
    handler: object,
    path: str,
    confirm_status: Callable[[int, Callable[[dict[str, object]], bool]], bool],
    sooperlooper_factory,
    looper_manager: LooperModeManager | None = None,
) -> bool:
    if looper_manager is None:
        looper_manager = LooperModeManager(
            load_settings=load_sooperlooper_settings,
            save_settings=save_sooperlooper_settings,
            factory=sooperlooper_factory,
        )
    if path in {
        "/sooperlooper/play_mode",
        "/sooperlooper/phrase_change",
        "/sooperlooper/loop_sync",
        "/sooperlooper/phrase_cancel",
    }:
        try:
            form = handler.read_secure_form()
            with looper_manager.operation_lock():
                settings = load_sooperlooper_settings()
                if path == "/sooperlooper/phrase_cancel":
                    result = looper_manager.cancel_phrase_change()
                    handler.send_json(200, {**result, "message": "Transition annulée."})
                    return True
                status = sooperlooper_factory().status()
                if path == "/sooperlooper/play_mode":
                    value = _strict_choice(
                        _field(form, "value"), {"single", "multi"}, "Play mode"
                    )
                    try:
                        result = looper_manager.set_play_mode(value)
                        if not result["confirmed"]:
                            handler.send_json(
                                409,
                                {"error": result.get("error", "Single mode confirmation failed.")},
                            )
                            return True
                    except RuntimeError as exc:
                        handler.send_json(409, {"error": str(exc)})
                        return True
                    settings["play_mode"] = value
                elif path == "/sooperlooper/phrase_change":
                    value = _strict_choice(
                        _field(form, "value"),
                        {"immediate", "loop_end"},
                        "Phrase change",
                    )
                    settings["phrase_change"] = value
                    result = looper_manager.set_phrase_change(value)
                    if not result["persisted"]:
                        handler.send_json(200, result)
                        return True
                else:
                    value = _strict_choice(_field(form, "value"), {"0", "1"}, "Loop sync")
                    enabled = value == "1"
                    settings["loop_sync"] = enabled
                    result = looper_manager.set_loop_sync(enabled)
                    if not result["observed"]:
                        handler.send_json(
                            200,
                            {
                                **result,
                                "message": "Loop Sync envoyé; état SooperLooper non confirmé.",
                            },
                        )
                        return True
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
            result = looper_manager.set_sync_source(sync_source)
        except (UnicodeDecodeError, ValueError) as exc:
            handler.send_json(400, {"error": str(exc)})
            return True
        except SooperLooperError as exc:
            handler.send_json(503, {"error": str(exc)})
            return True
        handler.send_json(
            200,
            {
                **result,
                "message": (
                    "Source de synchronisation confirmée."
                    if result["observed"]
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
            setting_value = int(value) if control == "quantize" else value != 0
            result = looper_manager.set_sync_control(
                loop_index,
                control,
                setting_value,
            )
        except (UnicodeDecodeError, ValueError) as exc:
            handler.send_json(400, {"error": str(exc)})
            return True
        except (SooperLooperError, OSError) as exc:
            handler.send_json(503, {"error": str(exc)})
            return True
        handler.send_json(
            200,
            {
                **result,
                "message": (
                    "Réglage SooperLooper confirmé."
                    if result["observed"]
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
        with looper_manager.operation_lock():
            client = sooperlooper_factory()
            settings = load_sooperlooper_settings()
            if action == "select":
                try:
                    result = looper_manager.select(loop_index)
                except ValueError as exc:
                    handler.send_json(400, {"error": str(exc)})
                    return True
                handler.send_json(
                    200,
                    {
                        "status": "observed" if result["confirmed"] else "failed",
                        "observed": result["confirmed"],
                        "message": (
                            "Piste sélectionnée."
                            if result["confirmed"]
                            else result.get("error", "Sélection non confirmée.")
                        ),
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
                        try:
                            transition = looper_manager.request_phrase_change(
                                source_loop["index"],
                                loop_index,
                            )
                        except RuntimeError as exc:
                            handler.send_json(409, {"error": str(exc)})
                            return True
                        handler.send_json(
                            200,
                            {"status": "pending", "observed": False, "message": "Changement prévu à la fin de la boucle.", "pending": True},
                        )
                        return True
            if action in {"record", "overdub", "mute", "clear", "play", "stop"}:
                operation = {
                    "record": looper_manager.record,
                    "play": looper_manager.play,
                    "overdub": looper_manager.overdub,
                    "mute": looper_manager.mute,
                    "clear": looper_manager.clear,
                    "stop": looper_manager.stop,
                }[action]
                manager_result = operation(loop_index)
                observed = bool(manager_result["confirmed"])
                result = {
                    "status": manager_result["status"] if observed else "failed",
                    "observed": observed,
                    "message": (
                        "Commande transmise et état SooperLooper confirmé."
                        if observed
                        else "Commande appliquée ou envoyée; l'état attendu n'a pas pu être confirmé."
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
