#!/usr/bin/env python3
"""Small local web configurator for the JACK2 ALSA backend."""

from __future__ import annotations

import html
import http.cookies
import json
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import traceback
from collections import deque
from collections.abc import Collection
from datetime import datetime, timezone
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
    parse_capture_source_controls,
    parse_alsa_devices,
    parse_udev_properties,
    probe_alsa_sample_rates,
    save_settings,
    set_capture_source,
    settings_path,
    validate_saved_settings,
)
from transport_client import TransportClientError, request_transport
from metronome_client import request_metronome
from transport_protocol import (
    SUPPORTED_METERS,
    TransportValidationError,
    validate_meter,
    validate_tempo,
)
from sooperlooper_control import (
    MAX_WEB_LOOPS,
    SooperLooperClient,
    SooperLooperError,
    validate_control_value,
    SooperLooperValidationError,
)
from routes.status_routes import handle_status_get, update_loop_timing
from routes.audio_routes import handle_post as handle_audio_post
from routes.sooperlooper_routes import handle_post as handle_sooperlooper_post
from routes.transport_routes import handle_post as handle_transport_post
from looper_mode_manager import LooperModeManager
from sooperlooper_control import (
    load_sooperlooper_settings,
    save_sooperlooper_settings,
    update_sooperlooper_settings,
)

MAX_POST_SIZE = 16384
WEB_HOST = "0.0.0.0"
WEB_PORT = 80
JACK_READY_TIMEOUT = 15.0
JACK_READY_POLL_INTERVAL = 0.25
RECORDING_PLAY_POLL_INTERVAL = 0.1
SYNC_PROFILE_POLL_INTERVAL = 0.5
SYNC_PROFILE_MAX_BACKOFF = 5.0
SYNC_PROFILE_STOP_GRACE = 60.0
STATUS_MAINTENANCE_INTERVAL = 1.0
SAMPLE_RATE_CACHE_TTL = 300.0
AUDIO_LIFECYCLE_LOCK = threading.RLock()
WEB_SHUTDOWN_EVENT = threading.Event()
SAMPLE_RATE_CACHE: dict[
    tuple[str, str, int, int],
    tuple[float, dict[str, tuple[int, ...]]],
] = {}


class AudioLifecycleManager:
    """Serialize operations that probe, restart, or reconfigure JACK."""

    def __init__(self, lock: threading.RLock) -> None:
        self.lock = lock

    def probe_sample_rates(
        self,
        capture_device: str,
        playback_device: str,
        input_channels: int,
        output_channels: int,
    ) -> SampleRateResult:
        with self.lock:
            return detect_common_sample_rates(
                capture_device,
                playback_device,
                input_channels,
                output_channels,
            )

    def restart_audio(self) -> None:
        with self.lock:
            restart_audio_service()

    def apply_settings(self, settings: dict[str, object]) -> None:
        with self.lock:
            apply_capture_source(settings)
            restart_audio_service()


AUDIO_LIFECYCLE_MANAGER = AudioLifecycleManager(AUDIO_LIFECYCLE_LOCK)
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
        self._last_occurrence: str | None = None
        self._history: deque[dict[str, str]] = deque(maxlen=20)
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
                occurrence = datetime.now(timezone.utc).isoformat()
                detail = line.strip()
                self._last_occurrence = occurrence
                self._history.append({"occurred_at": occurrence, "message": detail})

    def reset(self) -> dict[str, object]:
        with self._lock:
            self._count = 0
            self._last_occurrence = None
            self._history.clear()
            return self._snapshot_locked()

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> dict[str, object]:
        return {
            "count": self._count,
            "status": self._status,
            "error": self._error,
            "last_occurrence": self._last_occurrence,
            "history": list(self._history),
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
LOOPER_MODE_MANAGER = LooperModeManager(
    load_settings=load_sooperlooper_settings,
    save_settings=save_sooperlooper_settings,
    factory=SooperLooperClient,
    transport_status=lambda: request_transport("status"),
    update_settings=update_sooperlooper_settings,
)


class SyncProfileWorker:
    def __init__(
        self,
        manager: LooperModeManager,
        interval: float = SYNC_PROFILE_POLL_INTERVAL,
        max_backoff: float = SYNC_PROFILE_MAX_BACKOFF,
    ) -> None:
        if interval <= 0 or max_backoff < interval:
            raise ValueError("Invalid SYNC profile worker timing.")
        self._manager = manager
        self._interval = interval
        self._max_backoff = max_backoff
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lifecycle_lock = threading.Lock()
        self._started = False
        self._stop_requested = False

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            if self._started or self._stop_requested:
                raise RuntimeError("SYNC profile worker cannot be restarted.")
            self._started = True
            self._thread = threading.Thread(
                target=self._run,
                name="looper-pi-sync-profile",
                daemon=False,
            )
            self._thread.start()

    def request_stop(self) -> None:
        with self._lifecycle_lock:
            if self._stop_requested:
                return
            self._stop_requested = True
            self._stop_event.set()

    def stop(self, timeout: float = SYNC_PROFILE_STOP_GRACE) -> bool:
        self.request_stop()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, timeout))
        stopped = thread is None or not thread.is_alive()
        if not stopped:
            print(
                "SYNC profile worker exceeded its soft shutdown deadline; "
                "the in-flight transaction will finish before process exit.",
                flush=True,
            )
        return stopped

    @property
    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _run(self) -> None:
        delay = self._interval
        pending_check_failures = 0
        while not self._stop_event.wait(delay):
            try:
                pending = self._manager.has_pending_sync_profile()
            except (
                SooperLooperError,
                OSError,
                RuntimeError,
                KeyError,
                TypeError,
                ValueError,
            ) as exc:
                print(f"SYNC profile worker status check failed: {exc}", flush=True)
                delay = min(max(delay * 2, self._interval), self._max_backoff)
                continue
            except Exception:
                pending_check_failures += 1
                self._log_unexpected_failure(
                    "SYNC profile worker encountered an unexpected "
                    "status-check error."
                )
                if pending_check_failures > 1:
                    return
                delay = min(max(delay * 2, self._interval), self._max_backoff)
                continue
            if not pending:
                delay = self._interval
                continue
            try:
                result = self._manager.reconcile_pending_sync_profile()
            except (
                SooperLooperError,
                OSError,
                RuntimeError,
                KeyError,
                TypeError,
                ValueError,
            ) as exc:
                print(
                    f"SYNC profile reconciliation failed: {exc}",
                    flush=True,
                )
                delay = min(max(delay * 2, self._interval), self._max_backoff)
                continue
            except Exception:
                self._log_unexpected_failure(
                    "SYNC profile worker stopped after an unexpected "
                    "reconciliation error."
                )
                return

            if result.get("status") == "recovery_required":
                error = result.get("error")
                if error:
                    print(
                        f"SYNC profile reconciliation needs recovery: {error}",
                        flush=True,
                    )
            if result.get("pending"):
                if result.get("status") == "recovery_required":
                    delay = min(max(delay * 2, self._interval), self._max_backoff)
                else:
                    delay = self._interval
            else:
                delay = self._interval

    def _log_unexpected_failure(self, message: str) -> None:
        print(message, flush=True)
        traceback.print_exc()
        record_failure = getattr(
            self._manager,
            "record_sync_worker_failure",
            None,
        )
        if record_failure is not None:
            try:
                record_failure("Unexpected error; see web service journal.")
            except Exception:
                print(
                    "Could not record the SYNC worker failure in profile status.",
                    flush=True,
                )
                traceback.print_exc()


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


