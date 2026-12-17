"""UDP OSC control client for SooperLooper."""

from __future__ import annotations

import math
import socket
import struct
from typing import Protocol
from uuid import uuid4

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9951

HIT_COMMANDS = frozenset(
    {
        "record",
        "overdub",
        "multiply",
        "insert",
        "replace",
        "reverse",
        "mute",
        "undo",
        "redo",
        "oneshot",
        "trigger",
        "substitute",
        "undo_all",
        "redo_all",
        "mute_on",
        "mute_off",
        "solo",
        "pause",
        "solo_next",
        "solo_prev",
        "record_solo",
        "record_solo_next",
        "record_solo_prev",
        "set_sync_pos",
        "reset_sync_pos",
    }
)


class DatagramTransport(Protocol):
    def sendto(self, data: bytes, address: tuple[str, int]) -> int: ...

    def close(self) -> None: ...


def _encode_osc_string(value: str) -> bytes:
    if "\0" in value:
        raise ValueError("OSC strings cannot contain NUL bytes")
    encoded = value.encode("utf-8") + b"\0"
    return encoded + b"\0" * (-len(encoded) % 4)


def encode_osc_message(address: str, *arguments: str | int | float) -> bytes:
    if not address.startswith("/") or "\0" in address:
        raise ValueError("OSC address must start with '/' and contain no NUL bytes")

    type_tags = [","]
    encoded_arguments = []
    for argument in arguments:
        if isinstance(argument, bool):
            raise TypeError("Boolean OSC arguments are not supported")
        if isinstance(argument, str):
            type_tags.append("s")
            encoded_arguments.append(_encode_osc_string(argument))
        elif isinstance(argument, int):
            if not -(2**31) <= argument < 2**31:
                raise ValueError("OSC integer argument must fit in a signed 32-bit value")
            type_tags.append("i")
            encoded_arguments.append(struct.pack(">i", argument))
        elif isinstance(argument, float):
            if not math.isfinite(argument):
                raise ValueError("OSC float argument must be finite")
            type_tags.append("f")
            encoded_arguments.append(struct.pack(">f", argument))
        else:
            raise TypeError(f"Unsupported OSC argument type: {type(argument).__name__}")

    return (
        _encode_osc_string(address)
        + _encode_osc_string("".join(type_tags))
        + b"".join(encoded_arguments)
    )


def _decode_osc_string(packet: bytes, offset: int) -> tuple[str, int]:
    terminator = packet.find(b"\0", offset)
    if terminator < 0:
        raise ValueError("OSC string is missing its NUL terminator")
    try:
        value = packet[offset:terminator].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("OSC string is not valid UTF-8") from exc
    next_offset = (terminator + 4) & ~3
    if next_offset > len(packet):
        raise ValueError("OSC string has incomplete padding")
    return value, next_offset


def decode_osc_message(packet: bytes) -> tuple[str, tuple[str | int | float, ...]]:
    if not packet:
        raise ValueError("OSC packet is empty")

    address, offset = _decode_osc_string(packet, 0)
    if not address.startswith("/"):
        raise ValueError("OSC message address must start with '/'")
    type_tags, offset = _decode_osc_string(packet, offset)
    if not type_tags.startswith(","):
        raise ValueError("OSC type tag string must start with ','")

    arguments: list[str | int | float] = []
    for type_tag in type_tags[1:]:
        if type_tag == "s":
            value, offset = _decode_osc_string(packet, offset)
            arguments.append(value)
        elif type_tag in ("i", "f"):
            if offset + 4 > len(packet):
                raise ValueError("OSC numeric argument is incomplete")
            value = struct.unpack(">i" if type_tag == "i" else ">f", packet[offset:offset + 4])[0]
            arguments.append(value)
            offset += 4
        else:
            raise ValueError(f"Unsupported OSC type tag: {type_tag!r}")

    if offset != len(packet):
        raise ValueError("OSC packet contains unexpected trailing data")
    return address, tuple(arguments)


def _validate_loop_index(loop_index: int) -> None:
    if isinstance(loop_index, bool) or not isinstance(loop_index, int):
        raise TypeError("Loop index must be an integer")
    if loop_index < 0 and loop_index not in (-1, -3):
        raise ValueError("Loop index must be non-negative, -1 (all), or -3 (selected)")


