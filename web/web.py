#!/usr/bin/env python3
"""Small local web configurator for the JACK2 ALSA backend."""

from __future__ import annotations

import html
import http.cookies
import json
import math
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Collection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TypedDict
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "audio"))

from audio_settings import (
    AudioSettingsError,
    REQUIRED_JACK_STEREO_PORTS,
    SUPPORTED_BUFFER_SIZES,
    SUPPORTED_SAMPLE_RATES,
    alsa_card_id,
    friendly_alsa_label,
    get_capture_source,
    parse_capture_source_controls,
    parse_alsa_devices,
    parse_udev_properties,
    probe_alsa_sample_rates,
    save_settings,
    set_capture_source,
    settings_path,
    validate_saved_settings,
)
from run_audio import jack_connections
from transport_client import TransportClientError, request_transport
from transport_protocol import (
    DEFAULT_METER,
    DEFAULT_TEMPO,
    SUPPORTED_METERS,
    TransportValidationError,
    validate_meter,
    validate_metronome_volume,
    validate_tempo,
)
from metronome import DEFAULT_SOUND, SOUND_KITS
from looper_controller import (
    LooperActionConflict,
    LooperControlError,
    LooperController,
)
from sooperlooper_client import SooperLooperClient, SooperLooperError
from ui import render_app_shell, tabler_icon
MAX_POST_SIZE = 16384
WEB_HOST = "0.0.0.0"
WEB_PORT = 80
JACK_READY_TIMEOUT = 15.0
JACK_READY_POLL_INTERVAL = 0.25
SAMPLE_RATE_CACHE_TTL = 300.0
AUDIO_APPLY_DEBOUNCE_SECONDS = 0.5
STARTUP_DEFAULTS_TIMEOUT = 15.0
STARTUP_DEFAULTS_POLL_INTERVAL = 0.25
AUDIO_OPERATION_LOCK = threading.RLock()
LOOPER_CONTROLLER = LooperController(
    client=SooperLooperClient(enable_peak_meter_updates=True),
    transport_request=request_transport,
    transport_lock=AUDIO_OPERATION_LOCK,
)
SAMPLE_RATE_CACHE: dict[
    tuple[str, str, int, int],
    tuple[float, dict[str, tuple[int, ...]]],
] = {}
XRUN_LOG_PATTERN = re.compile(r"\bxruns?\b", re.IGNORECASE)
DEFAULT_SETTINGS = {
    "capture_device": "",
    "playback_device": "",
    "input_channels": 2,
    "output_channels": 2,
    "sample_rate": 44100,
    "buffer_size": 1024,
    "periods": 3,
    "input_source_control": "",
    "input_source": "",
    "software_monitor": False,
    "hardware_monitor_volumes": {},
}
DIRECT_MONITOR_ROUTES = (
    ("system:capture_1", "system:playback_1"),
    ("system:capture_2", "system:playback_2"),
)
JACK_RESTART_FIELDS = (
    "capture_device",
    "playback_device",
    "input_channels",
    "output_channels",
    "sample_rate",
    "buffer_size",
    "periods",
)
AUDIO_FORM_FIELDS = frozenset(
    ("audio_card", "input_source", "sample_rate", "buffer_size", "periods")
)
class WebConfigurationError(RuntimeError):
    """Raised when a requested audio setting cannot be applied."""


class SampleRateResult(TypedDict):
    capture_rates: list[int]
    playback_rates: list[int]
    rates: list[int]
    cached: bool


