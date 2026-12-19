"""UDP OSC control client for SooperLooper."""

from __future__ import annotations

import math
import socket
import struct
import threading
import time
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
        self._reply_socket: socket.socket | None = None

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

    def register_auto_update(
        self,
        loop_index: int,
        control: str,
        interval_ms: int,
        return_url: str,
        return_path: str,
    ) -> None:
        _validate_loop_index(loop_index)
        self._send(
            f"/sl/{loop_index}/register_auto_update",
            control,
            interval_ms,
            return_url,
            return_path,
        )

    def unregister_auto_update(
        self,
        loop_index: int,
        control: str,
        return_url: str,
        return_path: str,
    ) -> None:
        _validate_loop_index(loop_index)
        self._send(
            f"/sl/{loop_index}/unregister_auto_update",
            control,
            return_url,
            return_path,
        )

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
        if self._reply_socket is None:
            self._reply_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._reply_socket.bind((self._reply_host, 0))
        self._reply_socket.settimeout(timeout_seconds)
        reply_host, reply_port = self._reply_socket.getsockname()
        return_url = f"osc.udp://{reply_host}:{reply_port}"
        self._send(address, control, return_url, return_path)
        try:
            packet, _sender = self._reply_socket.recvfrom(65535)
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
        if self._reply_socket is not None:
            self._reply_socket.close()
            self._reply_socket = None
        self._transport.close()

    def __del__(self) -> None:
        if self._reply_socket is not None:
            self._reply_socket.close()
            self._reply_socket = None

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


class SooperLooperMonitor:
    CONTROLS = ("state", "loop_pos", "loop_len", "out_peak_meter")

    def __init__(
        self,
        loop_count: int,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        reply_host: str = "127.0.0.1",
        interval_ms: int = 100,
    ) -> None:
        if isinstance(loop_count, bool) or not isinstance(loop_count, int) or loop_count <= 0:
            raise ValueError("Loop count must be a positive integer.")
        if isinstance(interval_ms, bool) or not isinstance(interval_ms, int) or interval_ms <= 0:
            raise ValueError("Update interval must be a positive integer.")
        self._loop_count = loop_count
        self._target = (host, port)
        self._interval_ms = interval_ms
        self._return_path = "/looper/update"
        self._reply_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._reply_socket.bind((reply_host, 0))
        self._reply_socket.settimeout(0.2)
        reply_host, reply_port = self._reply_socket.getsockname()
        self._return_url = f"osc.udp://{reply_host}:{reply_port}"
        self._client = SooperLooperOscClient(
            host=host,
            port=port,
            reply_host=reply_host,
        )
        self._updates: dict[int, dict[str, float | None]] = {
            loop_index: {
                control: None
                for control in self.CONTROLS
            }
            for loop_index in range(loop_count)
        }
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._receive_updates,
            daemon=True,
            name="sooperlooper-monitor",
        )
        self._initial_thread = threading.Thread(
            target=self._initialize,
            daemon=True,
            name="sooperlooper-monitor-init",
        )
        self._registration_lock = threading.Lock()
        self._last_registration = 0.0

    @property
    def loop_count(self) -> int:
        return self._loop_count

    def start(self) -> None:
        self._thread.start()
        self._initial_thread.start()

    def _initialize(self) -> None:
        self._register()
        for loop_index in range(self._loop_count):
            try:
                state = self._client.get_parameter(
                    loop_index,
                    "state",
                    timeout=0.2,
                )
            except (OSError, TimeoutError, ValueError):
                continue
            with self._lock:
                self._updates[loop_index]["state"] = state

    def snapshot(self) -> list[dict[str, float | None]]:
        self._ensure_registered()
        with self._lock:
            return [
                dict(self._updates[loop_index])
                for loop_index in range(self._loop_count)
            ]

    def close(self) -> None:
        self._stop.set()
        try:
            self._unregister()
        except OSError:
            pass
        self._client.close()
        self._reply_socket.close()
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)
        if self._initial_thread.is_alive():
            self._initial_thread.join(timeout=1.0)

    def _register(self) -> None:
        with self._registration_lock:
            self._register_locked()

    def _unregister(self) -> None:
        with self._registration_lock:
            self._unregister_locked()

    def _register_locked(self) -> None:
        for loop_index in range(self._loop_count):
            for control in self.CONTROLS:
                self._client.register_auto_update(
                    loop_index,
                    control,
                    self._interval_ms,
                    self._return_url,
                    self._return_path,
                )
        self._last_registration = time.monotonic()

    def _unregister_locked(self) -> None:
        for loop_index in range(self._loop_count):
            for control in self.CONTROLS:
                self._client.unregister_auto_update(
                    loop_index,
                    control,
                    self._return_url,
                    self._return_path,
                )

    def _ensure_registered(self) -> None:
        with self._registration_lock:
            if time.monotonic() - self._last_registration < 5.0:
                return
            try:
                self._unregister_locked()
            except OSError:
                pass
            self._register_locked()

    def _receive_updates(self) -> None:
        while not self._stop.is_set():
            try:
                packet, _sender = self._reply_socket.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                address, arguments = decode_osc_message(packet)
            except ValueError:
                continue
            if address != self._return_path or len(arguments) != 3:
                continue
            loop_index, control, value = arguments
            if (
                isinstance(loop_index, bool)
                or not isinstance(loop_index, int)
                or not 0 <= loop_index < self._loop_count
                or control not in self.CONTROLS
                or isinstance(value, bool)
                or not isinstance(value, (int, float))
            ):
                continue
            with self._lock:
                self._updates[loop_index][control] = float(value)