class SooperLooperOscClient:
    """Send documented SooperLooper OSC control messages over UDP."""

    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        transport: DatagramTransport | None = None,
        reply_host: str = "127.0.0.1",
    ) -> None:
        if not host:
            raise ValueError("SooperLooper host cannot be empty")
        if not reply_host:
            raise ValueError("SooperLooper reply host cannot be empty")
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError("SooperLooper port must be an integer between 1 and 65535")

        self._target = (host, port)
        self._reply_host = reply_host
        self._transport = transport or socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def hit(self, loop_index: int, command: str) -> None:
        self._send_command("hit", loop_index, command)

    def down(self, loop_index: int, command: str) -> None:
        self._send_command("down", loop_index, command)

    def up(self, loop_index: int, command: str) -> None:
        self._send_command("up", loop_index, command)

    def set_parameter(self, loop_index: int, control: str, value: float) -> None:
        _validate_loop_index(loop_index)
        if not control or "\0" in control:
            raise ValueError("SooperLooper control name must be non-empty and contain no NUL")
        self._send_parameter(f"/sl/{loop_index}/set", control, value)

    def set_global_parameter(self, control: str, value: float) -> None:
        if not control or "\0" in control:
            raise ValueError("SooperLooper control name must be non-empty and contain no NUL")
        self._send_parameter("/set", control, value)

    def get_parameter(
        self,
        loop_index: int,
        control: str,
        timeout: float = 1.0,
    ) -> float:
        _validate_loop_index(loop_index)
        if loop_index < 0:
            raise ValueError("Parameter queries require a concrete loop index")
        return self._get_parameter_value(
            f"/sl/{loop_index}/get",
            loop_index,
            control,
            timeout,
        )

    def get_global_parameter(self, control: str, timeout: float = 1.0) -> float:
        return self._get_parameter_value("/get", -2, control, timeout)

    def _get_parameter_value(
        self,
        address: str,
        expected_instance: int,
        control: str,
        timeout: float,
    ) -> float:
        if not control or "\0" in control:
            raise ValueError("SooperLooper control name must be non-empty and contain no NUL")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise TypeError("SooperLooper query timeout must be numeric")
        timeout_seconds = float(timeout)
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("SooperLooper query timeout must be finite and positive")

        return_path = f"/looper/reply/{uuid4().hex}"
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            receiver.bind((self._reply_host, 0))
            receiver.settimeout(timeout_seconds)
            reply_host, reply_port = receiver.getsockname()
            return_url = f"osc.udp://{reply_host}:{reply_port}"
            self._send(address, control, return_url, return_path)
            try:
                packet, _sender = receiver.recvfrom(65535)
            except socket.timeout as exc:
                target = (
                    "global settings"
                    if expected_instance == -2
                    else f"loop {expected_instance}"
                )
                raise TimeoutError(
                    f"SooperLooper did not return {control!r} for {target}"
                ) from exc

        response_path, arguments = decode_osc_message(packet)
        if response_path != return_path:
            raise ValueError(f"Unexpected SooperLooper response path: {response_path!r}")
        if (
            len(arguments) != 3
            or arguments[0] != expected_instance
            or arguments[1] != control
            or isinstance(arguments[2], bool)
            or not isinstance(arguments[2], (int, float))
        ):
            raise ValueError(f"Unexpected SooperLooper {control!r} response: {arguments!r}")
        return float(arguments[2])

    def _send_parameter(self, address: str, control: str, value: float) -> None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError("SooperLooper parameter value must be numeric")
        numeric_value = float(value)
        if not math.isfinite(numeric_value):
            raise ValueError("SooperLooper parameter value must be finite")
        self._send(address, control, numeric_value)

    def close(self) -> None:
        self._transport.close()

    def _send_command(self, phase: str, loop_index: int, command: str) -> None:
        _validate_loop_index(loop_index)
        if command not in HIT_COMMANDS:
            raise ValueError(f"Unsupported SooperLooper command: {command!r}")
        self._send(f"/sl/{loop_index}/{phase}", command)

    def _send(self, address: str, *arguments: str | int | float) -> None:
        message = encode_osc_message(address, *arguments)
        sent = self._transport.sendto(message, self._target)
        if sent != len(message):
            raise OSError(f"Incomplete OSC datagram sent: {sent} of {len(message)} bytes")
