#!/usr/bin/env python3

from __future__ import annotations

import ipaddress
import json
import math
import os
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from drummer.humanization import prepare_hydrogen_song, validate_humanization
from drummer.midi_library import (
    MIDI_DATABASE_PATH,
    MIDI_SELECTION_PATH,
    MidiLibraryError,
    MidiSelectionError,
    get_midi_library,
    save_midi_selection,
)
from looper.audio import (
    AudioSettingsError,
    apply_mixer_setting,
    discover_alsa_devices,
    list_mixer_controls,
    load_settings,
    save_settings,
    validate_mixer_setting,
)
from looper.sooperlooper import SooperLooperOscClient
from looper.sooperlooper_settings import (
    BAR_QUANTIZATION_SETTINGS,
    JACK_SYNC_SOURCE,
    SooperLooperSettingsError,
    eighths_per_cycle,
    load_sooperlooper_settings,
    save_sooperlooper_options,
    save_sooperlooper_global_settings,
    save_loop_settings as save_persisted_loop_settings,
)
from looper.shared_tempo import set_shared_tempo, tap_shared_tempo
from drummer.options import (
    DRUMMER_SETTINGS_PATH,
    DrummerOptionsError,
    discover_drummer_options,
    load_drummer_selection,
    option_by_id,
    public_drummer_options,
    save_drummer_selection,
)
from web.jack_monitor import JackLevelMonitor, JackXrunMonitor

WEB_ROOT = Path(__file__).resolve().parent / "static"
SETTINGS_PATH = Path.home() / ".config" / "looper-pi" / "settings.json"
SOOPERLOOPER_SETTINGS_PATH = Path.home() / ".config" / "looper-pi" / "sooperlooper.json"
MIDI_LOG_PATH = Path(
    os.environ.get(
        "LOOPER_PI_MIDI_LOG",
        str(Path.home() / ".local" / "state" / "looper-pi" / "midi-events.jsonl"),
    )
).expanduser()
AUDIO_SERVICE = "looper-pi-audio.service"
DRUMMER_SERVICE = "looper-pi-drummer.service"
MAX_BODY_SIZE = 8192
PROC_STAT_PATH = Path("/proc/stat")
PROC_MEMINFO_PATH = Path("/proc/meminfo")
CPU_SAMPLE_MIN_INTERVAL_SECONDS = 0.75
_cpu_sample_lock = threading.Lock()
_previous_cpu_counters: tuple[int, ...] | None = None
_previous_cpu_sample_time: float | None = None
_last_cpu_percent: float | None = None
_jack_xrun_monitor: JackXrunMonitor | None = None
_jack_level_monitor: JackLevelMonitor | None = None
LOOP_STATES = {
    -1: "Unknown",
    0: "Off",
    1: "Waiting to start",
    2: "Recording",
    3: "Waiting to stop",
    4: "Playing",
    5: "Overdubbing",
    6: "Multiplying",
    7: "Inserting",
    8: "Replacing",
    9: "Delay",
    10: "Muted",
    11: "Scratching",
    12: "One shot",
    13: "Substitute",
    14: "Paused",
    20: "Off (muted)",
}
LOOP_TIMELINE_STATES = frozenset(range(2, 15))
LOOP_ACTIONS = {
    "record": "record",
    "overdub": "overdub",
    "play": "trigger",
    "pause": "pause",
    "mute": "mute",
    "clear": "undo_all",
    "undo": "undo",
}
GLOBAL_LOOPER_OPTIONS = ("tempo", "sync_source", "time_signature")
TRACK_LOOPER_OPTIONS = (
    "quantize",
    "round",
    "sync",
    "playback_sync",
    "overdub_quantized",
    "relative_sync",
    "feedback",
    "input_gain",
)
ALLOWED_HOSTS = {
    "looper-pi.local",
    "localhost",
    "127.0.0.1",
    "::1",
    socket.gethostname().lower(),
}


def _parse_cpu_counters(contents: str) -> tuple[int, ...]:
    for line in contents.splitlines():
        fields = line.split()
        if not fields or fields[0] != "cpu":
            continue
        if len(fields) < 5:
            raise ValueError("Aggregate CPU counters in /proc/stat are incomplete.")
        counters = [int(value) for value in fields[1:9]]
        counters.extend([0] * (8 - len(counters)))
        return tuple(counters)
    raise ValueError("Aggregate CPU counters are unavailable in /proc/stat.")


def _cpu_percent_from_counters(
    previous: tuple[int, ...] | None,
    current: tuple[int, ...],
) -> float | None:
    if previous is None:
        return None
    total_delta = sum(current) - sum(previous)
    idle_delta = current[3] + current[4] - previous[3] - previous[4]
    busy_delta = total_delta - idle_delta
    if total_delta <= 0 or busy_delta < 0 or busy_delta > total_delta:
        return None
    return round(busy_delta * 100 / total_delta, 1)


def _cpu_metrics() -> dict[str, Any]:
    global _last_cpu_percent, _previous_cpu_counters, _previous_cpu_sample_time

    try:
        with _cpu_sample_lock:
            sample_time = time.monotonic()
            if (
                _previous_cpu_sample_time is not None
                and sample_time - _previous_cpu_sample_time
                < CPU_SAMPLE_MIN_INTERVAL_SECONDS
            ):
                return {"percent": _last_cpu_percent}

            counters = _parse_cpu_counters(
                PROC_STAT_PATH.read_text(encoding="ascii")
            )
            _last_cpu_percent = _cpu_percent_from_counters(
                _previous_cpu_counters,
                counters,
            )
            _previous_cpu_counters = counters
            _previous_cpu_sample_time = sample_time
            return {"percent": _last_cpu_percent}
    except (OSError, ValueError) as exc:
        return {"percent": None, "error": str(exc)}


