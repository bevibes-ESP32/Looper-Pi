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


def _send_result(handler: object, result: dict[str, object], message: str) -> None:
    status = result.get("status")
    http_status = (
        503
        if status == "recovery_required"
        else 202
        if status == "pending"
        else 409
        if status in {"failed", "partial_failure", "sent"}
        else 200
    )
    payload = {**result, "message": message}
    if http_status in {409, 503}:
        payload["error"] = result.get("error") or message
    handler.send_json(http_status, payload)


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
            update_settings=update_sooperlooper_settings,
        )
    if path in {
        "/sooperlooper/play_mode",
        "/sooperlooper/phrase_change",
        "/sooperlooper/loop_sync",
        "/sooperlooper/phrase_cancel",
        "/sooperlooper/cycle_policy",
    }:
        try:
            form = handler.read_secure_form()
            with looper_manager.operation_lock():
                if path == "/sooperlooper/phrase_cancel":
                    result = looper_manager.cancel_phrase_change()
                    _send_result(
                        handler,
                        result,
                        (
                            "Transition annulée."
                            if result["status"] == "cancelled"
                            else "Transition déjà commencée; récupération en cours."
                        ),
                    )
                    return True
                if path == "/sooperlooper/play_mode":
                    value = _strict_choice(
                        _field(form, "value"), {"single", "multi"}, "Play mode"
                    )
                    try:
                        result = looper_manager.set_play_mode(value)
                        if not result["confirmed"]:
                            status_code = (
                                503
                                if result["status"] == "recovery_required"
                                else 409
                            )
                            handler.send_json(
                                status_code,
                                {
                                    **result,
                                    "error": result.get(
                                        "error",
                                        "Play mode change could not be confirmed.",
                                    ),
                                },
                            )
                            return True
                    except SooperLooperError as exc:
                        handler.send_json(503, {"error": str(exc)})
                        return True
                    except RuntimeError as exc:
                        handler.send_json(409, {"error": str(exc)})
                        return True
                    handler.send_json(
                        200,
                        {
                            **result,
                            "message": (
                                "Mode appliqué et persisté."
                                if result["persisted"]
                                else "Mode appliqué, mais sa persistance a échoué."
                            ),
                        },
                    )
                    return True
                elif path == "/sooperlooper/phrase_change":
                    value = _strict_choice(
                        _field(form, "value"),
                        {"immediate", "loop_end"},
                        "Phrase change",
                    )
                    result = looper_manager.set_phrase_change(value)
                    _send_result(
                        handler,
                        result,
                        (
                            "Phrase Change persisté."
                            if result["persisted"]
                            else "Phrase Change non persisté."
                        ),
                    )
                    return True
                elif path == "/sooperlooper/cycle_policy":
                    mode = _strict_choice(
                        _field(form, "cycle_mode"),
                        {"measure", "custom"},
                        "Cycle mode",
                    )
                    custom = None
                    if mode == "custom":
                        raw = _strict_choice(
                            _field(form, "eighth_per_cycle"),
                            {str(value) for value in range(1, 2049)},
                            "Eighth per cycle",
                        )
                        custom = int(raw)
                    result = looper_manager.set_cycle_policy(mode, custom)
                    _send_result(
                        handler,
                        result,
                        (
                            "Cycle SooperLooper appliqué et confirmé."
                            if result["confirmed"]
                            else result.get(
                                "error",
                                "Cycle SooperLooper en attente.",
                            )
                        ),
                    )
                    return True
                else:
                    value = _strict_choice(_field(form, "value"), {"0", "1"}, "Loop sync")
                    enabled = value == "1"
                    result = looper_manager.set_loop_sync(enabled)
                    _send_result(
                        handler,
                        result,
                        (
                            (
                                "Profil SYNC appliqué, confirmé et persisté sur les quatre pistes."
                                if result.get("persisted")
                                else "Profil SYNC appliqué et confirmé, mais sa persistance a échoué."
                            )
                            if result.get("confirmed")
                            else result.get(
                                "error",
                                "Profil SYNC en attente ou non confirmé.",
                            )
                        ),
                    )
                    return True
        except (UnicodeDecodeError, ValueError) as exc:
            handler.send_json(400, {"error": str(exc)})
            return True
        except (SooperLooperError, OSError) as exc:
            handler.send_json(503, {"error": str(exc)})
            return True
        except RuntimeError as exc:
            handler.send_json(400, {"error": str(exc)})
            return True
    if path == "/sooperlooper/settings":
        try:
            form = handler.read_secure_form()
            sync_source_text = _strict_choice(
                _field(form, "sync_source"),
                {"-1"},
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
        except OSError as exc:
            handler.send_json(503, {"error": str(exc)})
            return True
        except RuntimeError as exc:
            handler.send_json(400, {"error": str(exc)})
            return True
        _send_result(
            handler,
            result,
            (
                    result.get("error")
                    or "État de la source incertain; vérifiez SooperLooper."
                if result["status"] == "recovery_required"
                else (
                    "Source de synchronisation confirmée."
                    if result["confirmed"] and result["persisted"]
                    else (
                        "Source appliquée mais non persistée."
                        if result["observed"] and not result["persisted"]
                        else "Source envoyée; confirmation OSC indisponible."
                    )
                )
            ),
        )
        return True

    sync_control = re.fullmatch(
        r"/sooperlooper/(\d+)/"
        r"(sync|playback_sync|quantize|round|relative_sync|mute_quantized|overdub_quantized)",
        path,
    )
    if sync_control:
        try:
            form = handler.read_secure_form()
        except (UnicodeDecodeError, ValueError, RuntimeError) as exc:
            handler.send_json(400, {"error": str(exc)})
            return True
        try:
            loop_index = int(sync_control.group(1))
            control = sync_control.group(2)
            raw_value = _field(form, "value")
            if control in {
                "sync",
                "playback_sync",
                "round",
                "relative_sync",
                "mute_quantized",
                "overdub_quantized",
            }:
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
        except RuntimeError as exc:
            handler.send_json(409, {"error": str(exc)})
            return True
        _send_result(
            handler,
            result,
            (
                result.get("error")
                or "État du réglage incertain; vérifiez SooperLooper."
                if result["status"] == "recovery_required"
                else (
                    "Réglage SooperLooper confirmé."
                    if result["confirmed"] and result["persisted"]
                    else (
                        "Réglage appliqué mais non persisté."
                        if result["observed"] and not result["persisted"]
                        else "Réglage envoyé; confirmation OSC indisponible."
                    )
                )
            ),
        )
        return True

    contextual_action = re.fullmatch(
        r"/sooperlooper/(\d+)/(primary|secondary)",
        path,
    )
    if contextual_action:
        try:
            handler.read_secure_form()
        except (UnicodeDecodeError, ValueError, RuntimeError) as exc:
            handler.send_json(400, {"error": str(exc)})
            return True
        try:
            loop_index = int(contextual_action.group(1))
            button = contextual_action.group(2)
            with looper_manager.operation_lock():
                result = looper_manager.perform_contextual_action(
                    loop_index,
                    button,
                )
        except (UnicodeDecodeError, ValueError) as exc:
            handler.send_json(400, {"error": str(exc)})
            return True
        except (SooperLooperError, OSError) as exc:
            handler.send_json(503, {"error": str(exc)})
            return True
        except RuntimeError as exc:
            handler.send_json(409, {"error": str(exc)})
            return True
        _send_result(
            handler,
            result,
            (
                "Commande observée par SooperLooper."
                if result.get("confirmed")
                else result.get(
                    "error",
                    "Commande en attente ou état à vérifier.",
                )
            ),
        )
        return True

    match = re.fullmatch(
        r"/sooperlooper/(\d+)/(record|play|overdub|mute|stop|volume|pan|select)",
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
                _send_result(
                    handler,
                    {
                        **result,
                        "status": result["status"],
                        "observed": result["confirmed"],
                    },
                    (
                        "Piste sélectionnée."
                        if result["confirmed"]
                        else result.get("error", "Sélection non confirmée.")
                    ),
                )
                return True
            if (
                action == "play"
                and settings["play_mode"] == "single"
                and settings["phrase_change"] == "loop_end"
            ):
                status = client.status()
                available = [loop for loop in status["loops"] if loop["index"] == loop_index]
                if not available:
                    handler.send_json(400, {"error": "Piste SooperLooper indisponible."})
                    return True
                target_loop = available[0]
                recording_play = int(target_loop.get("state", -1)) in {1, 2} or (
                    int(target_loop.get("state", -1)) == 3
                    and bool(target_loop.get("waiting", False))
                    and int(target_loop.get("next_state", -1)) == 4
                )
                playing_indices = looper_manager.playing_loop_indices(
                    status["loops"]
                )
                playing = [
                    loop for loop in status["loops"]
                    if loop["index"] in playing_indices
                ]
                selected = looper_manager.selected_loop()
                source_loop = next(
                    (
                        loop for loop in playing
                        if loop["index"] == selected
                    ),
                    min(playing, key=lambda loop: loop["index"], default=None),
                ) if not recording_play else None
                if source_loop is not None and source_loop["index"] != loop_index:
                    if not looper_manager.is_playback_confirmed(source_loop):
                        handler.send_json(
                            409,
                            {"error": "La piste source a une transition en attente."},
                        )
                        return True
                    try:
                        looper_manager.request_phrase_change(
                            source_loop["index"],
                            loop_index,
                        )
                    except SooperLooperError as exc:
                        handler.send_json(503, {"error": str(exc)})
                        return True
                    except (RuntimeError, ValueError) as exc:
                        handler.send_json(409, {"error": str(exc)})
                        return True
                    _send_result(
                        handler,
                        {
                            "status": "pending",
                            "observed": False,
                            "confirmed": False,
                            "pending": True,
                        },
                        "Changement prévu à la fin de la boucle.",
                    )
                    return True
            if action in {"record", "overdub", "mute", "play", "stop"}:
                operation = {
                    "record": looper_manager.record,
                    "play": looper_manager.play,
                    "overdub": looper_manager.overdub,
                    "mute": looper_manager.mute,
                    "stop": looper_manager.stop,
                }[action]
                try:
                    manager_result = operation(loop_index)
                except SooperLooperError:
                    raise
                except RuntimeError as exc:
                    handler.send_json(409, {"error": str(exc)})
                    return True
                observed = bool(
                    manager_result.get("observed", manager_result["confirmed"])
                )
                operation_status = manager_result["status"]
                if operation_status == "runtime_applied":
                    message = "Commande transmise et état SooperLooper confirmé."
                elif operation_status == "pending":
                    message = manager_result.get(
                        "error",
                        "Commande en attente de son point de synchronisation.",
                    )
                elif operation_status == "partial_failure":
                    message = manager_result.get(
                        "error",
                        "Commande partiellement appliquée; vérifiez les pistes.",
                    )
                elif operation_status == "recovery_required":
                    message = manager_result.get(
                        "error",
                        "Résultat OSC incertain; vérifiez l’état avant toute nouvelle commande.",
                    )
                else:
                    message = manager_result.get(
                        "error",
                        "Commande non confirmée par SooperLooper.",
                    )
                result = {
                    **manager_result,
                    "status": operation_status,
                    "observed": observed,
                    "message": message,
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
                    "status": "runtime_applied" if observed else "sent",
                    "observed": observed,
                    "confirmed": observed,
                    "persisted": None,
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
                    "status": "runtime_applied" if observed else "sent",
                    "observed": observed,
                    "confirmed": observed,
                    "persisted": None,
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
    except OSError as exc:
        handler.send_json(503, {"error": str(exc)})
        return True
    except RuntimeError as exc:
        handler.send_json(400, {"error": str(exc)})
        return True
    _send_result(handler, result, result["message"])
    return True
