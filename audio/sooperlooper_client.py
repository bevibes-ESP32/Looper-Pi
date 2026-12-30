"""Minimal OSC client for the supported SooperLooper 1.7.8 controls."""

from __future__ import annotations

import math
import socket
import struct
import time
from dataclasses import dataclass
from secrets import token_hex

SOOPERLOOPER_HOST = "127.0.0.1"
SOOPERLOOPER_PORT = 9951
TRACK_COUNT = 4
OSC_TIMEOUT = 0.35
OSC_MAX_DATAGRAM = 8192
LOOP_CONTROLS = (
    "state",
    "next_state",
    "waiting",
    "loop_len",
    "loop_pos",
    "sync",
    "mute_quantized",
    "quantize",
    "rec_thresh",
    "round_integer_tempo",
    "overdub_quantized",
)
HIT_COMMANDS = frozenset(
    {
        "record",
        "record_exclusive",
        "overdub",
        "mute_on",
        "mute_off",
        "undo",
        "redo",
        "undo_all",
    }
)


class SooperLooperError(RuntimeError):
    """Raised when SooperLooper cannot be queried or controlled safely."""


@dataclass(frozen=True)
class LoopStatus:
    index: int
    state: int
    next_state: int
    waiting: bool
    loop_len: float
    loop_pos: float
    sync: bool
    mute_quantized: bool
    quantize: int
    rec_thresh: float
    round_integer_tempo: bool
    overdub_quantized: bool


@dataclass(frozen=True)
class SooperLooperStatus:
    version: str
    loop_count: int
    sync_source: float
    loops: tuple[LoopStatus, ...]


def _osc_string(value: str) -> bytes:
    encoded = value.encode("utf-8") + b"\0"
    return encoded + (b"\0" * (-len(encoded) % 4))


def encode_osc_message(path: str, arguments: tuple[object, ...]) -> bytes:
    if not path.startswith("/"):
        raise ValueError("An OSC address must start with '/'.")

    type_tags = [","]
    payload = bytearray()
    for value in arguments:
        if isinstance(value, str):
            type_tags.append("s")
            payload.extend(_osc_string(value))
        elif isinstance(value, bool):
            raise TypeError("Boolean OSC arguments are not supported.")
        elif isinstance(value, int):
            if not -(2**31) <= value < 2**31:
                raise ValueError("An OSC integer must fit in 32 bits.")
            type_tags.append("i")
            payload.extend(struct.pack(">i", value))
        elif isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError("An OSC float must be finite.")
            type_tags.append("f")
            payload.extend(struct.pack(">f", value))
        else:
            raise TypeError(f"Unsupported OSC argument type: {type(value).__name__}")

    return _osc_string(path) + _osc_string("".join(type_tags)) + bytes(payload)


def _read_osc_string(packet: bytes, offset: int) -> tuple[str, int]:
    end = packet.find(b"\0", offset)
    if end < 0:
        raise ValueError("OSC string is not terminated.")
    value = packet[offset:end].decode("utf-8")
    return value, (end + 4) & ~3


def decode_osc_message(packet: bytes) -> tuple[str, tuple[object, ...]]:
    if packet.startswith(b"#bundle\0"):
        raise ValueError("OSC bundles are not supported for SooperLooper replies.")

    path, offset = _read_osc_string(packet, 0)
    type_tags, offset = _read_osc_string(packet, offset)
    if not path.startswith("/") or not type_tags.startswith(","):
        raise ValueError("Invalid OSC message header.")

    arguments: list[object] = []
    for type_tag in type_tags[1:]:
        if type_tag == "s":
            value, offset = _read_osc_string(packet, offset)
            arguments.append(value)
        elif type_tag == "i":
            if offset + 4 > len(packet):
                raise ValueError("Truncated OSC integer.")
            arguments.append(struct.unpack_from(">i", packet, offset)[0])
            offset += 4
        elif type_tag == "f":
            if offset + 4 > len(packet):
                raise ValueError("Truncated OSC float.")
            arguments.append(struct.unpack_from(">f", packet, offset)[0])
            offset += 4
        else:
            raise ValueError(f"Unsupported OSC type tag: {type_tag}")
    if offset != len(packet):
        raise ValueError("Unexpected trailing data in OSC message.")
    return path, tuple(arguments)