def _parse_memory_metrics(contents: str) -> dict[str, Any]:
    values: dict[str, int] = {}
    for line in contents.splitlines():
        name, separator, raw_value = line.partition(":")
        if separator and name in ("MemTotal", "MemAvailable"):
            fields = raw_value.split()
            if len(fields) != 2 or fields[1] != "kB":
                raise ValueError(f"{name} in /proc/meminfo has an invalid format.")
            values[name] = int(fields[0])

    if "MemTotal" not in values or "MemAvailable" not in values:
        raise ValueError("MemTotal or MemAvailable is missing from /proc/meminfo.")
    total_kib = values["MemTotal"]
    if total_kib <= 0:
        raise ValueError("MemTotal in /proc/meminfo must be positive.")
    available_kib = min(total_kib, max(0, values["MemAvailable"]))
    used_kib = total_kib - available_kib
    return {
        "percent": round(used_kib * 100 / total_kib, 1),
        "used_bytes": used_kib * 1024,
        "total_bytes": total_kib * 1024,
    }


def _memory_metrics() -> dict[str, Any]:
    try:
        contents = PROC_MEMINFO_PATH.read_text(encoding="ascii")
        return _parse_memory_metrics(contents)
    except (OSError, ValueError) as exc:
        return {"percent": None, "error": str(exc)}


def _system_resources() -> dict[str, dict[str, Any]]:
    return {"cpu": _cpu_metrics(), "memory": _memory_metrics()}


def _jack_xruns(jack_state: dict[str, Any]) -> dict[str, Any]:
    global _jack_xrun_monitor

    if "started" not in jack_state.get("state", "").lower():
        return {"count": None, "error": "JACK is not running."}
    try:
        if _jack_xrun_monitor is None:
            _jack_xrun_monitor = JackXrunMonitor()
    except OSError as exc:
        return {"count": None, "error": f"Could not load the JACK xrun monitor: {exc}"}
    except RuntimeError as exc:
        return {"count": None, "error": str(exc)}
    return _jack_xrun_monitor.status(jack_running=True)


def _jack_levels(
    jack_state: dict[str, Any],
    settings: dict[str, Any],
) -> dict[str, Any]:
    global _jack_level_monitor

    if "started" not in jack_state.get("state", "").lower():
        return {"input": None, "output": None, "error": "JACK is not running."}
    try:
        if _jack_level_monitor is None:
            _jack_level_monitor = JackLevelMonitor()
    except (OSError, RuntimeError) as exc:
        return {"input": None, "output": None, "error": str(exc)}
    output_sources = [
        f"sooperlooper:loop{loop_index}_out_1"
        for loop_index in range(settings["loop_count"])
    ]
    if settings.get("direct_monitor"):
        output_sources.append("system:capture_1")
    output_sources.append("Hydrogen:out_L")
    return _jack_level_monitor.status(
        jack_running=True,
        output_sources=output_sources,
    )


def _reset_jack_xruns() -> dict[str, Any]:
    global _jack_xrun_monitor
    try:
        if _jack_xrun_monitor is None:
            _jack_xrun_monitor = JackXrunMonitor()
        _jack_xrun_monitor.reset()
    except (OSError, RuntimeError) as exc:
        raise RuntimeError(f"Could not reset the JACK xrun counter: {exc}") from exc
    return {"count": 0}


