"""Local OSC control for the SooperLooper 1.7.x interface."""

from __future__ import annotations

import copy
import contextlib
import json
import math
import os
import socket
import struct
import time
import threading
import tempfile
from pathlib import Path
from typing import Any


SOOPERLOOPER_HOST = "127.0.0.1"
SOOPERLOOPER_PORT = 9951
MAX_WEB_LOOPS = 4
OSC_REPLY_PATH = "/looper-pi/reply"
OSC_TIMEOUT = 0.6
SOOPERLOOPER_MUTATION_LOCK_TIMEOUT = 30.0
SOOPERLOOPER_SETTINGS_LOCK = threading.RLock()
SOOPERLOOPER_MUTATION_LOCK = threading.RLock()
SOOPERLOOPER_MUTATION_LOCK_STATE = threading.local()
SOOPERLOOPER_SETTINGS_WARNING = ""
LOOP_CONTROLS = (
    "state",
    "next_state",
    "waiting",
    "loop_len",
    "loop_pos",
    "cycle_len",
    "wet",
    "pan_1",
    "pan_2",
    "sync",
    "playback_sync",
    "quantize",
    "round",
    "relative_sync",
    "mute_quantized",
    "overdub_quantized",
)
GLOBAL_SYNC_SOURCE_JACK = -1.0
SUPPORTED_SYNC_SOURCES = frozenset({-3.0, -2.0, -1.0, 0.0})
SUPPORTED_HIT_COMMANDS = frozenset(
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


class SooperLooperError(RuntimeError):
    """Raised when SooperLooper cannot be reached or returns invalid data."""


class SooperLooperValidationError(ValueError):
    """Raised when a requested loop action or control value is invalid."""


@contextlib.contextmanager
def sooperlooper_mutation_lock():
    with SOOPERLOOPER_MUTATION_LOCK:
        depth = getattr(SOOPERLOOPER_MUTATION_LOCK_STATE, "depth", 0)
        if depth:
            SOOPERLOOPER_MUTATION_LOCK_STATE.depth = depth + 1
            try:
                yield
            finally:
                SOOPERLOOPER_MUTATION_LOCK_STATE.depth -= 1
            return

        lock_path = sooperlooper_settings_path().with_name(
            "sooperlooper-control.lock"
        )
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            deadline = time.monotonic() + SOOPERLOOPER_MUTATION_LOCK_TIMEOUT
            if os.name == "nt":
                import msvcrt

                if os.fstat(descriptor).st_size == 0:
                    os.write(descriptor, b"\0")
                while True:
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    try:
                        msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError(
                                "Timed out waiting for the SooperLooper mutation lock."
                            )
                        time.sleep(min(0.05, remaining))
            else:
                import fcntl

                while True:
                    try:
                        fcntl.flock(
                            descriptor,
                            fcntl.LOCK_EX | fcntl.LOCK_NB,
                        )
                        break
                    except BlockingIOError:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError(
                                "Timed out waiting for the SooperLooper mutation lock."
                            )
                        time.sleep(min(0.05, remaining))
            SOOPERLOOPER_MUTATION_LOCK_STATE.depth = 1
            try:
                yield
            finally:
                SOOPERLOOPER_MUTATION_LOCK_STATE.depth = 0
                if os.name == "nt":
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def sooperlooper_settings_path() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "looper-pi" / "sooperlooper.json"


def default_sooperlooper_settings() -> dict[str, object]:
    return {
        "sync_source": GLOBAL_SYNC_SOURCE_JACK,
        "play_mode": "multi",
        "phrase_change": "immediate",
        "loop_sync": True,
        "cycle_mode": "measure",
        "eighth_per_cycle": 8,
        "eighth_per_cycle_pending": False,
        "sync_recovery_required": False,
        "sync_recovery_error": "",
        "loops": [
            {
                "sync": True,
                "playback_sync": True,
                "quantize": 1,
                "round": False,
                "relative_sync": False,
                "mute_quantized": False,
                "overdub_quantized": True,
            }
            for _ in range(MAX_WEB_LOOPS)
        ],
    }


def load_sooperlooper_settings() -> dict[str, object]:
    global SOOPERLOOPER_SETTINGS_WARNING
    path = sooperlooper_settings_path()
    defaults = default_sooperlooper_settings()
    with SOOPERLOOPER_SETTINGS_LOCK:
        if not path.exists():
            SOOPERLOOPER_SETTINGS_WARNING = ""
            return defaults
        try:
            settings = json.loads(path.read_text(encoding="utf-8"))
            sync_source = float(settings["sync_source"])
            loops = settings["loops"]
            if sync_source not in SUPPORTED_SYNC_SOURCES:
                raise ValueError
            play_mode = settings.get("play_mode", "multi")
            phrase_change = settings.get("phrase_change", "immediate")
            loop_sync = settings.get("loop_sync", True)
            cycle_mode = settings.get("cycle_mode", "measure")
            eighth_per_cycle = settings.get("eighth_per_cycle", 8)
            eighth_per_cycle_pending = settings.get(
                "eighth_per_cycle_pending",
                False,
            )
            sync_recovery_required = settings.get(
                "sync_recovery_required",
                False,
            )
            sync_recovery_error = settings.get("sync_recovery_error", "")
            if play_mode not in ("single", "multi"):
                raise ValueError
            if phrase_change not in ("immediate", "loop_end"):
                raise ValueError
            if loop_sync not in (True, False):
                raise ValueError
            if cycle_mode not in ("measure", "custom"):
                raise ValueError
            if eighth_per_cycle_pending not in (True, False):
                raise ValueError
            if (
                type(sync_recovery_required) is not bool
                or not isinstance(sync_recovery_error, str)
            ):
                raise ValueError
            if (
                isinstance(eighth_per_cycle, bool)
                or not isinstance(eighth_per_cycle, int)
                or not 1 <= eighth_per_cycle <= 2048
            ):
                raise ValueError
            if not isinstance(loops, list) or len(loops) != MAX_WEB_LOOPS:
                raise ValueError
            normalized = []
            for loop in loops:
                sync = loop["sync"]
                playback_sync = loop["playback_sync"]
                quantize = loop["quantize"]
                round_enabled = loop.get("round", False)
                relative_sync = loop.get("relative_sync", False)
                mute_quantized = loop.get("mute_quantized", False)
                overdub_quantized = loop.get("overdub_quantized", False)
                if (
                    sync not in (True, False)
                    or playback_sync not in (True, False)
                    or round_enabled not in (True, False)
                    or relative_sync not in (True, False)
                    or mute_quantized not in (True, False)
                    or overdub_quantized not in (True, False)
                ):
                    raise ValueError
                if quantize not in (0, 1, 2, 3):
                    raise ValueError
                normalized.append(
                    {
                        "sync": bool(sync),
                        "playback_sync": bool(playback_sync),
                        "quantize": int(quantize),
                        "round": bool(round_enabled),
                        "relative_sync": bool(relative_sync),
                        "mute_quantized": bool(mute_quantized),
                        "overdub_quantized": bool(overdub_quantized),
                    }
                )
            SOOPERLOOPER_SETTINGS_WARNING = ""
            return {
                "sync_source": sync_source,
                "play_mode": play_mode,
                "phrase_change": phrase_change,
                "loop_sync": bool(loop_sync),
                "cycle_mode": cycle_mode,
                "eighth_per_cycle": int(eighth_per_cycle),
                "eighth_per_cycle_pending": bool(eighth_per_cycle_pending),
                "sync_recovery_required": sync_recovery_required,
                "sync_recovery_error": sync_recovery_error,
                "loops": normalized,
            }
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            SOOPERLOOPER_SETTINGS_WARNING = (
                f"Configuration SooperLooper invalide conservée dans {path}: {exc}"
            )
            print(f"looper: {SOOPERLOOPER_SETTINGS_WARNING}", flush=True)
            return defaults


def save_sooperlooper_settings(settings: dict[str, object]) -> Path:
    with SOOPERLOOPER_SETTINGS_LOCK:
        path = sooperlooper_settings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=path.parent,
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as temporary:
                json.dump(settings, temporary, indent=2, sort_keys=True)
                temporary.write("\n")
                temporary.flush()
                os.fsync(temporary.fileno())
            os.chmod(temporary_name, 0o600)
            os.replace(temporary_name, path)
        except Exception:
            try:
                os.unlink(temporary_name)
            except OSError:
                pass
            raise
        return path


def update_sooperlooper_settings(
    mutator,
) -> dict[str, object]:
    """Apply one read-modify-write settings transaction under the settings lock."""
    global SOOPERLOOPER_SETTINGS_WARNING
    with SOOPERLOOPER_SETTINGS_LOCK:
        path = sooperlooper_settings_path()
        settings = load_sooperlooper_settings()
        if SOOPERLOOPER_SETTINGS_WARNING:
            raise SooperLooperError(
                f"Invalid SooperLooper configuration is preserved at {path}; no settings were overwritten."
            )
        original = copy.deepcopy(settings)
        updated = mutator(settings)
        if not isinstance(updated, dict):
            raise ValueError("Settings mutator must return a settings dictionary.")
        if updated != original:
            save_sooperlooper_settings(updated)
        return updated


def validate_control_value(
    value: float, minimum: float, maximum: float, name: str
) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise SooperLooperValidationError(f"{name} must be a number.") from exc
    if not math.isfinite(number) or not minimum <= number <= maximum:
        raise SooperLooperValidationError(
            f"{name} must be between {minimum:g} and {maximum:g}."
        )
    return number


def _encode_string(value: str) -> bytes:
    if "\0" in value:
        raise ValueError("OSC strings cannot contain a null character.")
    encoded = value.encode("utf-8") + b"\0"
    return encoded + b"\0" * (-len(encoded) % 4)


def encode_osc_message(address: str, tags: str, arguments: tuple[Any, ...]) -> bytes:
    if not address.startswith("/"):
        raise ValueError("OSC message addresses must start with '/'.")
    if len(tags) != len(arguments):
        raise ValueError("OSC type tags and argument counts do not match.")

    packet = bytearray(_encode_string(address))
    packet.extend(_encode_string("," + tags))
    for tag, argument in zip(tags, arguments):
        if tag == "s" and isinstance(argument, str):
            packet.extend(_encode_string(argument))
        elif tag == "i" and isinstance(argument, int):
            packet.extend(struct.pack("!i", argument))
        elif tag == "f" and isinstance(argument, (int, float)):
            number = float(argument)
            if not math.isfinite(number):
                raise ValueError("OSC float arguments must be finite.")
            packet.extend(struct.pack("!f", number))
        else:
            raise ValueError(f"Unsupported OSC argument type: {tag}.")
    return bytes(packet)


def _decode_string(packet: bytes, offset: int) -> tuple[str, int]:
    end = packet.find(b"\0", offset)
    if end < 0:
        raise ValueError("OSC string is missing its terminator.")
    try:
        value = packet[offset:end].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("OSC string is not valid UTF-8.") from exc
    next_offset = (end + 4) & ~3
    if next_offset > len(packet):
        raise ValueError("OSC string padding extends beyond the packet.")
    return value, next_offset


def decode_osc_message(packet: bytes) -> tuple[str, str, tuple[Any, ...]]:
    address, offset = _decode_string(packet, 0)
    tags, offset = _decode_string(packet, offset)
    if not address.startswith("/") or not tags.startswith(","):
        raise ValueError("OSC packet does not contain a valid message header.")

    arguments: list[Any] = []
    for tag in tags[1:]:
        if tag == "s":
            value, offset = _decode_string(packet, offset)
            arguments.append(value)
        elif tag in {"i", "f"}:
            if offset + 4 > len(packet):
                raise ValueError("OSC numeric argument is truncated.")
            value = struct.unpack_from("!i" if tag == "i" else "!f", packet, offset)[0]
            offset += 4
            arguments.append(value)
        else:
            raise ValueError(f"Unsupported OSC reply type: {tag}.")
    if any(packet[offset:]):
        raise ValueError("OSC packet contains unexpected trailing data.")
    return address, tags[1:], tuple(arguments)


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

    def status(self) -> dict[str, object]:
        with self._open_socket() as client_socket:
            server_version, loop_count, return_url = self._ping(client_socket)
            query_count = min(loop_count, MAX_WEB_LOOPS)
            expected = {
                (loop_index, control)
                for loop_index in range(query_count)
                for control in LOOP_CONTROLS
            }
            for loop_index, control in expected:
                self._send(
                    client_socket,
                    encode_osc_message(
                        f"/sl/{loop_index}/get",
                        "sss",
                        (control, return_url, OSC_REPLY_PATH),
                    ),
                )
            values = self._collect_loop_values(client_socket, expected)
            global_controls = {"sync_source", "eighth_per_cycle"}
            for control in global_controls:
                self._send(
                    client_socket,
                    encode_osc_message(
                        "/get",
                        "sss",
                        (control, return_url, OSC_REPLY_PATH),
                    ),
                )
            global_values = self._collect_global_values(
                client_socket,
                global_controls,
            )
            sync_source = global_values["sync_source"]
            eighth_per_cycle = self._integer_control(
                global_values["eighth_per_cycle"],
                "eighth_per_cycle",
            )

        loops = []
        for loop_index in range(query_count):
            controls = {
                control: values[(loop_index, control)]
                for control in LOOP_CONTROLS
            }
            state = self._integer_control(controls["state"], "state")
            next_state = self._integer_control(controls["next_state"], "next_state")
            length = self._finite_control(controls["loop_len"], "loop_len")
            position = self._finite_control(controls["loop_pos"], "loop_pos")
            cycle_len = self._finite_control(
                controls["cycle_len"], "cycle_len"
            )
            volume = self._finite_control(controls["wet"], "wet")
            pan_left = self._finite_control(controls["pan_1"], "pan_1")
            pan_right = self._finite_control(controls["pan_2"], "pan_2")
            loops.append(
                {
                    "index": loop_index,
                    "state": state,
                    "next_state": next_state,
                    "waiting": self._finite_control(controls["waiting"], "waiting") > 0.5,
                    "loop_length": max(0.0, length),
                    "loop_position": max(0.0, position),
                    "cycle_len": max(0.0, cycle_len),
                    "has_loop": length > 0.0,
                    "volume": min(1.0, max(0.0, volume)),
                    "pan": min(1.0, max(-1.0, pan_left + pan_right - 1.0)),
                    "sync": self._finite_control(controls["sync"], "sync") > 0.5,
                    "playback_sync": self._finite_control(
                        controls["playback_sync"], "playback_sync"
                    ) > 0.5,
                    "quantize": self._integer_control(
                        controls["quantize"], "quantize"
                    ),
                    "round": self._finite_control(
                        controls["round"], "round"
                    ) > 0.5,
                    "relative_sync": self._finite_control(
                        controls["relative_sync"], "relative_sync"
                    ) > 0.5,
                    "mute_quantized": self._finite_control(
                        controls["mute_quantized"], "mute_quantized"
                    ) > 0.5,
                    "overdub_quantized": self._finite_control(
                        controls["overdub_quantized"], "overdub_quantized"
                    ) > 0.5,
                }
            )
        settings = load_sooperlooper_settings()
        effective_sync_state = [bool(loop["sync"]) for loop in loops]
        loop_sync_requested = bool(settings["loop_sync"])
        loop_sync_effective = bool(
            loop_sync_requested
            and loop_count == MAX_WEB_LOOPS
            and len(effective_sync_state) == MAX_WEB_LOOPS
            and all(effective_sync_state)
        )
        individual_sync_preferences = [
            bool(loop_settings["sync"])
            for loop_settings in settings["loops"]
        ]
        loop_sync_confirmed = bool(
            loop_count == MAX_WEB_LOOPS
            and len(effective_sync_state) == MAX_WEB_LOOPS
            and (
                all(effective_sync_state)
                if loop_sync_requested
                else effective_sync_state == individual_sync_preferences
            )
        )
        return {
            "status": "active",
            "version": server_version,
            "loop_count": loop_count,
            "sync_source": sync_source,
            "eighth_per_cycle": eighth_per_cycle,
            "cycle_mode": settings["cycle_mode"],
            "eighth_per_cycle_requested": settings["eighth_per_cycle"],
            "eighth_per_cycle_pending": settings[
                "eighth_per_cycle_pending"
            ],
            "play_mode": settings["play_mode"],
            "phrase_change": settings["phrase_change"],
            "loop_sync": loop_sync_effective,
            "loop_sync_effective": loop_sync_effective,
            "loop_sync_requested": loop_sync_requested,
            "loop_sync_confirmed": loop_sync_confirmed,
            "individual_sync_preferences": individual_sync_preferences,
            "effective_sync_state": effective_sync_state,
            "settings_warning": SOOPERLOOPER_SETTINGS_WARNING,
            "loops": loops,
        }

    def sync_safety_status(self) -> dict[str, object]:
        controls = ("state", "next_state", "waiting")
        with self._open_socket() as client_socket:
            _, loop_count, return_url = self._ping(client_socket)
            query_count = min(loop_count, MAX_WEB_LOOPS)
            expected = {
                (loop_index, control)
                for loop_index in range(query_count)
                for control in controls
            }
            for loop_index, control in expected:
                self._send(
                    client_socket,
                    encode_osc_message(
                        f"/sl/{loop_index}/get",
                        "sss",
                        (control, return_url, OSC_REPLY_PATH),
                    ),
                )
            values = self._collect_loop_values(client_socket, expected)

        loops = []
        for loop_index in range(query_count):
            loops.append(
                {
                    "index": loop_index,
                    "state": self._integer_control(
                        values[(loop_index, "state")],
                        "state",
                    ),
                    "next_state": self._integer_control(
                        values[(loop_index, "next_state")],
                        "next_state",
                    ),
                    "waiting": self._finite_control(
                        values[(loop_index, "waiting")],
                        "waiting",
                    )
                    > 0.5,
                }
            )
        return {"loop_count": loop_count, "loops": loops}

    def hit(self, loop_index: int, command: str) -> None:
        self._validate_loop_index(loop_index)
        if command not in SUPPORTED_HIT_COMMANDS:
            raise SooperLooperValidationError("Unsupported SooperLooper command.")
        with self._open_socket() as client_socket:
            _, loop_count, _ = self._ping(client_socket)
            self._validate_available_loop(loop_index, loop_count)
            self._send(
                client_socket,
                encode_osc_message(f"/sl/{loop_index}/hit", "s", (command,)),
            )

    def set_volume(self, loop_index: int, value: float) -> None:
        self._validate_loop_index(loop_index)
        number = validate_control_value(value, 0.0, 1.0, "Volume")
        self._set_controls(loop_index, (("wet", number),))

    def set_pan(self, loop_index: int, value: float) -> None:
        self._validate_loop_index(loop_index)
        pan = validate_control_value(value, -1.0, 1.0, "Pan")
        left_position = max(0.0, pan)
        right_position = min(1.0, 1.0 + pan)
        self._set_controls(
            loop_index,
            (("pan_1", left_position), ("pan_2", right_position)),
        )

    def set_global(self, control: str, value: float) -> None:
        if control not in {"sync_source", "eighth_per_cycle"}:
            raise SooperLooperValidationError("Unsupported SooperLooper global control.")
        with self._open_socket() as client_socket:
            self._send(
                client_socket,
                encode_osc_message("/set", "sf", (control, value)),
            )

    def set_sync(self, loop_index: int, enabled: bool) -> None:
        self._set_controls(loop_index, (("sync", 1.0 if enabled else 0.0),))

    def set_playback_sync(self, loop_index: int, enabled: bool) -> None:
        self._set_controls(
            loop_index,
            (("playback_sync", 1.0 if enabled else 0.0),),
        )

    def set_round(self, loop_index: int, enabled: bool) -> None:
        self._set_controls(loop_index, (("round", 1.0 if enabled else 0.0),))

    def set_relative_sync(self, loop_index: int, enabled: bool) -> None:
        self._set_controls(
            loop_index,
            (("relative_sync", 1.0 if enabled else 0.0),),
        )

    def set_mute_quantized(self, loop_index: int, enabled: bool) -> None:
        self._set_controls(
            loop_index,
            (("mute_quantized", 1.0 if enabled else 0.0),),
        )

    def set_overdub_quantized(self, loop_index: int, enabled: bool) -> None:
        self._set_controls(
            loop_index,
            (("overdub_quantized", 1.0 if enabled else 0.0),),
        )

    def set_eighth_per_cycle(self, value: int) -> None:
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 2048:
            raise SooperLooperValidationError(
                "Eighth per cycle must be an integer from 1 to 2048."
            )
        self.set_global("eighth_per_cycle", float(value))

    def set_quantize(self, loop_index: int, mode: int) -> None:
        if mode not in {0, 1, 2, 3}:
            raise SooperLooperValidationError(
                "Quantize must be off, cycle, 8th, or loop."
            )
        self._set_controls(loop_index, (("quantize", float(mode)),))

    def _set_controls(
        self, loop_index: int, controls: tuple[tuple[str, float], ...]
    ) -> None:
        with self._open_socket() as client_socket:
            _, loop_count, _ = self._ping(client_socket)
            self._validate_available_loop(loop_index, loop_count)
            for control, value in controls:
                self._send(
                    client_socket,
                    encode_osc_message(
                        f"/sl/{loop_index}/set",
                        "sf",
                        (control, value),
                    ),
                )

    def _open_socket(self) -> socket.socket:
        client_socket: socket.socket | None = None
        try:
            client_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            client_socket.bind((SOOPERLOOPER_HOST, 0))
            client_socket.settimeout(self.timeout)
            return client_socket
        except OSError as exc:
            if client_socket is not None:
                client_socket.close()
            raise SooperLooperError(f"Could not open the local OSC socket: {exc}") from exc

    def _send(self, client_socket: socket.socket, packet: bytes) -> None:
        try:
            client_socket.sendto(packet, (self.host, self.port))
        except OSError as exc:
            raise SooperLooperError(
                f"Could not send an OSC request to SooperLooper at {self.host}:{self.port}: {exc}"
            ) from exc

    def _ping(self, client_socket: socket.socket) -> tuple[str, int, str]:
        local_port = client_socket.getsockname()[1]
        return_url = f"osc.udp://{SOOPERLOOPER_HOST}:{local_port}/"
        try:
            self._send(
                client_socket,
                encode_osc_message(
                    "/ping", "ss", (return_url, OSC_REPLY_PATH)
                ),
            )
            deadline = time.monotonic() + self.timeout
            while True:
                address, _, arguments = self._receive(client_socket, deadline)
                if address != OSC_REPLY_PATH or len(arguments) < 3:
                    continue
                if not isinstance(arguments[1], str) or not isinstance(arguments[2], int):
                    raise SooperLooperError("SooperLooper returned an invalid ping response.")
                loop_count = arguments[2]
                if loop_count < 0:
                    raise SooperLooperError("SooperLooper reported an invalid loop count.")
                return arguments[1], loop_count, return_url
        except ConnectionResetError as exc:
            raise SooperLooperError(
                f"SooperLooper did not answer OSC ping at {self.host}:{self.port}."
            ) from exc
        except OSError as exc:
            raise SooperLooperError(
                f"Could not contact SooperLooper OSC at {self.host}:{self.port}: {exc}"
            ) from exc
        except TimeoutError as exc:
            raise SooperLooperError(
                f"SooperLooper did not answer OSC ping at {self.host}:{self.port}."
            ) from exc

    def _collect_loop_values(
        self,
        client_socket: socket.socket,
        expected: set[tuple[int, str]],
    ) -> dict[tuple[int, str], float]:
        values: dict[tuple[int, str], float] = {}
        deadline = time.monotonic() + self.timeout
        while expected - values.keys():
            try:
                address, _, arguments = self._receive(client_socket, deadline)
            except TimeoutError as exc:
                missing = sorted(expected - values.keys())
                missing_label = ", ".join(
                    f"loop {loop_index + 1} {control}"
                    for loop_index, control in missing[:4]
                )
                if len(missing) > 4:
                    missing_label += ", …"
                raise SooperLooperError(
                    f"Timed out waiting for SooperLooper loop status ({missing_label})."
                ) from exc
            if address != OSC_REPLY_PATH or len(arguments) != 3:
                continue
            loop_index, control, value = arguments
            key = (loop_index, control)
            if (
                isinstance(loop_index, int)
                and isinstance(control, str)
                and isinstance(value, float)
                and key in expected
            ):
                values[key] = value
        return values

    def _collect_global_values(
        self,
        client_socket: socket.socket,
        expected: set[str],
    ) -> dict[str, float]:
        deadline = time.monotonic() + self.timeout
        values: dict[str, float] = {}
        while True:
            address, _, arguments = self._receive(client_socket, deadline)
            if address != OSC_REPLY_PATH or len(arguments) != 3:
                continue
            _, control, value = arguments
            if isinstance(control, str) and control in expected:
                if isinstance(value, (int, float)):
                    values[control] = float(value)
                    if values.keys() >= expected:
                        return values

    def _receive(
        self, client_socket: socket.socket, deadline: float
    ) -> tuple[str, str, tuple[Any, ...]]:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("OSC response timed out.")
            client_socket.settimeout(remaining)
            try:
                packet, sender = client_socket.recvfrom(65535)
            except socket.timeout as exc:
                raise TimeoutError("OSC response timed out.") from exc
            if sender[0] != SOOPERLOOPER_HOST:
                continue
            try:
                return decode_osc_message(packet)
            except ValueError as exc:
                raise SooperLooperError(f"Invalid OSC response from SooperLooper: {exc}") from exc

    @staticmethod
    def _finite_control(value: float, name: str) -> float:
        if not math.isfinite(value):
            raise SooperLooperError(f"SooperLooper returned an invalid {name} value.")
        return value

    @staticmethod
    def _integer_control(value: float, name: str) -> int:
        number = SooperLooperClient._finite_control(value, name)
        rounded = round(number)
        if abs(number - rounded) > 0.01:
            raise SooperLooperError(f"SooperLooper returned an invalid {name} state.")
        return int(rounded)

    @staticmethod
    def _validate_loop_index(loop_index: int) -> None:
        if isinstance(loop_index, bool) or not 0 <= loop_index < MAX_WEB_LOOPS:
            raise SooperLooperValidationError("Loop index is outside the supported range.")

    @staticmethod
    def _validate_available_loop(loop_index: int, loop_count: int) -> None:
        if loop_index >= loop_count:
            raise SooperLooperValidationError(
                f"SooperLooper has only {loop_count} loop(s); loop {loop_index + 1} is unavailable."
            )

