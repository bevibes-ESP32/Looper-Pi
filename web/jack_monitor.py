"""Low-overhead JACK xrun event monitor."""

from __future__ import annotations

import ctypes
import ctypes.util
import threading
from typing import Any

JACK_NO_START_SERVER = 1
JackXrunCallback = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p)
JackShutdownCallback = ctypes.CFUNCTYPE(None, ctypes.c_void_p)


class JackXrunMonitor:
    def __init__(self) -> None:
        library_name = ctypes.util.find_library("jack") or "libjack.so.0"
        self._jack = ctypes.CDLL(library_name)
        self._jack.jack_client_open.argtypes = [
            ctypes.c_char_p,
            ctypes.c_uint,
            ctypes.POINTER(ctypes.c_uint),
        ]
        self._jack.jack_client_open.restype = ctypes.c_void_p
        self._jack.jack_set_xrun_callback.argtypes = [
            ctypes.c_void_p,
            JackXrunCallback,
            ctypes.c_void_p,
        ]
        self._jack.jack_set_xrun_callback.restype = ctypes.c_int
        self._jack.jack_on_shutdown.argtypes = [
            ctypes.c_void_p,
            JackShutdownCallback,
            ctypes.c_void_p,
        ]
        self._jack.jack_on_shutdown.restype = None
        self._jack.jack_activate.argtypes = [ctypes.c_void_p]
        self._jack.jack_activate.restype = ctypes.c_int
        self._jack.jack_client_close.argtypes = [ctypes.c_void_p]
        self._jack.jack_client_close.restype = ctypes.c_int

        self._lock = threading.Lock()
        self._client: int | None = None
        self._count = 0
        self._xrun_callback = JackXrunCallback(self._on_xrun)
        self._shutdown_callback = JackShutdownCallback(self._on_shutdown)

    def status(self, jack_running: bool) -> dict[str, Any]:
        if not jack_running:
            return {"count": None, "error": "JACK is not running."}
        try:
            with self._lock:
                if self._client is None:
                    self._start_client()
                return {"count": self._count, "scope": "Since monitor connected"}
        except OSError as exc:
            return {"count": None, "error": str(exc)}
        except RuntimeError as exc:
            return {"count": None, "error": str(exc)}

    def reset(self) -> int:
        with self._lock:
            self._count = 0
            return self._count

    def _start_client(self) -> None:
        jack_status = ctypes.c_uint()
        client = self._jack.jack_client_open(
            b"LooperPiXrunMonitor",
            JACK_NO_START_SERVER,
            ctypes.byref(jack_status),
        )
        if not client:
            raise RuntimeError(
                f"Could not connect the JACK xrun monitor (status {jack_status.value})."
            )

        if self._jack.jack_set_xrun_callback(
            client,
            self._xrun_callback,
            None,
        ) != 0:
            self._jack.jack_client_close(client)
            raise RuntimeError("Could not register the JACK xrun callback.")

        self._jack.jack_on_shutdown(client, self._shutdown_callback, None)
        if self._jack.jack_activate(client) != 0:
            self._jack.jack_client_close(client)
            raise RuntimeError("Could not activate the JACK xrun monitor.")
        self._client = client

    def _on_xrun(self, _argument: int) -> int:
        with self._lock:
            self._count += 1
        return 0

    def _on_shutdown(self, _argument: int) -> None:
        self._client = None