class XrunCounter:
    def __init__(self) -> None:
        self._count = 0
        self._status = "starting"
        self._error = ""
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._process: subprocess.Popen[str] | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._follow_jack_log, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        process = self._process
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except OSError as exc:
                print(f"web: could not stop the JACK journal reader: {exc}", flush=True)
        if self._thread is not None:
            self._thread.join(timeout=3)

    def consume_line(self, line: str) -> None:
        if XRUN_LOG_PATTERN.search(line):
            with self._lock:
                self._count += 1

    def reset(self) -> dict[str, object]:
        with self._lock:
            self._count = 0
            return self._snapshot_locked()

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> dict[str, object]:
        return {
            "count": self._count,
            "status": self._status,
            "error": self._error,
        }

    def _follow_jack_log(self) -> None:
        try:
            process = subprocess.Popen(
                [
                    "journalctl",
                    "--user",
                    "--unit=looper-pi-audio.service",
                    "--follow",
                    "--lines=0",
                    "--output=cat",
                    "--no-pager",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            with self._lock:
                self._status = "unavailable"
                self._error = f"Impossible de suivre le journal JACK : {exc}"
            return

        self._process = process
        if self._stop_event.is_set() and process.poll() is None:
            process.terminate()
        with self._lock:
            self._status = "stopped" if self._stop_event.is_set() else "active"
            self._error = ""

        last_output = ""
        if process.stdout is not None:
            for line in process.stdout:
                if self._stop_event.is_set():
                    break
                last_output = line.strip()
                self.consume_line(line)

        return_code = process.wait()
        with self._lock:
            if self._stop_event.is_set():
                self._status = "stopped"
            else:
                self._status = "unavailable"
                detail = last_output or f"code {return_code}"
                self._error = f"Le lecteur du journal JACK s’est arrêté ({detail})."


XRUN_COUNTER = XrunCounter()


class XrunDisplayCounter:
    def __init__(self) -> None:
        self._baseline = 0
        self._last_native_count: int | None = None
        self._lock = threading.Lock()

    def count_since_reset(self, native_count: int) -> int:
        with self._lock:
            if (
                self._last_native_count is not None
                and native_count < self._last_native_count
            ):
                self._baseline = 0
            self._last_native_count = native_count
            return max(0, native_count - self._baseline)

    def reset(self, native_count: int) -> int:
        with self._lock:
            self._last_native_count = native_count
            self._baseline = native_count
            return 0


XRUN_DISPLAY_COUNTER = XrunDisplayCounter()
XRUN_STATUS_LOCK = threading.Lock()


def xrun_response(
    transport_status: dict[str, object],
    reset_visual: bool = False,
) -> dict[str, object]:
    journal = XRUN_COUNTER.snapshot()
    native_count = transport_status.get("xrun_count")
    callback_available = (
        transport_status.get("xrun_callback_available") is True
        and type(native_count) is int
        and native_count >= 0
    )
    response: dict[str, object] = {
        "count": None,
        "status": "unavailable",
        "xrun_callback_available": callback_available,
        "last_xrun_delay_us": None,
        "journal_count": journal["count"],
        "journal_status": journal["status"],
        "journal_error": journal["error"],
    }
    if not callback_available:
        response["error"] = transport_status.get("xrun_callback_error") or (
            "Les notifications XRUN natives JACK sont indisponibles."
        )
        return response

    assert isinstance(native_count, int)
    response.update(
        {
            "count": (
                XRUN_DISPLAY_COUNTER.reset(native_count)
                if reset_visual
                else XRUN_DISPLAY_COUNTER.count_since_reset(native_count)
            ),
            "status": "active",
            "xrun_callback_available": True,
            "native_count": native_count,
            "last_xrun_delay_us": transport_status.get(
                "last_xrun_delay_us"
            ),
        }
    )
    return response


def run_command(arguments: list[str], timeout: float = 5.0) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            arguments,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WebConfigurationError(f"Could not run {arguments[0]}: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit status {result.returncode}"
        raise WebConfigurationError(f"{' '.join(arguments)} failed: {detail}")
    return result


def direct_monitor_connections() -> set[tuple[str, str]]:
    try:
        ports = set(run_command(["jack_lsp"]).stdout.splitlines())
    except WebConfigurationError as exc:
        raise WebConfigurationError(f"Impossible de vérifier les ports JACK : {exc}") from exc
    missing_ports = REQUIRED_JACK_STEREO_PORTS - ports
    if missing_ports:
        raise WebConfigurationError(
            "Les ports JACK stéréo requis sont indisponibles : "
            + ", ".join(sorted(missing_ports))
        )
    try:
        connections = jack_connections()
    except RuntimeError as exc:
        raise WebConfigurationError(f"Impossible de lire le graphe JACK : {exc}") from exc
    return {
        route for route in DIRECT_MONITOR_ROUTES if route in connections
    }


def restore_direct_monitor_connections(
    previous: set[tuple[str, str]],
) -> None:
    try:
        current = direct_monitor_connections()
    except WebConfigurationError as exc:
        raise WebConfigurationError(
            f"Impossible de vérifier l’état JACK pendant le rollback : {exc}"
        ) from exc

    command_errors = []
    for source, destination in DIRECT_MONITOR_ROUTES:
        route = (source, destination)
        if (route in current) == (route in previous):
            continue
        command = "jack_connect" if route in previous else "jack_disconnect"
        try:
            run_command([command, source, destination], timeout=3)
        except WebConfigurationError as exc:
            command_errors.append(
                f"Impossible de restaurer {source} vers {destination} : {exc}"
            )

    try:
        restored = direct_monitor_connections()
    except WebConfigurationError as exc:
        raise WebConfigurationError(
            f"Impossible de confirmer le rollback des connexions JACK : {exc}"
        ) from exc
    if restored != previous:
        details = f" Détail : {'; '.join(command_errors)}" if command_errors else ""
        raise WebConfigurationError(
            "Le rollback JACK n’a pas restauré exactement les connexions "
            f"Direct Monitoring initiales.{details}"
        )


def set_direct_monitor_routes(enabled: bool) -> set[tuple[str, str]]:
    previous = direct_monitor_connections()
    desired = set(DIRECT_MONITOR_ROUTES) if enabled else set()
    try:
        for source, destination in DIRECT_MONITOR_ROUTES:
            route = (source, destination)
            if (route in previous) == enabled:
                continue
            command = "jack_connect" if enabled else "jack_disconnect"
            try:
                run_command([command, source, destination], timeout=3)
            except WebConfigurationError as exc:
                action = "connecter" if enabled else "déconnecter"
                raise WebConfigurationError(
                    f"Impossible de {action} {source} vers {destination} : {exc}"
                ) from exc

        actual = direct_monitor_connections()
        if actual != desired:
            raise WebConfigurationError(
                "Le graphe JACK ne correspond pas à l’état Direct Monitoring demandé."
            )
    except WebConfigurationError as operation_error:
        try:
            restore_direct_monitor_connections(previous)
        except WebConfigurationError as rollback_error:
            raise WebConfigurationError(
                f"{operation_error} Échec du rollback des connexions JACK : "
                f"{rollback_error}"
            ) from operation_error
        raise
    return previous


def list_devices(command: str) -> list[dict[str, object]]:
    result = run_command([command, "-l"])
    return parse_alsa_devices(result.stdout)


def add_friendly_audio_labels(devices: list[dict[str, object]]) -> None:
    properties_by_card: dict[int, dict[str, str]] = {}
    for device in devices:
        card_number = int(device["card_number"])
        if card_number not in properties_by_card:
            sysfs_path = Path(f"/sys/class/sound/card{card_number}/device").resolve()
            try:
                output = run_command(
                    [
                        "udevadm",
                        "info",
                        "--query=property",
                        "--path",
                        str(sysfs_path),
                    ],
                    timeout=2,
                ).stdout
            except WebConfigurationError as exc:
                print(
                    f"web: could not read udev model for ALSA card {card_number}; "
                    f"using ALSA name: {exc}",
                    flush=True,
                )
                properties_by_card[card_number] = {}
            else:
                properties_by_card[card_number] = parse_udev_properties(output)
        device["label"] = friendly_alsa_label(
            device, properties_by_card[card_number]
        )


def shared_audio_cards(
    capture_devices: list[dict[str, object]],
    playback_devices: list[dict[str, object]],
) -> list[dict[str, str]]:
    captures_by_card: dict[str, list[dict[str, object]]] = {}
    playbacks_by_card: dict[str, list[dict[str, object]]] = {}
    for device in capture_devices:
        card_id = str(device.get("card_id") or alsa_card_id(str(device["alsa_name"])))
        captures_by_card.setdefault(card_id, []).append(device)
    for device in playback_devices:
        card_id = str(device.get("card_id") or alsa_card_id(str(device["alsa_name"])))
        playbacks_by_card.setdefault(card_id, []).append(device)

    cards = []
    for card_id, captures in captures_by_card.items():
        playbacks = playbacks_by_card.get(card_id)
        if not playbacks:
            continue
        matching_pair = next(
            (
                (capture, playback)
                for capture in captures
                for playback in playbacks
                if capture.get("device_number") == playback.get("device_number")
            ),
            None,
        )
        capture, playback = matching_pair or (captures[0], playbacks[0])
        cards.append(
            {
                "card_id": card_id,
                "label": str(capture.get("label") or playback.get("label") or card_id),
                "capture_device": str(capture["alsa_name"]),
                "playback_device": str(playback["alsa_name"]),
            }
        )
    return cards


def discover_audio() -> dict[str, object]:
    capture_devices = list_devices("arecord")
    playback_devices = list_devices("aplay")
    add_friendly_audio_labels(capture_devices + playback_devices)
    capture_sources: dict[str, list[dict[str, object]]] = {}

    for device in capture_devices:
        card_id = str(device["card_id"])
        if card_id not in capture_sources:
            output = run_command(["amixer", "-c", card_id, "contents"]).stdout
            capture_sources[card_id] = parse_capture_source_controls(output)

    return {
        "capture_devices": capture_devices,
        "playback_devices": playback_devices,
        "capture_sources": capture_sources,
    }


def field(form: dict[str, list[str]], name: str) -> str:
    values = form.get(name, [])
    if len(values) != 1:
        raise WebConfigurationError(f"Expected exactly one value for {name}.")
    return values[0]


def parse_integer(value: str, name: str, allowed: Collection[int]) -> int:
    try:
        result = int(value)
    except ValueError as exc:
        raise WebConfigurationError(f"{name} must be an integer.") from exc
    if result not in allowed:
        raise WebConfigurationError(f"{name} is not supported.")
    return result


def parse_bounded_float(
    value: str,
    name: str,
    minimum: float,
    maximum: float,
) -> float:
    try:
        result = float(value)
    except ValueError as exc:
        raise WebConfigurationError(f"{name} must be numeric.") from exc
    if not math.isfinite(result) or not minimum <= result <= maximum:
        raise WebConfigurationError(
            f"{name} must be between {minimum:g} and {maximum:g}."
        )
    return result


def theoretical_latency_ms(sample_rate: int, buffer_size: int, periods: int) -> float:
    return buffer_size * periods * 1000 / sample_rate


def parse_form(
    form: dict[str, list[str]],
    devices: dict[str, object],
    hardware_monitor_volumes: dict[str, int] | None = None,
) -> dict[str, object]:
    card_id = field(form, "audio_card")
    cards_by_id = {
        card["card_id"]: card
        for card in shared_audio_cards(
            devices["capture_devices"], devices["playback_devices"]
        )
    }
    if card_id not in cards_by_id:
        raise WebConfigurationError("Selected audio card is not currently available for stereo input and output.")
    card = cards_by_id[card_id]

    source_values = form.get("input_source", [""])
    if len(source_values) != 1:
        raise WebConfigurationError("Expected at most one value for input_source.")
    input_source_control = ""
    input_source = ""
    if source_values[0]:
        try:
            source_selection = json.loads(source_values[0])
        except json.JSONDecodeError as exc:
            raise WebConfigurationError("Selected ALSA capture source is malformed.") from exc
        if (
            not isinstance(source_selection, list)
            or len(source_selection) != 2
            or not all(isinstance(value, str) for value in source_selection)
        ):
            raise WebConfigurationError("Selected ALSA capture source is malformed.")
        input_source_control, input_source = source_selection
        source_controls = devices.get("capture_sources", {}).get(card_id, [])
        if not any(
            item["control"] == input_source_control
            and any(option["label"] == input_source for option in item["items"])
            for item in source_controls
        ):
            raise WebConfigurationError("Selected ALSA capture source is not available on that card.")

    settings = {
        "capture_device": card["capture_device"],
        "playback_device": card["playback_device"],
        "input_channels": 2,
        "output_channels": 2,
        "sample_rate": parse_integer(
            field(form, "sample_rate"), "Sample rate", SUPPORTED_SAMPLE_RATES
        ),
        "buffer_size": parse_integer(
            field(form, "buffer_size"), "Buffer size", SUPPORTED_BUFFER_SIZES
        ),
        "periods": parse_integer(field(form, "periods"), "Period count", {2, 3}),
        "input_source_control": input_source_control,
        "input_source": input_source,
        "software_monitor": "software_monitor" in form,
        "hardware_monitor_volumes": dict(hardware_monitor_volumes or {}),
    }
    return validate_saved_settings(settings)


def apply_capture_source(settings: dict[str, object]) -> None:
    if settings["input_source_control"]:
        try:
            set_capture_source(
                alsa_card_id(str(settings["capture_device"])),
                str(settings["input_source_control"]),
                str(settings["input_source"]),
            )
        except AudioSettingsError as exc:
            raise WebConfigurationError(str(exc)) from exc


def jack_startup_error(message: str) -> WebConfigurationError:
    try:
        journal = subprocess.run(
            [
                "journalctl",
                "--user",
                "-u",
                "looper-pi-audio.service",
                "--no-pager",
                "-n",
                "20",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return WebConfigurationError(
            f"{message}\nCould not read the JACK service journal: {exc}"
        )
    detail = journal.stdout.strip() or journal.stderr.strip() or "No service log was returned."
    return WebConfigurationError(f"{message}\nJACK service log:\n{detail}")


def restart_audio_service() -> None:
    run_command(["systemctl", "--user", "enable", "looper-pi-audio.service"])
    try:
        run_command(["systemctl", "--user", "restart", "looper-pi-audio.service"], timeout=20)
    except WebConfigurationError as exc:
        raise jack_startup_error(f"Could not restart JACK audio service: {exc}") from exc
    deadline = time.monotonic() + JACK_READY_TIMEOUT
    while True:
        try:
            active = subprocess.run(
                ["systemctl", "--user", "is-active", "--quiet", "looper-pi-audio.service"],
                check=False,
                capture_output=True,
                text=True,
                timeout=2,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WebConfigurationError(f"Could not verify JACK status after restart: {exc}") from exc
        if active.returncode != 0:
            raise jack_startup_error("The audio service stopped while JACK was starting.")
        try:
            ports = subprocess.run(
                ["jack_lsp"],
                check=False,
                capture_output=True,
                text=True,
                timeout=max(0.1, min(2.0, deadline - time.monotonic())),
            )
        except subprocess.TimeoutExpired:
            ports = None
        except OSError as exc:
            raise WebConfigurationError(f"Could not check JACK audio ports: {exc}") from exc
        if ports is not None and ports.returncode == 0:
            available_ports = set(ports.stdout.splitlines())
            if REQUIRED_JACK_STEREO_PORTS.issubset(available_ports):
                return
        if time.monotonic() >= deadline:
            failure = (
                "JACK did not expose stereo audio capture and playback ports within "
                f"{JACK_READY_TIMEOUT:g} seconds. The selected buffer size may not be "
                "supported by this audio interface, ALSA driver, or JACK."
            )
            raise jack_startup_error(failure)
        time.sleep(JACK_READY_POLL_INTERVAL)


def audio_service_is_active() -> bool:
    try:
        result = subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", "looper-pi-audio.service"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WebConfigurationError(f"Impossible de vérifier JACK : {exc}") from exc
    if result.returncode == 0:
        return True
    if result.returncode == 3:
        return False
    detail = result.stderr.strip() or result.stdout.strip() or result.returncode
    raise WebConfigurationError(f"État du service audio indéterminé : {detail}")


def jack_server_is_connected() -> bool:
    try:
        if not audio_service_is_active():
            return False
        result = subprocess.run(
            ["jack_lsp"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired, WebConfigurationError):
        return False
    if result.returncode != 0:
        return False
    ports = set(result.stdout.splitlines())
    return REQUIRED_JACK_STEREO_PORTS.issubset(ports)


def require_transport_stopped(audio_active: bool) -> None:
    try:
        status = request_transport("status")
    except TransportClientError as exc:
        if not audio_active:
            return
        raise WebConfigurationError(
            "Impossible de confirmer que le transport JACK est arrêté; "
            f"aucun réglage audio n’a été appliqué. {exc}"
        ) from exc
    if status.get("state") != "stopped" or status.get("running") is not False:
        raise WebConfigurationError(
            "Arrêtez le transport JACK avant d’appliquer une configuration audio."
        )


def sample_rate_cache_key(
    capture_device: str,
    playback_device: str,
    input_channels: int,
    output_channels: int,
) -> tuple[str, str, int, int]:
    return (capture_device, playback_device, input_channels, output_channels)


def cached_sample_rates(
    capture_device: str,
    playback_device: str,
    input_channels: int,
    output_channels: int,
) -> dict[str, list[int]] | None:
    key = sample_rate_cache_key(
        capture_device, playback_device, input_channels, output_channels
    )
    with AUDIO_OPERATION_LOCK:
        cached = SAMPLE_RATE_CACHE.get(key)
        if cached is None:
            return None
        timestamp, stored_rates = cached
        if time.monotonic() - timestamp > SAMPLE_RATE_CACHE_TTL:
            del SAMPLE_RATE_CACHE[key]
            return None
        return {name: list(rates) for name, rates in stored_rates.items()}


def probe_common_sample_rates(
    capture_device: str,
    playback_device: str,
    input_channels: int,
    output_channels: int,
) -> SampleRateResult:
    capture_rates = probe_alsa_sample_rates(
        capture_device, "capture", input_channels
    )
    playback_rates = probe_alsa_sample_rates(
        playback_device, "playback", output_channels
    )
    result = SampleRateResult(
        capture_rates=capture_rates,
        playback_rates=playback_rates,
        rates=sorted(set(capture_rates).intersection(playback_rates)),
        cached=False,
    )
    SAMPLE_RATE_CACHE[
        sample_rate_cache_key(
            capture_device, playback_device, input_channels, output_channels
        )
    ] = (
        time.monotonic(),
        {
            name: tuple(values)
            for name, values in result.items()
            if name != "cached"
        },
    )
    return result


def detect_common_sample_rates(
    capture_device: str,
    playback_device: str,
    input_channels: int,
    output_channels: int,
) -> SampleRateResult:
    key = sample_rate_cache_key(
        capture_device, playback_device, input_channels, output_channels
    )
    with AUDIO_OPERATION_LOCK:
        cached = SAMPLE_RATE_CACHE.get(key)
        if cached is not None:
            timestamp, stored_rates = cached
            if time.monotonic() - timestamp <= SAMPLE_RATE_CACHE_TTL:
                return SampleRateResult(
                    capture_rates=list(stored_rates["capture_rates"]),
                    playback_rates=list(stored_rates["playback_rates"]),
                    rates=list(stored_rates["rates"]),
                    cached=True,
                )
            del SAMPLE_RATE_CACHE[key]

        jack_was_active = audio_service_is_active()
        if jack_was_active:
            require_transport_stopped(jack_was_active)
            run_command(["systemctl", "--user", "stop", "looper-pi-audio.service"], timeout=20)

        probe_error: AudioSettingsError | None = None
        try:
            result = probe_common_sample_rates(
                capture_device,
                playback_device,
                input_channels,
                output_channels,
            )
        except AudioSettingsError as exc:
            probe_error = exc

        restore_error: WebConfigurationError | None = None
        if jack_was_active:
            try:
                restart_audio_service()
            except WebConfigurationError as exc:
                restore_error = exc

        if probe_error:
            message = f"ALSA sample-rate detection failed: {probe_error}"
            if restore_error:
                message += f"\nJACK could not be restored: {restore_error}"
            raise WebConfigurationError(message) from probe_error
        if restore_error:
            raise restore_error
        return result


def current_settings() -> tuple[dict[str, object], str | None]:
    path = settings_path()
    if not path.exists():
        return DEFAULT_SETTINGS.copy(), None
    try:
        with path.open("r", encoding="utf-8") as settings_file:
            loaded = json.load(settings_file)
        return validate_saved_settings(loaded), None
    except (OSError, json.JSONDecodeError, AudioSettingsError) as exc:
        return DEFAULT_SETTINGS.copy(), f"Saved audio settings could not be loaded: {exc}"


def stop_audio_service() -> None:
    run_command(
        ["systemctl", "--user", "stop", "looper-pi-audio.service"],
        timeout=20,
    )


def verify_candidate_devices(settings: dict[str, object]) -> None:
    devices = discover_audio()
    capture_device = str(settings["capture_device"])
    playback_device = str(settings["playback_device"])
    if not any(
        card["capture_device"] == capture_device
        and card["playback_device"] == playback_device
        for card in shared_audio_cards(
            devices["capture_devices"], devices["playback_devices"]
        )
    ):
        raise WebConfigurationError(
            "Les périphériques capture/playback demandés ne sont plus disponibles "
            "comme paire stéréo."
        )
    if settings["input_source_control"]:
        card_id = alsa_card_id(capture_device)
        sources = devices.get("capture_sources", {}).get(card_id, [])
        if not any(
            source["control"] == settings["input_source_control"]
            and any(
                option["label"] == settings["input_source"]
                for option in source["items"]
            )
            for source in sources
        ):
            raise WebConfigurationError(
                "La source ALSA demandée n’est plus disponible sur cette carte."
            )


def verify_transport_ready(sample_rate: int) -> None:
    deadline = time.monotonic() + JACK_READY_TIMEOUT
    last_error = "Le coordinateur de transport ne répond pas encore."
    while True:
        try:
            status = request_transport("status")
        except TransportClientError as exc:
            last_error = str(exc)
        else:
            metronome = status.get("metronome")
            if (
                status.get("state") == "stopped"
                and status.get("running") is False
                and isinstance(status.get("bar"), int)
                and isinstance(status.get("beat"), int)
                and isinstance(status.get("tick"), int)
                and isinstance(metronome, dict)
                and metronome.get("sample_rate") == sample_rate
            ):
                return
            last_error = (
                "Le statut du transport ou la fréquence JACK ne correspond "
                "pas à la configuration demandée."
            )
        if time.monotonic() >= deadline:
            raise WebConfigurationError(
                f"Le transport JACK n’est pas opérationnel après le démarrage : {last_error}"
            )
        time.sleep(JACK_READY_POLL_INTERVAL)


def verify_runtime_configuration(settings: dict[str, object]) -> None:
    verify_transport_ready(int(settings["sample_rate"]))
    try:
        connections = jack_connections()
    except (OSError, RuntimeError) as exc:
        raise WebConfigurationError(
            f"Impossible de vérifier le graphe JACK après démarrage : {exc}"
        ) from exc
    for route in DIRECT_MONITOR_ROUTES:
        if (route in connections) != bool(settings["software_monitor"]):
            raise WebConfigurationError(
                "Le graphe JACK ne correspond pas au réglage de monitoring logiciel."
            )
    if settings["input_source_control"] and settings["input_source"]:
        try:
            actual_source = get_capture_source(
                alsa_card_id(str(settings["capture_device"])),
                str(settings["input_source_control"]),
            )
        except AudioSettingsError as exc:
            raise WebConfigurationError(str(exc)) from exc
        if actual_source != settings["input_source"]:
            raise WebConfigurationError(
                "La source physique ALSA active ne correspond pas au réglage demandé."
            )


def _restore_audio_settings(
    previous: dict[str, object], previous_file_existed: bool
) -> None:
    path = settings_path()
    if previous_file_existed:
        save_settings(previous)
    else:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def _restore_capture_source(card_id: str, control: str, source: str) -> None:
    try:
        set_capture_source(card_id, control, source)
        actual_source = get_capture_source(card_id, control)
    except AudioSettingsError as exc:
        raise WebConfigurationError(
            f"Impossible de restaurer la source ALSA précédente : {exc}"
        ) from exc
    if actual_source != source:
        raise WebConfigurationError(
            "La source ALSA précédente n’a pas été restaurée."
        )


def _apply_hot_audio_settings(
    previous: dict[str, object],
    candidate: dict[str, object],
    source_restore: tuple[str, str, str] | None,
) -> dict[str, object]:
    previous_routes: set[tuple[str, str]] | None = None
    source_change_attempted = False
    try:
        if source_restore is not None:
            card_id, control, previous_source = source_restore
            source_change_attempted = True
            set_capture_source(
                card_id, control, str(candidate["input_source"])
            )
            actual_source = get_capture_source(card_id, control)
            if actual_source != candidate["input_source"]:
                raise WebConfigurationError(
                    "La source physique ALSA n’a pas pris la valeur demandée."
                )
        if previous["software_monitor"] != candidate["software_monitor"]:
            previous_routes = set_direct_monitor_routes(
                bool(candidate["software_monitor"])
            )
        save_settings(candidate)
    except (AudioSettingsError, OSError, WebConfigurationError) as exc:
        rollback_errors = []
        if previous_routes is not None:
            try:
                restore_direct_monitor_connections(previous_routes)
            except WebConfigurationError as rollback_error:
                rollback_errors.append(str(rollback_error))
        if source_change_attempted and source_restore is not None:
            try:
                _restore_capture_source(*source_restore)
            except WebConfigurationError as rollback_error:
                rollback_errors.append(str(rollback_error))
        if rollback_errors:
            raise WebConfigurationError(
                f"Application à chaud échouée : {exc}. "
                f"Le rollback a échoué : {'; '.join(rollback_errors)}"
            ) from exc
        raise WebConfigurationError(
            f"Application à chaud échouée : {exc}. "
            "La configuration et les états matériels précédents ont été restaurés."
        ) from exc
    return {"status": "applied", "restarted": False}


def apply_audio_configuration(
    requested_settings: dict[str, object],
    force_restart: bool = False,
) -> dict[str, object]:
    try:
        candidate = validate_saved_settings(dict(requested_settings))
    except AudioSettingsError as exc:
        raise WebConfigurationError(str(exc)) from exc

    previous_settings, settings_error = current_settings()
    if settings_error:
        raise WebConfigurationError(settings_error)
    previous = dict(previous_settings)
    path = settings_path()
    previous_file_existed = path.is_file()
    if candidate == previous and not force_restart:
        return {"status": "unchanged", "restarted": False}

    verify_candidate_devices(candidate)
    audio_active = audio_service_is_active()
    require_transport_stopped(audio_active)
    restart_required = force_restart or any(
        candidate[field] != previous[field] for field in JACK_RESTART_FIELDS
    )
    if not restart_required and not audio_active:
        raise WebConfigurationError(
            "Les réglages à chaud ne peuvent pas être confirmés : "
            "le service audio JACK est inactif."
        )

    source_restore: tuple[str, str, str] | None = None
    if candidate["input_source_control"] and candidate["input_source"]:
        card_id = alsa_card_id(str(candidate["capture_device"]))
        control = str(candidate["input_source_control"])
        try:
            previous_source = get_capture_source(card_id, control)
        except AudioSettingsError as exc:
            raise WebConfigurationError(str(exc)) from exc
        if previous_source != candidate["input_source"]:
            source_restore = (card_id, control, previous_source)

    if not restart_required:
        return _apply_hot_audio_settings(previous, candidate, source_restore)

    service_may_be_stopped = False
    source_change_attempted = False
    candidate_saved = False
    restart_attempted = False
    try:
        rate_result = cached_sample_rates(
            str(candidate["capture_device"]),
            str(candidate["playback_device"]),
            int(candidate["input_channels"]),
            int(candidate["output_channels"]),
        )
        if rate_result is None:
            if audio_active:
                service_may_be_stopped = True
                stop_audio_service()
            rate_result = probe_common_sample_rates(
                str(candidate["capture_device"]),
                str(candidate["playback_device"]),
                int(candidate["input_channels"]),
                int(candidate["output_channels"]),
            )
        if int(candidate["sample_rate"]) not in rate_result["rates"]:
            raise WebConfigurationError(
                f"La fréquence {candidate['sample_rate']} Hz n’est pas commune "
                "aux périphériques capture et playback."
            )

        if audio_active and not service_may_be_stopped:
            service_may_be_stopped = True
            stop_audio_service()
        if source_restore is not None:
            source_change_attempted = True
            apply_capture_source(candidate)
        save_settings(candidate)
        candidate_saved = True
        restart_attempted = True
        restart_audio_service()
        verify_runtime_configuration(candidate)

        persisted_settings, persisted_error = current_settings()
        if persisted_error:
            raise WebConfigurationError(persisted_error)
        committed_fields = (
            *JACK_RESTART_FIELDS,
            "input_source_control",
            "input_source",
            "software_monitor",
        )
        if any(
            persisted_settings[field] != candidate[field]
            for field in committed_fields
        ):
            raise WebConfigurationError(
                "La configuration persistée a changé pendant le démarrage JACK."
            )
        candidate["hardware_monitor_volumes"] = persisted_settings[
            "hardware_monitor_volumes"
        ]
        save_settings(candidate)
        return {"status": "applied", "restarted": True}
    except (AudioSettingsError, OSError, WebConfigurationError) as exc:
        rollback_errors = []
        if candidate_saved:
            try:
                _restore_audio_settings(previous, previous_file_existed)
            except (AudioSettingsError, OSError, WebConfigurationError) as rollback_error:
                rollback_errors.append(
                    f"restauration de audio.json impossible : {rollback_error}"
                )
        if source_change_attempted and source_restore is not None:
            try:
                _restore_capture_source(*source_restore)
            except WebConfigurationError as rollback_error:
                rollback_errors.append(str(rollback_error))
        if service_may_be_stopped or restart_attempted:
            if audio_active:
                try:
                    restart_audio_service()
                    verify_runtime_configuration(previous)
                except WebConfigurationError as rollback_error:
                    rollback_errors.append(
                        f"redémarrage/vérification de l’ancienne configuration : "
                        f"{rollback_error}"
                    )
            else:
                try:
                    stop_audio_service()
                    if audio_service_is_active():
                        raise WebConfigurationError(
                            "Le service audio est resté actif après le rollback."
                        )
                except WebConfigurationError as rollback_error:
                    rollback_errors.append(
                        f"restauration de l’état audio arrêté : {rollback_error}"
                    )
        if rollback_errors:
            raise WebConfigurationError(
                f"Application audio échouée : {exc}. "
                "Le système audio n’a pas pu être rétabli : "
                f"{'; '.join(rollback_errors)}"
            ) from exc
        raise WebConfigurationError(
            f"Application audio échouée : {exc}. "
            "La configuration précédente et son état opérationnel ont été restaurés."
        ) from exc


class AudioSettingsBatcher:
    def __init__(self, debounce_seconds: float = AUDIO_APPLY_DEBOUNCE_SECONDS) -> None:
        self._lock = threading.Lock()
        self._debounce_seconds = debounce_seconds
        self._timer: threading.Timer | None = None
        self._pending_settings: dict[str, object] | None = None
        active_settings, settings_error = current_settings()
        self._active_settings = (
            dict(active_settings) if settings_error is None else None
        )
        self._requested_settings: dict[str, object] | None = None
        self._operation_id = 0
        self._generation = 0
        self._state = "idle"
        self._error = ""
        self._restarted = False

    def submit(self, settings: dict[str, object]) -> dict[str, object]:
        with self._lock:
            if self._state == "applying":
                raise WebConfigurationError(
                    "Une application audio est déjà en cours; réessayez après son résultat."
                )
            if self._pending_settings is None:
                self._operation_id += 1
            self._pending_settings = dict(settings)
            self._requested_settings = dict(settings)
            self._state = "pending"
            self._error = ""
            self._generation += 1
            generation = self._generation
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(
                self._debounce_seconds,
                self._apply_pending,
                args=(generation,),
            )
            self._timer.daemon = True
            self._timer.start()
        return self.status()

    def apply_now(
        self,
        settings: dict[str, object],
        force_restart: bool = False,
    ) -> dict[str, object]:
        with self._lock:
            if self._state == "applying":
                raise WebConfigurationError(
                    "Une application audio est déjà en cours."
                )
            self._begin_locked(settings)
            operation_id = self._operation_id
        return self._execute(dict(settings), operation_id, force_restart)

    def apply_patch_now(
        self,
        base_settings: dict[str, object],
        patch: dict[str, object],
    ) -> dict[str, object]:
        with self._lock:
            if self._state == "applying":
                raise WebConfigurationError(
                    "Une application audio est déjà en cours."
                )
            settings = dict(self._pending_settings or base_settings)
            settings.update(patch)
            self._begin_locked(settings)
            operation_id = self._operation_id
        return self._execute(settings, operation_id)

    def busy(self) -> bool:
        with self._lock:
            return self._state in {"pending", "applying"}

    def status(self) -> dict[str, object]:
        with self._lock:
            result = self.status_locked()
        settings = result["requested_settings"] or result["active_settings"]
        if isinstance(settings, dict):
            cache_entry = SAMPLE_RATE_CACHE.get(
                sample_rate_cache_key(
                    str(settings["capture_device"]),
                    str(settings["playback_device"]),
                    int(settings["input_channels"]),
                    int(settings["output_channels"]),
                )
            )
            if (
                cache_entry is not None
                and time.monotonic() - cache_entry[0] <= SAMPLE_RATE_CACHE_TTL
            ):
                result["available_sample_rates"] = list(
                    cache_entry[1]["rates"]
                )
            else:
                result["available_sample_rates"] = None
        else:
            result["available_sample_rates"] = None
        return result

    def status_locked(self) -> dict[str, object]:
        return {
            "operation_id": self._operation_id,
            "state": self._state,
            "error": self._error,
            "restarted": self._restarted,
            "active_settings": (
                dict(self._active_settings)
                if self._active_settings is not None
                else None
            ),
            "requested_settings": (
                dict(self._pending_settings or self._requested_settings)
                if self._pending_settings is not None
                or self._requested_settings is not None
                else None
            ),
        }

    def _begin_locked(self, settings: dict[str, object]) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._generation += 1
        self._pending_settings = None
        self._requested_settings = dict(settings)
        self._operation_id += 1
        self._state = "applying"
        self._error = ""
        self._restarted = False

    def _apply_pending(self, generation: int) -> None:
        with self._lock:
            if (
                generation != self._generation
                or self._state != "pending"
                or self._pending_settings is None
            ):
                return
            settings = self._pending_settings
            operation_id = self._operation_id
            self._timer = None
            self._pending_settings = None
            self._state = "applying"
        try:
            self._execute(settings, operation_id)
        except WebConfigurationError:
            return

    def _execute(
        self,
        settings: dict[str, object],
        operation_id: int,
        force_restart: bool = False,
    ) -> dict[str, object]:
        error = ""
        result: dict[str, object] = {}
        completed = False
        try:
            with AUDIO_OPERATION_LOCK:
                result = apply_audio_configuration(settings, force_restart)
            completed = True
        except WebConfigurationError as exc:
            error = str(exc)
        finally:
            with self._lock:
                if self._operation_id == operation_id:
                    self._state = "complete" if completed else "error"
                    self._error = error or (
                        "" if completed else "Erreur interne pendant l’application audio."
                    )
                    self._restarted = bool(result.get("restarted", False))
                    if completed:
                        self._active_settings = dict(settings)
                    elif (
                        not error
                        or "rollback a échoué" in error.casefold()
                        or "n’a pas pu être rétabli" in error.casefold()
                        or "n'a pas pu être rétabli" in error.casefold()
                    ):
                        self._active_settings = None
        if error:
            raise WebConfigurationError(error)
        if not completed:
            raise WebConfigurationError(
                "Erreur interne pendant l’application audio."
            )
        return result


AUDIO_SETTINGS_BATCHER = AudioSettingsBatcher()


def select_html(
    name: str,
    options: list[tuple[str, str]],
    selected: str,
    blank_label: str | None = None,
    disabled: bool = False,
) -> str:
    escaped_name = html.escape(name, quote=True)
    attributes = f' id="{escaped_name}" name="{escaped_name}"'
    if disabled:
        attributes += " disabled"
    output = [f"<select{attributes}>"]
    if blank_label is not None:
        output.append(
            f'<option value="">{html.escape(blank_label)}</option>'
        )
    for value, label in options:
        chosen = " selected" if value == selected else ""
        output.append(
            f'<option value="{html.escape(value, quote=True)}"{chosen}>'
            f"{html.escape(label)}</option>"
        )
    output.append("</select>")
    return "".join(output)


def sample_rate_detection_script(
    csrf_token: str,
    audio_cards_by_id: dict[str, dict[str, str]],
    capture_sources_by_card: dict[str, list[dict[str, object]]],
    verified_on_load: bool,
    initial_settings: dict[str, object],
) -> str:
    script = """<script>
(() => {
    const xrunCount = document.getElementById("xrun-count");
    const xrunStatus = document.getElementById("xrun-status");
    const xrunJournalCount = document.getElementById("xrun-journal-count");
    const xrunReset = document.getElementById("xrun-reset");
    const jackStatus = document.getElementById("jack-status");
    const jackServerStatus = document.getElementById("jack-server-status");
    const jackActionStatus = document.getElementById("jack-action-status");
    const jackRestart = document.getElementById("jack-restart");
    const csrfToken = __CSRF_TOKEN__;

    async function updateXrunCount() {
        try {
            const response = await fetch("/xruns", {cache: "no-store"});
            const result = await response.json();
            if (Number.isInteger(result.journal_count)) {
                xrunJournalCount.textContent = new Intl.NumberFormat("fr-FR").format(result.journal_count);
            } else {
                xrunJournalCount.textContent = "—";
            }
            if (!response.ok) throw new Error(result.error || "Lecture du compteur impossible.");
            if (result.status === "active") {
                xrunCount.textContent = new Intl.NumberFormat("fr-FR").format(result.count);
                xrunStatus.className = "success";
                xrunStatus.textContent = "Notifications XRUN natives JACK actives";
                xrunReset.disabled = false;
            } else {
                xrunCount.textContent = "—";
                xrunStatus.className = result.status === "unavailable" ? "error" : "warning";
                xrunStatus.textContent = result.error || "Compteur en démarrage";
                xrunReset.disabled = true;
            }
        } catch (error) {
            xrunCount.textContent = "—";
            xrunStatus.className = "error";
            xrunStatus.textContent = error.message;
            xrunReset.disabled = true;
        }
    }

    xrunReset.addEventListener("click", async () => {
        xrunReset.disabled = true;
        try {
            const body = new URLSearchParams({csrf_token: csrfToken});
            const response = await fetch("/xruns/reset", {
                method: "POST",
                headers: {"Content-Type": "application/x-www-form-urlencoded"},
                body
            });
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || "Réinitialisation impossible.");
            xrunCount.textContent = "0";
            xrunStatus.className = "success";
            xrunStatus.textContent = "Affichage réinitialisé";
        } catch (error) {
            xrunStatus.className = "error";
            xrunStatus.textContent = error.message;
        } finally {
            await updateXrunCount();
        }
    });

    updateXrunCount();
    window.setInterval(() => {
        if (!document.hidden) updateXrunCount();
    }, 5000);

    jackRestart.addEventListener("click", async () => {
        if (!window.confirm("Le redémarrage interrompt momentanément l’audio et peut couper les loops. Continuer ?")) {
            return;
        }
        jackRestart.disabled = true;
        jackActionStatus.className = "warning";
        jackActionStatus.textContent = "Redémarrage de JACK en cours…";
        try {
            const body = new URLSearchParams({csrf_token: csrfToken});
            const response = await fetch("/jack/restart", {
                method: "POST",
                headers: {"Content-Type": "application/x-www-form-urlencoded"},
                body
            });
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || "Le redémarrage de JACK a échoué.");
            jackStatus.textContent = "actif";
            jackServerStatus.textContent = "Connecté";
            jackActionStatus.className = "success";
            jackActionStatus.textContent = "JACK a redémarré et ses ports audio sont disponibles.";
        } catch (error) {
            jackStatus.textContent = "indisponible";
            jackServerStatus.textContent = "Indisponible";
            jackActionStatus.className = "error";
            jackActionStatus.textContent = error.message;
        } finally {
            jackRestart.disabled = false;
        }
    });

    const form = document.getElementById("audio-settings-form");
    const audioCard = form.querySelector('[name="audio_card"]');
    const inputSource = form.querySelector('[name="input_source"]');
    const softwareMonitor = form.querySelector('[name="software_monitor"]');
    const softwareMonitorStatus = document.getElementById("software-monitor-status");
    const sampleRate = form.querySelector('[name="sample_rate"]');
    const bufferSize = form.querySelector('[name="buffer_size"]');
    const periods = form.querySelector('[name="periods"]');
    const rateStatus = document.getElementById("sample-rate-status");
    const applyStatus = document.getElementById("audio-settings-status");
    const activeConfig = document.getElementById("active-audio-configuration");
    const detectButton = document.getElementById("detect-sample-rates");
    const latency = document.getElementById("theoretical-latency");
    const audioCardsById = __AUDIO_CARDS__;
    const captureSourcesByCard = __CAPTURE_SOURCES__;
    const verifiedOnLoad = __VERIFIED_ON_LOAD__;
    let activeSettings = __INITIAL_SETTINGS__;
    let verifiedKey = verifiedOnLoad === true ? audioCard.value : "";
    let unverifiedSampleRate = null;
    let applyTimer = 0;
    let operationPollTimer = 0;
    let operationGeneration = 0;
    let rateRequestId = 0;
    let controlsLocked = true;
    let confirmedSoftwareMonitor = softwareMonitor.checked;

    const settingsControls = [
        audioCard,
        inputSource,
        sampleRate,
        bufferSize,
        periods,
        softwareMonitor
    ];

    function cardIdFor(settings) {
        if (!settings) return "";
        return Object.keys(audioCardsById).find(cardId => {
            const card = audioCardsById[cardId];
            return card.capture_device === settings.capture_device &&
                card.playback_device === settings.playback_device;
        }) || "";
    }

    function activeFormValues() {
        if (!activeSettings) return null;
        const input = activeSettings.input_source_control && activeSettings.input_source
            ? JSON.stringify([
                activeSettings.input_source_control,
                activeSettings.input_source
            ])
            : "";
        return {
            audio_card: cardIdFor(activeSettings),
            input_source: input,
            sample_rate: String(activeSettings.sample_rate),
            buffer_size: String(activeSettings.buffer_size),
            periods: String(activeSettings.periods),
            software_monitor: Boolean(activeSettings.software_monitor)
        };
    }

    function candidateValues() {
        return {
            audio_card: audioCard.value,
            input_source: inputSource.value,
            sample_rate: sampleRate.value || String(unverifiedSampleRate || ""),
            buffer_size: bufferSize.value,
            periods: periods.value,
            software_monitor: softwareMonitor.checked
        };
    }

    function hasJackChanges(candidate, settings = activeSettings) {
        if (!settings) return true;
        const card = audioCardsById[candidate.audio_card];
        return !card ||
            card.capture_device !== settings.capture_device ||
            card.playback_device !== settings.playback_device ||
            Number(candidate.sample_rate) !== settings.sample_rate ||
            Number(candidate.buffer_size) !== settings.buffer_size ||
            Number(candidate.periods) !== settings.periods;
    }

    function differsFromActive(candidate) {
        const active = activeFormValues();
        return !active ||
            candidate.audio_card !== active.audio_card ||
            candidate.input_source !== active.input_source ||
            candidate.sample_rate !== active.sample_rate ||
            candidate.buffer_size !== active.buffer_size ||
            candidate.periods !== active.periods ||
            candidate.software_monitor !== active.software_monitor;
    }

    function describeActiveSettings(settings) {
        if (!settings) {
            activeConfig.textContent = "Configuration active : non confirmée";
            return;
        }
        if (!settings.capture_device || !settings.playback_device) {
            activeConfig.textContent = "Configuration active : non configurée";
            return;
        }
        const cardId = cardIdFor(settings);
        const cardLabel = Array.from(audioCard.options)
            .find(option => option.value === cardId)?.textContent ||
            settings.capture_device;
        const rate = new Intl.NumberFormat("fr-FR").format(settings.sample_rate);
        const source = settings.input_source || "source par défaut";
        activeConfig.textContent =
            `Configuration active : ${cardLabel} · ${rate} Hz · buffer ${
                settings.buffer_size
            } · ${settings.periods} périodes · ${source} · monitoring direct ${
                settings.software_monitor ? "activé" : "désactivé"
            }`;
    }

    function applyRateOptions(rates, selectedRate) {
        if (!Array.isArray(rates) || rates.length === 0) return false;
        const normalizedRates = rates.filter(rate =>
            Number.isInteger(rate) && rate > 0
        );
        if (normalizedRates.length === 0) return false;
        sampleRate.replaceChildren();
        for (const rate of normalizedRates) {
            const option = document.createElement("option");
            option.value = String(rate);
            option.textContent =
                `${new Intl.NumberFormat("fr-FR").format(rate)} Hz`;
            sampleRate.append(option);
        }
        const preferred = Number(selectedRate);
        sampleRate.value = normalizedRates.includes(preferred)
            ? String(preferred)
            : String(normalizedRates[0]);
        verifiedKey = audioCard.value;
        unverifiedSampleRate = null;
        return true;
    }

    function updateControlAvailability() {
        audioCard.disabled = controlsLocked;
        inputSource.disabled = controlsLocked || inputSource.options.length <= 1;
        sampleRate.disabled =
            controlsLocked || verifiedKey !== audioCard.value ||
            sampleRate.options.length === 0;
        bufferSize.disabled = controlsLocked;
        periods.disabled = controlsLocked;
        softwareMonitor.disabled = controlsLocked;
        detectButton.disabled = controlsLocked || !audioCard.value;
    }

    function setApplyStatus(className, text) {
        applyStatus.className = className;
        applyStatus.textContent = text;
    }

    function updateOperationStatus(result) {
        if (result.active_settings !== undefined) {
            activeSettings = result.active_settings;
            if (activeSettings) {
                confirmedSoftwareMonitor = Boolean(activeSettings.software_monitor);
            }
            describeActiveSettings(activeSettings);
        }

        const requested = result.requested_settings;
        const requestedCard = cardIdFor(requested);
        if (
            Array.isArray(result.available_sample_rates) &&
            requestedCard &&
            requestedCard === audioCard.value
        ) {
            applyRateOptions(
                result.available_sample_rates,
                requested.sample_rate
            );
            updateTheoreticalLatency();
        }

        if (result.state === "pending") {
            controlsLocked = true;
            setApplyStatus("warning", "Modification en attente");
        } else if (result.state === "applying") {
            controlsLocked = true;
            setApplyStatus(
                "warning",
                hasJackChanges(
                    candidateValues(),
                    result.active_settings
                )
                    ? "Redémarrage audio en cours"
                    : "Application en cours"
            );
        } else if (result.state === "error") {
            controlsLocked = false;
            const error = result.error || "Erreur inconnue";
            const restored = error.toLocaleLowerCase().includes("restaur");
            if (result.active_settings === null) {
                setApplyStatus(
                    "error",
                    `Échec de l'application. État audio non confirmé : ${error}`
                );
            } else {
                setApplyStatus(
                    "error",
                    `Échec de l'application${
                        restored ? " · Ancienne configuration restaurée" : ""
                    } : ${error}`
                );
            }
            softwareMonitor.checked = confirmedSoftwareMonitor;
            updateControlAvailability();

            const unsupportedRate =
                error.includes("n’est pas commune") ||
                error.includes("n'est pas commune");
            if (
                unsupportedRate &&
                Array.isArray(result.available_sample_rates) &&
                result.available_sample_rates.length > 0 &&
                requestedCard === audioCard.value &&
                !result.available_sample_rates.includes(
                    Number(requested.sample_rate)
                )
            ) {
                applyRateOptions(
                    result.available_sample_rates,
                    result.available_sample_rates[0]
                );
                setApplyStatus(
                    "warning",
                    "Fréquence non supportée; nouvelle fréquence vérifiée sélectionnée."
                );
                scheduleApply(250);
            }
        } else if (result.state === "complete") {
            controlsLocked = false;
            softwareMonitor.checked = confirmedSoftwareMonitor;
            setApplyStatus("success", "Paramètres appliqués");
            updateControlAvailability();
        } else {
            controlsLocked = false;
            setApplyStatus("success", "Paramètres appliqués");
        }
        updateControlAvailability();
    }

    function updateInputSources() {
        const previousValue = inputSource.value;
        const options = captureSourcesByCard[audioCard.value] || [];
        inputSource.replaceChildren();
        if (options.length === 0) {
            const option = document.createElement("option");
            option.value = "";
            option.textContent = "Aucun sélecteur de source détecté";
            inputSource.append(option);
            return;
        }
        for (const source of options) {
            const option = document.createElement("option");
            option.value = source.value;
            option.textContent = source.label;
            inputSource.append(option);
        }
        inputSource.value = options.some(source => source.value === previousValue)
            ? previousValue
            : (options.find(source => source.selected) || options[0]).value;
        updateControlAvailability();
    }

    function currentKey() {
        return audioCard.value;
    }

    function updateTheoreticalLatency() {
        if (!audioCard.value || !verifiedKey || verifiedKey !== currentKey()) {
            latency.textContent = "—";
            return;
        }
        const rate = Number(sampleRate.value);
        const frames = Number(bufferSize.value);
        const periodCount = Number(periods.value);
        if (!rate || !frames || !periodCount) {
            latency.textContent = "—";
            return;
        }
        const milliseconds = (frames * periodCount * 1000) / rate;
        const formatted = new Intl.NumberFormat("fr-FR", {
            minimumFractionDigits: 2,
            maximumFractionDigits: 2
        }).format(milliseconds);
        latency.textContent = formatted;
    }

    async function detectSampleRates() {
        if (controlsLocked) return;
        const key = currentKey();
        rateRequestId += 1;
        const currentRequest = rateRequestId;
        const applyAfterDetection = differsFromActive(candidateValues());
        let detectionSucceeded = false;
        window.clearTimeout(applyTimer);
        applyTimer = 0;
        updateTheoreticalLatency();

        const selectedCard = audioCardsById[audioCard.value];
        if (!selectedCard) {
            sampleRate.disabled = true;
            rateStatus.className = "warning";
            rateStatus.textContent =
                "Sélectionnez une carte audio compatible pour détecter ses fréquences.";
            updateTheoreticalLatency();
            return;
        }

        controlsLocked = true;
        updateControlAvailability();
        rateStatus.className = "warning";
        rateStatus.textContent =
            "Détection ALSA stéréo en cours; JACK peut être brièvement arrêté puis relancé.";

        try {
            const body = new URLSearchParams({
                csrf_token: csrfToken,
                capture_device: selectedCard.capture_device,
                playback_device: selectedCard.playback_device,
                input_channels: "2",
                output_channels: "2"
            });
            const response = await fetch("/sample-rates", {
                method: "POST",
                headers: {"Content-Type": "application/x-www-form-urlencoded"},
                body
            });
            const result = await response.json();
            if (currentRequest !== rateRequestId) return;
            if (!response.ok) throw new Error(result.error || "La détection ALSA a échoué.");

            if (!applyRateOptions(result.rates, unverifiedSampleRate || sampleRate.value)) {
                sampleRate.replaceChildren();
                const option = document.createElement("option");
                option.value = "";
                option.textContent = "Aucune fréquence commune";
                sampleRate.append(option);
                rateStatus.className = "error";
                rateStatus.textContent =
                    `Aucune fréquence commune. Entrée: ${result.capture_rates.join(", ")} Hz. ` +
                    `Sortie: ${result.playback_rates.join(", ")} Hz.`;
                updateTheoreticalLatency();
                return;
            }
            rateStatus.className = "success";
            rateStatus.textContent = `Fréquences stéréo détectées: ${result.rates
                .map(rate => `${new Intl.NumberFormat("fr-FR").format(rate)} Hz`)
                .join(", ")}.`;
            updateTheoreticalLatency();
            detectionSucceeded = true;
        } catch (error) {
            if (currentRequest !== rateRequestId) return;
            rateStatus.className = "error";
            rateStatus.textContent = error.message;
        } finally {
            if (currentRequest === rateRequestId) {
                controlsLocked = false;
                if (detectionSucceeded && applyAfterDetection) {
                    scheduleApply();
                }
                updateControlAvailability();
                updateTheoreticalLatency();
            }
        }
    }

    function scheduleApply(delay = 1000) {
        window.clearTimeout(applyTimer);
        const candidate = candidateValues();
        if (!candidate.audio_card) {
            setApplyStatus("warning", "Sélectionnez une carte son.");
            return;
        }
        if (!differsFromActive(candidate)) {
            setApplyStatus("success", "Paramètres appliqués");
            return;
        }
        setApplyStatus("warning", "Modification en attente");
        applyTimer = window.setTimeout(() => {
            applyTimer = 0;
            sendSettings(candidateValues());
        }, delay);
    }

    async function watchOperation(targetOperationId) {
        operationGeneration += 1;
        const generation = operationGeneration;
        window.clearTimeout(operationPollTimer);
        const poll = async () => {
            if (generation !== operationGeneration) return;
            try {
                const response = await fetch("/audio/settings/status", {
                    cache: "no-store"
                });
                const result = await response.json();
                if (!response.ok) throw new Error(result.error || "État audio indisponible.");
                if (result.operation_id !== targetOperationId) {
                    targetOperationId = result.operation_id;
                }
                updateOperationStatus(result);
                if (result.state === "pending" || result.state === "applying") {
                    operationPollTimer = window.setTimeout(poll, 250);
                }
            } catch (error) {
                if (generation === operationGeneration) {
                    setApplyStatus("error", error.message);
                    operationPollTimer = window.setTimeout(poll, 1000);
                }
            }
        };
        await poll();
    }

    async function sendSettings(candidate) {
        if (controlsLocked) return;
        if (!candidate.audio_card) {
            setApplyStatus("warning", "Sélectionnez une carte son.");
            return;
        }
        const body = new URLSearchParams({
            csrf_token: csrfToken,
            audio_card: candidate.audio_card,
            input_source: candidate.input_source,
            sample_rate: candidate.sample_rate,
            buffer_size: candidate.buffer_size,
            periods: candidate.periods
        });
        if (candidate.software_monitor) body.set("software_monitor", "on");
        controlsLocked = true;
        setApplyStatus("warning", "Modification en attente");
        updateControlAvailability();
        try {
            const response = await fetch("/audio/settings", {
                method: "POST",
                headers: {"Content-Type": "application/x-www-form-urlencoded"},
                body
            });
            const result = await response.json();
            if (!response.ok) {
                throw new Error(result.error || "Application des paramètres impossible.");
            }
            await watchOperation(result.operation_id);
        } catch (error) {
            controlsLocked = false;
            try {
                const response = await fetch("/audio/settings/status", {
                    cache: "no-store"
                });
                const result = await response.json();
                if (!response.ok) {
                    throw new Error(result.error || "État audio indisponible.");
                }
                if (result.active_settings !== undefined) {
                    activeSettings = result.active_settings;
                    if (activeSettings) {
                        confirmedSoftwareMonitor = Boolean(
                            activeSettings.software_monitor
                        );
                    }
                    describeActiveSettings(activeSettings);
                }
                if (result.state === "error") {
                    updateOperationStatus(result);
                } else {
                    setApplyStatus(
                        "error",
                        `Échec de l'application : ${error.message}`
                    );
                }
            } catch (statusError) {
                setApplyStatus(
                    "error",
                    `Échec de l'application : ${error.message}. ` +
                        `État audio indisponible : ${statusError.message}`
                );
            }
            updateControlAvailability();
        }
    }

    async function updateSoftwareMonitor() {
        const requested = softwareMonitor.checked;
        softwareMonitor.disabled = true;
        softwareMonitorStatus.className = "warning";
        softwareMonitorStatus.textContent = "Application du monitoring direct…";
        try {
            const body = new URLSearchParams({
                csrf_token: csrfToken,
                enabled: String(requested)
            });
            const response = await fetch("/software-monitor", {
                method: "POST",
                headers: {"Content-Type": "application/x-www-form-urlencoded"},
                body
            });
            const result = await response.json();
            if (!response.ok) {
                throw new Error(
                    result.error || "Modification du monitoring direct impossible."
                );
            }
            if (result.enabled !== requested) {
                throw new Error("Le serveur n’a pas confirmé l’état demandé.");
            }
            confirmedSoftwareMonitor = result.enabled;
            if (activeSettings) {
                activeSettings.software_monitor = result.enabled;
                describeActiveSettings(activeSettings);
            }
            softwareMonitorStatus.className = "success";
            softwareMonitorStatus.textContent = requested
                ? "Monitoring direct activé sans redémarrage."
                : "Monitoring direct désactivé sans redémarrage.";
        } catch (error) {
            softwareMonitor.checked = confirmedSoftwareMonitor;
            softwareMonitorStatus.className = "error";
            softwareMonitorStatus.textContent = error.message;
        } finally {
            updateControlAvailability();
        }
    }

    audioCard.addEventListener("change", () => {
        unverifiedSampleRate = sampleRate.value ||
            (activeSettings ? String(activeSettings.sample_rate) : "");
        verifiedKey = "";
        updateInputSources();
        sampleRate.replaceChildren();
        if (unverifiedSampleRate) {
            const option = document.createElement("option");
            option.value = unverifiedSampleRate;
            option.textContent = `${
                new Intl.NumberFormat("fr-FR").format(Number(unverifiedSampleRate))
            } Hz · à vérifier`;
            sampleRate.append(option);
        }
        rateStatus.className = "warning";
        rateStatus.textContent =
            "La fréquence sera vérifiée avec la nouvelle carte avant son application.";
        updateTheoreticalLatency();
        scheduleApply();
    });
    sampleRate.addEventListener("change", () => {
        unverifiedSampleRate = null;
        updateTheoreticalLatency();
        scheduleApply();
    });
    bufferSize.addEventListener("change", () => {
        updateTheoreticalLatency();
        scheduleApply();
    });
    periods.addEventListener("change", () => {
        updateTheoreticalLatency();
        scheduleApply();
    });
    inputSource.addEventListener("change", () => {
        const candidate = candidateValues();
        if (hasJackChanges(candidate)) {
            scheduleApply();
        } else {
            window.clearTimeout(applyTimer);
            sendSettings(candidate);
        }
    });
    softwareMonitor.addEventListener("change", updateSoftwareMonitor);
    form.addEventListener("submit", event => event.preventDefault());
    detectButton.addEventListener("click", detectSampleRates);

    updateInputSources();
    describeActiveSettings(activeSettings);
    if (verifiedOnLoad === true && audioCard.value && sampleRate.options.length > 0) {
        verifiedKey = currentKey();
        rateStatus.className = "success";
        rateStatus.textContent =
            "Fréquences vérifiées disponibles; aucun nouveau sondage requis.";
    } else if (!audioCard.value) {
        rateStatus.className = "warning";
        rateStatus.textContent =
            "Sélectionnez une carte audio compatible pour détecter ses fréquences.";
    } else {
        rateStatus.className = "warning";
        rateStatus.textContent =
            "La fréquence active est conservée; détectez les autres fréquences disponibles.";
    }
    updateControlAvailability();
    updateTheoreticalLatency();

    fetch("/audio/settings/status", {cache: "no-store"})
        .then(response => response.json().then(result => ({response, result})))
        .then(({response, result}) => {
            if (!response.ok) throw new Error(result.error || "État audio indisponible.");
            updateOperationStatus(result);
            if (result.state === "pending" || result.state === "applying") {
                watchOperation(result.operation_id);
            }
        })
        .catch(error => setApplyStatus("error", error.message));
})();
</script>"""
    audio_cards_json = json.dumps(audio_cards_by_id).replace("<", "\\u003c")
    source_json = json.dumps(capture_sources_by_card).replace("<", "\\u003c")
    return script.replace("__CSRF_TOKEN__", json.dumps(csrf_token)).replace(
        "__AUDIO_CARDS__", audio_cards_json
    ).replace(
        "__CAPTURE_SOURCES__", source_json
    ).replace(
        "__VERIFIED_ON_LOAD__", json.dumps(verified_on_load)
    ).replace(
        "__INITIAL_SETTINGS__",
        json.dumps(initial_settings).replace("<", "\\u003c")
    ).replace(
        "<script>", f'<script nonce="{html.escape(csrf_token, quote=True)}">'
    )


def friendly_capture_source_label(source: str) -> str:
    labels = {
        "Microphone": "Microphone (Mic In)",
        "Line": "Entrée ligne (Line In)",
        "Instrument": "Instrument (Guitar In)",
        "Inst & Mic": "Instrument + microphone",
    }
    return labels.get(source, source)


def transport_control_script(csrf_token: str) -> str:
    script = """<script>
(() => {
    const csrfToken = __CSRF_TOKEN__;
    const playButton = document.getElementById("transport-play");
    const stopButton = document.getElementById("transport-stop");
    const tapTempoButton = document.getElementById("transport-tap-tempo");
    const metronomeButton = document.getElementById("metronome-toggle");
    const metronomeSound = document.getElementById("metronome-sound");
    const metronomeStatus = document.getElementById("metronome-status");
    const metronomeVolume = document.getElementById("metronome-volume");
    const metronomeVolumeValue = document.getElementById("metronome-volume-value");
    const tempoInput = document.getElementById("transport-tempo");
    const meterInput = document.getElementById("transport-meter");
    const stateLabel = document.getElementById("transport-state");
    const barLabel = document.getElementById("transport-bar");
    const beatLabel = document.getElementById("transport-beat");
    const timeline = document.getElementById("transport-timeline");
    const message = document.getElementById("transport-message");
    let polling = false;
    let timer = 0;
    let metronomeEnabled = false;
    let metronomeAvailable = false;
    let volumeAvailable = false;
    let confirmedVolume = 100;
    let metronomeBusy = false;
    let volumeTimer = 0;
    let timelineCellCount = timeline.children.length || 8;
    let timelineAnchor = null;
    let animationFrame = null;
    let tapIntervals = [];
    let tapOutliers = [];
    let lastTapAt = null;
    let tapApplyTimer = 0;
    let tapSettingsPending = false;
    let tapFeedbackTimer = 0;
    const tapResetMilliseconds = 3000;
    const tapMinimumInterval = 60000 / Number(tempoInput.max);

    function renderMetronome(
        result,
        unavailableMessage = "Le service transport n'a pas publié l'état du métronome."
    ) {
        if (!result || !Array.isArray(result.sounds)) {
            metronomeAvailable = false;
            metronomeEnabled = false;
            metronomeButton.classList.remove("active");
            metronomeButton.setAttribute("aria-pressed", "false");
            metronomeButton.setAttribute("aria-label", "Activer le métronome");
            metronomeButton.disabled = true;
            metronomeSound.disabled = true;
            metronomeVolume.disabled = true;
            metronomeStatus.textContent = unavailableMessage;
            return;
        }
        const choices = result.sounds;
        metronomeAvailable = Boolean(result.available);
        volumeAvailable = Number.isInteger(result.volume) &&
            result.volume >= 0 && result.volume <= 100;
        if (volumeAvailable) {
            confirmedVolume = result.volume;
            if (
                document.activeElement !== metronomeVolume &&
                volumeTimer === 0 &&
                !metronomeBusy
            ) {
                metronomeVolume.value = String(confirmedVolume);
                metronomeVolumeValue.textContent = `${confirmedVolume}%`;
            }
        }
        if (document.activeElement !== metronomeSound) {
            metronomeSound.replaceChildren();
            for (const sound of choices) {
                const option = document.createElement("option");
                option.value = sound;
                option.textContent = sound.replace(/_/g, " ");
                metronomeSound.append(option);
            }
            if (choices.includes(result.sound)) metronomeSound.value = result.sound;
        }
        metronomeEnabled = Boolean(result.enabled);
        metronomeButton.classList.toggle("active", metronomeEnabled);
        metronomeButton.setAttribute("aria-pressed", String(metronomeEnabled));
        metronomeButton.setAttribute(
            "aria-label",
            metronomeEnabled ? "Désactiver le métronome" : "Activer le métronome"
        );
        metronomeButton.disabled = !result.available || metronomeBusy;
        metronomeSound.disabled = !result.available || metronomeBusy;
        metronomeVolume.disabled =
            !result.available || !volumeAvailable || metronomeBusy;
        metronomeStatus.textContent = result.error ||
            (result.available
                ? `${metronomeEnabled ? "Activé" : "Désactivé"}${
                    volumeAvailable ? "" : " · volume indisponible"
                }`
                : "Indisponible");
    }

    function renderTimeline(count, progress, synchronized = true) {
        if (timeline.children.length !== count) {
            timeline.replaceChildren();
            for (let index = 0; index < count; index += 1) {
                const cell = document.createElement("span");
                cell.className = "timeline-cell";
                cell.setAttribute("aria-label", `Subdivision ${index + 1}`);
                timeline.append(cell);
            }
            timeline.style.setProperty("--subdivision-count", String(count));
        }
        timelineCellCount = count;
        if (!synchronized) {
            Array.from(timeline.children).forEach(cell => {
                cell.classList.remove("done", "current");
                cell.style.removeProperty("--cell-fill");
            });
            return;
        }

        const boundedProgress = Math.max(0, Math.min(0.999999999, progress));
        const position = boundedProgress * count;
        const current = Math.min(count - 1, Math.floor(position));
        const currentFill = `${(position - current) * 100}%`;
        Array.from(timeline.children).forEach((cell, index) => {
            cell.classList.toggle("done", index < current);
            cell.classList.toggle("current", index === current);
            if (index === current) {
                cell.style.setProperty("--cell-fill", currentFill);
            } else {
                cell.style.removeProperty("--cell-fill");
            }
        });
    }

    function stopTimelineAnimation() {
        if (animationFrame !== null) {
            window.cancelAnimationFrame(animationFrame);
            animationFrame = null;
        }
    }

    function scheduleTimelineFrame() {
        if (
            animationFrame === null &&
            !document.hidden &&
            timelineAnchor?.state === "rolling"
        ) {
            animationFrame = window.requestAnimationFrame(renderTimelineFrame);
        }
    }

    function interpolatedTimelinePosition(anchor, now) {
        const elapsed = Math.max(0, now - anchor.receivedAt) / 1000;
        const beatsElapsed = anchor.state === "rolling"
            ? elapsed * anchor.tempo / 60
            : 0;
        const totalProgress = anchor.progress + beatsElapsed / anchor.beatsPerBar;
        const barsElapsed = Math.floor(totalProgress);
        return {
            bar: anchor.bar + barsElapsed,
            beat: Math.min(
                anchor.beatsPerBar,
                Math.floor((totalProgress - barsElapsed) * anchor.beatsPerBar) + 1
            ),
            progress: totalProgress - barsElapsed
        };
    }

    function renderTimelineFrame(now) {
        animationFrame = null;
        const anchor = timelineAnchor;
        if (
            !anchor ||
            document.hidden ||
            anchor.state !== "rolling"
        ) {
            return;
        }

        const position = interpolatedTimelinePosition(anchor, now);
        barLabel.textContent = String(position.bar).padStart(3, "0");
        beatLabel.textContent = String(position.beat).padStart(2, "0");
        renderTimeline(anchor.subdivisions, position.progress);
        scheduleTimelineFrame();
    }

    function synchronizeTimeline(result, count, progress) {
        stopTimelineAnimation();
        timelineAnchor = {
            bar: Number(result.bar),
            progress,
            tempo: Number(result.tempo),
            beatsPerBar: Number(result.beats_per_bar),
            subdivisions: count,
            state: result.state,
            receivedAt: performance.now()
        };
        barLabel.textContent = String(timelineAnchor.bar).padStart(3, "0");
        beatLabel.textContent = String(result.beat).padStart(2, "0");
        renderTimeline(count, progress);
        window.looperPiTransportBbt = {
            tempo: Number(result.beats_per_minute),
            beatsPerBar: Number(result.beats_per_bar),
            beatType: Number(result.beat_type),
            state: result.state,
            available: true,
            receivedAt: performance.now()
        };
        scheduleTimelineFrame();
    }

    async function updateStatus() {
        if (polling || document.hidden) return;
        polling = true;
        let nextDelay = 1000;
        try {
            const response = await fetch("/transport/status", {cache: "no-store"});
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || "Transport JACK indisponible.");
            renderMetronome(result.metronome);
            const count = Number(result.subdivisions);
            const progress = Number(result.progress);
            const bar = Number(result.bar);
            const beat = Number(result.beat);
            const tempo = Number(result.tempo);
            const beatsPerBar = Number(result.beats_per_bar);
            if (
                !Number.isInteger(count) ||
                count < 2 ||
                !Number.isInteger(bar) ||
                bar < 1 ||
                !Number.isInteger(beat) ||
                beat < 1 ||
                beat > beatsPerBar ||
                !Number.isFinite(progress) ||
                progress < 0 ||
                progress >= 1 ||
                !Number.isFinite(tempo) ||
                tempo <= 0 ||
                !Number.isInteger(beatsPerBar) ||
                beatsPerBar < 1
            ) {
                throw new Error("Position BBT JACK invalide.");
            }
            const stateLabels = {
                rolling: "En lecture",
                starting: "Démarrage…",
                "network-starting": "Synchronisation réseau…",
                stopped: "Arrêté"
            };
            stateLabel.textContent = stateLabels[result.state] || "État inconnu";
            stateLabel.classList.toggle("is-running", result.state === "rolling");
            stateLabel.classList.toggle("is-stopped", result.state === "stopped");
            playButton.classList.toggle("is-active", result.state === "rolling");
            stopButton.classList.toggle("is-active", result.state === "stopped");
            synchronizeTimeline(result, count, progress);
            if (
                document.activeElement !== tempoInput &&
                tapApplyTimer === 0 &&
                !tapSettingsPending
            ) {
                tempoInput.value = String(result.pending?.tempo ?? result.tempo);
            }
            if (document.activeElement !== meterInput) {
                meterInput.value = result.pending?.meter ?? result.meter;
            }
            if (result.pending) {
                if (message.dataset.owner !== "looper") {
                    message.dataset.owner = "transport";
                    message.className = "warning";
                    message.textContent =
                        `Changement prévu au début de la mesure ${result.pending.target_bar}.`;
                }
            } else if (
                message.dataset.owner === "transport" &&
                message.className !== "error"
            ) {
                message.className = "";
                message.textContent = "";
                delete message.dataset.owner;
            }
            nextDelay = result.running ? 100 : 1000;
        } catch (error) {
            const errorText = String(error.message || error);
            window.looperPiTransportBbt = {
                ...(window.looperPiTransportBbt || {}),
                available: false,
                receivedAt: performance.now()
            };
            stopTimelineAnimation();
            timelineAnchor = null;
            renderMetronome(null, errorText);

            const isTransient =
                errorText.startsWith("Connexion JACK impossible") ||
                errorText.startsWith("Service transport JACK indisponible") ||
                errorText.startsWith("JACK n'a pas encore publié les champs BBT requis");

            if (isTransient) {
                stateLabel.textContent = "Connexion…";
                if (message.dataset.owner !== "looper") {
                    message.dataset.owner = "transport";
                    message.className = "warning";
                    message.textContent = "Connexion au moteur audio en cours. Nouvelle tentative automatique…";
                }
            } else {
                stateLabel.textContent = "Indisponible";
                if (message.dataset.owner !== "looper") {
                    message.dataset.owner = "transport";
                    message.className = "error";
                    message.textContent = errorText;
                }
            }

            barLabel.textContent = "—";
            beatLabel.textContent = "—";
            stateLabel.classList.remove("is-running", "is-stopped");
            playButton.classList.remove("is-active");
            stopButton.classList.remove("is-active");
            renderTimeline(timelineCellCount, 0, false);
        } finally {
            polling = false;
            window.clearTimeout(timer);
            timer = window.setTimeout(updateStatus, nextDelay);
        }
    }

    async function sendCommand(path, values = {}) {
        playButton.disabled = true;
        stopButton.disabled = true;
        message.dataset.owner = "transport";
        message.className = "warning";
        message.textContent = "Commande transport en cours…";
        try {
            const body = new URLSearchParams({csrf_token: csrfToken, ...values});
            const response = await fetch(path, {
                method: "POST",
                headers: {"Content-Type": "application/x-www-form-urlencoded"},
                body
            });
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || "Commande transport impossible.");
            message.dataset.owner = "transport";
            message.className = "success";
            message.textContent = result.message || "Commande appliquée.";
            await updateStatus();
        } catch (error) {
            message.dataset.owner = "transport";
            message.className = "error";
            message.textContent = error.message;
        } finally {
            playButton.disabled = false;
            stopButton.disabled = false;
        }
    }

    playButton.addEventListener("click", () => sendCommand("/transport/play"));
    stopButton.addEventListener("click", () => sendCommand("/transport/stop"));
    async function sendMetronome(enabled, sound, volume) {
        window.clearTimeout(volumeTimer);
        volumeTimer = 0;
        metronomeBusy = true;
        metronomeButton.disabled = true;
        metronomeSound.disabled = true;
        metronomeVolume.disabled = true;
        try {
            const body = new URLSearchParams({
                csrf_token: csrfToken,
                enabled: String(enabled),
                sound,
                volume: String(volume)
            });
            const response = await fetch("/transport/metronome", {
                method: "POST",
                headers: {"Content-Type": "application/x-www-form-urlencoded"},
                body
            });
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || "Commande métronome impossible.");
            renderMetronome(result.metronome);
        } catch (error) {
            metronomeVolume.value = String(confirmedVolume);
            metronomeVolumeValue.textContent = `${confirmedVolume}%`;
            metronomeStatus.textContent = error.message;
        } finally {
            metronomeBusy = false;
            metronomeButton.disabled = !metronomeAvailable;
            metronomeSound.disabled = !metronomeAvailable;
            metronomeVolume.disabled = !metronomeAvailable || !volumeAvailable;
            updateStatus();
        }
    }
    function updateVolumeLabel() {
        metronomeVolumeValue.textContent = `${metronomeVolume.value}%`;
    }
    function scheduleVolumeUpdate() {
        window.clearTimeout(volumeTimer);
        volumeTimer = 0;
        const send = () => sendMetronome(
            metronomeEnabled,
            metronomeSound.value,
            Number(metronomeVolume.value)
        );
        if (Number(metronomeVolume.value) === confirmedVolume) return;
        volumeTimer = window.setTimeout(() => {
            volumeTimer = 0;
            send();
        }, 300);
    }
    metronomeButton.addEventListener("click", () => {
        sendMetronome(
            !metronomeEnabled,
            metronomeSound.value,
            Number(metronomeVolume.value)
        );
    });
    metronomeSound.addEventListener("change", () => {
        sendMetronome(
            metronomeEnabled,
            metronomeSound.value,
            Number(metronomeVolume.value)
        );
    });
    metronomeVolume.addEventListener("input", () => {
        updateVolumeLabel();
        scheduleVolumeUpdate();
    });
    metronomeVolume.addEventListener("change", () => {
        scheduleVolumeUpdate();
    });
    async function updateSettings() {
        await sendCommand("/transport/settings", {
            tempo: tempoInput.value,
            meter: meterInput.value
        });
    }
    function medianInterval(intervals) {
        const ordered = intervals.slice().sort((left, right) => left - right);
        const middle = Math.floor(ordered.length / 2);
        return ordered.length % 2 === 0
            ? (ordered[middle - 1] + ordered[middle]) / 2
            : ordered[middle];
    }
    function resetTapTempo() {
        tapIntervals = [];
        tapOutliers = [];
        lastTapAt = null;
    }
    function acceptTapInterval(interval) {
        if (interval < tapMinimumInterval) {
            tapOutliers = [];
            return false;
        }
        if (tapIntervals.length >= 2) {
            const baseline = medianInterval(tapIntervals);
            const isOutlier = interval < baseline * 0.65 || interval > baseline * 1.5;
            if (isOutlier) {
                const previousOutlier = tapOutliers[tapOutliers.length - 1];
                if (
                    previousOutlier !== undefined &&
                    Math.abs(interval - previousOutlier) <= previousOutlier * 0.2
                ) {
                    tapOutliers.push(interval);
                    if (tapOutliers.length >= 2) {
                        tapIntervals = tapOutliers.slice(-5);
                        tapOutliers = [];
                        return true;
                    }
                } else {
                    tapOutliers = [interval];
                }
                return false;
            }
        }
        tapOutliers = [];
        tapIntervals.push(interval);
        if (tapIntervals.length > 5) tapIntervals.shift();
        return true;
    }
    function scheduleTapTempoUpdate(interval) {
        window.clearTimeout(tapApplyTimer);
        const delay = Math.min(
            tapResetMilliseconds - 250,
            Math.max(650, interval * 1.25)
        );
        tapApplyTimer = window.setTimeout(() => {
            tapApplyTimer = 0;
            tapSettingsPending = true;
            updateSettings().finally(() => {
                tapSettingsPending = false;
            });
        }, delay);
    }
    tapTempoButton.addEventListener("click", () => {
        tapTempoButton.classList.remove("tap-feedback");
        void tapTempoButton.offsetWidth;
        tapTempoButton.classList.add("tap-feedback");
        window.clearTimeout(tapFeedbackTimer);
        tapFeedbackTimer = window.setTimeout(
            () => tapTempoButton.classList.remove("tap-feedback"),
            180
        );

        const now = performance.now();
        if (lastTapAt === null || now - lastTapAt > tapResetMilliseconds) {
            resetTapTempo();
            lastTapAt = now;
            return;
        }
        const interval = now - lastTapAt;
        lastTapAt = now;
        if (!acceptTapInterval(interval) || tapIntervals.length < 2) return;

        const measuredTempo = Math.round((60000 / medianInterval(tapIntervals)) * 10) / 10;
        const tempo = Math.max(
            Number(tempoInput.min),
            Math.min(Number(tempoInput.max), measuredTempo)
        );
        tempoInput.value = tempo.toFixed(1);
        scheduleTapTempoUpdate(medianInterval(tapIntervals));
    });
    tempoInput.addEventListener("change", () => {
        window.clearTimeout(tapApplyTimer);
        tapApplyTimer = 0;
        resetTapTempo();
        updateSettings();
    });
    meterInput.addEventListener("change", updateSettings);
    document.addEventListener("visibilitychange", () => {
        if (document.hidden) {
            stopTimelineAnimation();
        } else {
            updateStatus();
        }
    });
    updateStatus();
})();
</script>"""
    return script.replace("__CSRF_TOKEN__", json.dumps(csrf_token)).replace(
        "<script>", f'<script nonce="{html.escape(csrf_token, quote=True)}">'
    )


def looper_control_script(csrf_token: str) -> str:
    script = """<script>
(() => {
    const csrfToken = __CSRF_TOKEN__;
    const message = document.getElementById("transport-message");
    const modeButton = document.getElementById("single-multi");
    const syncButton = document.getElementById("transport-sync");
    const rows = Array.from(document.querySelectorAll("[data-loop-index]"));
    const gestures = new WeakMap();
    const mixEditing = new WeakSet();
    const mixPending = new WeakSet();
    const busyTracks = new Set();
    const longPressMilliseconds = 650;
    const statusIntervalMilliseconds = 400;
    const vuFloorDb = -60;
    let polling = false;
    let timer = 0;
    let available = false;
    let modeBusy = false;
    let syncBusy = false;
    let suppressNextClick = false;
    let vuAnimationFrame = 0;
    let previousVuFrame = 0;
    let trackCounterAnimationFrame = 0;
    const trackCounters = new WeakMap();
    let trackCounterTransportState = null;

    const stateLabels = {
        "-1": "État inconnu",
        "0": "Vide",
        "1": "Attente de démarrage",
        "2": "Enregistrement",
        "3": "Arrêt quantifié en attente",
        "4": "Lecture",
        "5": "Overdub",
        "6": "Multiplication",
        "7": "Insertion",
        "8": "Remplacement",
        "9": "Délai",
        "10": "Muette",
        "11": "Scratch",
        "12": "One-shot",
        "13": "Substitution",
        "14": "Pause",
        "20": "Vide"
    };

    function setMessage(text, className, owner = "looper") {
        message.dataset.owner = owner;
        message.className = className;
        message.textContent = text;
    }

    function clearOwnedMessage() {
        if (
            message.dataset.owner === "looper-status" &&
            message.className === "error"
        ) {
            message.className = "";
            message.textContent = "";
            delete message.dataset.owner;
        }
    }

    function loopStateLabel(track) {
        if (track.transition_pending) {
            if (track.state === 1) return "REC en attente";
            if (track.state === 3) return "Fin en attente";
            const target = stateLabels[String(track.next_state)] ||
                track.next_state_name || "transition";
            return `${target} en attente`;
        }
        if (track.state === 20 && Number(track.loop_len) <= 0) return "Vide";
        return stateLabels[String(track.state)] || track.state_name || "État inconnu";
    }

    function animateVuMeters(timestamp) {
        const elapsed = previousVuFrame
            ? Math.min(0.1, Math.max(0, (timestamp - previousVuFrame) / 1000))
            : 0;
        previousVuFrame = timestamp;
        let animating = false;
        rows.forEach(row => {
            const meter = row.querySelector("[data-vu-meter]");
            const fill = meter.querySelector("[data-vu-fill]");
            const current = Number(meter.dataset.currentLevel) || 0;
            const target = Number(meter.dataset.targetLevel) || 0;
            const timeConstant = target > current ? 0.045 : 0.24;
            const next = target + (current - target) *
                Math.exp(-elapsed / timeConstant);
            meter.dataset.currentLevel = String(next);
            fill.style.transform = `scaleY(${next})`;
            if (Math.abs(target - next) > 0.002) animating = true;
        });
        if (animating) {
            vuAnimationFrame = window.requestAnimationFrame(animateVuMeters);
        } else {
            vuAnimationFrame = 0;
            previousVuFrame = 0;
        }
    }

    function setVuTarget(meter, level, snap = false) {
        meter.dataset.targetLevel = String(level);
        if (snap) {
            meter.dataset.currentLevel = String(level);
            meter.querySelector("[data-vu-fill]").style.transform =
                `scaleY(${level})`;
        } else if (!vuAnimationFrame) {
            vuAnimationFrame = window.requestAnimationFrame(animateVuMeters);
        }
    }

    function renderVuMeter(row, track, meterError = "") {
        const meter = row.querySelector("[data-vu-meter]");
        const value = meter.querySelector("[data-vu-value]");
        const amplitude = track && track.out_peak_meter;
        const db = track && track.out_peak_meter_db;
        const hasMeasurement =
            typeof amplitude === "number" &&
            Number.isFinite(amplitude) &&
            amplitude >= 0 &&
            typeof db === "number" &&
            Number.isFinite(db);
        if (!hasMeasurement) {
            meter.classList.remove("track-vu--clipped");
            value.textContent = "N/D";
            const reason = meterError || "Aucune mesure reçue.";
            meter.setAttribute(
                "aria-label",
                `Niveau audio piste ${Number(row.dataset.loopIndex) + 1} indisponible : ${reason}`
            );
            meter.title = reason;
            setVuTarget(meter, 0, true);
            return;
        }

        const clipped = amplitude >= 1;
        const shownDb = `${db > 0 ? "+" : ""}${db.toFixed(1)} dB`;
        const boundedDb = Math.max(vuFloorDb, Math.min(0, db));
        const level = (boundedDb - vuFloorDb) / -vuFloorDb;
        meter.classList.toggle("track-vu--clipped", clipped);
        value.textContent = shownDb;
        const label = `Niveau audio piste ${Number(row.dataset.loopIndex) + 1} : ${shownDb}`;
        meter.setAttribute(
            "aria-label",
            clipped ? `${label}, saturation.` : label
        );
        meter.title = clipped ? `${shownDb} — saturation` : shownDb;
        setVuTarget(meter, level);
    }

    function clamp(value, minimum, maximum) {
        return Math.min(maximum, Math.max(minimum, value));
    }

    function setVolumeVisual(control, percent) {
        const value = clamp(Number(percent) || 0, 0, 100);
        control.dataset.value = String(value);
        control.style.setProperty(
            "--volume-position",
            `${100 - value}%`
        );
        control.setAttribute("aria-valuenow", value.toFixed(1));
        control.setAttribute(
            "aria-valuetext",
            `${value.toFixed(1).replace(".", ",")} pour cent`
        );
        control.closest(".track-volume")
            .querySelector("[data-volume-value]")
            .textContent = `${value.toFixed(1).replace(".", ",")} %`;
    }

    function setPanVisual(control, position) {
        const value = clamp(Number(position) || 0, 0, 1);
        control.dataset.value = String(value);
        control.style.setProperty(
            "--pan-angle",
            `${(value - 0.5) * 270}deg`
        );
        const percent = Math.round(value * 100);
        const side = percent === 50
            ? "centre"
            : `${Math.abs(percent - 50) * 2} pour cent ${
                percent < 50 ? "gauche" : "droite"
            }`;
        control.setAttribute(
            "aria-label",
            `Panoramique piste ${Number(control.closest("[data-loop-index]").dataset.loopIndex) + 1} : ${side}`
        );
        control.setAttribute("aria-valuenow", (value * 100).toFixed(1));
        control.setAttribute("aria-valuetext", side);
        control.title = `PAN : ${side}`;
    }

    function renderMixControls(row, track) {
        const volume = row.querySelector("[data-track-volume]");
        const pan = row.querySelector("[data-track-pan]");
        volume.setAttribute("aria-disabled", "false");
        volume.tabIndex = 0;
        volume.setAttribute(
            "aria-label",
            `Volume piste ${track.index + 1}`
        );
        pan.disabled = false;
        pan.setAttribute("aria-disabled", "false");
        if (!mixEditing.has(volume) && !mixPending.has(volume)) {
            setVolumeVisual(volume, track.volume_percent);
        }
        if (!mixEditing.has(pan) && !mixPending.has(pan)) {
            setPanVisual(pan, track.pan_position);
        }
    }

    function secondsPerBar(bbt) {
        const tempo = Number(bbt?.tempo);
        const beatsPerBar = Number(bbt?.beatsPerBar);
        const beatType = Number(bbt?.beatType);
        if (
            !Number.isFinite(tempo) || tempo <= 0 ||
            !Number.isFinite(beatsPerBar) || beatsPerBar <= 0 ||
            !Number.isFinite(beatType) || beatType <= 0
        ) return null;
        return beatsPerBar * 60 / tempo;
    }

    function musicalLoopValue(length, position, bbt) {
        const barSeconds = secondsPerBar(bbt);
        if (
            !bbt?.available ||
            !Number.isFinite(length) || length <= 0 ||
            !Number.isFinite(position) ||
            barSeconds === null || barSeconds <= 0
        ) return null;
        const totalBars = length / barSeconds;
        const roundedBars = Math.round(totalBars);
        if (
            roundedBars < 1 ||
            Math.abs(totalBars - roundedBars) > 0.01
        ) return null;
        const wrappedPosition = ((Math.max(0, position) % length) + length) % length;
        const barIndex = Math.floor(wrappedPosition / barSeconds);
        const positionInBar = wrappedPosition - barIndex * barSeconds;
        const beat = Math.min(
            bbt.beatsPerBar,
            Math.floor(positionInBar / (barSeconds / bbt.beatsPerBar)) + 1
        );
        return `${barIndex + 1}.${beat}/${roundedBars} BAR`;
    }
    window.looperPiMusicalLoopValue = musicalLoopValue;

    function loopCounterPosition(anchor, now) {
        if (!anchor || !anchor.length) return 0;
        const transport = window.looperPiTransportBbt;
        const moving = anchor.advancing &&
            transport?.available === true &&
            transport.state === "rolling";
        const elapsed = moving
            ? Math.max(0, now - anchor.receivedAt) / 1000
            : 0;
        const position = anchor.position + elapsed;
        return position % anchor.length;
    }
    window.looperPiLoopCounterPosition = loopCounterPosition;

    function renderTrackCounter(row, now = performance.now()) {
        const anchor = trackCounters.get(row);
        const output = row.querySelector(".track-length");
        if (!anchor) return;
        if (anchor.syncState !== "on") {
            output.textContent = anchor.syncState === "off" && anchor.length > 0
                ? `${anchor.length.toFixed(1)} s`
                : "—";
            output.setAttribute(
                "aria-label",
                output.textContent === "—"
                    ? "Position de boucle indisponible"
                    : `Longueur de boucle ${anchor.length.toFixed(1)} secondes`
            );
            return;
        }
        const value = musicalLoopValue(
            anchor.length,
            loopCounterPosition(anchor, now),
            window.looperPiTransportBbt
        );
        output.textContent = value || "—";
        output.setAttribute(
            "aria-label",
            value
                ? `Position musicale : ${value}`
                : "Position musicale indisponible"
        );
    }

    function animateTrackCounters(now) {
        const transportState = window.looperPiTransportBbt?.available
            ? window.looperPiTransportBbt.state
            : "unavailable";
        if (transportState !== trackCounterTransportState) {
            if (transportState === "rolling") {
                rows.forEach(row => {
                    const anchor = trackCounters.get(row);
                    if (anchor) anchor.receivedAt = now;
                });
            }
            trackCounterTransportState = transportState;
        }
        let animating = false;
        rows.forEach(row => {
            renderTrackCounter(row, now);
            const anchor = trackCounters.get(row);
            if (
                anchor?.syncState === "on" &&
                anchor.advancing &&
                window.looperPiTransportBbt?.available === true &&
                window.looperPiTransportBbt.state === "rolling"
            ) {
                animating = true;
            }
        });
        if (animating) {
            trackCounterAnimationFrame =
                window.requestAnimationFrame(animateTrackCounters);
        } else {
            trackCounterAnimationFrame = 0;
        }
    }

    function updateTrackCounter(row, track, syncState) {
        const length = Number(track.loop_len);
        const position = Number(track.loop_pos);
        const hasLength = Number.isFinite(length) && length > 0;
        const advancing = (
            track.state === 4 ||
            track.state === 5 ||
            track.state === 10
        ) && !track.transition_pending;
        trackCounters.set(row, {
            syncState,
            length: hasLength ? length : 0,
            position: Number.isFinite(position) ? position : 0,
            advancing,
            receivedAt: performance.now()
        });
        renderTrackCounter(row);
        if (
            syncState === "on" &&
            advancing &&
            window.looperPiTransportBbt?.available === true &&
            window.looperPiTransportBbt.state === "rolling" &&
            !trackCounterAnimationFrame
        ) {
            trackCounterAnimationFrame =
                window.requestAnimationFrame(animateTrackCounters);
        }
    }

    function renderTrack(track, meterError = "", syncState = "unknown") {
        const row = rows.find(item => Number(item.dataset.loopIndex) === track.index);
        if (!row) return;
        renderVuMeter(row, track, meterError);
        const label = loopStateLabel(track);
        const isPending = Boolean(track.transition_pending);
        const length = Number(track.loop_len);
        const position = Number(track.loop_pos);
        const hasLength = Number.isFinite(length) && length > 0;
        const led = row.querySelector(".track-led");
        const primary = row.querySelector('[data-track-button="primary"]');
        const secondary = row.querySelector('[data-track-button="secondary"]');
        const lengthOutput = row.querySelector(".track-length");
        const timelineFill = row.querySelector(".track-timeline-fill");
        const visualState = isPending
            ? "pending"
            : track.state === 2
                ? "recording"
                : track.state === 5
                    ? "overdubbing"
                    : track.state === 4
                        ? "playing"
                        : track.state === 10 || (track.state === 20 && hasLength)
                            ? "muted"
                            : track.state === 14
                                ? "paused"
                                : track.state === 0 || (track.state === 20 && !hasLength)
                                    ? "empty"
                                    : "unknown";

        row.dataset.loopState = visualState;
        row.setAttribute("aria-label", `Piste ${track.index + 1} : ${label}`);
        led.className = `track-led track-led--${visualState}`;
        led.setAttribute("aria-label", `Piste ${track.index + 1} : ${label}`);
        led.title = label;
        lengthOutput.setAttribute(
            "aria-label",
            hasLength
                ? `Longueur de boucle ${length.toFixed(1)} secondes`
                : "Aucune longueur de boucle active"
        );
        updateTrackCounter(row, track, syncState);
        const progress = hasLength && Number.isFinite(position)
            ? Math.max(0, Math.min(1, position / length))
            : 0;
        timelineFill.style.width = `${progress * 100}%`;
        row.querySelector(".track-timeline-block").setAttribute(
            "aria-label",
            `Progression de piste ${track.index + 1} : ${label}`
        );
        renderMixControls(row, track);

        const unavailableLabel =
            "SooperLooper indisponible; commandes de piste désactivées.";
        const canAct = available && !busyTracks.has(track.index) && !isPending;
        primary.disabled = !canAct;
        secondary.disabled = !canAct;
        primary.querySelectorAll("[data-primary-icon]").forEach(icon => {
            icon.hidden = !canAct || icon.dataset.primaryIcon !== track.primary_action;
        });
        primary.querySelectorAll("[data-history-icon]").forEach(icon => {
            icon.hidden = !canAct || icon.dataset.historyIcon !== track.next_history;
        });
        secondary.querySelectorAll(".track-command-icon, .track-command-badge")
            .forEach(icon => {
                icon.hidden = !canAct;
            });
        const primaryActionLabels = {
            record: "REC",
            play: "PLAY",
            overdub: "OVERDUB",
            unmute: "UNMUTE"
        };
        const primaryAction = primaryActionLabels[track.primary_action] ||
            "aucune action courte disponible";
        const nextHistory = track.next_history === "redo" ? "REDO" : "UNDO";
        const commandUnavailable = isPending
            ? "transition en cours; commandes désactivées"
            : busyTracks.has(track.index)
                ? "commande en cours; commandes désactivées"
                : unavailableLabel;
        primary.setAttribute(
            "aria-label",
            canAct
                ? `Piste ${track.index + 1}. Appui court : ${primaryAction}; appui long : ${nextHistory}.`
                : `Piste ${track.index + 1}. ${commandUnavailable}.`
        );
        secondary.setAttribute(
            "aria-label",
            canAct
                ? `Piste ${track.index + 1}. Appui court : MUTE; appui long : CLEAR.`
                : `Piste ${track.index + 1}. ${commandUnavailable}.`
        );
        primary.title = canAct
            ? `Appui court : ${primaryAction}. Appui long : ${nextHistory}.`
            : commandUnavailable;
        secondary.title = canAct
            ? "Appui court : MUTE. Appui long : CLEAR."
            : commandUnavailable;
    }

    function renderSyncControl(result) {
        const state = result.sync_state;
        syncButton.dataset.syncState = state;
        if (state === "unknown") {
            syncButton.classList.add("is-unknown");
            syncButton.classList.remove("is-mixed");
            syncButton.removeAttribute("aria-pressed");
            syncButton.disabled = true;
            syncButton.setAttribute(
                "aria-label",
                "Synchronisation Looper indisponible; dernier état conservé"
            );
            syncButton.title = "Synchronisation Looper indisponible";
            return;
        }
        syncButton.classList.toggle(
            "is-active",
            state === "on"
        );
        syncButton.classList.toggle("is-mixed", state === "mixed");
        syncButton.classList.remove("is-unknown");
        if (state === "on" || state === "off") {
            syncButton.setAttribute("aria-pressed", String(state === "on"));
        } else {
            syncButton.removeAttribute("aria-pressed");
        }
        syncButton.disabled = !available || syncBusy;
        const label = state === "on"
            ? "Synchronisation globale activée; désactiver"
            : state === "off"
                ? "Synchronisation globale désactivée; activer"
                : "Synchronisation Looper incohérente entre les pistes; activer la synchronisation";
        syncButton.setAttribute("aria-label", label);
        syncButton.title = label;
    }

    function renderStatus(result) {
        if (
            !result ||
            result.available !== true ||
            !Array.isArray(result.tracks) ||
            result.tracks.length !== 4 ||
            ![true, false, null].includes(result.sync_enabled) ||
            !["on", "off", "mixed", "unknown"].includes(result.sync_state) ||
            !["single", "multi"].includes(result.mode)
        ) {
            throw new Error("État SooperLooper incomplet ou invalide.");
        }
        available = true;
        modeButton.disabled = modeBusy;
        modeButton.dataset.mode = result.mode;
        modeButton.classList.toggle("is-multi", result.mode === "multi");
        modeButton.setAttribute("aria-pressed", String(result.mode === "multi"));
        modeButton.setAttribute(
            "aria-label",
            result.mode === "single"
                ? "Mode SINGLE actif; activer MULTI"
                : "Mode MULTI actif; activer SINGLE"
        );
        renderSyncControl(result);
        modeButton.querySelectorAll(".single-multi-label > span:not(.single-multi-divider)")
            .forEach(label => {
                label.classList.toggle(
                    "is-current",
                    label.textContent.toLowerCase() === result.mode
                );
            });
        result.tracks.forEach(track => renderTrack(
            track,
            result.peak_meter_error || "",
            result.sync_state
        ));
        if (result.peak_meter_error) {
            setMessage(
                `VU-mètres indisponibles : ${result.peak_meter_error}`,
                "warning",
                "looper-meter"
            );
        } else if (message.dataset.owner === "looper-meter") {
            message.className = "";
            message.textContent = "";
            delete message.dataset.owner;
        }
        if (result.sync_persistence_error) {
            setMessage(
                result.sync_persistence_error,
                "warning",
                "looper-sync"
            );
        } else if (message.dataset.owner === "looper-sync") {
            message.className = "";
            message.textContent = "";
            delete message.dataset.owner;
        }
        clearOwnedMessage();
    }

    function renderUnavailable(errorText) {
        available = false;
        modeButton.disabled = true;
        modeButton.setAttribute("aria-label", "Mode SINGLE / MULTI indisponible");
        modeButton.removeAttribute("aria-pressed");
        syncButton.disabled = true;
        syncButton.dataset.syncState = "unknown";
        syncButton.classList.add("is-unknown");
        syncButton.removeAttribute("aria-pressed");
        syncButton.setAttribute(
            "aria-label",
            "Synchronisation Looper indisponible"
        );
        rows.forEach(row => {
            trackCounters.delete(row);
            row.dataset.loopState = "unavailable";
            const led = row.querySelector(".track-led");
            led.className = "track-led track-led--unavailable";
            led.setAttribute("aria-label", "État de piste indisponible");
            led.title = "État de piste indisponible";
            renderVuMeter(row, null, errorText);
            row.querySelector(".track-length").textContent = "—";
            row.querySelector(".track-timeline-fill").style.width = "0%";
            const volume = row.querySelector("[data-track-volume]");
            volume.setAttribute("aria-disabled", "true");
            volume.setAttribute("aria-label", "Volume de piste indisponible");
            volume.tabIndex = -1;
            row.querySelector("[data-volume-value]").textContent = "N/D";
            row.querySelector("[data-track-pan]").disabled = true;
            const pan = row.querySelector("[data-track-pan]");
            pan.setAttribute("aria-disabled", "true");
            pan.setAttribute(
                "aria-label",
                "Panoramique de piste indisponible"
            );
            pan.setAttribute("aria-valuetext", "indisponible");
            row.querySelectorAll("[data-track-button]").forEach(button => {
                button.disabled = true;
                button.querySelectorAll(
                    ".track-command-icon, .track-command-badge"
                ).forEach(icon => {
                    icon.hidden = true;
                });
                button.setAttribute(
                    "aria-label",
                    `Piste ${Number(row.dataset.loopIndex) + 1} indisponible`
                );
                button.title = "SooperLooper indisponible; commande désactivée.";
            });
        });
        setMessage(errorText, "error", "looper-status");
    }

    async function updateStatus() {
        if (polling || document.hidden) return;
        polling = true;
        let nextDelay = statusIntervalMilliseconds;
        try {
            const response = await fetch("/looper/status", {cache: "no-store"});
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || "SooperLooper indisponible.");
            renderStatus(result);
        } catch (error) {
            nextDelay = 1000;
            renderUnavailable(String(error.message || error));
        } finally {
            polling = false;
            window.clearTimeout(timer);
            timer = window.setTimeout(updateStatus, nextDelay);
        }
    }

    async function postForm(path, values) {
        const body = new URLSearchParams({csrf_token: csrfToken, ...values});
        const response = await fetch(path, {
            method: "POST",
            headers: {"Content-Type": "application/x-www-form-urlencoded"},
            body
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || "Commande de piste impossible.");
        return result;
    }

    async function sendAction(button, gesture) {
        const row = button.closest("[data-loop-index]");
        const index = Number(row.dataset.loopIndex);
        if (!available || busyTracks.has(index)) return;
        busyTracks.add(index);
        button.disabled = true;
        try {
            const result = await postForm("/looper/action", {
                track: String(index),
                button: button.dataset.trackButton,
                gesture
            });
            setMessage(result.message, "warning");
            await updateStatus();
        } catch (error) {
            setMessage(String(error.message || error), "error", "looper-action");
        } finally {
            busyTracks.delete(index);
            if (available) await updateStatus();
        }
    }

    async function commitMixControl(control, kind, value) {
        if (mixPending.has(control)) return;
        mixPending.add(control);
        control.setAttribute("aria-busy", "true");
        const row = control.closest("[data-loop-index]");
        const path = kind === "volume" ? "/looper/volume" : "/looper/pan";
        const values = kind === "volume"
            ? {track: String(row.dataset.loopIndex), volume: String(value)}
            : {track: String(row.dataset.loopIndex), position: String(value)};
        try {
            renderStatus(await postForm(path, values));
        } catch (error) {
            setMessage(String(error.message || error), "error", "looper-mix");
        } finally {
            mixPending.delete(control);
            control.removeAttribute("aria-busy");
            if (available) updateStatus();
        }
    }

    for (const row of rows) {
        const volume = row.querySelector("[data-track-volume]");
        let volumePointer = null;
        volume.addEventListener("pointerdown", event => {
            if (volume.getAttribute("aria-disabled") === "true" ||
                mixPending.has(volume)) return;
            volumePointer = event.pointerId;
            mixEditing.add(volume);
            volume.setPointerCapture(event.pointerId);
            event.preventDefault();
        });
        volume.addEventListener("pointermove", event => {
            if (event.pointerId !== volumePointer) return;
            const bounds = volume.getBoundingClientRect();
            const percent = clamp(
                (1 - (event.clientY - bounds.top) / bounds.height) * 100,
                0,
                100
            );
            setVolumeVisual(volume, percent);
            event.preventDefault();
        });
        volume.addEventListener("pointerup", event => {
            if (event.pointerId !== volumePointer) return;
            const bounds = volume.getBoundingClientRect();
            const percent = clamp(
                (1 - (event.clientY - bounds.top) / bounds.height) * 100,
                0,
                100
            );
            setVolumeVisual(volume, percent);
            volumePointer = null;
            mixEditing.delete(volume);
            void commitMixControl(volume, "volume", Math.round(percent));
            event.preventDefault();
        });
        volume.addEventListener("pointercancel", () => {
            volumePointer = null;
            mixEditing.delete(volume);
            updateStatus();
        });
        volume.addEventListener("lostpointercapture", () => {
            if (volumePointer === null) return;
            volumePointer = null;
            mixEditing.delete(volume);
            updateStatus();
        });
        volume.addEventListener("keydown", event => {
            const supported = [
                "ArrowUp", "ArrowRight", "ArrowDown", "ArrowLeft",
                "PageUp", "PageDown", "Home", "End"
            ];
            if (!supported.includes(event.key)) return;
            event.preventDefault();
            if (event.repeat || mixPending.has(volume)) return;
            const current = Number(volume.dataset.value) || 0;
            let next = current;
            if (event.key === "ArrowUp" || event.key === "ArrowRight") next += 1;
            else if (event.key === "ArrowDown" || event.key === "ArrowLeft") next -= 1;
            else if (event.key === "PageUp") next += 10;
            else if (event.key === "PageDown") next -= 10;
            else if (event.key === "Home") next = 0;
            else if (event.key === "End") next = 100;
            else return;
            next = clamp(next, 0, 100);
            setVolumeVisual(volume, next);
            void commitMixControl(volume, "volume", next);
        });

        const pan = row.querySelector("[data-track-pan]");
        let panPointer = null;
        pan.addEventListener("pointerdown", event => {
            if (pan.disabled || mixPending.has(pan)) return;
            panPointer = event.pointerId;
            mixEditing.add(pan);
            pan.setPointerCapture(event.pointerId);
            const bounds = pan.getBoundingClientRect();
            setPanVisual(pan, clamp((event.clientX - bounds.left) / bounds.width, 0, 1));
            event.preventDefault();
        });
        pan.addEventListener("pointermove", event => {
            if (event.pointerId !== panPointer) return;
            const bounds = pan.getBoundingClientRect();
            setPanVisual(pan, clamp((event.clientX - bounds.left) / bounds.width, 0, 1));
            event.preventDefault();
        });
        pan.addEventListener("pointerup", event => {
            if (event.pointerId !== panPointer) return;
            panPointer = null;
            mixEditing.delete(pan);
            void commitMixControl(
                pan,
                "pan",
                Number(pan.dataset.value) || 0
            );
            event.preventDefault();
        });
        pan.addEventListener("pointercancel", () => {
            panPointer = null;
            mixEditing.delete(pan);
            updateStatus();
        });
        pan.addEventListener("lostpointercapture", () => {
            if (panPointer === null) return;
            panPointer = null;
            mixEditing.delete(pan);
            updateStatus();
        });
        pan.addEventListener("keydown", event => {
            const supported = [
                "ArrowUp", "ArrowRight", "ArrowDown", "ArrowLeft",
                "PageUp", "PageDown", "Home", "End"
            ];
            if (!supported.includes(event.key)) return;
            event.preventDefault();
            if (event.repeat || mixPending.has(pan)) return;
            const current = Number(pan.dataset.value) || 0;
            let next = current;
            if (event.key === "ArrowUp" || event.key === "ArrowRight") next += 0.02;
            else if (event.key === "ArrowDown" || event.key === "ArrowLeft") next -= 0.02;
            else if (event.key === "PageUp") next += 0.1;
            else if (event.key === "PageDown") next -= 0.1;
            else if (event.key === "Home") next = 0;
            else if (event.key === "End") next = 1;
            else return;
            next = clamp(next, 0, 1);
            setPanVisual(pan, next);
            void commitMixControl(pan, "pan", next);
        });
    }

    function beginGesture(button, pointerId = null) {
        if (!available || button.disabled || gestures.has(button)) return false;
        const gesture = {
            pointerId,
            startedAt: performance.now(),
            longReached: false,
            timer: window.setTimeout(() => {
                gesture.longReached = true;
            }, longPressMilliseconds)
        };
        gestures.set(button, gesture);
        return true;
    }

    function cancelGesture(button) {
        const gesture = gestures.get(button);
        if (!gesture) return;
        window.clearTimeout(gesture.timer);
        gestures.delete(button);
    }

    function finishGesture(button) {
        const gesture = gestures.get(button);
        if (!gesture) return false;
        window.clearTimeout(gesture.timer);
        gestures.delete(button);
        suppressNextClick = true;
        window.setTimeout(() => {
            suppressNextClick = false;
        }, 0);
        const elapsed = performance.now() - gesture.startedAt;
        void sendAction(
            button,
            gesture.longReached || elapsed >= longPressMilliseconds ? "long" : "short"
        );
        return true;
    }

    for (const row of rows) {
        for (const button of row.querySelectorAll("[data-track-button]")) {
            button.addEventListener("pointerdown", event => {
                if (event.pointerType === "mouse" && event.button !== 0) return;
                if (beginGesture(button, event.pointerId)) {
                    event.preventDefault();
                    button.focus({preventScroll: true});
                    button.setPointerCapture(event.pointerId);
                }
            });
            button.addEventListener("pointerup", event => {
                const gesture = gestures.get(button);
                if (gesture && gesture.pointerId === event.pointerId) {
                    event.preventDefault();
                    finishGesture(button);
                }
            });
            button.addEventListener("pointercancel", () => cancelGesture(button));
            button.addEventListener("lostpointercapture", () => cancelGesture(button));
            button.addEventListener("keydown", event => {
                if (![" ", "Enter"].includes(event.key) || event.repeat) return;
                if (beginGesture(button)) event.preventDefault();
            });
            button.addEventListener("keyup", event => {
                if (![" ", "Enter"].includes(event.key)) return;
                if (finishGesture(button)) event.preventDefault();
            });
            button.addEventListener("click", event => {
                event.preventDefault();
                if (suppressNextClick || event.detail !== 0) {
                    suppressNextClick = false;
                    return;
                }
                void sendAction(button, "short");
            });
            button.addEventListener("contextmenu", event => event.preventDefault());
            button.addEventListener("blur", () => cancelGesture(button));
        }
    }

    modeButton.addEventListener("click", async () => {
        if (!available || modeBusy) return;
        modeBusy = true;
        modeButton.disabled = true;
        const nextMode = modeButton.dataset.mode === "single" ? "multi" : "single";
        try {
            renderStatus(await postForm("/looper/mode", {mode: nextMode}));
        } catch (error) {
            setMessage(String(error.message || error), "error", "looper-action");
        } finally {
            modeBusy = false;
            modeButton.disabled = !available;
        }
    });

    syncButton.addEventListener("click", async () => {
        if (!available || syncBusy) return;
        syncBusy = true;
        syncButton.disabled = true;
        const enabled = syncButton.getAttribute("aria-pressed") !== "true";
        try {
            renderStatus(await postForm("/looper/sync", {
                enabled: String(enabled)
            }));
        } catch (error) {
            setMessage(String(error.message || error), "error", "looper-sync");
            if (available) updateStatus();
        } finally {
            syncBusy = false;
            renderSyncControl({
                sync_enabled:
                    syncButton.dataset.syncState === "mixed"
                        ? null
                        : syncButton.getAttribute("aria-pressed") === "true",
                sync_state: syncButton.dataset.syncState || "mixed"
            });
        }
    });

    document.addEventListener("visibilitychange", () => {
        if (document.hidden) {
            window.clearTimeout(timer);
            rows.forEach(row => {
                row.querySelectorAll("[data-track-button]").forEach(cancelGesture);
                const volume = row.querySelector("[data-track-volume]");
                const pan = row.querySelector("[data-track-pan]");
                mixEditing.delete(volume);
                mixEditing.delete(pan);
            });
            if (trackCounterAnimationFrame) {
                window.cancelAnimationFrame(trackCounterAnimationFrame);
                trackCounterAnimationFrame = 0;
            }
        } else {
            updateStatus();
        }
    });
    updateStatus();
})();
</script>"""
    return script.replace("__CSRF_TOKEN__", json.dumps(csrf_token)).replace(
        "<script>", f'<script nonce="{html.escape(csrf_token, quote=True)}">'
    )


def render_page(
    devices: dict[str, object],
    settings: dict[str, object],
    csrf_token: str,
    message: str = "",
    error: str = "",
    available_sample_rates: list[int] | None = None,
    initial_page: str = "looper",
) -> str:
    audio_cards = shared_audio_cards(
        devices["capture_devices"], devices["playback_devices"]
    )
    audio_card_options = [
        (card["card_id"], card["label"]) for card in audio_cards
    ]
    audio_cards_by_id = {
        card["card_id"]: {
            "capture_device": card["capture_device"],
            "playback_device": card["playback_device"],
        }
        for card in audio_cards
    }
    capture_card = (
        alsa_card_id(str(settings["capture_device"]))
        if settings["capture_device"]
        else ""
    )
    playback_card = (
        alsa_card_id(str(settings["playback_device"]))
        if settings["playback_device"]
        else ""
    )
    selected_audio_card = (
        capture_card
        if capture_card == playback_card and capture_card in audio_cards_by_id
        else ""
    )
    capture_sources_by_card: dict[str, list[dict[str, object]]] = {}
    for card in audio_cards:
        card_id = card["card_id"]
        choices = []
        controls = devices.get("capture_sources", {}).get(card_id, [])
        for control in controls:
            for item in control["items"]:
                label = friendly_capture_source_label(str(item["label"]))
                if len(controls) > 1:
                    label = f"{control['control']}: {label}"
                value = json.dumps(
                    [control["control"], item["label"]],
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                choices.append(
                    {
                        "value": value,
                        "label": label,
                        "control": control["control"],
                        "source": item["label"],
                        "current": item["index"] == control["current"],
                        "selected": False,
                    }
                )
        if card_id == selected_audio_card:
            preferred = next(
                (
                    choice
                    for choice in choices
                    if choice["control"] == settings.get("input_source_control")
                    and choice["source"] == settings.get("input_source")
                ),
                None,
            )
        else:
            preferred = None
        if preferred is None:
            preferred = next((choice for choice in choices if choice["current"]), None)
        if preferred is not None:
            preferred["selected"] = True
        capture_sources_by_card[card_id] = choices
    input_source_options = [
        (str(option["value"]), str(option["label"]))
        for option in capture_sources_by_card.get(selected_audio_card, [])
    ]
    selected_input_source = next(
        (
            str(option["value"])
            for option in capture_sources_by_card.get(selected_audio_card, [])
            if option["selected"]
        ),
        "",
    )
    sample_rates = (
        available_sample_rates
        if available_sample_rates is not None
        else (
            (int(settings["sample_rate"]),)
            if selected_audio_card
            else ()
        )
    )
    initial_latency = theoretical_latency_ms(
        int(settings["sample_rate"]),
        int(settings["buffer_size"]),
        int(settings["periods"]),
    )
    initial_latency_text = (
        f"{initial_latency:.2f}".replace(".", ",")
        if selected_audio_card
        else "—"
    )

    def number_select(name: str, values: tuple[int, ...], current: object, labels: dict[int, str] | None = None) -> str:
        return select_html(
            name,
            [(str(value), labels[value] if labels else str(value)) for value in values],
            str(current),
        )

    try:
        status_result = subprocess.run(
            ["systemctl", "--user", "is-active", "looper-pi-audio.service"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        service_status = "actif" if status_result.returncode == 0 else "indisponible"
    except (OSError, subprocess.TimeoutExpired) as exc:
        service_status = "indisponible"

    jack_server_status = "Connecté" if jack_server_is_connected() else "Indisponible"

    message_html = f'<p class="success">{html.escape(message)}</p>' if message else ""
    error_html = f'<pre class="error">{html.escape(error)}</pre>' if error else ""
    if not audio_cards:
        no_device = (
            "<p class=\"error\">Aucune carte ALSA commune à l’entrée et à la sortie n’a été détectée. "
            "Branchez une carte compatible stéréo, puis rechargez la page.</p>"
        )
    else:
        no_device = ""

    shared_markup = f"""<section class="transport-panel" aria-label="Bandeau de transport JACK">
<div class="transport-zone transport-zone--tempo">
<div class="tempo-controls">
<div class="tempo-display">
<label class="visually-hidden" for="transport-tempo">Tempo en BPM</label>
<input id="transport-tempo" type="number" min="0.1" max="300" step="0.1" value="120">
<span>BPM</span>
</div>
<div class="tempo-secondary">
<label class="visually-hidden" for="transport-meter">Signature rythmique</label>
{select_html("transport-meter", [(meter, meter) for meter in SUPPORTED_METERS], "4/4")}
<button id="transport-tap-tempo" class="transport-tap-button" type="button" aria-label="Tap tempo" title="Tap tempo">TAP
</button>
</div>
</div>
</div>
<div class="transport-zone transport-zone--commands">
<h2>TRANSPORT</h2>
<div class="transport-command-buttons">
<button id="transport-play" class="transport-command transport-command--play" type="button" aria-label="Démarrer le transport" title="Play">
{tabler_icon("play")}
</button>
<button id="transport-stop" class="transport-command transport-command--stop" type="button" aria-label="Arrêter le transport" title="Stop">
{tabler_icon("stop")}
</button>
<button id="transport-sync" class="transport-command transport-command--sync is-unknown" type="button" data-sync-state="unknown" aria-label="Synchronisation Looper indisponible" title="Synchronisation Looper" disabled>
{tabler_icon("sync")}
</button>
</div>
</div>
<div class="transport-zone transport-zone--position">
<div class="position-controls">
<div class="transport-position" role="group" aria-label="Position musicale">
<span>BAR</span><strong id="transport-bar">001</strong>
<span class="position-separator">·</span>
<span>BEAT</span><strong id="transport-beat">01</strong>
</div>
<div class="metronome-controls">
<div class="metronome-control-stack">
<button id="metronome-toggle" type="button" aria-label="Activer le métronome" aria-pressed="false" disabled>
<span class="metronome-icon">{tabler_icon("metronome")}</span>
</button>
<details class="metronome-settings">
<summary aria-label="Réglages du métronome" title="Réglages du métronome">
<span class="metronome-settings-dots" aria-hidden="true"><i></i><i></i><i></i></span>
</summary>
<div class="metronome-settings-panel">
<select id="metronome-sound" aria-label="Son du métronome" disabled>
{"".join(f'<option value="{html.escape(sound, quote=True)}" {"selected" if sound == DEFAULT_SOUND else ""}>{html.escape(sound.replace("_", " "))}</option>' for sound in SOUND_KITS)}
</select>
<div class="metronome-volume">
<label for="metronome-volume">{tabler_icon("volume")}<span>Volume</span></label>
<input id="metronome-volume" type="range" min="0" max="100" step="1" value="100" aria-label="Volume du métronome" disabled>
<output id="metronome-volume-value" for="metronome-volume">100%</output>
</div>
</div>
 </details>
</div>
<small id="metronome-status" class="visually-hidden" aria-live="polite">Connexion…</small>
</div>
<div id="transport-timeline" class="transport-timeline" role="img" aria-label="Progression de la mesure">
{"".join('<span class="timeline-cell"></span>' for _ in range(8))}
</div>
</div>
    </section>"""
    xrun_markup = f"""<section class="xrun-counter" aria-label="Compteur XRUN JACK" aria-live="polite">
<strong>XRUNs : <span id="xrun-count">--</span></strong>
    <button id="xrun-reset" type="button" disabled aria-label="R\u00e9initialiser le compteur XRUN" title="R\u00e9initialiser le compteur XRUN">
{tabler_icon("refresh")}
</button>
</section>
"""
    status_markup = f"""<div class="status-strip" aria-label="\u00c9tat des services">
<section class="jack-status-card" aria-label="\u00c9tat du moteur audio">
<span class="service-status">Audio : <strong id="jack-status">{html.escape(service_status)}</strong></span>
<span class="transport-status">Transport : <strong id="transport-state" class="transport-state" aria-live="polite">Connexion…</strong></span>
<span class="jack-server-status">JACK : <strong id="jack-server-status">{html.escape(jack_server_status)}</strong></span>
<button id="jack-restart" type="button">Red\u00e9marrer JACK</button>
</section>
<section class="xrun-details" aria-label="Notifications XRUN" aria-live="polite">
<span id="xrun-status" class="warning">Compteur en d\u00e9marrage</span>
<small>Journal audio (diagnostic) : <span id="xrun-journal-count">--</span> XRUN</small>
</section>
</div>
<p id="jack-action-status" aria-live="polite"></p>"""
    setup_markup = f"""<div class="setup-feedback">{message_html}{error_html}{no_device}</div>
<p class="warning setup-warning">Les changements de carte, fréquence, buffer ou périodes redémarrent JACK et peuvent interrompre l’audio ou les loops. Les modifications rapprochées sont regroupées automatiquement.</p>
<p id="active-audio-configuration" aria-live="polite">Configuration active : lecture en cours…</p>
<form id="audio-settings-form" autocomplete="off">
<input type="hidden" name="csrf_token" value="{html.escape(csrf_token, quote=True)}">
<fieldset><legend>Carte et entrée</legend>
<label for="audio_card">Carte son</label>
{select_html("audio_card", audio_card_options, selected_audio_card, "Choisir une carte son")}
<label for="input_source">Source physique d’entrée</label>
{select_html("input_source", input_source_options, selected_input_source, "Aucun sélecteur ALSA de source détecté")}
<small>Les choix dépendent du pilote (par exemple Mic In, Line In ou Guitar In). La sortie utilise cette même carte; entrée et sortie JACK sont fixes en stéréo.</small>
</fieldset>
<fieldset><legend>JACK et latence</legend>
<div class="row"><div><label>Fréquence</label>{number_select("sample_rate", tuple(sample_rates), settings["sample_rate"], {rate: f"{rate:,}".replace(",", " ") + " Hz" for rate in sample_rates})}</div>
<div><label>Taille du buffer (frames)</label>{number_select("buffer_size", tuple(sorted(SUPPORTED_BUFFER_SIZES)), settings["buffer_size"])}</div></div>
<p id="sample-rate-status" class="warning" aria-live="polite">Aucun sondage n'est lancé automatiquement.</p>
<button id="detect-sample-rates" type="button">Détecter les fréquences compatibles</button>
<small>La détection peut arrêter brièvement JACK, sonder les deux périphériques, puis relancer JACK.</small>
<label>Périodes par buffer</label>{number_select("periods", (2, 3), settings["periods"])}
<p>Latence estimée du buffer par sens : <strong id="theoretical-latency" aria-live="polite">{initial_latency_text}</strong> ms</p>
<small>Estimation par sens : buffer × périodes / fréquence. Elle n’inclut pas les délais propres à l’interface, aux convertisseurs ou aux pilotes. Au redémarrage, JACK est vérifié; en cas d’échec, le journal du service est affiché.</small>
</fieldset>
<fieldset><legend>Monitoring direct</legend>
<label><input type="checkbox" id="software-monitor" name="software_monitor" {"checked" if settings["software_monitor"] else ""}>
Activer le monitoring direct.</label>
<small id="software-monitor-status" aria-live="polite">État enregistré; les changements s’appliquent immédiatement.</small>
<small>Cette case active ou retire les connexions stéréo JACK (avec la latence du buffer). Pour éviter un chemin parallèle sans latence, le service maintient « Monitor Playback Volume » à zéro si la carte l’expose; son niveau initial est conservé dans la configuration, sans être réactivé automatiquement.</small>
</fieldset>
</form>
<p><small>Accès prévu au réseau local uniquement. Ne configurez pas de redirection du port 80 vers Internet.</small></p>
"""
    scripts = sample_rate_detection_script(
        csrf_token,
        audio_cards_by_id,
        capture_sources_by_card,
        available_sample_rates is not None,
        settings,
    ) + transport_control_script(csrf_token) + looper_control_script(csrf_token)
    return render_app_shell(
        csrf_token=csrf_token,
        initial_page=initial_page,
        shared_markup=shared_markup,
        xrun_markup=xrun_markup,
        status_markup=status_markup,
        setup_markup=setup_markup,
        scripts=scripts,
    )


class AudioWebHandler(BaseHTTPRequestHandler):
    server_version = "LooperPiAudio/1"

    def log_message(self, format_string: str, *args: object) -> None:
        print(f"web: {format_string % args}", flush=True)

    def send_html(self, status: int, page: str, csrf_token: str | None = None) -> None:
        body = page.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        script_policy = (
            f"script-src 'nonce-{csrf_token}'"
            if csrf_token
            else "script-src 'none'"
        )
        self.send_header(
            "Content-Security-Policy",
            f"default-src 'self'; style-src 'unsafe-inline'; {script_policy}; "
            "form-action 'self'; frame-ancestors 'none'",
        )
        if csrf_token:
            self.send_header(
                "Set-Cookie",
                f"looper_pi_csrf={csrf_token}; HttpOnly; SameSite=Strict; Path=/",
            )
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status: int, data: dict[str, object]) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def read_secure_form(self) -> dict[str, list[str]]:
        origin = self.headers.get("Origin")
        if origin and urlsplit(origin).netloc != self.headers.get("Host", ""):
            raise WebConfigurationError("Cross-origin form submissions are not accepted.")
        cookie = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
        cookie_token = cookie.get("looper_pi_csrf")
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > MAX_POST_SIZE:
            raise WebConfigurationError("Form body is empty or exceeds the size limit.")
        body = self.rfile.read(length).decode("utf-8")
        form = parse_qs(body, keep_blank_values=True, strict_parsing=True)
        submitted_token = field(form, "csrf_token")
        if cookie_token is None or not secrets.compare_digest(
            submitted_token, cookie_token.value
        ):
            raise WebConfigurationError(
                "Form security token is missing or expired; reload the page."
            )
        return form

    def load_page_data(self) -> tuple[dict[str, object], dict[str, object], str | None]:
        devices = discover_audio()
        settings, settings_error = current_settings()
        return devices, settings, settings_error

    def do_GET(self) -> None:
        request_url = urlsplit(self.path)
        path = request_url.path
        if path == "/audio/settings/status":
            self.send_json(200, AUDIO_SETTINGS_BATCHER.status())
            return
        if path == "/transport/status":
            try:
                self.send_json(200, request_transport("status"))
            except TransportClientError as exc:
                self.send_json(503, {"error": str(exc)})
            return
        if path == "/looper/status":
            try:
                self.send_json(200, LOOPER_CONTROLLER.status())
            except (LooperControlError, SooperLooperError) as exc:
                self.send_json(503, {"error": str(exc)})
            return
        if path == "/xruns":
            with XRUN_STATUS_LOCK:
                try:
                    transport_status = request_transport("status")
                except TransportClientError as exc:
                    status_code = 503
                    result = xrun_response(
                        {
                            "xrun_callback_available": False,
                            "xrun_callback_error": str(exc),
                        }
                    )
                else:
                    status_code = 200
                    result = xrun_response(transport_status)
            self.send_json(status_code, result)
            return
        if path == "/health":
            body = b'{"ok":true}\n'
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if path != "/":
            self.send_error(404)
            return
        try:
            devices, settings, settings_error = self.load_page_data()
        except WebConfigurationError as exc:
            self.send_html(503, f"<!doctype html><meta charset=utf-8><h1>Audio indisponible</h1><pre>{html.escape(str(exc))}</pre>")
            return
        sample_rates = None
        if settings["capture_device"] and settings["playback_device"]:
            cached_rates = cached_sample_rates(
                str(settings["capture_device"]),
                str(settings["playback_device"]),
                int(settings["input_channels"]),
                int(settings["output_channels"]),
            )
            if cached_rates is not None:
                sample_rates = cached_rates["rates"]
        token = secrets.token_urlsafe(24)
        query = parse_qs(request_url.query)
        message = (
            "Réglages enregistrés et moteur JACK redémarré avec succès."
            if query.get("applied") == ["1"]
            else ""
        )
        page = render_page(
            devices,
            settings,
            token,
            message=message,
            error=settings_error or "",
            available_sample_rates=sample_rates,
            initial_page=(
                "setup"
                if message or settings_error
                else "looper"
            ),
        )
        self.send_html(200, page, token)

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path == "/looper/sync":
            try:
                form = self.read_secure_form()
                if set(form) != {"csrf_token", "enabled"}:
                    raise WebConfigurationError(
                        "La commande SYNC contient des champs manquants "
                        "ou inattendus."
                    )
                enabled_value = field(form, "enabled")
                if enabled_value not in {"true", "false"}:
                    raise WebConfigurationError(
                        "L’état SYNC doit être true ou false."
                    )
                result = LOOPER_CONTROLLER.set_sync_enabled(
                    enabled_value == "true"
                )
            except (UnicodeDecodeError, ValueError, WebConfigurationError) as exc:
                self.send_json(400, {"error": str(exc)})
                return
            except LooperActionConflict as exc:
                self.send_json(409, {"error": str(exc)})
                return
            except (LooperControlError, SooperLooperError) as exc:
                self.send_json(503, {"error": str(exc)})
                return
            self.send_json(200, result)
            return
        if path in {"/looper/volume", "/looper/pan"}:
            try:
                form = self.read_secure_form()
                value_field = "volume" if path == "/looper/volume" else "position"
                if set(form) != {"csrf_token", "track", value_field}:
                    raise WebConfigurationError(
                        "La commande de mixage Looper contient des champs "
                        "manquants ou inattendus."
                    )
                track_value = field(form, "track")
                if not re.fullmatch(r"[0-3]", track_value):
                    raise WebConfigurationError("L’index de piste est invalide.")
                if path == "/looper/volume":
                    result = LOOPER_CONTROLLER.set_volume(
                        int(track_value),
                        parse_bounded_float(
                            field(form, "volume"),
                            "Track volume",
                            0.0,
                            100.0,
                        ),
                    )
                else:
                    result = LOOPER_CONTROLLER.set_pan(
                        int(track_value),
                        parse_bounded_float(
                            field(form, "position"),
                            "Track pan",
                            0.0,
                            1.0,
                        ),
                    )
            except (UnicodeDecodeError, ValueError, WebConfigurationError) as exc:
                self.send_json(400, {"error": str(exc)})
                return
            except (LooperControlError, SooperLooperError) as exc:
                self.send_json(503, {"error": str(exc)})
                return
            self.send_json(200, result)
            return
        if path in {"/looper/action", "/looper/mode"}:
            try:
                form = self.read_secure_form()
                expected_fields = (
                    {"csrf_token", "track", "button", "gesture"}
                    if path == "/looper/action"
                    else {"csrf_token", "mode"}
                )
                if set(form) != expected_fields:
                    raise WebConfigurationError(
                        "La commande Looper contient des champs manquants ou inattendus."
                    )
                if path == "/looper/action":
                    track_value = field(form, "track")
                    if not re.fullmatch(r"[0-3]", track_value):
                        raise WebConfigurationError("L’index de piste est invalide.")
                    result = LOOPER_CONTROLLER.dispatch(
                        int(track_value),
                        field(form, "button"),
                        field(form, "gesture"),
                    )
                else:
                    result = LOOPER_CONTROLLER.set_mode(field(form, "mode"))
            except (UnicodeDecodeError, ValueError, WebConfigurationError) as exc:
                self.send_json(400, {"error": str(exc)})
                return
            except LooperActionConflict as exc:
                self.send_json(409, {"error": str(exc)})
                return
            except (LooperControlError, SooperLooperError) as exc:
                self.send_json(503, {"error": str(exc)})
                return
            self.send_json(200, result)
            return
        if path in {
            "/transport/play",
            "/transport/stop",
            "/transport/settings",
            "/transport/metronome",
        }:
            try:
                form = self.read_secure_form()
            except (UnicodeDecodeError, ValueError, WebConfigurationError) as exc:
                self.send_json(400, {"error": str(exc)})
                return
            try:
                if path == "/transport/settings":
                    tempo = validate_tempo(field(form, "tempo"))
                    meter = validate_meter(field(form, "meter"))
                    with AUDIO_OPERATION_LOCK:
                        result = request_transport(
                            "set_settings", tempo=tempo, meter=meter
                        )
                elif path == "/transport/metronome":
                    enabled_value = field(form, "enabled")
                    if enabled_value not in {"true", "false"}:
                        raise WebConfigurationError(
                            "L'état du métronome doit être true ou false."
                        )
                    sound = field(form, "sound")
                    if sound not in SOUND_KITS:
                        raise WebConfigurationError(
                            "Le type de son du métronome est invalide."
                        )
                    volume = validate_metronome_volume(field(form, "volume"))
                    with AUDIO_OPERATION_LOCK:
                        result = request_transport(
                            "set_metronome",
                            enabled=enabled_value == "true",
                            sound=sound,
                            volume=volume,
                        )
                else:
                    command = "play" if path == "/transport/play" else "stop"
                    with AUDIO_OPERATION_LOCK:
                        result = request_transport(command)
            except (TransportValidationError, WebConfigurationError) as exc:
                self.send_json(400, {"error": str(exc)})
                return
            except TransportClientError as exc:
                self.send_json(503, {"error": str(exc)})
                return
            self.send_json(200, result)
            return
        if path == "/audio/settings":
            apply_immediately = False
            try:
                form = self.read_secure_form()
                expected_fields = AUDIO_FORM_FIELDS | {"csrf_token"}
                if frozenset(form) not in {
                    frozenset(expected_fields),
                    frozenset(expected_fields | {"software_monitor"}),
                }:
                    raise WebConfigurationError(
                        "La configuration audio contient des champs manquants ou inattendus."
                    )
                if (
                    "software_monitor" in form
                    and field(form, "software_monitor") != "on"
                ):
                    raise WebConfigurationError(
                        "La valeur du monitoring logiciel est invalide."
                    )
                with AUDIO_OPERATION_LOCK:
                    devices = discover_audio()
                    previous_settings, settings_error = current_settings()
                    if settings_error:
                        raise WebConfigurationError(settings_error)
                    candidate = parse_form(
                        form,
                        devices,
                        previous_settings["hardware_monitor_volumes"],
                    )
                    apply_immediately = not any(
                        candidate[field] != previous_settings[field]
                        for field in JACK_RESTART_FIELDS
                    )
                    if apply_immediately:
                        AUDIO_SETTINGS_BATCHER.apply_now(
                            candidate
                        )
                        status = AUDIO_SETTINGS_BATCHER.status()
                    else:
                        status = AUDIO_SETTINGS_BATCHER.submit(candidate)
            except (UnicodeDecodeError, ValueError, AudioSettingsError, WebConfigurationError) as exc:
                self.send_json(503 if apply_immediately else 400, {"error": str(exc)})
                return
            self.send_json(200 if apply_immediately else 202, status)
            return
        if path == "/software-monitor":
            try:
                form = self.read_secure_form()
                if set(form) != {"csrf_token", "enabled"}:
                    raise WebConfigurationError(
                        "La requête Direct Monitoring contient des champs inattendus."
                    )
                enabled_value = field(form, "enabled")
                if enabled_value not in {"true", "false"}:
                    raise WebConfigurationError(
                        "L’état du monitoring direct doit être true ou false."
                    )
            except (UnicodeDecodeError, ValueError, WebConfigurationError) as exc:
                self.send_json(400, {"error": str(exc)})
                return

            enabled = enabled_value == "true"
            try:
                with AUDIO_OPERATION_LOCK:
                    settings, settings_error = current_settings()
                    if settings_error:
                        raise WebConfigurationError(settings_error)
                    if not settings["capture_device"] or not settings["playback_device"]:
                        raise WebConfigurationError(
                            "Configurez d’abord les périphériques audio avant de modifier "
                            "le monitoring direct."
                        )
                    AUDIO_SETTINGS_BATCHER.apply_patch_now(
                        settings, {"software_monitor": enabled}
                    )
            except (AudioSettingsError, OSError, WebConfigurationError) as exc:
                self.send_json(503, {"error": str(exc)})
                return
            self.send_json(200, {"enabled": enabled})
            return
        if path == "/jack/restart":
            try:
                self.read_secure_form()
            except (UnicodeDecodeError, ValueError, WebConfigurationError) as exc:
                self.send_json(400, {"error": str(exc)})
                return
            with AUDIO_OPERATION_LOCK:
                if AUDIO_SETTINGS_BATCHER.busy():
                    self.send_json(
                        409,
                        {"error": "Une application automatique des réglages audio est en cours."},
                    )
                    return
                try:
                    restart_audio_service()
                except WebConfigurationError as exc:
                    self.send_json(503, {"error": str(exc)})
                    return
            self.send_json(200, {"status": "active"})
            return
        if path == "/xruns/reset":
            try:
                self.read_secure_form()
            except (UnicodeDecodeError, ValueError, WebConfigurationError) as exc:
                self.send_json(400, {"error": str(exc)})
                return
            with XRUN_STATUS_LOCK:
                try:
                    transport_status = request_transport("status")
                except TransportClientError as exc:
                    status_code = 503
                    result = xrun_response(
                        {
                            "xrun_callback_available": False,
                            "xrun_callback_error": str(exc),
                        }
                    )
                else:
                    result = xrun_response(transport_status, reset_visual=True)
                    status_code = (
                        200 if result["status"] == "active" else 503
                    )
            self.send_json(status_code, result)
            return
        if path == "/sample-rates":
            self.do_sample_rate_probe()
            return
        if path != "/apply":
            self.send_error(404)
            return
        with AUDIO_OPERATION_LOCK:
            self.do_audio_apply()

    def do_audio_apply(self) -> None:
        available_sample_rates = None
        try:
            form = self.read_secure_form()
            devices = discover_audio()
            previous_settings, settings_error = current_settings()
            if settings_error:
                raise WebConfigurationError(settings_error)
            settings = parse_form(
                form,
                devices,
                previous_settings["hardware_monitor_volumes"],
            )
            rate_result = cached_sample_rates(
                str(settings["capture_device"]),
                str(settings["playback_device"]),
                int(settings["input_channels"]),
                int(settings["output_channels"]),
            )
            if rate_result is not None:
                available_sample_rates = rate_result["rates"]
        except (UnicodeDecodeError, ValueError, WebConfigurationError, AudioSettingsError) as exc:
            try:
                devices, current, settings_error = self.load_page_data()
                page = render_page(
                    devices,
                    current,
                    secrets.token_urlsafe(24),
                    error=f"{exc}\n{settings_error or ''}".strip(),
                    available_sample_rates=available_sample_rates,
                    initial_page="setup",
                )
                self.send_html(400, page, page_token(page))
            except WebConfigurationError as discovery_error:
                self.send_html(503, f"<!doctype html><meta charset=utf-8><h1>Erreur audio</h1><pre>{html.escape(str(discovery_error))}</pre>")
            return

        try:
            AUDIO_SETTINGS_BATCHER.apply_now(settings, force_restart=True)
            print(f"Applied and verified audio settings from {settings_path()}.", flush=True)
        except WebConfigurationError as exc:
            try:
                devices, current, settings_error = self.load_page_data()
                page = render_page(
                    devices,
                    current,
                    secrets.token_urlsafe(24),
                    error=f"{exc}\n{settings_error or ''}".strip(),
                    available_sample_rates=available_sample_rates,
                    initial_page="setup",
                )
                self.send_html(503, page, page_token(page))
            except WebConfigurationError as discovery_error:
                self.send_html(503, f"<!doctype html><meta charset=utf-8><h1>Erreur audio</h1><pre>{html.escape(str(discovery_error))}</pre>")
            return

        self.send_response(303)
        self.send_header("Location", "/?applied=1")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_sample_rate_probe(self) -> None:
        with AUDIO_OPERATION_LOCK:
            if AUDIO_SETTINGS_BATCHER.busy():
                self.send_json(
                    409,
                    {"error": "Une application audio est en attente ou en cours."},
                )
                return
            try:
                form = self.read_secure_form()
                capture_device = field(form, "capture_device")
                playback_device = field(form, "playback_device")
                input_channels = parse_integer(
                    field(form, "input_channels"), "Input channels", {2}
                )
                output_channels = parse_integer(
                    field(form, "output_channels"), "Output channels", {2}
                )
                devices = discover_audio()
                if capture_device not in {
                    str(device["alsa_name"]) for device in devices["capture_devices"]
                }:
                    raise WebConfigurationError("Selected capture device is not currently available.")
                if playback_device not in {
                    str(device["alsa_name"]) for device in devices["playback_devices"]
                }:
                    raise WebConfigurationError("Selected playback device is not currently available.")
                rates = detect_common_sample_rates(
                    capture_device,
                    playback_device,
                    input_channels,
                    output_channels,
                )
            except (UnicodeDecodeError, ValueError, WebConfigurationError, AudioSettingsError) as exc:
                self.send_json(400, {"error": str(exc)})
                return
            self.send_json(200, rates)


def page_token(page: str) -> str | None:
    match = re.search(r'name="csrf_token" value="([^"]+)"', page)
    return match.group(1) if match else None


def startup_defaults_marker() -> Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime_dir:
        raise WebConfigurationError(
            "XDG_RUNTIME_DIR n'est pas défini pour l'initialisation au boot."
        )
    return Path(runtime_dir) / "looper-pi-startup-defaults-applied"


def apply_startup_defaults(
    *,
    marker_path: Path | None = None,
    timeout: float = STARTUP_DEFAULTS_TIMEOUT,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    marker = marker_path or startup_defaults_marker()
    if marker.exists():
        return

    clock = monotonic
    pause = sleep
    deadline = clock() + timeout
    last_error: Exception | None = None
    while True:
        try:
            request_transport("prepare_play")
            request_transport(
                "set_settings",
                tempo=DEFAULT_TEMPO,
                meter=DEFAULT_METER,
            )
            transport = request_transport("status")
            metronome = transport["metronome"]
            if not isinstance(metronome, dict):
                raise WebConfigurationError(
                    "Le statut du métronome est absent pendant l'initialisation."
                )
            request_transport(
                "set_metronome",
                enabled=False,
                sound=metronome["sound"],
                volume=metronome["volume"],
            )
            LOOPER_CONTROLLER.reset_to_startup_defaults()
            marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            marker.write_text("applied\n", encoding="ascii")
            return
        except (
            LooperControlError,
            SooperLooperError,
            TransportClientError,
            WebConfigurationError,
            OSError,
            TypeError,
            ValueError,
        ) as exc:
            last_error = exc
        remaining = deadline - clock()
        if remaining <= 0.0:
            raise WebConfigurationError(
                "Les valeurs de démarrage Looper-Pi n’ont pas pu être "
                f"confirmées dans les {timeout:g} secondes : {last_error}"
            ) from last_error
        pause(min(STARTUP_DEFAULTS_POLL_INTERVAL, remaining))


def main() -> int:
    try:
        apply_startup_defaults()
    except WebConfigurationError as exc:
        print(
            f"Looper Pi startup defaults failed: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return 1
    host = WEB_HOST
    port = WEB_PORT
    try:
        server = ThreadingHTTPServer((host, port), AudioWebHandler)
    except OSError as exc:
        print(f"Could not start Looper Pi web configurator on {host}:{port}: {exc}")
        return 1
    print(f"Looper Pi audio configurator listening on http://{host}/", flush=True)
    XRUN_COUNTER.start()

    def stop_on_sigterm(_signal_number: int, _frame: object) -> None:
        raise KeyboardInterrupt

    previous_sigterm_handler = signal.signal(signal.SIGTERM, stop_on_sigterm)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            server.server_close()
        finally:
            try:
                LOOPER_CONTROLLER.client.close()
            finally:
                XRUN_COUNTER.stop()
                signal.signal(signal.SIGTERM, previous_sigterm_handler)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())