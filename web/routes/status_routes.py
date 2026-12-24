from __future__ import annotations

import subprocess
from contextlib import nullcontext

import loop_timing
from looper_mode_manager import LooperModeManager
from metronome_client import MetronomeClientError, request_metronome
from sooperlooper_control import SooperLooperClient, SooperLooperError
from transport_client import TransportClientError, request_transport


LOOP_TIMING_TRACKER = loop_timing.LoopTimingTracker()


def handle_status_get(
    handler: object,
    path: str,
    xrun_counter: object,
    sooperlooper_factory,
    transport_request,
    metronome_request=request_metronome,
    looper_manager=None,
) -> bool:
    if path.startswith("/static/"):
        handler.send_static(path.removeprefix("/static/"))
        return True
    if path == "/sooperlooper/status":
        transport_status = None
        try:
            operation_lock = (
                looper_manager.operation_lock()
                if looper_manager is not None
                else nullcontext()
            )
            with operation_lock:
                transport_status = None
                transport_error = None
                try:
                    transport_status = transport_request("status")
                except (TransportClientError, AttributeError, OSError) as exc:
                    transport_error = str(exc)

                cycle_policy = {"status": "idle", "observed": True}
                sync_profile_result = {"status": "idle", "observed": True}
                if looper_manager is not None:
                    try:
                        cycle_policy = looper_manager.reconcile_cycle_policy()
                    except (
                        OSError,
                        RuntimeError,
                        AttributeError,
                        KeyError,
                        TypeError,
                        ValueError,
                    ) as exc:
                        cycle_policy = {
                            "status": "recovery_required",
                            "observed": False,
                            "error": str(exc),
                        }

                status = sooperlooper_factory().status()
                if transport_error is not None:
                    status["transport_error"] = transport_error
                status["transport"] = transport_status
                status["cycle_policy"] = cycle_policy
                if looper_manager is not None:
                    sync_profile = looper_manager.sync_profile_status(
                        status,
                        transport_status,
                    )
                    status["sync_profile"] = sync_profile
                    status["sync_profile_result"] = (
                        sync_profile.get("last_result")
                        or sync_profile_result
                    )
                else:
                    status["sync_profile_result"] = sync_profile_result
                loops = LooperModeManager.annotate_loop_runtime(
                    status.get("loops", []),
                    (
                        looper_manager.undo_uncertain_loops()
                        if looper_manager is not None
                        else None
                    ),
                )
                for loop in loops:
                    loop["timing"] = LOOP_TIMING_TRACKER.analyze(
                        loop,
                        transport_status,
                        status.get("sync_source"),
                    )
                status["loops"] = loops
                status["playing_loop_indices"] = [
                    int(loop["index"]) for loop in loops if loop["playing"]
                ]
                status["muted_loop_indices"] = [
                    int(loop["index"]) for loop in loops if loop["muted"]
                ]
                status["audible_loop_indices"] = [
                    int(loop["index"]) for loop in loops if loop["audible"]
                ]
                status["pending_loop_indices"] = [
                    int(loop["index"]) for loop in loops if loop["pending"]
                ]
                status["audibility_unknown_loop_indices"] = [
                    int(loop["index"])
                    for loop in loops
                    if not loop["audibility_known"]
                ]
                status["pending_phrase"] = (
                    looper_manager.pending_phrase()
                    if looper_manager is not None
                    else None
                )
                status["phrase_transition_last"] = (
                    looper_manager.last_phrase_result()
                    if looper_manager is not None
                    else None
                )
                status["recording_play_transition"] = (
                    looper_manager.recording_play_status()
                    if looper_manager is not None
                    else {"pending": [], "last": None}
                )
                status["selected_loop"] = (
                    looper_manager.selected_loop()
                    if looper_manager is not None
                    else None
                )
            handler.send_json(200, status)
        except (SooperLooperError, AttributeError, OSError) as exc:
            payload = {"error": str(exc)}
            if looper_manager is not None:
                sync_profile = looper_manager.sync_profile_status(
                    None,
                    transport_status,
                )
                if sync_profile.get("pending") and not sync_profile.get(
                    "last_error"
                ):
                    sync_profile["last_error"] = str(exc)
                payload["sync_profile"] = sync_profile
                payload["sync_profile_result"] = (
                    sync_profile.get("last_result")
                    or {"status": "idle", "observed": False}
                )
            handler.send_json(503, payload)
        return True
    if path == "/transport/status":
        try:
            status = transport_request("status")
        except (TransportClientError, AttributeError, OSError) as exc:
            handler.send_json(503, {"error": str(exc)})
            return True
        if looper_manager is not None:
            try:
                status["cycle_policy"] = (
                    looper_manager.reconcile_cycle_policy()
                )
            except (
                OSError,
                RuntimeError,
                AttributeError,
                KeyError,
                TypeError,
                ValueError,
            ) as exc:
                status["cycle_policy"] = {
                    "status": "recovery_required",
                    "observed": False,
                    "error": str(exc),
                }
        try:
            status["metronome"] = metronome_request("status")
        except (MetronomeClientError, AttributeError, OSError) as exc:
            status["metronome"] = {
                "status": "unavailable",
                "error": str(exc),
            }
        handler.send_json(200, status)
        return True
    if path == "/xruns":
        handler.send_json(200, xrun_counter.snapshot())
        return True
    if path == "/system/status":
        services: dict[str, object] = {}
        for name, unit in (
            ("jack", "looper-pi-audio.service"),
            ("transport", "looper-pi-transport.service"),
            ("sooperlooper", "looper-pi-sooperlooper.service"),
        ):
            try:
                result = subprocess.run(
                    ["systemctl", "--user", "is-active", unit],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                services[name] = (
                    "active"
                    if result.returncode == 0
                    else (result.stdout.strip() or "inactive")
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                services[name] = f"unavailable: {exc}"

        try:
            transport_request("status")
            transport_status = "connected"
        except (TransportClientError, AttributeError, OSError):
            transport_status = "unavailable"
        try:
            looper = sooperlooper_factory().status()
            looper_status = "active"
            looper_count = looper.get("loop_count", 0)
        except (SooperLooperError, AttributeError, OSError):
            looper_status = "unavailable"
            looper_count = 0
        handler.send_json(
            200,
            {
                "services": services,
                "transport": transport_status,
                "sooperlooper": looper_status,
                "looper_count": looper_count,
            },
        )
        return True
    if path == "/health":
        body = b'{"ok":true}\n'
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        handler.wfile.write(body)
        return True
    return False
