#!/usr/bin/env python3
"""Small local web configurator for the JACK2 ALSA backend."""

from __future__ import annotations

import html
import http.cookies
import json
import re
import secrets
import subprocess
import sys
import threading
import time
from collections.abc import Collection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TypedDict
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "audio"))

from audio_settings import (
    AudioSettingsError,
    SUPPORTED_BUFFER_SIZES,
    SUPPORTED_SAMPLE_RATES,
    alsa_card_id,
    friendly_alsa_label,
    parse_capture_source_controls,
    parse_alsa_devices,
    parse_simple_controls,
    parse_udev_properties,
    probe_alsa_sample_rates,
    save_settings,
    set_capture_source,
    settings_path,
    validate_saved_settings,
)

MAX_POST_SIZE = 16384
WEB_HOST = "0.0.0.0"
WEB_PORT = 80
JACK_READY_TIMEOUT = 15.0
JACK_READY_POLL_INTERVAL = 0.25
SAMPLE_RATE_CACHE_TTL = 300.0
AUDIO_PROBE_LOCK = threading.Lock()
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
    "input_mixer_control": "",
    "input_level": 100,
    "input_source_control": "",
    "input_source": "",
    "output_mixer_control": "",
    "output_level": 100,
    "software_monitor": False,
    "hardware_monitor_control": "",
    "hardware_monitor_side": "capture",
    "hardware_monitor_enabled": False,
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


def list_devices(command: str) -> list[dict[str, object]]:
    result = run_command([command, "-l"])
    return parse_alsa_devices(result.stdout)


def mixer_features(card_id: str, side: str) -> tuple[list[str], list[str]]:
    if side not in ("capture", "playback"):
        raise WebConfigurationError(f"Unsupported ALSA mixer direction: {side}")
    controls = parse_simple_controls(
        run_command(["amixer", "-c", card_id, "scontrols"]).stdout
    )
    volume_controls = []
    monitor_switches = []
    volume_capability = "cvolume" if side == "capture" else "pvolume"
    for control in controls:
        try:
            details = run_command(["amixer", "-c", card_id, "sget", control]).stdout
        except WebConfigurationError:
            continue
        if volume_capability in details and re.search(
            r"\[\s*-?\d+(?:\.\d+)?%\s*\]", details
        ):
            volume_controls.append(control)
        if "monitor" in control.lower() and re.search(r"\[(?:on|off)\]", details, re.IGNORECASE):
            monitor_switches.append(control)
    return volume_controls, monitor_switches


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


