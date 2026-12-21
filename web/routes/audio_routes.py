from __future__ import annotations

import re


def handle_post(
    handler: object,
    path: str,
    lifecycle_manager,
    xrun_counter,
) -> bool:
    if path == "/jack/restart":
        try:
            handler.read_secure_form()
        except (UnicodeDecodeError, ValueError) as exc:
            handler.send_json(400, {"error": str(exc)})
            return True
        except RuntimeError as exc:
            handler.send_json(400, {"error": str(exc)})
            return True
        try:
            lifecycle_manager.restart_audio()
        except Exception as exc:
            handler.send_json(503, {"error": str(exc)})
            return True
        handler.send_json(200, {"status": "active"})
        return True
    if path == "/xruns/reset":
        try:
            handler.read_secure_form()
        except (UnicodeDecodeError, ValueError, RuntimeError) as exc:
            handler.send_json(400, {"error": str(exc)})
            return True
        handler.send_json(200, xrun_counter.reset())
        return True
    if path == "/sample-rates":
        handler.do_sample_rate_probe()
        return True
    return False
