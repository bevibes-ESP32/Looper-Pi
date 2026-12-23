"""Use JACK's native transport struct layout for ARM-safe transport access."""

from __future__ import annotations

import ctypes
import ctypes.util
import errno
import platform
from typing import Any, Callable


_MACHINE = platform.machine().lower()
_IS_UNPACKED_JACK_ARCH = _MACHINE.startswith(
    ("arm", "aarch64", "mips", "ppc", "powerpc")
) and platform.system() != "Darwin"


class JackPosition(ctypes.Structure):
    """JACK position structure with the platform's native C alignment."""

    if not _IS_UNPACKED_JACK_ARCH:
        _pack_ = 1

    _fields_ = [
        ("unique_1", ctypes.c_uint64),
        ("usecs", ctypes.c_uint64),
        ("frame_rate", ctypes.c_uint32),
        ("frame", ctypes.c_uint32),
        ("valid", ctypes.c_int),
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


_TimebaseCallback = ctypes.CFUNCTYPE(
    None,
    ctypes.c_int,
    ctypes.c_uint32,
    ctypes.POINTER(JackPosition),
    ctypes.c_int,
    ctypes.c_void_p,
)


class JackTransportAPI:
    def __init__(self, jack_module: Any, client: Any) -> None:
        library_name = ctypes.util.find_library("jack")
        if library_name is None:
            raise OSError("Impossible de trouver la bibliothèque libjack.")

        self._library = ctypes.CDLL(library_name)
        # The Python binding's CFFI position type has the wrong ARM alignment.
        client_address = int(
            jack_module._ffi.cast("unsigned long long", client._ptr)
        )
        self._client = ctypes.c_void_p(client_address)
        self._timebase_callback: Any | None = None

        self._library.jack_transport_query.argtypes = (
            ctypes.c_void_p,
            ctypes.POINTER(JackPosition),
        )
        self._library.jack_transport_query.restype = ctypes.c_int
        self._library.jack_set_timebase_callback.argtypes = (
            ctypes.c_void_p,
            ctypes.c_int,
            _TimebaseCallback,
            ctypes.c_void_p,
        )
        self._library.jack_set_timebase_callback.restype = ctypes.c_int
        self._library.jack_release_timebase.argtypes = (ctypes.c_void_p,)
        self._library.jack_release_timebase.restype = ctypes.c_int

    def query(self) -> tuple[int, JackPosition]:
        position = JackPosition()
        return self.query_into(position)

    def query_into(self, position: JackPosition) -> tuple[int, JackPosition]:
        state = self.query_state_into(position)
        return state, position

    def query_state_into(
        self,
        position: JackPosition,
        position_pointer: Any | None = None,
    ) -> int:
        pointer = position_pointer or ctypes.byref(position)
        return self._library.jack_transport_query(self._client, pointer)

    def set_timebase_callback(
        self,
        callback: Callable[[int, int, JackPosition, bool], None],
        conditional: bool,
    ) -> bool:
        def invoke(
            state: int,
            nframes: int,
            position: ctypes.POINTER(JackPosition),
            new_position: int,
            _argument: ctypes.c_void_p,
        ) -> None:
            callback(state, nframes, position.contents, bool(new_position))

        native_callback = _TimebaseCallback(invoke)
        result = self._library.jack_set_timebase_callback(
            self._client, int(conditional), native_callback, None
        )
        if result == 0:
            self._timebase_callback = native_callback
            return True
        if result == errno.EBUSY:
            return False
        raise OSError(result, "Impossible d'enregistrer le maître timebase JACK.")

    def release_timebase(self) -> None:
        result = self._library.jack_release_timebase(self._client)
        if result != 0:
            raise OSError(result, "Impossible de libérer le maître timebase JACK.")
