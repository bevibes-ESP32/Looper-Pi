"""Low-overhead JACK xrun event monitor."""

from __future__ import annotations

import ctypes
import ctypes.util
import threading
from typing import Any

JACK_NO_START_SERVER = 1
JackXrunCallback = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p)
JackShutdownCallback = ctypes.CFUNCTYPE(None, ctypes.c_void_p)
JackProcessCallback = ctypes.CFUNCTYPE(None, ctypes.c_void_p)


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


class JackLevelMonitor:
    def __init__(self) -> None:
        library_name = ctypes.util.find_library("jack") or "libjack.so.0"
        self._jack = ctypes.CDLL(library_name)
        self._jack.jack_client_open.argtypes = [
            ctypes.c_char_p,
            ctypes.c_uint,
            ctypes.POINTER(ctypes.c_uint),
        ]
        self._jack.jack_client_open.restype = ctypes.c_void_p
        self._jack.jack_set_process_callback.argtypes = [
            ctypes.c_void_p,
            JackProcessCallback,
            ctypes.c_void_p,
        ]
        self._jack.jack_set_process_callback.restype = ctypes.c_int
        self._jack.jack_port_register.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_ulong,
            ctypes.c_ulong,
        ]
        self._jack.jack_port_register.restype = ctypes.c_void_p
        self._jack.jack_port_get_buffer.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        self._jack.jack_port_get_buffer.restype = ctypes.c_void_p
        self._jack.jack_get_buffer_size.argtypes = [ctypes.c_void_p]
        self._jack.jack_get_buffer_size.restype = ctypes.c_uint
        self._jack.jack_activate.argtypes = [ctypes.c_void_p]
        self._jack.jack_activate.restype = ctypes.c_int
        self._jack.jack_connect.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
        self._jack.jack_connect.restype = ctypes.c_int
        self._jack.jack_client_close.argtypes = [ctypes.c_void_p]
        self._jack.jack_client_close.restype = ctypes.c_int

        self._lock = threading.Lock()
        self._client: int | None = None
        self._input_port: int | None = None
        self._output_port: int | None = None
        self._input_peak = 0.0
        self._output_peak = 0.0
        self._process_callback = JackProcessCallback(self._on_process)

    def status(
        self,
        jack_running: bool,
        output_sources: list[str],
    ) -> dict[str, Any]:
        if not jack_running:
            return {
                "input": None,
                "output": None,
                "error": "JACK is not running.",
            }
        try:
            with self._lock:
                if self._client is None:
                    self._start_client()
                self._connect_sources(output_sources)
                return {
                    "input": self._input_peak,
                    "output": self._output_peak,
                }
        except (OSError, RuntimeError) as exc:
            return {"input": None, "output": None, "error": str(exc)}

    def _start_client(self) -> None:
        jack_status = ctypes.c_uint()
        client = self._jack.jack_client_open(
            b"LooperPiLevelMonitor",
            JACK_NO_START_SERVER,
            ctypes.byref(jack_status),
        )
        if not client:
            raise RuntimeError(
                f"Could not connect the JACK level monitor (status {jack_status.value})."
            )
        self._input_port = self._jack.jack_port_register(
            client,
            b"input",
            b"32 bit float mono audio",
            1,
            0,
        )
        self._output_port = self._jack.jack_port_register(
            client,
            b"output",
            b"32 bit float mono audio",
            1,
            0,
        )
        if not self._input_port or not self._output_port:
            self._jack.jack_client_close(client)
            raise RuntimeError("Could not register JACK level monitor ports.")
        if self._jack.jack_set_process_callback(
            client,
            self._process_callback,
            None,
        ) != 0:
            self._jack.jack_client_close(client)
            raise RuntimeError("Could not register the JACK process callback.")
        if self._jack.jack_activate(client) != 0:
            self._jack.jack_client_close(client)
            raise RuntimeError("Could not activate the JACK level monitor.")
        self._client = client

    def _connect_sources(self, output_sources: list[str]) -> None:
        if self._client is None:
            return
        for source, destination in (
            ("system:capture_1", "LooperPiLevelMonitor:input"),
            *(
                (source, "LooperPiLevelMonitor:output")
                for source in output_sources
            ),
        ):
            self._jack.jack_connect(
                self._client,
                source.encode("utf-8"),
                destination.encode("utf-8"),
            )

    def _on_process(self, _argument: int) -> None:
        if self._client is None:
            return
        buffer_size = self._jack.jack_get_buffer_size(self._client)
        for port, attr in (
            (self._input_port, "_input_peak"),
            (self._output_port, "_output_peak"),
        ):
            if port is None:
                continue
            buffer = self._jack.jack_port_get_buffer(port, buffer_size)
            if not buffer:
                continue
            values = ctypes.cast(
                buffer,
                ctypes.POINTER(ctypes.c_float * buffer_size),
            ).contents
            peak = max((abs(value) for value in values), default=0.0)
            setattr(self, attr, min(1.0, peak))