def confirm_sooperlooper_status(
    loop_index: int,
    predicate,
    attempts: int = 6,
    delay: float = 0.05,
) -> bool:
    for attempt in range(attempts):
        try:
            status = SooperLooperClient().status()
            loop = next(
                (
                    item
                    for item in status.get("loops", [])
                    if item["index"] == loop_index
                ),
                None,
            )
            if loop is not None and predicate(loop):
                return True
        except (SooperLooperError, KeyError, TypeError, ValueError):
            pass
        if attempt + 1 < attempts:
            time.sleep(delay)
    return False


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
    with AUDIO_LIFECYCLE_LOCK:
        cached = SAMPLE_RATE_CACHE.get(key)
        if cached is None:
            return None
        timestamp, stored_rates = cached
        if time.monotonic() - timestamp > SAMPLE_RATE_CACHE_TTL:
            del SAMPLE_RATE_CACHE[key]
            return None
        return {name: list(rates) for name, rates in stored_rates.items()}


def detect_common_sample_rates(
    capture_device: str,
    playback_device: str,
    input_channels: int,
    output_channels: int,
) -> SampleRateResult:
    key = sample_rate_cache_key(
        capture_device, playback_device, input_channels, output_channels
    )
    with AUDIO_LIFECYCLE_LOCK:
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

        try:
            active = subprocess.run(
                ["systemctl", "--user", "is-active", "--quiet", "looper-pi-audio.service"],
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WebConfigurationError(f"Could not check JACK before ALSA probing: {exc}") from exc
        if active.returncode not in (0, 3):
            raise WebConfigurationError(
                f"Could not determine whether JACK is running: "
                f"{active.stderr.strip() or active.stdout.strip() or active.returncode}"
            )

        jack_was_active = active.returncode == 0
        if jack_was_active:
            run_command(["systemctl", "--user", "stop", "looper-pi-audio.service"], timeout=20)

        probe_error: AudioSettingsError | None = None
        capture_rates: list[int] = []
        playback_rates: list[int] = []
        try:
            capture_rates = probe_alsa_sample_rates(
                capture_device, "capture", input_channels
            )
            playback_rates = probe_alsa_sample_rates(
                playback_device, "playback", output_channels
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

        rates = sorted(set(capture_rates).intersection(playback_rates))
        result = SampleRateResult(
            capture_rates=capture_rates,
            playback_rates=playback_rates,
            rates=rates,
            cached=False,
        )
        SAMPLE_RATE_CACHE[key] = (
            time.monotonic(),
            {
                name: tuple(values)
                for name, values in result.items()
                if name != "cached"
            },
        )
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
) -> str:
    script = """<script>
(() => {
    const xrunCount = document.getElementById("xrun-count");
    const xrunStatus = document.getElementById("xrun-status");
    const xrunLast = document.getElementById("xrun-last");
    const xrunHistory = document.getElementById("xrun-history");
    const xrunReset = document.getElementById("xrun-reset");
    const jackStatus = document.getElementById("jack-status");
    const jackActionStatus = document.getElementById("jack-action-status");
    const jackRestart = document.getElementById("jack-restart");
    const csrfToken = __CSRF_TOKEN__;

    async function updateXrunCount() {
        try {
            const response = await fetch("/xruns", {cache: "no-store"});
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || "Lecture du compteur impossible.");
            if (result.status === "active") {
                xrunCount.textContent = new Intl.NumberFormat("fr-FR").format(result.count);
                xrunStatus.className = "success";
                xrunStatus.textContent = "Suivi du journal JACK actif";
                xrunReset.disabled = false;
            } else {
                xrunCount.textContent = "—";
                xrunStatus.className = result.status === "unavailable" ? "error" : "warning";
                xrunStatus.textContent = result.error || "Compteur en démarrage";
                xrunReset.disabled = true;
            }
            if (result.last_occurrence) {
                const occurred = new Date(result.last_occurrence);
                xrunLast.textContent =
                    `Dernière occurrence : ${occurred.toLocaleString("fr-FR")}`;
            } else {
                xrunLast.textContent = "Dernière occurrence : aucune";
            }
            xrunHistory.replaceChildren();
            for (const entry of (result.history || []).slice().reverse()) {
                const item = document.createElement("li");
                item.textContent =
                    `${new Date(entry.occurred_at).toLocaleString("fr-FR")} — ${entry.message}`;
                xrunHistory.append(item);
            }
        } catch (error) {
            xrunCount.textContent = "—";
            xrunStatus.className = "error";
            xrunStatus.textContent = error.message;
            xrunReset.disabled = true;
            xrunLast.textContent = "Dernière occurrence : inconnue";
            xrunHistory.replaceChildren();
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
            xrunStatus.textContent = "Compteur réinitialisé";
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
            jackStatus.textContent = "active";
            jackActionStatus.className = "success";
            jackActionStatus.textContent = "JACK a redémarré et ses ports audio sont disponibles.";
        } catch (error) {
            jackStatus.textContent = "erreur";
            jackActionStatus.className = "error";
            jackActionStatus.textContent = error.message;
        } finally {
            jackRestart.disabled = false;
        }
    });

    const form = document.querySelector('form[action="/apply"]');
    const audioCard = form.querySelector('[name="audio_card"]');
    const inputSource = form.querySelector('[name="input_source"]');
    const sampleRate = form.querySelector('[name="sample_rate"]');
    const bufferSize = form.querySelector('[name="buffer_size"]');
    const periods = form.querySelector('[name="periods"]');
    const status = document.getElementById("sample-rate-status");
    const detectButton = document.getElementById("detect-sample-rates");
    const latency = document.getElementById("theoretical-latency");
    const applyButton = form.querySelector('button[type="submit"]');
    const controls = [audioCard];
    const audioCardsById = __AUDIO_CARDS__;
    const captureSourcesByCard = __CAPTURE_SOURCES__;
    let verifiedKey = "";
    let requestId = 0;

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
        const key = currentKey();
        verifiedKey = "";
        requestId += 1;
        const currentRequest = requestId;
        updateTheoreticalLatency();

        const selectedCard = audioCardsById[audioCard.value];
        if (!selectedCard) {
            sampleRate.disabled = true;
            applyButton.disabled = true;
            status.className = "warning";
            status.textContent = "Sélectionnez une carte audio compatible pour détecter ses fréquences.";
            updateTheoreticalLatency();
            return;
        }

        controls.forEach(control => { control.disabled = true; });
        detectButton.disabled = true;
        sampleRate.disabled = true;
        applyButton.disabled = true;
        status.className = "warning";
        status.textContent = "Détection ALSA stéréo en cours; JACK peut être brièvement arrêté puis relancé.";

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
            if (currentRequest !== requestId) return;
            if (!response.ok) throw new Error(result.error || "La détection ALSA a échoué.");

            const previousRate = sampleRate.value;
            sampleRate.replaceChildren();
            if (result.rates.length === 0) {
                const option = document.createElement("option");
                option.value = "";
                option.textContent = "Aucune fréquence commune";
                sampleRate.append(option);
                status.className = "error";
                status.textContent =
                    `Aucune fréquence commune. Entrée: ${result.capture_rates.join(", ")} Hz. ` +
                    `Sortie: ${result.playback_rates.join(", ")} Hz.`;
                updateTheoreticalLatency();
                return;
            }

            for (const rate of result.rates) {
                const option = document.createElement("option");
                option.value = String(rate);
                option.textContent = `${new Intl.NumberFormat("fr-FR").format(rate)} Hz`;
                sampleRate.append(option);
            }
            sampleRate.value = result.rates.includes(Number(previousRate))
                ? previousRate
                : String(result.rates[0]);
            sampleRate.disabled = false;
            verifiedKey = key;
            status.className = "success";
            status.textContent = `Fréquences stéréo détectées: ${result.rates
                .map(rate => `${new Intl.NumberFormat("fr-FR").format(rate)} Hz`)
                .join(", ")}.`;
            updateTheoreticalLatency();
        } catch (error) {
            if (currentRequest !== requestId) return;
            status.className = "error";
            status.textContent = error.message;
        } finally {
            if (currentRequest === requestId) {
                controls.forEach(control => { control.disabled = false; });
                detectButton.disabled = false;
                applyButton.disabled = !verifiedKey || verifiedKey !== currentKey();
                updateTheoreticalLatency();
            }
        }
    }

    detectButton.addEventListener("click", () => {
        if (!window.confirm("La détection peut arrêter brièvement JACK et interrompre le transport et les loops. Continuer ?")) {
            return;
        }
        detectSampleRates();
    });
    audioCard.addEventListener("change", updateInputSources);
    sampleRate.addEventListener("change", updateTheoreticalLatency);
    bufferSize.addEventListener("change", updateTheoreticalLatency);
    periods.addEventListener("change", updateTheoreticalLatency);
    form.addEventListener("submit", event => {
        if (!verifiedKey || verifiedKey !== currentKey()) {
            event.preventDefault();
            status.className = "warning";
            status.textContent = "Détection des fréquences requise avant l'application.";
        }
    });

    if (audioCard.value) {
        updateInputSources();
    } else {
        updateInputSources();
        sampleRate.disabled = true;
        applyButton.disabled = true;
        status.className = "warning";
        status.textContent = "Sélectionnez une carte audio compatible pour détecter ses fréquences.";
        updateTheoreticalLatency();
    }
})();
</script>"""
    audio_cards_json = json.dumps(audio_cards_by_id).replace("<", "\\u003c")
    source_json = json.dumps(capture_sources_by_card).replace("<", "\\u003c")
    return script.replace("__CSRF_TOKEN__", json.dumps(csrf_token)).replace(
        "__AUDIO_CARDS__", audio_cards_json
    ).replace(
        "__CAPTURE_SOURCES__", source_json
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


def system_status_script(csrf_token: str) -> str:
    script = """<script>
(() => {
    const panel = document.getElementById("system-status");
    if (!panel) return;
    async function updateSystemStatus() {
        try {
            const response = await fetch("/system/status", {cache: "no-store"});
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || "Supervision indisponible.");
            for (const [name, status] of Object.entries(result.services || {})) {
                const target = document.getElementById(`system-${name}`);
                if (target) target.textContent = status;
            }
            document.getElementById("system-transport").textContent = result.transport;
            document.getElementById("system-sooperlooper").textContent =
                `${result.sooperlooper}${result.looper_count ? ` · ${result.looper_count} loop(s)` : ""}`;
        } catch (error) {
            panel.querySelectorAll("[data-system-state]").forEach(target => {
                target.textContent = "indisponible";
            });
        }
    }
    updateSystemStatus();
    window.setInterval(updateSystemStatus, 5000);
})();
</script>"""
    return script.replace(
        "<script>", f'<script nonce="{html.escape(csrf_token, quote=True)}">'
    )


def transport_control_script(csrf_token: str) -> str:
    script = """<script>
(() => {
    const csrfToken = __CSRF_TOKEN__;
    const playButton = document.getElementById("transport-play");
    const stopButton = document.getElementById("transport-stop");
    const tempoInput = document.getElementById("transport-tempo");
    const meterInput = document.getElementById("transport-meter");
    const stateLabel = document.getElementById("transport-state");
    const barLabel = document.getElementById("transport-bar");
    const timeline = document.getElementById("transport-timeline");
    const message = document.getElementById("transport-message");
    let polling = false;
    let timer = 0;

    function renderTimeline(count, progress) {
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
        const current = Math.min(count - 1, Math.floor(progress * count));
        Array.from(timeline.children).forEach((cell, index) => {
            cell.classList.toggle("done", index < current);
            cell.classList.toggle("current", index === current);
        });
    }

    async function updateStatus() {
        if (polling || document.hidden) return;
        polling = true;
        let nextDelay = 1000;
        try {
            const response = await fetch("/transport/status", {cache: "no-store"});
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || "Transport JACK indisponible.");
            const count = Number(result.subdivisions);
            const progress = Number(result.progress);
            if (!Number.isInteger(count) || count < 2 || !Number.isFinite(progress)) {
                throw new Error("Position BBT JACK invalide.");
            }
            const stateLabels = {
                rolling: "En lecture",
                starting: "Démarrage…",
                "network-starting": "Synchronisation réseau…",
                stopped: "Arrêté"
            };
            stateLabel.textContent = stateLabels[result.state] || "État inconnu";
            barLabel.textContent = String(result.bar);
            renderTimeline(count, Math.max(0, Math.min(0.999999, progress)));
            if (document.activeElement !== tempoInput) {
                tempoInput.value = String(result.pending?.tempo ?? result.tempo);
            }
            if (document.activeElement !== meterInput) {
                meterInput.value = result.pending?.meter ?? result.meter;
            }
            if (result.pending) {
                message.className = "warning";
                message.textContent =
                    `Changement prévu au début de la mesure ${result.pending.target_bar}.`;
            } else if (message.className !== "error") {
                message.className = "";
                message.textContent = "";
            }
            nextDelay = result.running ? 100 : 1000;
        } catch (error) {
            const errorText = String(error.message || error);

            const isTransient =
                errorText.startsWith("Connexion JACK impossible") ||
                errorText.startsWith("Service transport JACK indisponible") ||
                errorText.startsWith("JACK n'a pas encore publié les champs BBT requis");

            if (isTransient) {
                stateLabel.textContent = "Connexion…";
                message.className = "warning";
                message.textContent = "Connexion au moteur audio en cours. Nouvelle tentative automatique…";
            } else {
                stateLabel.textContent = "Indisponible";
                message.className = "error";
                message.textContent = errorText;
            }

            renderTimeline(8, 0);
        } finally {
            polling = false;
            window.clearTimeout(timer);
            timer = window.setTimeout(updateStatus, nextDelay);
        }
    }

    let settingsCommandQueue = Promise.resolve();
    let settingsTimer = null;

    async function sendCommand(path, values = {}) {
        playButton.disabled = true;
        stopButton.disabled = true;
        tempoInput.disabled = true;
        meterInput.disabled = true;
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
            message.className = "success";
            message.textContent = result.message || "Commande appliquée.";
            await updateStatus();
        } catch (error) {
            message.className = "error";
            message.textContent = error.message;
        } finally {
            playButton.disabled = false;
            stopButton.disabled = false;
            tempoInput.disabled = false;
            meterInput.disabled = false;
        }
    }

    playButton.addEventListener("click", () => sendCommand("/transport/play"));
    stopButton.addEventListener("click", () => sendCommand("/transport/stop"));
    function updateSettings() {
        window.clearTimeout(settingsTimer);
        const tempo = tempoInput.value;
        const meter = meterInput.value;
        settingsTimer = window.setTimeout(() => {
            settingsCommandQueue = settingsCommandQueue
                .catch(() => {})
                .then(() => sendCommand("/transport/settings", {tempo, meter}));
        }, 250);
    }
    tempoInput.addEventListener("change", updateSettings);
    meterInput.addEventListener("change", updateSettings);
    document.addEventListener("visibilitychange", () => {
        if (!document.hidden) updateStatus();
    });
    updateStatus();
})();
</script>"""
    return script.replace("__CSRF_TOKEN__", json.dumps(csrf_token)).replace(
        "<script>", f'<script nonce="{html.escape(csrf_token, quote=True)}">'
    )


def sooperlooper_control_script(csrf_token: str) -> str:
    script = """<script>
(() => {
    const csrfToken = __CSRF_TOKEN__;
    const serviceStatus = document.getElementById("sooperlooper-status");
    const message = document.getElementById("sooperlooper-message");
    const loops = Array.from(document.querySelectorAll(".looper-track"));
    let polling = false;
    let busy = false;
    let timer = 0;

    const stateLabels = {
        0: "Arrêté",
        1: "En attente",
        2: "Enregistrement",
        3: "Fin d’enregistrement",
        4: "Lecture",
        5: "Overdub",
        6: "Multiplication",
        7: "Insertion",
        8: "Remplacement",
        9: "Délai",
        10: "Muet",
        11: "Scratch",
        12: "Lecture unique",
        13: "Substitution",
        14: "En pause",
        15: "Effacement",
        16: "Déclenchement",
        17: "Annulation",
        18: "Rétablissement",
        19: "Rétablissement complet",
        20: "Arrêt muet"
    };

    function setServiceStatus(text, className) {
        serviceStatus.textContent = text;
        serviceStatus.className = className;
    }

    function panLabel(value) {
        if (Math.abs(value) < 0.02) return "Centre";
        const direction = value < 0 ? "gauche" : "droite";
        return `${Math.round(Math.abs(value) * 100)}% à ${direction}`;
    }

    async function updateStatus() {
        if (polling || busy || document.hidden) return;
        polling = true;
        let nextDelay = 1200;
        try {
            const response = await fetch("/sooperlooper/status", {cache: "no-store"});
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || "SooperLooper indisponible.");
            const count = Number(result.loop_count);
            setServiceStatus(
                `Actif · ${count} loop(s) · SooperLooper ${result.version}`,
                count === loops.length ? "success" : "warning"
            );
            if (count !== loops.length) {
                message.className = "warning";
                message.textContent =
                    `Le service expose ${count} loop(s), mais l’interface en prévoit ${loops.length}.`;
            } else if (message.className !== "error") {
                message.className = "";
                message.textContent = "";
            }

            for (const card of loops) {
                const index = Number(card.dataset.loop);
                const state = document.getElementById(`loop-${index}-state`);
                const position = document.getElementById(`loop-${index}-position`);
                const progress = document.getElementById(`loop-${index}-progress`);
                const volume = document.getElementById(`loop-${index}-volume`);
                const pan = document.getElementById(`loop-${index}-pan`);
                const volumeValue = document.getElementById(`loop-${index}-volume-value`);
                const panValue = document.getElementById(`loop-${index}-pan-value`);
                const loop = result.loops.find(item => item.index === index);
                const hasLoop = Boolean(loop && loop.has_loop);

                if (!loop) {
                    state.textContent = "Indisponible";
                    card.querySelectorAll("button, input").forEach(control => {
                        control.disabled = true;
                    });
                    continue;
                }

                state.textContent = stateLabels[loop.state] || `État ${loop.state}`;
                if (loop.waiting && loop.next_state >= 0) {
                    state.textContent += ` · en attente de ${stateLabels[loop.next_state] || "la suite"}`;
                }
                const length = Number(loop.loop_length);
                const current = Number(loop.loop_position);
                position.textContent = hasLoop
                    ? `${current.toFixed(1)} s / ${length.toFixed(1)} s`
                    : "Aucune loop enregistrée";
                progress.max = length > 0 ? length : 1;
                progress.value = hasLoop ? Math.min(current, length) : 0;
                if (document.activeElement !== volume) {
                    volume.value = String(loop.volume);
                }
                if (document.activeElement !== pan) {
                    pan.value = String(loop.pan);
                }
                volumeValue.textContent = `${Math.round(Number(volume.value) * 100)}%`;
                panValue.textContent = panLabel(Number(pan.value));
                card.querySelectorAll("button").forEach(button => {
                    button.disabled = button.dataset.action !== "record" && !hasLoop;
                });
                volume.disabled = !hasLoop;
                pan.disabled = !hasLoop;
            }
        } catch (error) {
            setServiceStatus("Indisponible", "error");
            message.className = "error";
            message.textContent = error.message;
            for (const card of loops) {
                card.querySelectorAll("button, input").forEach(control => {
                    control.disabled = true;
                });
                document.getElementById(`loop-${card.dataset.loop}-state`).textContent =
                    "État inconnu";
            }
        } finally {
            polling = false;
            window.clearTimeout(timer);
            timer = window.setTimeout(updateStatus, nextDelay);
        }
    }

    async function sendCommand(path, values = {}, control = null) {
        if (busy) return;
        busy = true;
        loops.forEach(card => {
            card.querySelectorAll("button, input").forEach(item => {
                item.disabled = true;
            });
        });
        message.className = "warning";
        message.textContent = "Commande SooperLooper en cours…";
        try {
            const body = new URLSearchParams({csrf_token: csrfToken, ...values});
            const response = await fetch(path, {
                method: "POST",
                headers: {"Content-Type": "application/x-www-form-urlencoded"},
                body
            });
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || "Commande SooperLooper impossible.");
            message.className = "success";
            message.textContent = result.message || "Commande envoyée.";
        } catch (error) {
            message.className = "error";
            message.textContent = error.message;
        } finally {
            busy = false;
            await updateStatus();
        }
    }

    for (const card of loops) {
        const index = card.dataset.loop;
        for (const button of card.querySelectorAll("button[data-action]")) {
            button.addEventListener("click", () => {
                if (button.dataset.action === "clear") return;
                sendCommand(
                    `/sooperlooper/${index}/${button.dataset.action}`,
                    {},
                    button
                );
            });
        }
        for (const input of card.querySelectorAll("input[data-control]")) {
            input.addEventListener("input", () => {
                const value = Number(input.value);
                const output = document.getElementById(
                    `loop-${index}-${input.dataset.control}-value`
                );
                output.textContent = input.dataset.control === "volume"
                    ? `${Math.round(value * 100)}%`
                    : panLabel(value);
            });
            input.addEventListener("change", () => {
                sendCommand(
                    `/sooperlooper/${index}/${input.dataset.control}`,
                    {value: input.value},
                    input
                );
            });
        }
    }

    document.addEventListener("visibilitychange", () => {
        if (!document.hidden) updateStatus();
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
        else tuple(sorted(SUPPORTED_SAMPLE_RATES))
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
        service_status = status_result.stdout.strip() or "indisponible"
        if status_result.returncode not in (0, 3):
            service_status = status_result.stderr.strip() or service_status
    except (OSError, subprocess.TimeoutExpired) as exc:
        service_status = f"indisponible: {exc}"

    message_html = f'<p class="success">{html.escape(message)}</p>' if message else ""
    error_html = f'<pre class="error">{html.escape(error)}</pre>' if error else ""
    if not audio_cards:
        no_device = (
            "<p class=\"error\">Aucune carte ALSA commune à l’entrée et à la sortie n’a été détectée. "
            "Branchez une carte compatible stéréo, puis rechargez la page.</p>"
        )
    else:
        no_device = ""

    return f"""<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Looper Pi — Audio</title>
<link rel="stylesheet" href="/static/looper.css">
</head>
<body>
<h1>Looper Pi — configuration audio</h1>
<section id="system-status" class="transport-panel" aria-labelledby="system-status-heading">
<h2 id="system-status-heading">État global</h2>
<small>JACK : <strong id="system-jack" data-system-state>Connexion…</strong></small><br>
<small>Transport : <strong id="system-transport" data-system-state>Connexion…</strong></small><br>
<small>SooperLooper : <strong id="system-sooperlooper" data-system-state>Connexion…</strong></small>
<small>Synchronisation : <strong id="system-sync">Évaluation…</strong></small>
</section>
<section class="transport-panel" aria-labelledby="transport-heading">
<h2 id="transport-heading">Transport JACK</h2>
<div class="transport-controls">
<button id="transport-play" type="button">Play</button>
<button id="transport-stop" type="button">Stop</button>
<div><label for="transport-tempo">Tempo (BPM)</label><input id="transport-tempo" type="number" min="0.1" max="300" step="0.1" value="120"></div>
<div><label for="transport-meter">Signature rythmique</label>{select_html("transport-meter", [(meter, meter) for meter in SUPPORTED_METERS], "4/4")}</div>
</div>
<div class="metronome-controls">
<label><input id="metronome-enabled" type="checkbox"> Métronome</label>
<details class="metronome-settings">
<summary>Réglages du métronome</summary>
<div class="metronome-settings-grid">
<label for="metronome-volume">Volume <output id="metronome-volume-value">35%</output></label>
<input id="metronome-volume" type="range" min="0" max="1" step="0.01" value="0.35">
<label for="metronome-subdivision">Subdivision</label>
<select id="metronome-subdivision">
<option value="1">Noires · 1 par temps</option>
<option value="2">Croches · 2 par temps</option>
<option value="4">Doubles croches · 4 par temps</option>
</select>
<label for="metronome-sound">Son du métronome</label>
<select id="metronome-sound">
<option value="woodblock" selected>Woodblock</option>
<option value="digital_beep">Digital Beep</option>
</select>
<label><input id="metronome-accent" type="checkbox" checked> Accentuer le premier temps</label>
</div>
</details>
<small id="metronome-status" aria-live="polite">État du métronome en attente.</small>
</div>
<p>Mesure <strong id="transport-bar">1</strong> · <span id="transport-state" aria-live="polite">Connexion…</span></p>
<details class="transport-diagnostic">
<summary>Diagnostic synchronisation</summary>
<p id="transport-diagnostic-status" aria-live="polite">Position JACK en attente.</p>
</details>
<div id="transport-timeline" class="transport-timeline" role="img" aria-label="Progression de la mesure">
{"".join('<span class="timeline-cell"></span>' for _ in range(8))}
</div>
<p id="transport-message" aria-live="polite"></p>
<small>Les changements de tempo et de signature pendant la lecture s’appliquent à la mesure suivante.</small>
</section>
<section class="transport-panel" aria-labelledby="sooperlooper-heading">
<h2 id="sooperlooper-heading">SooperLooper</h2>
<p>État du service : <strong id="sooperlooper-status" class="warning" aria-live="polite">Connexion…</strong></p>
<fieldset class="looper-mode">
<legend>Configuration standard</legend>
<p>Play Mode : <strong>MULTI</strong> · Source : <strong>JACK Transport</strong></p>
<label><input id="loop-sync" type="checkbox" checked disabled> SYNC global</label>
<small id="loop-sync-status" class="loop-sync-status" aria-live="polite">Profil SYNC en attente de confirmation moteur.</small>
</fieldset>
<div class="looper-grid">
{"".join(f'''<article class="looper-track" data-loop="{index}">
<header class="track-heading"><h3>Piste {index + 1}</h3><span id="loop-{index}-led" class="track-led" role="img" aria-label="État inconnu"></span></header>
<p class="track-state" id="loop-{index}-state" aria-live="polite">Connexion…</p>
<p class="track-timing"><span class="track-position">BAR —</span><span class="track-signature">—</span><span class="track-length">LOOP ? BAR</span></p>
<div class="looper-actions">
<button type="button" data-button="primary" disabled>—</button>
<button type="button" data-button="secondary" disabled>—</button>
</div>
</article>''' for index in range(MAX_WEB_LOOPS))}
</div>
<p id="sooperlooper-message" aria-live="polite"></p>
<small>Les commandes courtes restent contextuelles. Maintenir REC/PLAY/OVERDUB demande UNDO uniquement si le serveur le confirme; REDO n’est pas exposé. Maintenir MUTE n’efface rien: l’API actuelle n’offre pas de commande CLEAR distincte sûre.</small>
</section>
<section class="xrun-counter" aria-live="polite">
<strong>XRuns JACK : <span id="xrun-count">—</span></strong>
<span id="xrun-status" class="warning">Compteur en démarrage</span>
<small id="xrun-last">Dernière occurrence : aucune</small>
<ol id="xrun-history" class="xrun-history"></ol>
<button id="xrun-reset" type="button" disabled>Réinitialiser</button>
<small>Messages du journal JACK depuis le démarrage du web ou la dernière réinitialisation.</small>
</section>
<p>État du moteur JACK : <strong id="jack-status">{html.escape(service_status)}</strong></p>
<button id="jack-restart" type="button">Redémarrer JACK</button>
<p id="jack-action-status" aria-live="polite"></p>
{message_html}{error_html}{no_device}
<p class="warning">La détection des fréquences arrête brièvement JACK et peut interrompre l’audio ou les loops; appliquer les réglages redémarre aussi JACK.</p>
<form method="post" action="/apply">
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
<p id="sample-rate-status" class="warning" aria-live="polite">Fréquences connues affichées; la détection matérielle est facultative.</p>
<button id="detect-sample-rates" type="button">Détecter les fréquences</button>
<small>La détection peut interrompre brièvement JACK, le transport et les loops. Elle doit être lancée explicitement.</small>
<label>Périodes par buffer</label>{number_select("periods", (2, 3), settings["periods"])}
<p>Latence estimée du buffer par sens : <strong id="theoretical-latency" aria-live="polite">{initial_latency_text}</strong> ms</p>
<small>Estimation par sens : buffer × périodes / fréquence. Elle n’inclut pas les délais propres à l’interface, aux convertisseurs ou aux pilotes. Au redémarrage, JACK est vérifié; en cas d’échec, le journal du service est affiché.</small>
</fieldset>
<fieldset><legend>Monitoring direct</legend>
<label><input type="checkbox" name="software_monitor" {"checked" if settings["software_monitor"] else ""}>
Activer le monitoring direct.</label>
<small>Cette case active ou retire les connexions stéréo JACK (avec la latence du buffer). Pour éviter un chemin parallèle sans latence, le service maintient « Monitor Playback Volume » à zéro si la carte l’expose; son niveau initial est conservé dans la configuration, sans être réactivé automatiquement.</small>
</fieldset>
<button type="submit">Enregistrer et appliquer maintenant</button>
</form>
<p><small>Accès prévu au réseau local uniquement. Ne configurez pas de redirection du port 80 vers Internet.</small></p>
<script id="looper-data" type="application/json">{{"audio_cards":{json.dumps(audio_cards_by_id, ensure_ascii=False)},"capture_sources":{json.dumps(capture_sources_by_card, ensure_ascii=False)}}}</script>
<script src="/static/system-status.js?v=2"></script>
<script src="/static/transport.js"></script>
<script src="/static/sooperlooper-ui.js?v=1"></script>
<script src="/static/sooperlooper.js?v=18"></script>
<script src="/static/sample-rates.js"></script>
</body></html>"""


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
            "script-src 'self'"
            if csrf_token
            else "script-src 'none'"
        )
        self.send_header(
            "Content-Security-Policy",
            f"default-src 'self'; style-src 'self'; {script_policy}; "
            "form-action 'self'; frame-ancestors 'none'",
        )
        if csrf_token:
            self.send_header(
                "Set-Cookie",
                f"looper_pi_csrf={csrf_token}; HttpOnly; SameSite=Strict; Path=/",
            )
        self.end_headers()
        self.wfile.write(body)

    def send_static(self, path: str) -> None:
        static_dir = (Path(__file__).resolve().parent / "static").resolve()
        requested = (static_dir / path).resolve()
        try:
            requested.relative_to(static_dir)
        except ValueError:
            self.send_error(404)
            return
        if not requested.is_file():
            self.send_error(404)
            return
        content_type = (
            "text/css; charset=utf-8"
            if requested.suffix == ".css"
            else "text/javascript; charset=utf-8"
        )
        body = requested.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=300")
        self.send_header("X-Content-Type-Options", "nosniff")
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
        if WEB_SHUTDOWN_EVENT.is_set():
            self.send_error(503, "Server is shutting down")
            return
        request_url = urlsplit(self.path)
        path = request_url.path
        if handle_status_get(
            self,
            path,
            XRUN_COUNTER,
            SooperLooperClient,
            request_transport,
            request_metronome,
            LOOPER_MODE_MANAGER,
        ):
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
        )
        self.send_html(200, page, token)

    def do_POST(self) -> None:
        if WEB_SHUTDOWN_EVENT.is_set():
            self.send_error(503, "Server is shutting down")
            return
        path = urlsplit(self.path).path
        if handle_sooperlooper_post(
            self,
            path,
            confirm_sooperlooper_status,
            SooperLooperClient,
            LOOPER_MODE_MANAGER,
        ):
            return
        if handle_transport_post(
            self,
            path,
            request_transport,
            request_metronome,
            LOOPER_MODE_MANAGER,
        ):
            return
        if handle_audio_post(
            self,
            path,
            AUDIO_LIFECYCLE_MANAGER,
            XRUN_COUNTER,
        ):
            return
        if path != "/apply":
            self.send_error(404)
            return
        available_sample_rates = None
        try:
            form = self.read_secure_form()
            devices = discover_audio()
            previous_settings, _ = current_settings()
            settings = parse_form(
                form,
                devices,
                previous_settings["hardware_monitor_volumes"],
            )
            rate_result = AUDIO_LIFECYCLE_MANAGER.probe_sample_rates(
                str(settings["capture_device"]),
                str(settings["playback_device"]),
                int(settings["input_channels"]),
                int(settings["output_channels"]),
            )
            available_sample_rates = rate_result["rates"]
            if settings["sample_rate"] not in available_sample_rates:
                capture_rates = ", ".join(str(rate) for rate in rate_result["capture_rates"])
                playback_rates = ", ".join(str(rate) for rate in rate_result["playback_rates"])
                raise WebConfigurationError(
                    f"La fréquence {settings['sample_rate']} Hz n’est pas commune aux deux périphériques. "
                    f"Entrée: {capture_rates or 'aucune'} Hz; sortie: {playback_rates or 'aucune'} Hz."
                )
            saved_path = save_settings(settings)
            print(f"Saved audio settings to {saved_path}.", flush=True)
        except (UnicodeDecodeError, ValueError, WebConfigurationError, AudioSettingsError) as exc:
            try:
                devices, current, settings_error = self.load_page_data()
                page = render_page(
                    devices,
                    current,
                    secrets.token_urlsafe(24),
                    error=f"{exc}\n{settings_error or ''}".strip(),
                    available_sample_rates=available_sample_rates,
                )
                self.send_html(400, page, page_token(page))
            except WebConfigurationError as discovery_error:
                self.send_html(503, f"<!doctype html><meta charset=utf-8><h1>Erreur audio</h1><pre>{html.escape(str(discovery_error))}</pre>")
            return

        try:
            AUDIO_LIFECYCLE_MANAGER.apply_settings(settings)
        except WebConfigurationError as exc:
            token = secrets.token_urlsafe(24)
            page = render_page(
                devices,
                settings,
                token,
                error=f"Réglages enregistrés dans {saved_path}, mais leur application a échoué:\n{exc}",
                available_sample_rates=available_sample_rates,
            )
            self.send_html(503, page, token)
            return

        self.send_response(303)
        self.send_header("Location", "/?applied=1")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_sample_rate_probe(self) -> None:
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
            rates = AUDIO_LIFECYCLE_MANAGER.probe_sample_rates(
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


def request_web_shutdown(
    shutdown_requested: threading.Event,
    phrase_stop: threading.Event,
    maintenance_stop: threading.Event,
    sync_profile_worker: SyncProfileWorker,
) -> None:
    shutdown_requested.set()
    WEB_SHUTDOWN_EVENT.set()
    phrase_stop.set()
    maintenance_stop.set()
    sync_profile_worker.request_stop()


def main() -> int:
    host = WEB_HOST
    port = WEB_PORT
    try:
        server = ThreadingHTTPServer((host, port), AudioWebHandler)
    except OSError as exc:
        print(f"Could not start Looper Pi web configurator on {host}:{port}: {exc}")
        return 1
    print(f"Looper Pi audio configurator listening on http://{host}/", flush=True)
    WEB_SHUTDOWN_EVENT.clear()
    XRUN_COUNTER.start()
    phrase_stop = threading.Event()
    maintenance_stop = threading.Event()
    next_recording_play_poll = 0.0

    def reconcile_phrases() -> None:
        nonlocal next_recording_play_poll
        while not phrase_stop.is_set():
            LOOPER_MODE_MANAGER.reconcile_pending_phrase()
            now = time.monotonic()
            if now >= next_recording_play_poll:
                LOOPER_MODE_MANAGER.reconcile_pending_recording_plays()
                next_recording_play_poll = now + RECORDING_PLAY_POLL_INTERVAL
            phrase_stop.wait(0.05)

    def maintain_status() -> None:
        while not maintenance_stop.is_set():
            try:
                with LOOPER_MODE_MANAGER.operation_lock():
                    try:
                        transport_status = request_transport("status")
                    except (TransportClientError, OSError, RuntimeError) as exc:
                        transport_status = None
                        print(
                            "Status maintenance: JACK transport unavailable: "
                            f"{exc}",
                            flush=True,
                        )
                    try:
                        status = SooperLooperClient().status()
                        update_loop_timing(
                            status,
                            transport_status,
                            LOOPER_MODE_MANAGER,
                        )
                    except (
                        SooperLooperError,
                        OSError,
                        RuntimeError,
                        AttributeError,
                        KeyError,
                        TypeError,
                        ValueError,
                    ) as exc:
                        print(
                            "Status maintenance: SooperLooper unavailable: "
                            f"{exc}",
                            flush=True,
                        )
            except (OSError, RuntimeError) as exc:
                print(
                    f"Status maintenance could not acquire the OSC lock: {exc}",
                    flush=True,
                )
            try:
                LOOPER_MODE_MANAGER.reconcile_cycle_policy()
            except (
                OSError,
                RuntimeError,
                AttributeError,
                KeyError,
                TypeError,
                ValueError,
            ) as exc:
                print(f"Cycle policy reconciliation failed: {exc}", flush=True)
            maintenance_stop.wait(STATUS_MAINTENANCE_INTERVAL)

    phrase_thread = threading.Thread(
        target=reconcile_phrases,
        name="looper-pi-phrase-transition",
        daemon=False,
    )
    maintenance_thread = threading.Thread(
        target=maintain_status,
        name="looper-pi-status-maintenance",
        daemon=False,
    )
    sync_profile_worker = SyncProfileWorker(LOOPER_MODE_MANAGER)
    shutdown_requested = threading.Event()

    def request_shutdown(_signum, _frame) -> None:
        request_web_shutdown(
            shutdown_requested,
            phrase_stop,
            maintenance_stop,
            sync_profile_worker,
        )

    old_sigterm_handler = signal.signal(signal.SIGTERM, request_shutdown)
    try:
        old_sigint_handler = signal.signal(signal.SIGINT, request_shutdown)
    except ValueError:
        old_sigint_handler = signal.SIG_DFL

    phrase_thread.start()
    maintenance_thread.start()
    sync_profile_worker.start()
    server_thread = threading.Thread(
        target=server.serve_forever,
        name="looper-pi-http-server",
        kwargs={"poll_interval": 0.25},
        daemon=True,
    )
    server_thread.start()
    try:
        while not shutdown_requested.wait(0.1):
            pass
    finally:
        WEB_SHUTDOWN_EVENT.set()
        shutdown_requested.set()
        phrase_stop.set()
        maintenance_stop.set()
        sync_profile_worker.request_stop()
        server.shutdown()
        server_thread.join()
        phrase_stop.set()
        maintenance_stop.set()
        shutdown_deadline = time.monotonic() + SYNC_PROFILE_STOP_GRACE
        phrase_thread.join(timeout=max(0.0, shutdown_deadline - time.monotonic()))
        maintenance_thread.join(
            timeout=max(0.0, shutdown_deadline - time.monotonic())
        )
        sync_profile_worker.stop(
            timeout=max(0.0, shutdown_deadline - time.monotonic())
        )
        server.server_close()
        XRUN_COUNTER.stop()
        signal.signal(signal.SIGTERM, old_sigterm_handler)
        signal.signal(signal.SIGINT, old_sigint_handler)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())