"""Low-overhead JACK xrun event monitor."""

from __future__ import annotations

import ctypes
import os
import threading
from typing import Any

DEFAULT_XRUN_LIBRARY_PATH = "/opt/looper-pi/web/liblooper_jack_xrun.so"


class JackXrunMonitor:
    def __init__(self, library_path: str | None = None) -> None:
        path = library_path or os.environ.get(
            "LOOPER_PI_JACK_XRUN_LIBRARY",
            DEFAULT_XRUN_LIBRARY_PATH,
        )
        self._jack = ctypes.CDLL(path)
        self._jack.looper_xrun_create.argtypes = [
            ctypes.c_char_p,
            ctypes.c_size_t,
        ]
        self._jack.looper_xrun_create.restype = ctypes.c_void_p
        self._jack.looper_xrun_status.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.c_char_p,
            ctypes.c_size_t,
        ]
        self._jack.looper_xrun_status.restype = ctypes.c_int
        self._jack.looper_xrun_reset.argtypes = [ctypes.c_void_p]
        self._jack.looper_xrun_reset.restype = ctypes.c_int
        self._jack.looper_xrun_destroy.argtypes = [ctypes.c_void_p]
        self._jack.looper_xrun_destroy.restype = None
        self._lock = threading.Lock()
        error = ctypes.create_string_buffer(256)
        self._monitor = self._jack.looper_xrun_create(error, len(error))
        if not self._monitor:
            raise RuntimeError(error.value.decode("utf-8", errors="replace"))

    def status(self, jack_running: bool) -> dict[str, Any]:
        if not jack_running:
            return {"count": None, "error": "JACK is not running."}
        try:
            with self._lock:
                count = ctypes.c_uint64()
                error = ctypes.create_string_buffer(256)
                result = self._jack.looper_xrun_status(
                    self._monitor,
                    ctypes.byref(count),
                    error,
                    len(error),
                )
                if result != 0:
                    raise RuntimeError(
                        error.value.decode("utf-8", errors="replace")
                    )
                return {
                    "count": int(count.value),
                    "scope": "Since monitor connected",
                }
        except OSError as exc:
            return {"count": None, "error": str(exc)}
        except RuntimeError as exc:
            return {"count": None, "error": str(exc)}

    def reset(self) -> int:
        with self._lock:
            result = self._jack.looper_xrun_reset(self._monitor)
            if result != 0:
                raise RuntimeError("Could not reset JACK xrun counter.")
            return 0

    def close(self) -> None:
        with self._lock:
            if self._monitor:
                self._jack.looper_xrun_destroy(self._monitor)
                self._monitor = None
