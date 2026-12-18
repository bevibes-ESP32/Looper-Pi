"""Minimal OSC control for a headless Hydrogen process."""

from __future__ import annotations

import math
import socket
import struct
from typing import Any

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9952
OSC_COMMANDS = {
    "play": ("/Hydrogen/PLAY", 0),
    "stop": ("/Hydrogen/STOP", 0),
    "tap_tempo": ("/Hydrogen/TAP_TEMPO", 0),
    "tempo": ("/Hydrogen/BPM", 1),
    "master_volume": ("/Hydrogen/MASTER_VOLUME_ABSOLUTE", 1),
    "loop_mode": ("/Hydrogen/LOOP_MODE_ACTIVATION", 1),
}
OSC_STRING_COMMANDS = {
    "open_song": "/Hydrogen/OPEN_SONG",
    "load_drumkit": "/Hydrogen/LOAD_DRUMKIT",
}


def _osc_string(value: str) -> bytes:
    encoded = value.encode("utf-8") + b"\0"
    return encoded + (b"\0" * (-len(encoded) % 4))


def encode_hydrogen_message(path: str, *values: float) -> bytes:
    if not path.startswith("/") or "\0" in path:
        raise ValueError("Hydrogen OSC path must be an absolute OSC address.")
    if any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in values):
        raise TypeError("Hydrogen OSC values must be numeric.")
    numeric_values = [float(value) for value in values]
    if any(not math.isfinite(value) for value in numeric_values):
        raise ValueError("Hydrogen OSC values must be finite.")
    tags = "," + ("f" * len(numeric_values))
    return _osc_string(path) + _osc_string(tags) + b"".join(
        struct.pack(">f", value) for value in numeric_values
    )


def encode_hydrogen_string_message(path: str, value: str) -> bytes:
    if not path.startswith("/") or "\0" in path:
        raise ValueError("Hydrogen OSC path must be an absolute OSC address.")
    if not isinstance(value, str) or not value or "\0" in value:
        raise ValueError("Hydrogen OSC string values must be non-empty strings.")
    return _osc_string(path) + _osc_string(",s") + _osc_string(value)


class HydrogenOscClient:
    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        transport: Any | None = None,
    ) -> None:
        if not host or "\0" in host:
            raise ValueError("Hydrogen OSC host must be non-empty.")
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError("Hydrogen OSC port must be between 1 and 65535.")
        self._address = (host, port)
        self._transport = transport or socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def send(self, command: str, *values: float) -> None:
        control = OSC_COMMANDS.get(command)
        if control is None:
            raise ValueError(f"Unsupported Hydrogen command: {command}")
        path, argument_count = control
        if len(values) != argument_count:
            raise ValueError(f"Hydrogen {command} requires {argument_count} value(s).")
        self._transport.sendto(encode_hydrogen_message(path, *values), self._address)

    def send_string(self, command: str, value: str) -> None:
        path = OSC_STRING_COMMANDS.get(command)
        if path is None:
            raise ValueError(f"Unsupported Hydrogen string command: {command}")
        self._transport.sendto(
            encode_hydrogen_string_message(path, value),
            self._address,
        )

    def play(self) -> None:
        self.send("play")

    def stop(self) -> None:
        self.send("stop")

    def tap_tempo(self) -> None:
        self.send("tap_tempo")

    def set_tempo(self, bpm: float) -> None:
        if isinstance(bpm, bool) or not isinstance(bpm, (int, float)) or not 20 <= bpm <= 300:
            raise ValueError("Hydrogen tempo must be from 20 to 300 BPM.")
        self.send("tempo", bpm)

    def set_master_volume(self, level: float) -> None:
        if (
            isinstance(level, bool)
            or not isinstance(level, (int, float))
            or not 0 <= level <= 1
        ):
            raise ValueError("Hydrogen master volume must be from 0 to 1.")
        self.send("master_volume", level)

    def set_loop_mode(self, enabled: bool) -> None:
        if not isinstance(enabled, bool):
            raise ValueError("Hydrogen loop mode must be a boolean.")
        self.send("loop_mode", 1 if enabled else 0)

    def open_song(self, path: str) -> None:
        self.send_string("open_song", path)

    def load_drumkit(self, path: str) -> None:
        self.send_string("load_drumkit", path)

    def close(self) -> None:
        self._transport.close()