def discover_audio() -> dict[str, object]:
    capture_devices = list_devices("arecord")
    playback_devices = list_devices("aplay")
    add_friendly_audio_labels(capture_devices + playback_devices)
    capture_controls: dict[str, list[str]] = {}
    playback_controls: dict[str, list[str]] = {}
    capture_sources: dict[str, list[dict[str, object]]] = {}
    hardware_monitor_controls: list[dict[str, str]] = []

    for device in capture_devices:
        card_id = str(device["card_id"])
        if card_id not in capture_sources:
            output = run_command(["amixer", "-c", card_id, "contents"]).stdout
            capture_sources[card_id] = parse_capture_source_controls(output)

    for side, devices, level_controls in (
        ("capture", capture_devices, capture_controls),
        ("playback", playback_devices, playback_controls),
    ):
        for device in devices:
            card_id = str(device["card_id"])
            if card_id in level_controls:
                continue
            volume_controls, monitor_switches = mixer_features(card_id, side)
            level_controls[card_id] = volume_controls
            for control in monitor_switches:
                hardware_monitor_controls.append(
                    {"control": control, "side": side, "card_id": card_id}
                )

    return {
        "capture_devices": capture_devices,
        "playback_devices": playback_devices,
        "capture_controls": capture_controls,
        "playback_controls": playback_controls,
        "capture_sources": capture_sources,
        "hardware_monitor_controls": hardware_monitor_controls,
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


def parse_form(form: dict[str, list[str]], devices: dict[str, object]) -> dict[str, object]:
    capture_device = field(form, "capture_device")
    playback_device = field(form, "playback_device")
    capture_by_name = {
        str(device["alsa_name"]): device for device in devices["capture_devices"]
    }
    playback_by_name = {
        str(device["alsa_name"]): device for device in devices["playback_devices"]
    }
    if capture_device not in capture_by_name:
        raise WebConfigurationError("Selected capture device is not currently available.")
    if playback_device not in playback_by_name:
        raise WebConfigurationError("Selected playback device is not currently available.")

    capture_card = alsa_card_id(capture_device)
    playback_card = alsa_card_id(playback_device)
    capture_controls = devices["capture_controls"].get(capture_card, [])
    playback_controls = devices["playback_controls"].get(playback_card, [])
    input_control = field(form, "input_mixer_control")
    output_control = field(form, "output_mixer_control")
    if input_control and input_control not in capture_controls:
        raise WebConfigurationError("Selected input mixer control is not available on that card.")
    if output_control and output_control not in playback_controls:
        raise WebConfigurationError("Selected output mixer control is not available on that card.")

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
        source_controls = devices.get("capture_sources", {}).get(capture_card, [])
        if not any(
            item["control"] == input_source_control
            and any(option["label"] == input_source for option in item["items"])
            for item in source_controls
        ):
            raise WebConfigurationError("Selected ALSA capture source is not available on that card.")

    monitor_target = field(form, "hardware_monitor_target")
    if monitor_target:
        monitor_side, separator, monitor_control = monitor_target.partition("|")
        if not separator:
            raise WebConfigurationError("Selected hardware-monitor switch is malformed.")
    else:
        monitor_side, monitor_control = "capture", ""
    monitor_control_enabled = "hardware_monitor_enabled" in form
    valid_monitors = devices["hardware_monitor_controls"]
    if monitor_control:
        if not any(
            item["control"] == monitor_control and item["side"] == monitor_side
            for item in valid_monitors
        ):
            raise WebConfigurationError("Selected hardware-monitor switch is unavailable.")
    elif monitor_control_enabled:
        raise WebConfigurationError("Hardware monitoring is enabled but the card has no usable monitor switch.")

    settings = {
        "capture_device": capture_device,
        "playback_device": playback_device,
        "input_channels": parse_integer(field(form, "input_channels"), "Input channels", {1, 2}),
        "output_channels": parse_integer(field(form, "output_channels"), "Output channels", {1, 2}),
        "sample_rate": parse_integer(
            field(form, "sample_rate"), "Sample rate", SUPPORTED_SAMPLE_RATES
        ),
        "buffer_size": parse_integer(
            field(form, "buffer_size"), "Buffer size", SUPPORTED_BUFFER_SIZES
        ),
        "periods": parse_integer(field(form, "periods"), "Period count", {2, 3}),
        "input_mixer_control": input_control,
        "input_level": parse_integer(field(form, "input_level"), "Input level", range(101)),
        "input_source_control": input_source_control,
        "input_source": input_source,
        "output_mixer_control": output_control,
        "output_level": parse_integer(field(form, "output_level"), "Output level", range(101)),
        "software_monitor": "software_monitor" in form,
        "hardware_monitor_control": monitor_control,
        "hardware_monitor_side": monitor_side,
        "hardware_monitor_enabled": monitor_control_enabled,
    }
    return validate_saved_settings(settings)


def apply_mixer_settings(settings: dict[str, object]) -> None:
    for side, device_field, control_field, level_field in (
        ("input", "capture_device", "input_mixer_control", "input_level"),
        ("output", "playback_device", "output_mixer_control", "output_level"),
    ):
        control = settings[control_field]
        if control:
            card_id = alsa_card_id(str(settings[device_field]))
            run_command(
                ["amixer", "-c", card_id, "sset", str(control), f"{settings[level_field]}%"]
            )
            print(f"Applied {side} mixer level on {card_id}:{control}.", flush=True)

    if settings["input_source_control"]:
        try:
            set_capture_source(
                alsa_card_id(str(settings["capture_device"])),
                str(settings["input_source_control"]),
                str(settings["input_source"]),
            )
        except AudioSettingsError as exc:
            raise WebConfigurationError(str(exc)) from exc

    monitor_control = settings["hardware_monitor_control"]
    if monitor_control:
        device_field = (
            "capture_device"
            if settings["hardware_monitor_side"] == "capture"
            else "playback_device"
        )
        card_id = alsa_card_id(str(settings[device_field]))
        monitor_state = "on" if settings["hardware_monitor_enabled"] else "off"
        run_command(
            ["amixer", "-c", card_id, "sset", str(monitor_control), monitor_state]
        )
        print(f"Set hardware monitor {card_id}:{monitor_control} {monitor_state}.", flush=True)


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
                timeout=2,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WebConfigurationError(f"Could not check JACK audio ports: {exc}") from exc
        if ports.returncode == 0:
            available_ports = set(ports.stdout.splitlines())
            if {"system:capture_1", "system:playback_1"}.issubset(available_ports):
                return
        if time.monotonic() >= deadline:
            failure = (
                "JACK did not expose audio capture and playback ports within "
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
    with AUDIO_PROBE_LOCK:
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
    with AUDIO_PROBE_LOCK:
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
    capture_sources_by_device: dict[str, list[dict[str, object]]],
    mixer_controls_by_device: dict[str, dict[str, list[dict[str, str]]]],
) -> str:
    script = """<script>
(() => {
    const xrunCount = document.getElementById("xrun-count");
    const xrunStatus = document.getElementById("xrun-status");
    const xrunReset = document.getElementById("xrun-reset");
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

    const form = document.querySelector('form[action="/apply"]');
    const capture = form.querySelector('[name="capture_device"]');
    const inputSource = form.querySelector('[name="input_source"]');
    const inputMixer = form.querySelector('[name="input_mixer_control"]');
    const playback = form.querySelector('[name="playback_device"]');
    const outputMixer = form.querySelector('[name="output_mixer_control"]');
    const inputChannels = form.querySelector('[name="input_channels"]');
    const outputChannels = form.querySelector('[name="output_channels"]');
    const sampleRate = form.querySelector('[name="sample_rate"]');
    const status = document.getElementById("sample-rate-status");
    const applyButton = form.querySelector('button[type="submit"]');
    const controls = [capture, playback, inputChannels, outputChannels];
    const captureSourcesByDevice = __CAPTURE_SOURCES__;
    const mixerControlsByDevice = __MIXER_CONTROLS__;
    let verifiedKey = "";
    let requestId = 0;

    function updateInputSources() {
        const previousValue = inputSource.value;
        const options = captureSourcesByDevice[capture.value] || [];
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

    function updateMixerControl(select, options, blankLabel) {
        const previousValue = select.value;
        select.replaceChildren();
        const blank = document.createElement("option");
        blank.value = "";
        blank.textContent = blankLabel;
        select.append(blank);
        for (const control of options) {
            const option = document.createElement("option");
            option.value = control.value;
            option.textContent = control.label;
            select.append(option);
        }
        select.value = options.some(control => control.value === previousValue)
            ? previousValue
            : "";
    }

    function updateInputMixer() {
        const options = mixerControlsByDevice[capture.value];
        updateMixerControl(
            inputMixer,
            options ? options.input : [],
            "Aucun contrôle sélectionné"
        );
    }

    function updateOutputMixer() {
        const options = mixerControlsByDevice[playback.value];
        updateMixerControl(
            outputMixer,
            options ? options.output : [],
            "Aucun contrôle sélectionné"
        );
    }

    function currentKey() {
        return JSON.stringify([
            capture.value,
            playback.value,
            inputChannels.value,
            outputChannels.value
        ]);
    }

    form.querySelectorAll('input[type="range"]').forEach(range => {
        range.addEventListener("input", () => {
            const output = range.previousElementSibling.querySelector("output");
            if (output) output.value = `${range.value}%`;
        });
    });

    async function detectSampleRates() {
        const key = currentKey();
        verifiedKey = "";
        requestId += 1;
        const currentRequest = requestId;

        if (!capture.value || !playback.value) {
            sampleRate.disabled = true;
            applyButton.disabled = true;
            status.className = "warning";
            status.textContent = "Sélectionnez une entrée et une sortie pour détecter les fréquences compatibles.";
            return;
        }

        controls.forEach(control => { control.disabled = true; });
        sampleRate.disabled = true;
        applyButton.disabled = true;
        status.className = "warning";
        status.textContent = "Détection ALSA en cours; JACK peut être brièvement arrêté puis relancé.";

        try {
            const body = new URLSearchParams({
                csrf_token: csrfToken,
                capture_device: capture.value,
                playback_device: playback.value,
                input_channels: inputChannels.value,
                output_channels: outputChannels.value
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
            status.textContent = `Fréquences communes détectées: ${result.rates
                .map(rate => `${new Intl.NumberFormat("fr-FR").format(rate)} Hz`)
                .join(", ")}.`;
        } catch (error) {
            if (currentRequest !== requestId) return;
            status.className = "error";
            status.textContent = error.message;
        } finally {
            if (currentRequest === requestId) {
                controls.forEach(control => { control.disabled = false; });
                applyButton.disabled = !verifiedKey || verifiedKey !== currentKey();
            }
        }
    }

    capture.addEventListener("change", () => {
        updateInputSources();
        updateInputMixer();
        detectSampleRates();
    });
    playback.addEventListener("change", () => {
        updateOutputMixer();
        detectSampleRates();
    });
    [inputChannels, outputChannels].forEach(
        control => control.addEventListener("change", detectSampleRates)
    );
    form.addEventListener("submit", event => {
        if (!verifiedKey || verifiedKey !== currentKey()) {
            event.preventDefault();
            detectSampleRates();
        }
    });

    if (capture.value && playback.value) {
        updateInputSources();
        updateInputMixer();
        updateOutputMixer();
        detectSampleRates();
    } else {
        updateInputSources();
        updateInputMixer();
        updateOutputMixer();
        sampleRate.disabled = true;
        applyButton.disabled = true;
        status.className = "warning";
        status.textContent = "Sélectionnez une entrée et une sortie pour détecter les fréquences compatibles.";
    }
})();
</script>"""
    source_json = json.dumps(capture_sources_by_device).replace("<", "\\u003c")
    mixer_json = json.dumps(mixer_controls_by_device).replace("<", "\\u003c")
    return script.replace("__CSRF_TOKEN__", json.dumps(csrf_token)).replace(
        "__CAPTURE_SOURCES__", source_json
    ).replace(
        "__MIXER_CONTROLS__", mixer_json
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


def friendly_mixer_control_label(control: str, side: str) -> str:
    labels = {
        ("PCM", "capture"): "PCM — niveau de capture",
        ("PCM", "playback"): "PCM — volume de lecture",
        ("Monitor", "playback"): "Monitor — niveau de mixage ALSA",
        ("PCM Playback Volume", "playback"): "PCM — volume de lecture",
        ("Monitor Playback Volume", "playback"): "Monitor — niveau de mixage ALSA",
        ("PCM Capture Volume", "capture"): "PCM — niveau de capture",
    }
    return labels.get((control, side), control)


def render_page(
    devices: dict[str, object],
    settings: dict[str, object],
    csrf_token: str,
    message: str = "",
    error: str = "",
    available_sample_rates: list[int] | None = None,
) -> str:
    capture_options = [
        (str(device["alsa_name"]), str(device["label"]))
        for device in devices["capture_devices"]
    ]
    playback_options = [
        (str(device["alsa_name"]), str(device["label"]))
        for device in devices["playback_devices"]
    ]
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
    input_control_options = [
        (control, friendly_mixer_control_label(control, "capture"))
        for control in devices["capture_controls"].get(capture_card, [])
    ]
    output_control_options = [
        (control, friendly_mixer_control_label(control, "playback"))
        for control in devices["playback_controls"].get(playback_card, [])
    ]
    mixer_controls_by_device: dict[
        str, dict[str, list[dict[str, str]]]
    ] = {}
    for side, device_list, card_controls in (
        ("input", devices["capture_devices"], devices["capture_controls"]),
        ("output", devices["playback_devices"], devices["playback_controls"]),
    ):
        for device in device_list:
            device_name = str(device["alsa_name"])
            card_id = str(device.get("card_id") or alsa_card_id(device_name))
            mixer_controls_by_device.setdefault(
                device_name, {"input": [], "output": []}
            )[side] = [
                {
                    "value": control,
                    "label": friendly_mixer_control_label(
                        control, "capture" if side == "input" else "playback"
                    ),
                }
                for control in card_controls.get(card_id, [])
            ]
    capture_sources_by_device: dict[str, list[dict[str, object]]] = {}
    for device in devices["capture_devices"]:
        device_name = str(device["alsa_name"])
        card_id = str(device.get("card_id") or alsa_card_id(device_name))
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
        if device_name == str(settings["capture_device"]):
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
        capture_sources_by_device[device_name] = choices
    input_source_options = [
        (str(option["value"]), str(option["label"]))
        for option in capture_sources_by_device.get(
            str(settings["capture_device"]), []
        )
    ]
    selected_input_source = next(
        (
            str(option["value"])
            for option in capture_sources_by_device.get(
                str(settings["capture_device"]), []
            )
            if option["selected"]
        ),
        "",
    )
    monitor_options = [
        (
            f"{item['side']}|{item['control']}",
            f"{item['side']} card {item['card_id']}: {item['control']}",
        )
        for item in devices["hardware_monitor_controls"]
    ]
    saved_monitor = (
        f"{settings['hardware_monitor_side']}|{settings['hardware_monitor_control']}"
        if settings["hardware_monitor_control"]
        else ""
    )
    monitor_side, monitor_control = (
        saved_monitor.split("|", 1) if saved_monitor else ("capture", "")
    )
    monitor_options = [
        (value, label) for value, label in monitor_options
    ]
    hardware_available = bool(monitor_options)
    sample_rates = (
        available_sample_rates
        if available_sample_rates is not None
        else tuple(sorted(SUPPORTED_SAMPLE_RATES))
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
    if not devices["capture_devices"] or not devices["playback_devices"]:
        no_device = (
            "<p class=\"error\">Aucun périphérique ALSA de capture ou de lecture n’a été détecté. "
            "Connectez l’interface audio puis rechargez cette page.</p>"
        )
    else:
        no_device = ""

    return f"""<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Looper Pi — Audio</title>
<style>
body{{font:16px system-ui,sans-serif;max-width:760px;margin:2rem auto;padding:0 1rem;background:#111827;color:#f3f4f6}}
fieldset{{border:1px solid #4b5563;border-radius:10px;margin:1rem 0;padding:1rem}}
label{{display:block;margin:.8rem 0 .25rem}}select,input{{box-sizing:border-box;width:100%;padding:.55rem;border-radius:6px;border:1px solid #6b7280}}
input[type=range],input[type=checkbox]{{width:auto}}button{{padding:.8rem 1.2rem;background:#16a34a;color:white;border:0;border-radius:7px;font-weight:700}}
.xrun-counter{{display:flex;align-items:center;gap:.8rem;flex-wrap:wrap;padding:.65rem .8rem;border:1px solid #4b5563;border-radius:8px}}
.xrun-counter button{{padding:.45rem .75rem;background:#374151}}
.warning{{color:#fbbf24}}.success{{color:#86efac}}.error{{color:#fecaca;white-space:pre-wrap}}
small{{color:#cbd5e1}}.row{{display:grid;grid-template-columns:1fr 1fr;gap:1rem}}
@media(max-width:600px){{.row{{grid-template-columns:1fr}}}}
</style>
</head>
<body>
<h1>Looper Pi — configuration audio</h1>
<section class="xrun-counter" aria-live="polite">
<strong>XRuns JACK : <span id="xrun-count">—</span></strong>
<span id="xrun-status" class="warning">Compteur en démarrage</span>
<button id="xrun-reset" type="button" disabled>Réinitialiser</button>
<small>Messages du journal JACK depuis le démarrage du web ou la dernière réinitialisation.</small>
</section>
<p>État du moteur JACK : <strong>{html.escape(service_status)}</strong></p>
{message_html}{error_html}{no_device}
<p class="warning">La détection des fréquences arrête brièvement JACK et peut interrompre l’audio ou les loops; appliquer les réglages redémarre aussi JACK.</p>
<form method="post" action="/apply">
<input type="hidden" name="csrf_token" value="{html.escape(csrf_token, quote=True)}">
<fieldset><legend>Périphériques et canaux</legend>
<label for="capture_device">Carte / entrée ALSA</label>
{select_html("capture_device", capture_options, str(settings["capture_device"]), "Choisir l’entrée")}
<label for="input_source">Source physique d’entrée</label>
{select_html("input_source", input_source_options, selected_input_source, "Aucun sélecteur ALSA de source détecté")}
<small>Ce choix provient du sélecteur exposé par le pilote. Sur la UX1 : Microphone, Line In, Guitar In ou Instrument + microphone.</small>
<label for="playback_device">Carte / sortie ALSA</label>
{select_html("playback_device", playback_options, str(settings["playback_device"]), "Choisir la sortie")}
<small>Les jacks physiques (Line Out / Headphones) ne sont sélectionnables séparément que si le pilote ALSA les expose comme sorties distinctes.</small>
<div class="row"><div><label>Entrée</label>{number_select("input_channels", (1, 2), settings["input_channels"], {1: "Mono (1 canal)", 2: "Stéréo (2 canaux)"})}</div>
<div><label>Sortie</label>{number_select("output_channels", (1, 2), settings["output_channels"], {1: "Mono (1 canal)", 2: "Stéréo (2 canaux)"})}</div></div>
</fieldset>
<fieldset><legend>JACK et latence</legend>
<div class="row"><div><label>Fréquence</label>{number_select("sample_rate", tuple(sample_rates), settings["sample_rate"], {rate: f"{rate:,}".replace(",", " ") + " Hz" for rate in sample_rates})}</div>
<div><label>Taille du buffer (frames)</label>{number_select("buffer_size", tuple(sorted(SUPPORTED_BUFFER_SIZES)), settings["buffer_size"])}</div></div>
<p id="sample-rate-status" class="warning" aria-live="polite"></p>
<label>Periods / buffer</label>{number_select("periods", (2, 3), settings["periods"])}
<small>16 et 32 frames sont des réglages expérimentaux et peuvent ne pas être pris en charge. À l’application, JACK est vérifié; une erreur de démarrage affiche le journal du service. Même si JACK démarre, vérifiez l’absence de xruns avec votre interface.</small>
</fieldset>
<fieldset><legend>Niveaux ALSA (pas le choix des prises)</legend>
<div class="row"><div><label>Contrôle de niveau d’entrée</label>{select_html("input_mixer_control", input_control_options, str(settings["input_mixer_control"]), "Aucun contrôle sélectionné")}
<label>Niveau d’entrée: <output>{settings["input_level"]}%</output></label><input type="range" min="0" max="100" name="input_level" value="{settings["input_level"]}">
<small>PCM/Monitor sont des contrôles de niveau ALSA, pas des entrées ou sorties physiques.</small></div>
<div><label>Contrôle de niveau de sortie</label>{select_html("output_mixer_control", output_control_options, str(settings["output_mixer_control"]), "Aucun contrôle sélectionné")}
<label>Niveau de sortie: <output>{settings["output_level"]}%</output></label><input type="range" min="0" max="100" name="output_level" value="{settings["output_level"]}">
<small>PCM règle la lecture; Monitor règle le retour direct exposé par la carte.</small></div></div>
</fieldset>
<fieldset><legend>Monitoring direct</legend>
<label><input type="checkbox" name="software_monitor" {"checked" if settings["software_monitor"] else ""}>
Monitoring logiciel JACK (route les entrées directement vers les sorties, avec la latence du buffer)</label>
<label>Contrôle matériel ALSA de monitoring</label>
{select_html("hardware_monitor_target", monitor_options, saved_monitor, "Aucun interrupteur matériel détecté")}
<label><input type="checkbox" name="hardware_monitor_enabled" {"checked" if settings["hardware_monitor_enabled"] else ""} {"disabled" if not hardware_available else ""}>
Activer le contrôle matériel sélectionné (si la carte l’expose)</label>
<small>Seuls les interrupteurs ALSA dont le nom contient « monitor » sont proposés. Aucun contrôle matériel non vérifié n’est supposé.</small>
</fieldset>
<button type="submit">Enregistrer et appliquer maintenant</button>
</form>
<p><small>Accès prévu au réseau local uniquement. Ne configurez pas de redirection du port 80 vers Internet.</small></p>
{sample_rate_detection_script(
    csrf_token, capture_sources_by_device, mixer_controls_by_device
)}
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
        path = urlsplit(self.path).path
        if path == "/xruns":
            self.send_json(200, XRUN_COUNTER.snapshot())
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
        page = render_page(
            devices,
            settings,
            token,
            error=settings_error or "",
            available_sample_rates=sample_rates,
        )
        self.send_html(200, page, token)

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path == "/xruns/reset":
            try:
                self.read_secure_form()
            except (UnicodeDecodeError, ValueError, WebConfigurationError) as exc:
                self.send_json(400, {"error": str(exc)})
                return
            self.send_json(200, XRUN_COUNTER.reset())
            return
        if path == "/sample-rates":
            self.do_sample_rate_probe()
            return
        if path != "/apply":
            self.send_error(404)
            return
        available_sample_rates = None
        try:
            form = self.read_secure_form()
            devices = discover_audio()
            settings = parse_form(form, devices)
            rate_result = detect_common_sample_rates(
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
            apply_mixer_settings(settings)
            restart_audio_service()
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

        token = secrets.token_urlsafe(24)
        page = render_page(
            devices,
            settings,
            token,
            message="Réglages enregistrés et moteur JACK redémarré avec succès.",
            available_sample_rates=available_sample_rates,
        )
        self.send_html(200, page, token)

    def do_sample_rate_probe(self) -> None:
        try:
            form = self.read_secure_form()
            capture_device = field(form, "capture_device")
            playback_device = field(form, "playback_device")
            input_channels = parse_integer(
                field(form, "input_channels"), "Input channels", {1, 2}
            )
            output_channels = parse_integer(
                field(form, "output_channels"), "Output channels", {1, 2}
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


def main() -> int:
    host = WEB_HOST
    port = WEB_PORT
    try:
        server = ThreadingHTTPServer((host, port), AudioWebHandler)
    except OSError as exc:
        print(f"Could not start Looper Pi web configurator on {host}:{port}: {exc}")
        return 1
    print(f"Looper Pi audio configurator listening on http://{host}/", flush=True)
    XRUN_COUNTER.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        XRUN_COUNTER.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())