class SooperLooperClient:
    def __init__(
        self,
        host: str = SOOPERLOOPER_HOST,
        port: int = SOOPERLOOPER_PORT,
        timeout: float = OSC_TIMEOUT,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout

    def status(self) -> SooperLooperStatus:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
                connection.bind(("127.0.0.1", 0))
                connection.settimeout(self.timeout)
                return self._read_status(connection)
        except SooperLooperError:
            raise
        except (OSError, UnicodeDecodeError, ValueError, struct.error) as exc:
            raise SooperLooperError(
                f"Impossible de lire l’état OSC de SooperLooper : {exc}"
            ) from exc

    def _read_status(self, connection: socket.socket) -> SooperLooperStatus:
        return_url = f"osc.udp://127.0.0.1:{connection.getsockname()[1]}/"
        ping_path = f"/looper-pi/ping/{token_hex(8)}"
        connection.sendto(
            encode_osc_message("/ping", (return_url, ping_path)),
            (self.host, self.port),
        )

        deadline = time.monotonic() + self.timeout
        version = ""
        loop_count = 0
        ping_received = False
        while time.monotonic() < deadline:
            connection.settimeout(max(0.001, deadline - time.monotonic()))
            try:
                packet, _address = connection.recvfrom(OSC_MAX_DATAGRAM)
            except socket.timeout:
                break
            try:
                path, arguments = decode_osc_message(packet)
            except ValueError:
                continue
            if path != ping_path:
                continue
            if (
                len(arguments) != 3
                or not isinstance(arguments[0], str)
                or not isinstance(arguments[1], str)
                or isinstance(arguments[2], bool)
                or not isinstance(arguments[2], int)
            ):
                raise SooperLooperError("Réponse /ping de SooperLooper invalide.")
            version = arguments[1]
            loop_count = arguments[2]
            ping_received = True
            break
        if not ping_received:
            raise SooperLooperError("SooperLooper est indisponible sur OSC/UDP 9951.")

        if version != "1.7.8":
            raise SooperLooperError(
                f"SooperLooper {version} non vérifié; la version 1.7.8 est requise."
            )
        if loop_count < TRACK_COUNT:
            raise SooperLooperError(
                f"SooperLooper expose {loop_count} pistes; quatre sont nécessaires."
            )

        reply_path = f"/looper-pi/reply/{token_hex(8)}"
        expected = {
            (index, control)
            for index in range(TRACK_COUNT)
            for control in LOOP_CONTROLS
        }
        expected_global = {("sync_source",)}
        values: dict[tuple[object, ...], float] = {}
        for index, control in sorted(expected):
            connection.sendto(
                encode_osc_message(
                    f"/sl/{index}/get",
                    (control, return_url, reply_path),
                ),
                (self.host, self.port),
            )
        connection.sendto(
            encode_osc_message("/get", ("sync_source", return_url, reply_path)),
            (self.host, self.port),
        )

        deadline = time.monotonic() + self.timeout
        pending = set(expected)
        global_pending = set(expected_global)
        while (pending or global_pending) and time.monotonic() < deadline:
            connection.settimeout(max(0.001, deadline - time.monotonic()))
            try:
                packet, _address = connection.recvfrom(OSC_MAX_DATAGRAM)
            except socket.timeout:
                break
            try:
                path, arguments = decode_osc_message(packet)
            except ValueError:
                continue
            if path != reply_path:
                continue
            if len(arguments) == 3 and arguments[1] == "sync_source":
                if (
                    type(arguments[0]) is not int
                    or arguments[0] != -2
                    or isinstance(arguments[2], bool)
                    or not isinstance(arguments[2], (int, float))
                    or not math.isfinite(float(arguments[2]))
                ):
                    raise SooperLooperError(
                        "Réponse OSC globale sync_source invalide; "
                        "instance -2 et valeur numérique finie requises."
                    )
                global_pending.clear()
                values[("sync_source",)] = float(arguments[2])
            elif len(arguments) == 2 and arguments[0] == "sync_source":
                raise SooperLooperError(
                    "Réponse OSC globale sync_source invalide; "
                    "le format SooperLooper à trois arguments est requis."
                )
            elif (
                len(arguments) == 3
                and isinstance(arguments[0], int)
                and isinstance(arguments[1], str)
                and isinstance(arguments[2], (int, float))
            ):
                key = (arguments[0], arguments[1])
                if key in pending and math.isfinite(float(arguments[2])):
                    pending.remove(key)
                    values[key] = float(arguments[2])

        if pending or global_pending:
            missing = sorted(f"{index}:{control}" for index, control in pending)
            missing.extend(control[0] for control in global_pending)
            raise SooperLooperError(
                "État OSC SooperLooper incomplet : " + ", ".join(missing)
            )

        loops = tuple(
            LoopStatus(
                index=index,
                state=self._state_value(values[(index, "state")], "state"),
                next_state=self._state_value(
                    values[(index, "next_state")], "next_state"
                ),
                waiting=values[(index, "waiting")] != 0.0,
                loop_len=values[(index, "loop_len")],
                loop_pos=values[(index, "loop_pos")],
                sync=values[(index, "sync")] != 0.0,
                mute_quantized=values[(index, "mute_quantized")] != 0.0,
                quantize=self._indexed_value(
                    values[(index, "quantize")], "quantize"
                ),
                rec_thresh=values[(index, "rec_thresh")],
                round_integer_tempo=self._boolean_value(
                    values[(index, "round_integer_tempo")],
                    "round_integer_tempo",
                ),
                overdub_quantized=self._boolean_value(
                    values[(index, "overdub_quantized")],
                    "overdub_quantized",
                ),
            )
            for index in range(TRACK_COUNT)
        )
        return SooperLooperStatus(
            version=version,
            loop_count=loop_count,
            sync_source=values[("sync_source",)],
            loops=loops,
        )

    @staticmethod
    def _state_value(value: float, control: str) -> int:
        rounded = round(value)
        if not math.isclose(value, rounded, abs_tol=0.001):
            raise SooperLooperError(
                f"La valeur OSC {control} de SooperLooper n’est pas un état entier."
            )
        return int(rounded)

    @staticmethod
    def _indexed_value(value: float, control: str) -> int:
        rounded = round(value)
        if not math.isclose(value, rounded, abs_tol=0.001):
            raise SooperLooperError(
                f"La valeur OSC {control} de SooperLooper n’est pas un index entier."
            )
        return int(rounded)

    @staticmethod
    def _boolean_value(value: float, control: str) -> bool:
        if value not in {0.0, 1.0}:
            raise SooperLooperError(
                f"La valeur OSC {control} de SooperLooper n’est pas booléenne."
            )
        return value == 1.0

    def hit(self, loop_index: int, command: str) -> None:
        if type(loop_index) is not int or not 0 <= loop_index < TRACK_COUNT:
            raise ValueError("L’index de piste doit être compris entre 0 et 3.")
        if command not in HIT_COMMANDS:
            raise ValueError(f"Commande SooperLooper non autorisée : {command}.")
        try:
            packet = encode_osc_message(
                f"/sl/{loop_index}/hit",
                (command,),
            )
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
                sent = connection.sendto(packet, (self.host, self.port))
        except (OSError, ValueError, TypeError) as exc:
            raise SooperLooperError(
                f"Impossible d’envoyer la commande OSC {command} : {exc}"
            ) from exc
        if sent != len(packet):
            raise SooperLooperError(
                f"La commande OSC {command} n’a pas été envoyée intégralement."
            )