def _validate_loop_settings(payload: dict[str, Any], loop_count: int) -> tuple[int, float, float]:
    if set(payload) != {"loop", "wet", "pan"}:
        raise RequestError("Loop settings require loop, wet, and pan values.")

    loop_index = payload["loop"]
    if (
        isinstance(loop_index, bool)
        or not isinstance(loop_index, int)
        or not 0 <= loop_index < loop_count
    ):
        raise RequestError("Loop index is outside the configured loop range.")

    values = []
    for name in ("wet", "pan"):
        value = payload[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RequestError(f"{name} must be a number from 0 to 1.")
        numeric_value = float(value)
        maximum = 2 if name == "wet" else 1
        if not math.isfinite(numeric_value) or not 0 <= numeric_value <= maximum:
            raise RequestError(
                f"{name} must be a number from 0 to {maximum}."
            )
        values.append(numeric_value)
    return loop_index, values[0], values[1]


def _pan_channel_positions(pan: float, channels: int) -> dict[str, float]:
    if channels == 1:
        return {"pan_1": pan}
    return {
        "pan_1": max(0.0, 2 * pan - 1),
        "pan_2": min(1.0, 2 * pan),
    }


def _validate_looper_options(
    payload: dict[str, Any],
    loop_count: int,
) -> tuple[int, dict[str, Any], dict[str, Any]]:
    if set(payload) != {"loop", "global", "track"}:
        raise RequestError("Looper options require loop, global, and track values.")

    loop_index = payload["loop"]
    if (
        isinstance(loop_index, bool)
        or not isinstance(loop_index, int)
        or not 0 <= loop_index < loop_count
    ):
        raise RequestError("Loop index is outside the configured loop range.")

    global_options = payload["global"]
    track_options = payload["track"]
    if not isinstance(global_options, dict) or set(global_options) != set(GLOBAL_LOOPER_OPTIONS):
        raise RequestError("Global options require tempo, sync_source, and time_signature.")
    if not isinstance(track_options, dict) or set(track_options) != set(TRACK_LOOPER_OPTIONS):
        raise RequestError("Track options contain missing or unsupported values.")

    tempo = global_options["tempo"]
    if (
        isinstance(tempo, bool)
        or not isinstance(tempo, (int, float))
    ):
        raise RequestError("Tempo must be a number from 20 to 300 BPM.")
    try:
        numeric_tempo = float(tempo)
    except OverflowError as exc:
        raise RequestError("Tempo must be a number from 20 to 300 BPM.") from exc
    if not math.isfinite(numeric_tempo) or not 20 <= numeric_tempo <= 300:
        raise RequestError("Tempo must be a number from 20 to 300 BPM.")

    sync_source = global_options["sync_source"]
    if (
        isinstance(sync_source, bool)
        or not isinstance(sync_source, int)
        or sync_source != JACK_SYNC_SOURCE
    ):
        raise RequestError("SooperLooper must follow the JACK transport.")

    time_signature = global_options["time_signature"]
    try:
        eighths_per_cycle(time_signature)
    except SooperLooperSettingsError as exc:
        raise RequestError(str(exc)) from exc

    quantize = track_options["quantize"]
    if isinstance(quantize, bool) or not isinstance(quantize, int) or quantize not in range(4):
        raise RequestError("Quantize must be Off, Cycle, Eighth, or Loop.")

    for name in (
        "round",
        "sync",
        "playback_sync",
        "overdub_quantized",
        "relative_sync",
    ):
        if not isinstance(track_options[name], bool):
            raise RequestError(f"{name} must be a boolean.")

    normalized_track = {
        "quantize": quantize,
        "round": track_options["round"],
        "sync": track_options["sync"],
        "playback_sync": track_options["playback_sync"],
        "overdub_quantized": track_options["overdub_quantized"],
        "relative_sync": track_options["relative_sync"],
    }
    for name in ("feedback", "input_gain"):
        value = track_options[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RequestError(f"{name} must be a number from 0 to 1.")
        try:
            numeric_value = float(value)
        except OverflowError as exc:
            raise RequestError(f"{name} must be a number from 0 to 1.") from exc
        if not math.isfinite(numeric_value) or not 0 <= numeric_value <= 1:
            raise RequestError(f"{name} must be a number from 0 to 1.")
        normalized_track[name] = numeric_value

    return (
        loop_index,
        {
            "tempo": float(tempo),
            "sync_source": JACK_SYNC_SOURCE,
            "time_signature": time_signature,
        },
        normalized_track,
    )


def _configured_shared_tempo() -> float:
    return float(
        load_sooperlooper_settings(SOOPERLOOPER_SETTINGS_PATH)["global"]["tempo"]
    )


def _is_local_address(address: str) -> bool:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped:
        parsed = parsed.ipv4_mapped
    return parsed.is_loopback or parsed.is_private or parsed.is_link_local


def _user_session_environment() -> dict[str, str]:
    environment = os.environ.copy()
    runtime_dir = f"/run/user/{os.getuid()}"
    environment["XDG_RUNTIME_DIR"] = runtime_dir
    environment["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime_dir}/bus"
    return environment


def _systemctl_user(*arguments: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["systemctl", "--user", *arguments],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
            env=_user_session_environment(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Could not run systemctl --user: {exc}") from exc


def _service_state() -> dict[str, Any]:
    result = _systemctl_user("is-active", AUDIO_SERVICE)
    state = result.stdout.strip()
    if result.returncode == 0:
        return {"state": state}
    if state in ("inactive", "failed", "activating", "deactivating"):
        response: dict[str, Any] = {"state": state}
        details = (result.stderr or "").strip()
        if state == "failed" and not details:
            details = (
                "The audio service failed; inspect "
                "'journalctl --user -u looper-pi-audio.service'."
            )
        if details:
            response["error"] = details
        return response
    details = (result.stderr or result.stdout).strip()
    return {
        "state": "unknown",
        "error": details or "Could not query the audio service.",
    }


def _drummer_service_state() -> dict[str, Any]:
    try:
        result = _systemctl_user("is-active", DRUMMER_SERVICE)
    except RuntimeError as exc:
        return {"state": "unknown", "error": str(exc)}
    state = result.stdout.strip()
    if result.returncode == 0:
        return {"state": state}
    if state in ("inactive", "failed", "activating", "deactivating"):
        response: dict[str, Any] = {"state": state}
        details = (result.stderr or "").strip()
        if details:
            response["error"] = details
        return response
    details = (result.stderr or result.stdout).strip()
    if state == "unknown" or "could not be found" in details.lower():
        return {
            "state": "not-installed",
            "error": "Hydrogen drummer service is not installed.",
        }
    return {"state": "unknown", "error": details or "Could not query the Drummer service."}


def _jack_state() -> dict[str, Any]:
    try:
        result = subprocess.run(
            ["jack_control", "status"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
            env=_user_session_environment(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"state": "unknown", "error": f"Could not query JACK: {exc}"}
    output = (result.stdout or result.stderr).strip()
    if result.returncode != 0:
        return {"state": "unknown", "error": output or "Could not query JACK."}
    return {"state": output or "unknown"}


def _looper_states(
    loop_count: int,
    audio_active: bool = True,
) -> list[dict[str, Any]]:
    if not audio_active:
        return [
            {
                "index": loop_index,
                "state": "Unavailable",
                "error": "Audio service is not active.",
                "position": None,
                "length": None,
            }
            for loop_index in range(loop_count)
        ]

    loops: list[dict[str, Any]] = []
    try:
        client = SooperLooperOscClient()
    except OSError as exc:
        return [
            {
                "index": loop_index,
                "state": "Unavailable",
                "error": str(exc),
                "position": None,
                "length": None,
            }
            for loop_index in range(loop_count)
        ]
    try:
        for loop_index in range(loop_count):
            try:
                raw_state = client.get_parameter(loop_index, "state", timeout=0.2)
                state_number = round(raw_state)
                state = LOOP_STATES.get(state_number, "Unknown")
                loop_status: dict[str, Any] = {
                    "index": loop_index,
                    "state": state,
                    "raw_state": raw_state,
                    "position": None,
                    "length": None,
                    "input_level": None,
                    "output_level": None,
                }
                try:
                    loop_status["input_level"] = client.get_parameter(
                        loop_index,
                        "in_peak_meter",
                        timeout=0.1,
                    )
                except (OSError, TimeoutError, ValueError, KeyError):
                    pass
                try:
                    loop_status["output_level"] = client.get_parameter(
                        loop_index,
                        "out_peak_meter",
                        timeout=0.1,
                    )
                except (OSError, TimeoutError, ValueError, KeyError):
                    pass
                if state_number in LOOP_TIMELINE_STATES:
                    try:
                        loop_status["position"] = client.get_parameter(
                            loop_index,
                            "loop_pos",
                            timeout=0.2,
                        )
                        loop_status["length"] = client.get_parameter(
                            loop_index,
                            "loop_len",
                            timeout=0.2,
                        )
                    except (OSError, TimeoutError, ValueError) as exc:
                        loop_status["timeline_error"] = str(exc)
                loops.append(loop_status)
            except (OSError, TimeoutError, ValueError) as exc:
                loops.append(
                    {
                        "index": loop_index,
                        "state": "Unavailable",
                        "error": str(exc),
                        "position": None,
                        "length": None,
                    }
                )
    finally:
        client.close()
    return loops


class RequestError(ValueError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class LooperRequestHandler(BaseHTTPRequestHandler):
    server_version = "LooperPi/1.0"
    sys_version = ""

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(encoded)

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self'; script-src 'self'; "
            "connect-src 'self'; img-src 'self' data:; object-src 'none'; "
            "base-uri 'none'; frame-ancestors 'none'",
        )

    def _send_static(self, filename: str, content_type: str) -> None:
        try:
            data = (WEB_ROOT / filename).read_bytes()
        except OSError as exc:
            self._send_json(500, {"error": f"Could not read the web interface: {exc}"})
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(data)

    def _check_request_origin(self, mutation: bool = False) -> None:
        client_address = self.client_address[0]
        if not _is_local_address(client_address):
            raise RequestError("The web interface only accepts local-network clients.", 403)

        host_header = self.headers.get("Host", "")
        try:
            host = urlsplit(f"//{host_header}").hostname
        except ValueError as exc:
            raise RequestError("Invalid Host header.", 403) from exc
        if not host or host.lower() not in ALLOWED_HOSTS:
            raise RequestError("Unexpected Host header.", 403)

        origin = self.headers.get("Origin")
        if origin:
            try:
                origin_host = urlsplit(origin).hostname
            except ValueError as exc:
                raise RequestError("Invalid Origin header.", 403) from exc
            if not origin_host or origin_host.lower() not in ALLOWED_HOSTS:
                raise RequestError("Cross-origin requests are not allowed.", 403)
            if origin_host.lower() != host.lower():
                raise RequestError("Cross-origin requests are not allowed.", 403)

        if mutation and self.headers.get("X-Looper-Pi-Request") != "web-ui":
            raise RequestError("Missing web-interface request header.", 403)

    def _read_json(self) -> dict[str, Any]:
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip()
        if content_type != "application/json":
            raise RequestError("Content-Type must be application/json.", 415)
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise RequestError("Invalid Content-Length.") from exc
        if content_length <= 0 or content_length > MAX_BODY_SIZE:
            raise RequestError(f"Request body must be between 1 and {MAX_BODY_SIZE} bytes.")
        try:
            payload = json.loads(self.rfile.read(content_length))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise RequestError("Request body must contain valid JSON.") from exc
        if not isinstance(payload, dict):
            raise RequestError("Request body must be a JSON object.")
        return payload

    def _handle_request(self, operation: Any, mutation: bool = False) -> None:
        try:
            self._check_request_origin(mutation)
            result = operation()
            self._send_json(200, result)
        except RequestError as exc:
            self._send_json(exc.status, {"error": str(exc)})
        except (AudioSettingsError, OSError, RuntimeError) as exc:
            self._send_json(503, {"error": str(exc)})

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        static_routes = {
            "/": ("index.html", "text/html; charset=utf-8"),
            "/app.js": ("app.js", "text/javascript; charset=utf-8"),
            "/style.css": ("style.css", "text/css; charset=utf-8"),
        }
        if path in static_routes:
            try:
                self._check_request_origin()
                filename, content_type = static_routes[path]
                self._send_static(filename, content_type)
            except RequestError as exc:
                self._send_json(exc.status, {"error": str(exc)})
            return

        routes = {
            "/api/status": self._status,
            "/api/config": self._config,
            "/api/audio/devices": self._devices,
            "/api/looper/global": self._global_options,
            "/api/midi/events": self._midi_events,
            "/api/looper/settings": self._loop_settings,
            "/api/looper/options": self._loop_options,
            "/api/drummer/options": self._drummer_options,
            "/api/drummer/midi-library": self._drummer_midi_library,
        }
        route = routes.get(path)
        if route is None:
            self._handle_request(self._not_found)
            return
        self._handle_request(route)

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        routes = {
            "/api/config": self._save_config,
            "/api/audio/service": self._audio_service,
            "/api/looper/global": self._save_global_options,
            "/api/xruns/reset": self._reset_xruns,
            "/api/looper/command": self._looper_command,
            "/api/looper/settings": self._save_loop_settings,
            "/api/looper/options": self._save_loop_options,
            "/api/drummer/service": self._drummer_service,
            "/api/drummer/command": self._drummer_command,
            "/api/drummer/midi-library": self._save_drummer_midi_selection,
        }
        route = routes.get(path)
        if route is None:
            self._handle_request(self._not_found, True)
            return
        self._handle_request(route, True)

    @staticmethod
    def _not_found() -> dict[str, Any]:
        raise RequestError("Not found.", 404)

    def _config(self) -> dict[str, Any]:
        return {"settings": load_settings(SETTINGS_PATH)}

    def _drummer_options(self) -> dict[str, Any]:
        options = discover_drummer_options()
        selection = load_drummer_selection(options)
        public_options = public_drummer_options(options, selection)
        public_options["shared_tempo"] = _configured_shared_tempo()
        return public_options

    def _drummer_midi_library(self) -> dict[str, Any]:
        try:
            query_string = urlsplit(self.path).query
            query = parse_qs(query_string, strict_parsing=bool(query_string))
        except ValueError as exc:
            raise RequestError("Invalid MIDI library query.") from exc
        if set(query) - {"style"} or len(query.get("style", [])) > 1:
            raise RequestError("Only one style filter may be supplied.")
        style_values = query.get("style", [])
        style_id = style_values[0] if style_values and style_values[0] else None
        try:
            shared = load_sooperlooper_settings(SOOPERLOOPER_SETTINGS_PATH)["global"]
        except SooperLooperSettingsError as exc:
            raise RuntimeError(f"Could not load the active tempo and meter: {exc}") from exc
        try:
            return get_midi_library(
                shared["tempo"],
                shared["time_signature"],
                style_id=style_id,
                database_path=MIDI_DATABASE_PATH,
                selection_path=MIDI_SELECTION_PATH,
            )
        except MidiSelectionError as exc:
            raise RequestError(str(exc)) from exc

    def _global_options(self) -> dict[str, Any]:
        saved = load_sooperlooper_settings(SOOPERLOOPER_SETTINGS_PATH)["global"]
        return {
            "tempo": saved["tempo"],
            "time_signature": saved["time_signature"],
        }

    def _save_global_options(self) -> dict[str, Any]:
        payload = self._read_json()
        if set(payload) != {"tempo", "time_signature"}:
            raise RequestError("Global transport requires tempo and time_signature.")
        tempo = payload["tempo"]
        try:
            numeric_tempo = float(tempo)
        except (OverflowError, TypeError, ValueError):
            numeric_tempo = math.nan
        if (
            isinstance(tempo, bool)
            or not isinstance(tempo, (int, float))
            or not math.isfinite(numeric_tempo)
            or not 20 <= numeric_tempo <= 300
        ):
            raise RequestError("Tempo must be a number from 20 to 300 BPM.")
        time_signature = payload["time_signature"]
        try:
            eighths_per_cycle(time_signature)
        except SooperLooperSettingsError as exc:
            raise RequestError(str(exc)) from exc

        global_options = {
            "tempo": numeric_tempo,
            "sync_source": JACK_SYNC_SOURCE,
            "time_signature": time_signature,
        }
        if _service_state()["state"] == "active":
            from drummer.hydrogen import HydrogenOscClient

            hydrogen = HydrogenOscClient()
            try:
                hydrogen.set_tempo(global_options["tempo"])
            finally:
                hydrogen.close()
            client = SooperLooperOscClient()
            try:
                client.set_global_parameter("sync_source", JACK_SYNC_SOURCE)
                client.set_global_parameter(
                    "eighth_per_cycle",
                    eighths_per_cycle(time_signature),
                )
            finally:
                client.close()
        try:
            save_sooperlooper_global_settings(
                SOOPERLOOPER_SETTINGS_PATH,
                global_options,
            )
        except SooperLooperSettingsError as exc:
            raise RuntimeError(f"Could not save global transport settings: {exc}") from exc
        return {
            "tempo": global_options["tempo"],
            "time_signature": time_signature,
        }

    def _reset_xruns(self) -> dict[str, Any]:
        return _reset_jack_xruns()

    def _save_drummer_midi_selection(self) -> dict[str, Any]:
        payload = self._read_json()
        try:
            shared = load_sooperlooper_settings(SOOPERLOOPER_SETTINGS_PATH)["global"]
        except SooperLooperSettingsError as exc:
            raise RuntimeError(f"Could not load the active tempo and meter: {exc}") from exc
        try:
            selection = save_midi_selection(
                payload,
                shared["tempo"],
                shared["time_signature"],
                database_path=MIDI_DATABASE_PATH,
                selection_path=MIDI_SELECTION_PATH,
            )
        except MidiSelectionError as exc:
            raise RequestError(str(exc)) from exc
        except MidiLibraryError as exc:
            raise RuntimeError(str(exc)) from exc
        return {"selection": selection}

    def _devices(self) -> dict[str, Any]:
        cards = discover_alsa_devices()
        for card in cards:
            try:
                card["mixer_controls"] = list_mixer_controls(card["id"])
            except AudioSettingsError as exc:
                card["mixer_controls"] = []
                card["mixer_error"] = str(exc)
        return {"cards": cards}

    def _midi_events(self) -> dict[str, Any]:
        try:
            lines = MIDI_LOG_PATH.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return {
                "available": False,
                "events": [],
                "error": "MIDI event log is not available yet.",
            }
        except OSError as exc:
            raise RuntimeError(f"Could not read MIDI event log: {exc}") from exc

        events: list[dict[str, Any]] = []
        invalid_lines = 0
        for line in lines[-200:]:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                invalid_lines += 1
                continue
            if isinstance(event, dict):
                events.append(event)
        return {
            "available": True,
            "events": events,
            "invalid_lines": invalid_lines,
        }

    def _status(self) -> dict[str, Any]:
        settings = load_settings(SETTINGS_PATH)
        service = _service_state()
        jack = _jack_state()
        loops = _looper_states(
            settings["loop_count"],
            audio_active=service["state"] == "active",
        )
        return {
            "audio_service": service,
            "drummer_service": _drummer_service_state(),
            "jack": jack,
            "xruns": _jack_xruns(jack),
            "audio_levels": _jack_levels(jack, settings),
            "loops": loops,
            "system_resources": _system_resources(),
            "settings": settings,
        }

    def _loop_settings(self) -> dict[str, Any]:
        if _service_state()["state"] != "active":
            raise RequestError("Start the audio engine before editing loop settings.", 503)

        settings = load_settings(SETTINGS_PATH)
        try:
            query = parse_qs(urlsplit(self.path).query, strict_parsing=True)
            loop_values = query.get("loop", [])
            if len(loop_values) != 1:
                raise ValueError
            loop_index = int(loop_values[0])
        except (ValueError, KeyError) as exc:
            raise RequestError("A valid loop index is required.") from exc
        if not 0 <= loop_index < settings["loop_count"]:
            raise RequestError("Loop index is outside the configured loop range.")

        client = SooperLooperOscClient()
        try:
            try:
                wet = client.get_parameter(loop_index, "wet", timeout=0.2)
                pan_positions = [
                    client.get_parameter(loop_index, f"pan_{channel}", timeout=0.2)
                    for channel in range(1, settings["channels"] + 1)
                ]
            except ValueError as exc:
                raise RuntimeError(f"Could not read SooperLooper loop settings: {exc}") from exc
        finally:
            client.close()
        pan = sum(pan_positions) / len(pan_positions)
        return {"loop": loop_index, "wet": wet, "pan": pan}

    def _loop_options(self) -> dict[str, Any]:
        if _service_state()["state"] != "active":
            raise RequestError("Start the audio engine before editing SooperLooper options.", 503)

        settings = load_settings(SETTINGS_PATH)
        saved_sooperlooper = load_sooperlooper_settings(SOOPERLOOPER_SETTINGS_PATH)
        try:
            query = parse_qs(urlsplit(self.path).query, strict_parsing=True)
            loop_values = query.get("loop", [])
            if len(loop_values) != 1:
                raise ValueError
            loop_index = int(loop_values[0])
        except (ValueError, KeyError) as exc:
            raise RequestError("A valid loop index is required.") from exc
        if not 0 <= loop_index < settings["loop_count"]:
            raise RequestError("Loop index is outside the configured loop range.")

        client = SooperLooperOscClient()
        try:
            try:
                raw_sync_source = client.get_global_parameter("sync_source", timeout=0.2)
                raw_track_options = {
                    name: client.get_parameter(loop_index, name, timeout=0.2)
                    for name in TRACK_LOOPER_OPTIONS
                }
            except (TimeoutError, ValueError) as exc:
                raise RuntimeError(f"Could not read SooperLooper options: {exc}") from exc
        finally:
            client.close()

        if (
            not math.isfinite(raw_sync_source)
            or not raw_sync_source.is_integer()
        ):
            raise RuntimeError("SooperLooper returned an invalid sync source.")
        sync_source = int(raw_sync_source)
        if (
            sync_source not in (-3, -2, -1, 0)
            and not 1 <= sync_source <= settings["loop_count"]
        ):
            raise RuntimeError("SooperLooper returned a sync source outside the configured range.")
        if sync_source != JACK_SYNC_SOURCE:
            raise RuntimeError(
                f"SooperLooper is not following JACK transport: {sync_source}."
            )

        quantize = raw_track_options["quantize"]
        if not math.isfinite(quantize) or not quantize.is_integer() or int(quantize) not in range(4):
            raise RuntimeError("SooperLooper returned an unsupported quantize setting.")
        track_options: dict[str, Any] = {"quantize": int(quantize)}
        for name in (
            "round",
            "sync",
            "playback_sync",
            "overdub_quantized",
            "relative_sync",
        ):
            value = raw_track_options[name]
            if not math.isfinite(value):
                raise RuntimeError(f"SooperLooper returned an invalid {name} setting.")
            track_options[name] = value != 0
        for name in ("feedback", "input_gain"):
            value = raw_track_options[name]
            if not math.isfinite(value) or not 0 <= value <= 1:
                raise RuntimeError(f"SooperLooper returned an invalid {name} level.")
            track_options[name] = value
        return {
            "loop": loop_index,
            "global": {
                "tempo": saved_sooperlooper["global"]["tempo"],
                "sync_source": JACK_SYNC_SOURCE,
                "time_signature": saved_sooperlooper["global"]["time_signature"],
            },
            "track": track_options,
        }

    def _save_loop_settings(self) -> dict[str, Any]:
        if _service_state()["state"] != "active":
            raise RequestError("Start the audio engine before editing loop settings.", 503)
        payload = self._read_json()
        settings = load_settings(SETTINGS_PATH)
        loop_index, wet, pan = _validate_loop_settings(
            payload,
            settings["loop_count"],
        )
        client = SooperLooperOscClient()
        try:
            client.set_parameter(loop_index, "wet", wet)
            for control, value in _pan_channel_positions(pan, settings["channels"]).items():
                client.set_parameter(loop_index, control, value)
        finally:
            client.close()
        try:
            save_persisted_loop_settings(
                SOOPERLOOPER_SETTINGS_PATH,
                loop_index,
                {"wet": wet, "pan": pan},
            )
        except SooperLooperSettingsError as exc:
            raise RuntimeError(
                f"Loop mix was applied, but could not be saved for next startup: {exc}"
            ) from exc
        return {"loop": loop_index, "wet": wet, "pan": pan}

    def _save_loop_options(self) -> dict[str, Any]:
        if _service_state()["state"] != "active":
            raise RequestError("Start the audio engine before editing SooperLooper options.", 503)
        settings = load_settings(SETTINGS_PATH)
        loop_index, global_options, track_options = _validate_looper_options(
            self._read_json(),
            settings["loop_count"],
        )
        from drummer.hydrogen import HydrogenOscClient

        hydrogen = HydrogenOscClient()
        try:
            hydrogen.set_tempo(global_options["tempo"])
        finally:
            hydrogen.close()

        client = SooperLooperOscClient()
        try:
            client.set_global_parameter("sync_source", JACK_SYNC_SOURCE)
            client.set_global_parameter(
                "eighth_per_cycle",
                eighths_per_cycle(global_options["time_signature"]),
            )
            for name, value in track_options.items():
                client.set_parameter(
                    loop_index,
                    name,
                    float(value) if isinstance(value, bool) else value,
                )
        finally:
            client.close()
        try:
            save_sooperlooper_options(
                SOOPERLOOPER_SETTINGS_PATH,
                global_options,
                loop_index,
                track_options,
            )
        except SooperLooperSettingsError as exc:
            raise RuntimeError(
                "SooperLooper options were applied, but could not be saved for "
                f"next startup: {exc}"
            ) from exc
        return {
            "loop": loop_index,
            "global": global_options,
            "track": track_options,
        }

    def _drummer_service(self) -> dict[str, Any]:
        payload = self._read_json()
        action = payload.get("action")
        if action not in ("start", "stop"):
            raise RequestError("Drummer service action must be start or stop.")
        result = _systemctl_user(action, DRUMMER_SERVICE)
        if result.returncode != 0:
            details = (result.stderr or result.stdout).strip()
            raise RuntimeError(
                f"Could not {action} the Hydrogen drummer service: "
                + (details or "systemctl returned an error.")
            )
        return {"drummer_service": _drummer_service_state()}

    def _drummer_command(self) -> dict[str, Any]:
        if _drummer_service_state()["state"] != "active":
            raise RequestError("Start the Drummer service before sending controls.", 503)
        payload = self._read_json()
        command = payload.get("command")
        if command in ("play", "stop", "tap_tempo"):
            if set(payload) != {"command"}:
                raise RequestError(f"{command} does not accept additional values.")
        elif command in ("tempo", "master_volume"):
            if set(payload) != {"command", "value"}:
                raise RequestError(f"{command} requires a value.")
            value = payload["value"]
            minimum, maximum = (20, 300) if command == "tempo" else (0, 1)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or not minimum <= value <= maximum
            ):
                raise RequestError(
                    f"{command} must be a number from {minimum} to {maximum}."
                )
        elif command == "loop_mode":
            if set(payload) != {"command", "value"} or not isinstance(
                payload["value"], bool
            ):
                raise RequestError("loop_mode requires a boolean value.")
            value = payload["value"]
        elif command == "humanization":
            if set(payload) != {"command", "value"}:
                raise RequestError("humanization requires swing, timing, and velocity values.")
            try:
                value = validate_humanization(payload["value"])
            except ValueError as exc:
                raise RequestError(str(exc)) from exc
        elif command in ("select_song", "select_kit"):
            if set(payload) != {"command", "value"} or not isinstance(
                payload["value"], str
            ):
                raise RequestError(f"{command} requires an installed option ID.")
            value = payload["value"]
        else:
            raise RequestError("Unsupported Drummer command.")

        options = None
        selection = None
        selected_option = None
        prepared_song = None
        if command in ("loop_mode", "select_song", "select_kit", "humanization"):
            options = discover_drummer_options()
            try:
                selection = load_drummer_selection(options, DRUMMER_SETTINGS_PATH)
            except DrummerOptionsError as exc:
                raise RuntimeError(str(exc)) from exc
            if command == "select_song":
                selected_option = option_by_id(options, "songs", value)
                if selected_option is None:
                    raise RequestError("Choose an installed Hydrogen demo song.")
                selection["song"] = value
            elif command == "select_kit":
                selected_option = option_by_id(options, "kits", value)
                if selected_option is None:
                    raise RequestError("Choose an installed Hydrogen drumkit.")
                selection["kit"] = value
            elif command == "humanization":
                selection["humanization"] = value
            else:
                selection["loop"] = value
            if command in ("select_song", "humanization"):
                song = (
                    selected_option
                    if command == "select_song"
                    else option_by_id(options, "songs", selection["song"])
                )
                if song is None:
                    raise RequestError("Choose an installed Hydrogen demo song.")
                prepared_song = prepare_hydrogen_song(
                    Path(song["path"]),
                    selection["humanization"],
                )

        if command == "tempo":
            set_shared_tempo(float(value))
            return {"command": command, "value": value, "selection": None}
        if command == "tap_tempo":
            value = tap_shared_tempo()
            return {"command": command, "value": value, "selection": None}

        from drummer.hydrogen import HydrogenOscClient

        client = HydrogenOscClient()
        try:
            if command == "play":
                client.play()
            elif command == "stop":
                client.stop()
            elif command == "master_volume":
                client.set_master_volume(value)
            elif command == "loop_mode":
                client.set_loop_mode(value)
            elif command == "humanization":
                client.stop()
                client.open_song(str(prepared_song))
                kit = option_by_id(options, "kits", selection["kit"])
                if kit is not None:
                    client.load_drumkit(kit["path"])
                client.set_loop_mode(selection["loop"])
                client.set_tempo(_configured_shared_tempo())
            elif command == "select_song":
                client.open_song(str(prepared_song))
                kit = option_by_id(options, "kits", selection["kit"])
                if kit is not None:
                    client.load_drumkit(kit["path"])
                client.set_loop_mode(selection["loop"])
                client.set_tempo(_configured_shared_tempo())
            elif command == "select_kit":
                client.load_drumkit(selected_option["path"])
        finally:
            client.close()

        if selection is not None:
            try:
                save_drummer_selection(selection, options, DRUMMER_SETTINGS_PATH)
            except DrummerOptionsError as exc:
                raise RuntimeError(
                    f"Hydrogen was updated, but the selection could not be saved: {exc}"
                ) from exc
        return {
            "command": command,
            "value": payload.get("value"),
            "selection": selection,
        }

    def _save_config(self) -> dict[str, Any]:
        payload = self._read_json()
        settings = payload.get("settings")
        if not isinstance(settings, dict):
            raise RequestError("A settings object is required.")

        cards = discover_alsa_devices()
        selected_card = next(
            (card for card in cards if card["id"] == settings.get("alsa_card_id")),
            None,
        )
        if selected_card is None or settings.get("alsa_device") not in selected_card["devices"]:
            raise RequestError("Choose an ALSA device that supports capture and playback.")

        if settings.get("mixer_control"):
            validate_mixer_setting(
                settings.get("alsa_card_id", ""),
                settings["mixer_control"],
                settings.get("mixer_value", ""),
            )
        saved = save_settings(SETTINGS_PATH, settings)
        if saved["mixer_control"]:
            apply_mixer_setting(
                saved["alsa_card_id"],
                saved["mixer_control"],
                saved["mixer_value"],
            )

        service_state = _service_state()
        action = "restart" if service_state["state"] == "active" else "enable"
        arguments = (
            ("restart", AUDIO_SERVICE)
            if action == "restart"
            else ("enable", "--now", AUDIO_SERVICE)
        )
        result = _systemctl_user(*arguments)
        if result.returncode != 0:
            details = (result.stderr or result.stdout).strip()
            raise RuntimeError(
                "Settings were saved, but the audio service did not start: "
                + (details or "systemctl returned an error.")
            )
        return {"settings": saved, "audio_service": "restarted" if action == "restart" else "started"}

    def _audio_service(self) -> dict[str, Any]:
        payload = self._read_json()
        action = payload.get("action")
        if action not in ("start", "stop", "restart"):
            raise RequestError("Audio service action must be start, stop, or restart.")
        arguments = {
            "start": ("enable", "--now", AUDIO_SERVICE),
            "stop": ("stop", AUDIO_SERVICE),
            "restart": ("restart", AUDIO_SERVICE),
        }[action]
        result = _systemctl_user(*arguments)
        if result.returncode != 0:
            details = (result.stderr or result.stdout).strip()
            raise RuntimeError(details or f"Could not {action} the audio service.")
        return {"audio_service": action}

    def _looper_command(self) -> dict[str, Any]:
        payload = self._read_json()
        loop_index = payload.get("loop")
        action = payload.get("action")
        if (
            isinstance(loop_index, bool)
            or not isinstance(loop_index, int)
            or not 0 <= loop_index < 16
        ):
            raise RequestError("Loop index must be an integer between 0 and 15.")
        command = LOOP_ACTIONS.get(action)
        if command is None:
            raise RequestError("Unsupported SooperLooper action.")

        settings = load_settings(SETTINGS_PATH)
        if loop_index >= settings["loop_count"]:
            raise RequestError("The requested loop is not configured.")
        if action in ("record", "play"):
            shared_global = load_sooperlooper_settings(
                SOOPERLOOPER_SETTINGS_PATH
            )["global"]
        client = SooperLooperOscClient()
        try:
            if action in ("record", "play"):
                if action == "play":
                    track_settings = {
                        "quantize": 1,
                        "sync": True,
                        "playback_sync": True,
                    }
                    previous_settings = {}
                else:
                    track_settings = BAR_QUANTIZATION_SETTINGS
                    previous_settings = {
                        control: client.get_parameter(
                            loop_index,
                            control,
                            timeout=0.2,
                        )
                        for control in track_settings
                    }
                client.set_global_parameter("sync_source", JACK_SYNC_SOURCE)
                client.set_global_parameter(
                    "eighth_per_cycle",
                    eighths_per_cycle(shared_global["time_signature"]),
                )
                for control, value in track_settings.items():
                    client.set_parameter(
                        loop_index,
                        control,
                        float(value) if isinstance(value, bool) else value,
                    )
                client.hit(loop_index, command)
                if action == "record":
                    for control, value in previous_settings.items():
                        client.set_parameter(loop_index, control, value)
            else:
                client.hit(loop_index, command)
        finally:
            client.close()
        return {"loop": loop_index, "action": action}


def create_server(host: str = "0.0.0.0", port: int = 80) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), LooperRequestHandler)


def main() -> None:
    host = os.environ.get("LOOPER_PI_WEB_HOST", "0.0.0.0")
    port = int(os.environ.get("LOOPER_PI_WEB_PORT", "80"))
    server = create_server(host, port)
    print(f"Looper Pi web interface listening on [{host}]:{port}", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
