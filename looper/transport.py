"""JACK transport query and local transport-coordinator client."""

from __future__ import annotations

import ctypes
import ctypes.util
import json
import math
import os
from pathlib import Path
import socket
from typing import Any

JACK_NO_START_SERVER = 1
JACK_TRANSPORT_STOPPED = 0
JACK_TRANSPORT_ROLLING = 1
JACK_TRANSPORT_STARTING = 3
DEFAULT_TRANSPORT_SOCKET = (
    Path(
        os.environ.get(
            "XDG_RUNTIME_DIR",
            f"/run/user/{getattr(os, 'getuid', lambda: 0)()}",
        )
    )
    / "looper-pi"
    / "transport.sock"
)
TRANSPORT_SOCKET_PATH = Path(
    os.environ.get("LOOPER_PI_TRANSPORT_SOCKET", str(DEFAULT_TRANSPORT_SOCKET))
)


class JackTransportError(RuntimeError):
    """Raised when JACK transport state cannot be queried."""


class JackPosition(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("unique_1", ctypes.c_uint64),
        ("usecs", ctypes.c_uint64),
        ("frame_rate", ctypes.c_uint32),
        ("frame", ctypes.c_uint32),
        ("valid", ctypes.c_uint32),
        ("bar", ctypes.c_int32),
        ("beat", ctypes.c_int32),
        ("tick", ctypes.c_int32),
        ("bar_start_tick", ctypes.c_double),
        ("beats_per_bar", ctypes.c_float),
        ("beat_type", ctypes.c_float),
        ("ticks_per_beat", ctypes.c_double),
        ("beats_per_minute", ctypes.c_double),
        ("frame_time", ctypes.c_double),
        ("next_time", ctypes.c_double),
        ("bbt_offset", ctypes.c_uint32),
        ("audio_frames_per_video_frame", ctypes.c_float),
        ("video_offset", ctypes.c_uint32),
        ("tick_double", ctypes.c_double),
        ("padding", ctypes.c_int32 * 5),
        ("unique_2", ctypes.c_uint64),
    ]


class JackTransportQuery:
    def __init__(self) -> None:
        library_name = ctypes.util.find_library("jack") or "libjack.so.0"
        self._jack = ctypes.CDLL(library_name)
        self._jack.jack_client_open.argtypes = [
            ctypes.c_char_p,
            ctypes.c_uint,
            ctypes.POINTER(ctypes.c_uint),
        ]
        self._jack.jack_client_open.restype = ctypes.c_void_p
        self._jack.jack_activate.argtypes = [ctypes.c_void_p]
        self._jack.jack_activate.restype = ctypes.c_int
        self._jack.jack_transport_query.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(JackPosition),
        ]
        self._jack.jack_transport_query.restype = ctypes.c_int
        self._jack.jack_get_current_transport_frame.argtypes = [
            ctypes.c_void_p,
        ]
        self._jack.jack_get_current_transport_frame.restype = ctypes.c_uint32
        self._jack.jack_client_close.argtypes = [ctypes.c_void_p]
        self._jack.jack_client_close.restype = ctypes.c_int
        status = ctypes.c_uint()
        self._client = self._jack.jack_client_open(
            b"LooperPiTransportQuery",
            JACK_NO_START_SERVER,
            ctypes.byref(status),
        )
        if not self._client:
            raise JackTransportError(
                f"Could not open JACK transport query client (status {status.value})."
            )
        if self._jack.jack_activate(self._client) != 0:
            self._jack.jack_client_close(self._client)
            self._client = None
            raise JackTransportError("Could not activate JACK transport query client.")

    def query(self) -> dict[str, float | int]:
        if not self._client:
            raise JackTransportError("JACK transport query client is closed.")
        position = JackPosition()
        state = self._jack.jack_transport_query(
            self._client,
            ctypes.byref(position),
        )
        frame = self._jack.jack_get_current_transport_frame(self._client)
        if position.frame_rate <= 0:
            raise JackTransportError("JACK transport returned an invalid frame rate.")
        return {
            "state": int(state),
            "frame": int(frame),
            "frame_rate": int(position.frame_rate),
            "tempo": float(position.beats_per_minute),
        }

    def close(self) -> None:
        if self._client:
            self._jack.jack_client_close(self._client)
            self._client = None


