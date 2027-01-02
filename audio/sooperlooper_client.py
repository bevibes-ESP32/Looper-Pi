"""Minimal OSC client for the supported SooperLooper 1.7.8 controls."""

from __future__ import annotations

import logging
import math
import socket
import struct
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from secrets import token_hex

SOOPERLOOPER_HOST = "127.0.0.1"
SOOPERLOOPER_PORT = 9951
TRACK_COUNT = 4
OSC_TIMEOUT = 0.35
OSC_MAX_DATAGRAM = 8192
PEAK_METER_UPDATE_INTERVAL_MS = 100
PEAK_METER_RETURN_PATH = "/looper-pi/peak-meter"
PEAK_METER_FLOOR_DB = -60.0
LOOP_CONTROLS = (
    "state",
    "next_state",
    "waiting",
    "loop_len",
    "loop_pos",
    "sync",
    "playback_sync",
    "relative_sync",
    "round",
    "mute_quantized",
    "quantize",
    "rec_thresh",
    "round_integer_tempo",
    "overdub_quantized",
    "autoset_latency",
    "wet",
    "pan_1",
    "pan_2",
    "channel_count",
)
GLOBAL_CONTROLS = ("sync_source", "eighth_per_cycle")
SETTABLE_CONTROLS = frozenset(
    {
        "wet",
        "pan_1",
        "pan_2",
        "sync",
        "playback_sync",
        "quantize",
        "relative_sync",
        "round",
        "autoset_latency",
        "mute_quantized",
        "overdub_quantized",
        "rec_thresh",
    }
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


logger = logging.getLogger(__name__)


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
    out_peak_meter: float | None = None
    wet: float = 1.0
    pan_1: float = 0.0
    pan_2: float = 1.0
    channel_count: int = 2
    playback_sync: bool = True
    relative_sync: bool = False
    round_mode: bool = False
    autoset_latency: bool = True


@dataclass(frozen=True)
class SooperLooperStatus:
    version: str
    loop_count: int
    sync_source: float
    loops: tuple[LoopStatus, ...]
    peak_meter_error: str | None = None
    eighth_per_cycle: int = 8


def amplitude_to_db(amplitude: object) -> float | None:
    if (
        isinstance(amplitude, bool)
        or not isinstance(amplitude, (int, float))
    ):
        return None
    try:
        level = float(amplitude)
    except OverflowError:
        return None
    if not math.isfinite(level) or level < 0.0:
        return None
    if level == 0.0:
        return PEAK_METER_FLOOR_DB
    return max(PEAK_METER_FLOOR_DB, 20.0 * math.log10(level))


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
        enable_peak_meter_updates: bool = False,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.enable_peak_meter_updates = enable_peak_meter_updates
        self._peak_meter_lock = threading.Lock()
        self._peak_meter_values: list[float | None] = [None] * TRACK_COUNT
        self._peak_meter_error: str | None = None
        self._peak_meter_socket: socket.socket | None = None
        self._peak_meter_thread: threading.Thread | None = None
        self._peak_meter_stop = threading.Event()
        self._peak_meter_registered = False
        self._peak_meter_needs_registration = False
        self._closed = False

    def status(
        self,
        *,
        deadline: float | None = None,
    ) -> SooperLooperStatus:
        if (
            deadline is not None
            and (
                isinstance(deadline, bool)
                or not isinstance(deadline, (int, float))
                or not math.isfinite(deadline)
            )
        ):
            raise ValueError("Le délai OSC doit être un instant monotonic fini.")
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
                connection.bind(("127.0.0.1", 0))
                if deadline is None:
                    connection.settimeout(self.timeout)
                snapshot = self._read_status(connection, deadline)
        except SooperLooperError as exc:
            self._invalidate_peak_meter_updates(exc)
            raise
        except (OSError, UnicodeDecodeError, ValueError, struct.error) as exc:
            self._invalidate_peak_meter_updates(exc)
            raise SooperLooperError(
                f"Impossible de lire l’état OSC de SooperLooper : {exc}"
            ) from exc
        self._ensure_peak_meter_updates()
        with self._peak_meter_lock:
            loops = tuple(
                replace(loop, out_peak_meter=self._peak_meter_values[loop.index])
                for loop in snapshot.loops
            )
            return replace(
                snapshot,
                loops=loops,
                peak_meter_error=self._peak_meter_error,
            )

    def close(self) -> None:
        with self._peak_meter_lock:
            if self._closed:
                return
            self._closed = True
            connection = self._peak_meter_socket
            thread = self._peak_meter_thread
            if connection is not None and self._peak_meter_registered:
                self._unregister_peak_meter_updates(connection)
            self._peak_meter_registered = False
            self._peak_meter_needs_registration = False
            self._peak_meter_stop.set()
            self._reset_peak_meter_values_locked()
            if connection is not None:
                connection.close()
            self._peak_meter_socket = None
            self._peak_meter_thread = None
        if thread is not None:
            thread.join(timeout=1.0)
            if thread.is_alive():
                logger.error("SooperLooper peak-meter receiver did not stop.")

    def _ensure_peak_meter_updates(self) -> None:
        if not self.enable_peak_meter_updates:
            return
        with self._peak_meter_lock:
            if self._closed:
                self._peak_meter_error = "Le récepteur des VU-mètres est arrêté."
                return
            if (
                self._peak_meter_socket is not None
                and self._peak_meter_thread is not None
                and self._peak_meter_thread.is_alive()
                and self._peak_meter_registered
                and not self._peak_meter_needs_registration
            ):
                return
            if (
                self._peak_meter_socket is not None
                and self._peak_meter_thread is not None
                and self._peak_meter_thread.is_alive()
            ):
                connection = self._peak_meter_socket
                try:
                    self._register_peak_meter_updates(connection)
                    self._query_peak_meter_values(connection)
                except OSError as exc:
                    self._unregister_peak_meter_updates(connection)
                    self._peak_meter_registered = False
                    self._peak_meter_needs_registration = True
                    self._peak_meter_error = (
                        f"Impossible de s’abonner aux VU-mètres SooperLooper : {exc}"
                    )
                    logger.warning(self._peak_meter_error)
                    return
                self._peak_meter_registered = True
                self._peak_meter_needs_registration = False
                self._peak_meter_error = None
                return
            if self._peak_meter_socket is not None:
                old_connection = self._peak_meter_socket
                self._unregister_peak_meter_updates(old_connection)
                self._peak_meter_stop.set()
                old_connection.close()
                old_thread = self._peak_meter_thread
                self._peak_meter_socket = None
                self._peak_meter_thread = None
                self._peak_meter_registered = False
                self._reset_peak_meter_values_locked()
            else:
                old_thread = None
            if old_thread is not None:
                old_thread.join(timeout=1.0)
                if old_thread.is_alive():
                    self._peak_meter_error = (
                        "Le récepteur des VU-mètres ne s’est pas arrêté."
                    )
                    logger.error(self._peak_meter_error)
                    return

            try:
                connection = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                connection.bind(("127.0.0.1", 0))
                connection.settimeout(0.2)
            except OSError as exc:
                self._peak_meter_error = (
                    f"Impossible de démarrer le récepteur des VU-mètres : {exc}"
                )
                logger.warning(self._peak_meter_error)
                return

            self._peak_meter_stop.clear()
            thread = threading.Thread(
                target=self._receive_peak_meter_updates,
                args=(connection,),
                name="sooperlooper-peak-meters",
                daemon=True,
            )
            self._peak_meter_socket = connection
            self._peak_meter_thread = thread
            thread.start()
            try:
                self._register_peak_meter_updates(connection)
                self._query_peak_meter_values(connection)
            except OSError as exc:
                self._unregister_peak_meter_updates(connection)
                self._peak_meter_stop.set()
                connection.close()
                self._peak_meter_socket = None
                self._peak_meter_thread = None
                self._peak_meter_error = (
                    f"Impossible de s’abonner aux VU-mètres SooperLooper : {exc}"
                )
                logger.warning(self._peak_meter_error)
                thread.join(timeout=1.0)
                if thread.is_alive():
                    logger.error("SooperLooper peak-meter receiver did not stop.")
                return
            self._peak_meter_registered = True
            self._peak_meter_needs_registration = False
            self._peak_meter_error = None

    def _query_peak_meter_values(self, connection: socket.socket) -> None:
        return_url = f"osc.udp://127.0.0.1:{connection.getsockname()[1]}/"
        for loop_index in range(TRACK_COUNT):
            packet = encode_osc_message(
                f"/sl/{loop_index}/get",
                ("out_peak_meter", return_url, PEAK_METER_RETURN_PATH),
            )
            sent = connection.sendto(packet, (self.host, self.port))
            if sent != len(packet):
                raise OSError("lecture initiale du VU envoyée partiellement")

    def _register_peak_meter_updates(self, connection: socket.socket) -> None:
        return_url = f"osc.udp://127.0.0.1:{connection.getsockname()[1]}/"
        for loop_index in range(TRACK_COUNT):
            packet = encode_osc_message(
                f"/sl/{loop_index}/register_auto_update",
                (
                    "out_peak_meter",
                    PEAK_METER_UPDATE_INTERVAL_MS,
                    return_url,
                    PEAK_METER_RETURN_PATH,
                ),
            )
            sent = connection.sendto(packet, (self.host, self.port))
            if sent != len(packet):
                raise OSError("abonnement OSC envoyé partiellement")

    def _unregister_peak_meter_updates(self, connection: socket.socket) -> None:
        return_url = f"osc.udp://127.0.0.1:{connection.getsockname()[1]}/"
        for loop_index in range(TRACK_COUNT):
            try:
                packet = encode_osc_message(
                    f"/sl/{loop_index}/unregister_auto_update",
                    ("out_peak_meter", return_url, PEAK_METER_RETURN_PATH),
                )
                sent = connection.sendto(packet, (self.host, self.port))
                if sent != len(packet):
                    raise OSError("désabonnement OSC envoyé partiellement")
            except OSError as exc:
                logger.warning(
                    "Could not unsubscribe SooperLooper peak meter %d: %s",
                    loop_index,
                    exc,
                )

    def _receive_peak_meter_updates(self, connection: socket.socket) -> None:
        while not self._peak_meter_stop.is_set():
            try:
                packet, _address = connection.recvfrom(OSC_MAX_DATAGRAM)
            except socket.timeout:
                continue
            except OSError as exc:
                if not self._peak_meter_stop.is_set():
                    with self._peak_meter_lock:
                        self._peak_meter_error = (
                            f"Réception des VU-mètres SooperLooper interrompue : {exc}"
                        )
                    logger.warning(
                        "SooperLooper peak-meter receiver stopped: %s", exc
                    )
                return
            self._process_peak_meter_packet(packet)

    def _process_peak_meter_packet(self, packet: bytes) -> None:
        try:
            path, arguments = decode_osc_message(packet)
        except (UnicodeDecodeError, ValueError):
            return
        if path != PEAK_METER_RETURN_PATH or len(arguments) != 3:
            return
        loop_index, control, amplitude = arguments
        if (
            type(loop_index) is not int
            or not 0 <= loop_index < TRACK_COUNT
            or control != "out_peak_meter"
            or isinstance(amplitude, bool)
            or not isinstance(amplitude, (int, float))
            or not math.isfinite(float(amplitude))
            or amplitude < 0.0
        ):
            return
        with self._peak_meter_lock:
            if self._closed or self._peak_meter_stop.is_set():
                return
            self._peak_meter_values[loop_index] = float(amplitude)

    def _invalidate_peak_meter_updates(self, error: Exception) -> None:
        if not self.enable_peak_meter_updates:
            return
        with self._peak_meter_lock:
            self._reset_peak_meter_values_locked()
            self._peak_meter_needs_registration = True
            self._peak_meter_error = str(error)

    def _reset_peak_meter_values_locked(self) -> None:
        self._peak_meter_values = [None] * TRACK_COUNT

    def _prepare_deadline_operation(
        self,
        connection: socket.socket,
        deadline: float,
    ) -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            raise SooperLooperError("Délai OSC global dépassé.")
        connection.settimeout(remaining)

    def _raise_if_deadline_expired(self, deadline: float) -> None:
        if deadline - time.monotonic() <= 0.0:
            raise SooperLooperError("Délai OSC global dépassé.")

    def _sendto_before_deadline(
        self,
        connection: socket.socket,
        packet: bytes,
        address: tuple[str, int],
        deadline: float | None,
    ) -> int:
        if deadline is not None:
            self._prepare_deadline_operation(connection, deadline)
        sent = connection.sendto(packet, address)
        if deadline is not None:
            self._raise_if_deadline_expired(deadline)
        return sent

    def _prepare_receive(
        self,
        connection: socket.socket,
        deadline: float,
        *,
        strict_deadline: bool,
    ) -> bool:
        if strict_deadline:
            self._prepare_deadline_operation(connection, deadline)
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return False
        connection.settimeout(max(0.001, remaining))
        return True

    def _read_status(
        self,
        connection: socket.socket,
        deadline: float | None = None,
    ) -> SooperLooperStatus:
        return_url = f"osc.udp://127.0.0.1:{connection.getsockname()[1]}/"
        ping_path = f"/looper-pi/ping/{token_hex(8)}"
        self._sendto_before_deadline(
            connection,
            encode_osc_message("/ping", (return_url, ping_path)),
            (self.host, self.port),
            deadline,
        )

        receive_deadline = (
            deadline if deadline is not None else time.monotonic() + self.timeout
        )
        version = ""
        loop_count = 0
        ping_received = False
        while self._prepare_receive(
            connection,
            receive_deadline,
            strict_deadline=deadline is not None,
        ):
            try:
                packet, _address = connection.recvfrom(OSC_MAX_DATAGRAM)
            except socket.timeout:
                break
            if deadline is not None:
                self._raise_if_deadline_expired(deadline)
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
        expected_global = set(GLOBAL_CONTROLS)
        values: dict[tuple[object, ...], float] = {}
        for index, control in sorted(expected):
            self._sendto_before_deadline(
                connection,
                encode_osc_message(
                    f"/sl/{index}/get",
                    (control, return_url, reply_path),
                ),
                (self.host, self.port),
                deadline,
            )
        for control in GLOBAL_CONTROLS:
            self._sendto_before_deadline(
                connection,
                encode_osc_message(
                    "/get",
                    (control, return_url, reply_path),
                ),
                (self.host, self.port),
                deadline,
            )

        receive_deadline = (
            deadline if deadline is not None else time.monotonic() + self.timeout
        )
        pending = set(expected)
        global_pending = set(expected_global)
        while (pending or global_pending) and self._prepare_receive(
            connection,
            receive_deadline,
            strict_deadline=deadline is not None,
        ):
            try:
                packet, _address = connection.recvfrom(OSC_MAX_DATAGRAM)
            except socket.timeout:
                break
            if deadline is not None:
                self._raise_if_deadline_expired(deadline)
            try:
                path, arguments = decode_osc_message(packet)
            except ValueError:
                continue
            if path != reply_path:
                continue
            if len(arguments) == 3 and arguments[1] in expected_global:
                if (
                    type(arguments[0]) is not int
                    or arguments[0] != -2
                    or isinstance(arguments[2], bool)
                    or not isinstance(arguments[2], (int, float))
                    or not math.isfinite(float(arguments[2]))
                ):
                    raise SooperLooperError(
                        f"Réponse OSC globale {arguments[1]} invalide; "
                        "instance -2 et valeur numérique finie requises."
                    )
                control = arguments[1]
                global_pending.discard(control)
                values[(control,)] = float(arguments[2])
            elif len(arguments) == 2 and arguments[0] in expected_global:
                raise SooperLooperError(
                    f"Réponse OSC globale {arguments[0]} invalide; "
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
            missing.extend(sorted(global_pending))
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
                playback_sync=self._boolean_value(
                    values[(index, "playback_sync")],
                    "playback_sync",
                ),
                relative_sync=self._boolean_value(
                    values[(index, "relative_sync")],
                    "relative_sync",
                ),
                round_mode=self._boolean_value(
                    values[(index, "round")],
                    "round",
                ),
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
                autoset_latency=self._boolean_value(
                    values[(index, "autoset_latency")],
                    "autoset_latency",
                ),
                wet=values[(index, "wet")],
                pan_1=values[(index, "pan_1")],
                pan_2=values[(index, "pan_2")],
                channel_count=self._indexed_value(
                    values[(index, "channel_count")],
                    "channel_count",
                ),
            )
            for index in range(TRACK_COUNT)
        )
        return SooperLooperStatus(
            version=version,
            loop_count=loop_count,
            sync_source=values[("sync_source",)],
            loops=loops,
            eighth_per_cycle=self._indexed_value(
                values[("eighth_per_cycle",)],
                "eighth_per_cycle",
            ),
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

    def set_controls(
        self,
        loop_index: int,
        controls: Mapping[str, float],
    ) -> None:
        if type(loop_index) is not int or not 0 <= loop_index < TRACK_COUNT:
            raise ValueError("L’index de piste doit être compris entre 0 et 3.")
        if not controls:
            raise ValueError("Au moins un contrôle SooperLooper est requis.")
        packets: list[bytes] = []
        for control, raw_value in controls.items():
            if control not in SETTABLE_CONTROLS:
                raise ValueError(f"Contrôle SooperLooper non autorisé : {control}.")
            if (
                isinstance(raw_value, bool)
                or not isinstance(raw_value, (int, float))
            ):
                raise ValueError(f"La valeur OSC {control} doit être numérique.")
            value = float(raw_value)
            if not math.isfinite(value):
                raise ValueError(f"La valeur OSC {control} doit être finie.")
            if control == "quantize":
                if (
                    value not in {0.0, 1.0, 2.0, 3.0}
                    or not math.isclose(value, round(value), abs_tol=0.001)
                ):
                    raise ValueError(
                        "quantize doit valoir 0, 1, 2 ou 3."
                    )
            elif not 0.0 <= value <= 1.0:
                raise ValueError(
                    f"La valeur OSC {control} doit être comprise entre 0 et 1."
                )
            packets.append(
                encode_osc_message(
                    f"/sl/{loop_index}/set",
                    (control, value),
                )
            )
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
                for packet in packets:
                    sent = connection.sendto(packet, (self.host, self.port))
                    if sent != len(packet):
                        raise OSError("écriture OSC envoyée partiellement")
        except (OSError, ValueError, TypeError) as exc:
            raise SooperLooperError(
                f"Impossible d’écrire les contrôles OSC de la piste "
                f"{loop_index + 1} : {exc}"
            ) from exc

    def set_global_controls(
        self,
        controls: Mapping[str, float],
    ) -> None:
        if not controls:
            raise ValueError("Au moins un contrôle global SooperLooper est requis.")
        packets: list[bytes] = []
        for control, raw_value in controls.items():
            if control not in GLOBAL_CONTROLS:
                raise ValueError(
                    f"Contrôle global SooperLooper non autorisé : {control}."
                )
            if (
                isinstance(raw_value, bool)
                or not isinstance(raw_value, (int, float))
            ):
                raise ValueError(f"La valeur OSC {control} doit être numérique.")
            value = float(raw_value)
            if not math.isfinite(value):
                raise ValueError(f"La valeur OSC {control} doit être finie.")
            if control == "sync_source" and value not in {-1.0, 0.0}:
                raise ValueError("sync_source doit être JACK (-1) ou NoSync (0).")
            if control == "eighth_per_cycle":
                if (
                    not 1.0 <= value <= 2048.0
                    or not math.isclose(value, round(value), abs_tol=0.001)
                ):
                    raise ValueError(
                        "eighth_per_cycle doit être un entier entre 1 et 2048."
                    )
            packets.append(encode_osc_message("/set", (control, value)))
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
                for packet in packets:
                    sent = connection.sendto(packet, (self.host, self.port))
                    if sent != len(packet):
                        raise OSError("écriture OSC globale envoyée partiellement")
        except (OSError, ValueError, TypeError) as exc:
            raise SooperLooperError(
                f"Impossible d’écrire les contrôles OSC globaux : {exc}"
            ) from exc

    def apply_sync_configuration(
        self,
        snapshot: SooperLooperStatus,
        eighth_per_cycle: int,
        enabled: bool = True,
    ) -> bool:
        if type(enabled) is not bool:
            raise TypeError("enabled doit être un booléen.")
        if type(eighth_per_cycle) is not int or not 1 <= eighth_per_cycle <= 2048:
            raise ValueError("eighth_per_cycle doit être un entier valide.")

        changed = False
        global_changes: dict[str, float] = {}
        sync_source = -1.0 if enabled else 0.0
        if not math.isclose(snapshot.sync_source, sync_source, abs_tol=0.001):
            global_changes["sync_source"] = sync_source
        if enabled and snapshot.eighth_per_cycle != eighth_per_cycle:
            global_changes["eighth_per_cycle"] = float(eighth_per_cycle)
        if global_changes:
            self.set_global_controls(global_changes)
            changed = True

        target = {
            "sync": float(enabled),
            "playback_sync": float(enabled),
            "quantize": float(enabled),
            "relative_sync": 0.0,
            "round": 0.0,
        }
        for loop in snapshot.loops:
            actual = {
                "sync": float(loop.sync),
                "playback_sync": float(loop.playback_sync),
                "quantize": float(loop.quantize),
                "relative_sync": float(loop.relative_sync),
                "round": float(loop.round_mode),
            }
            changes = {
                control: expected
                for control, expected in target.items()
                if not math.isclose(actual[control], expected, abs_tol=0.001)
            }
            if changes:
                self.set_controls(loop.index, changes)
                changed = True
        return changed