def next_bar_frame(
    frame: int,
    frame_rate: int,
    tempo: float,
    meter: str,
) -> int:
    if (
        isinstance(frame, bool)
        or not isinstance(frame, int)
        or frame < 0
        or isinstance(frame_rate, bool)
        or not isinstance(frame_rate, int)
        or frame_rate <= 0
        or isinstance(tempo, bool)
        or not isinstance(tempo, (int, float))
        or not math.isfinite(float(tempo))
        or tempo <= 0
    ):
        raise ValueError("Invalid JACK transport position.")
    parts = meter.split("/", 1)
    if len(parts) != 2:
        raise ValueError(f"Unsupported time signature: {meter!r}")
    try:
        numerator = int(parts[0])
        denominator = int(parts[1])
    except ValueError as exc:
        raise ValueError(f"Unsupported time signature: {meter!r}") from exc
    if numerator <= 0 or denominator <= 0:
        raise ValueError(f"Unsupported time signature: {meter!r}")
    frames_per_bar = (
        frame_rate * 60.0 / float(tempo) * numerator * 4.0 / denominator
    )
    if not math.isfinite(frames_per_bar) or frames_per_bar <= 0:
        raise ValueError("Could not calculate the next bar frame.")
    bar_index = math.floor(frame / frames_per_bar) + 1
    return int(math.ceil(bar_index * frames_per_bar))


def bar_position(
    frame: int,
    frame_rate: int,
    tempo: float,
    meter: str,
) -> dict[str, int | float]:
    if (
        isinstance(frame, bool)
        or not isinstance(frame, int)
        or frame < 0
        or isinstance(frame_rate, bool)
        or not isinstance(frame_rate, int)
        or frame_rate <= 0
        or isinstance(tempo, bool)
        or not isinstance(tempo, (int, float))
        or not math.isfinite(float(tempo))
        or tempo <= 0
    ):
        raise ValueError("Invalid JACK transport position.")
    parts = meter.split("/", 1)
    if len(parts) != 2:
        raise ValueError(f"Unsupported time signature: {meter!r}")
    try:
        numerator = int(parts[0])
        denominator = int(parts[1])
    except ValueError as exc:
        raise ValueError(f"Unsupported time signature: {meter!r}") from exc
    if numerator <= 0 or denominator <= 0:
        raise ValueError(f"Unsupported time signature: {meter!r}")
    frames_per_bar = (
        frame_rate * 60.0 / float(tempo) * numerator * 4.0 / denominator
    )
    if not math.isfinite(frames_per_bar) or frames_per_bar <= 0:
        raise ValueError("Could not calculate the bar position.")
    bar = math.floor(frame / frames_per_bar) + 1
    progress = (frame % frames_per_bar) / frames_per_bar
    return {
        "bar": int(bar),
        "progress": max(0.0, min(1.0, progress)),
    }


def request_transport(command: str, **payload: Any) -> dict[str, Any]:
    if not command or "\0" in command:
        raise RuntimeError("Transport command is invalid.")
    request = {"command": command, **payload}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2.0)
            client.connect(str(TRANSPORT_SOCKET_PATH))
            client.sendall(
                (json.dumps(request, separators=(",", ":")) + "\n").encode("utf-8")
            )
            response = bytearray()
            while b"\n" not in response:
                chunk = client.recv(65535)
                if not chunk:
                    break
                response.extend(chunk)
    except (OSError, socket.timeout) as exc:
        raise RuntimeError(
            f"Transport coordinator is unavailable: {exc}"
        ) from exc
    try:
        result = json.loads(response.split(b"\n", 1)[0])
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise RuntimeError("Transport coordinator returned invalid JSON.") from exc
    if not isinstance(result, dict):
        raise RuntimeError("Transport coordinator returned an invalid response.")
    if result.get("ok") is not True:
        raise RuntimeError(
            str(result.get("error") or "Transport coordinator rejected the command.")
        )
    return result
