#!/usr/bin/env python3
"""Independent JACK metronome client driven by the existing transport timebase."""

from __future__ import annotations

import math
import signal
import socket
import threading
import time
from array import array
import ctypes
from pathlib import Path
from typing import Any

from jack_transport_api import JackPosition, JackTransportAPI
from metronome_protocol import (
    MetronomeSettings,
    MetronomeValidationError,
    load_settings,
    metronome_socket_path,
    prepare_socket,
    read_request,
    save_settings,
    send_response,
)


RECONNECT_INTERVAL = 2.0
WOODBLOCK_DURATION_SECONDS = 0.035
BEEP_DURATION_SECONDS = 0.025


class MetronomeEngine:
    """Bounded sample scheduler for a JACK process callback."""

    def __init__(
        self,
        settings: MetronomeSettings,
        sample_rate: float,
    ) -> None:
        self._settings = settings
        self._sample_rate = float(sample_rate)
        self._woodblock_accent = self._make_woodblock(True)
        self._woodblock_normal = self._make_woodblock(False)
        self._beep_accent = self._make_beep(True)
        self._beep_normal = self._make_beep(False)
        self._last_bar = 0
        self._last_beat = 0
        self._last_tick = 0
        self._last_tempo = 0.0
        self._last_beats_per_bar = 0.0
        self._last_beat_type = 0.0
        self._last_transport_state = -1
        self._last_click = "none"
        self._last_frame = -1
        self._accent_count = 0

    def _normalize_click(self, click: array) -> array:
        peak = max(abs(value) for value in click)
        if peak <= 0.0:
            return click
        scale = 0.45 / peak
        for sample in range(len(click)):
            click[sample] *= scale
        click[-1] = 0.0
        return click

    def _make_woodblock(self, accent: bool) -> array:
        sample_count = max(
            1,
            int(self._sample_rate * WOODBLOCK_DURATION_SECONDS),
        )
        click = array("f", [0.0]) * sample_count
        for sample in range(sample_count):
            time_seconds = sample / self._sample_rate
            attack = 1.0 - math.exp(-time_seconds * 180.0)
            body = (
                math.sin(2.0 * math.pi * 520.0 * time_seconds)
                * math.exp(-time_seconds * 48.0)
                + 0.55
                * math.sin(2.0 * math.pi * 780.0 * time_seconds)
                * math.exp(-time_seconds * 72.0)
                + 0.25
                * math.sin(2.0 * math.pi * 1240.0 * time_seconds)
                * math.exp(-time_seconds * 98.0)
            )
            transient = (
                math.sin(2.0 * math.pi * 2300.0 * time_seconds)
                * math.exp(-time_seconds * 190.0)
            )
            amplitude = 1.18 if accent else 1.0
            click[sample] = amplitude * attack * (0.72 * body + 0.28 * transient)
        return self._normalize_click(click)

    def _make_beep(self, accent: bool) -> array:
        sample_count = max(1, int(self._sample_rate * BEEP_DURATION_SECONDS))
        click = array("f", [0.0]) * sample_count
        frequency = 920.0 if accent else 760.0
        amplitude = 1.12 if accent else 1.0
        for sample in range(sample_count):
            time_seconds = sample / self._sample_rate
            attack = 1.0 - math.exp(-time_seconds * 130.0)
            decay = math.exp(-time_seconds * 45.0)
            click[sample] = (
                amplitude
                * attack
                * decay
                * math.sin(2.0 * math.pi * frequency * time_seconds)
            )
        return self._normalize_click(click)

    def set_settings(self, settings: MetronomeSettings) -> None:
        self._settings = settings

    def _zero(self, output_1, output_2, nframes: int) -> None:
        for sample in range(nframes):
            output_1[sample] = 0.0
            output_2[sample] = 0.0

    def render_block(
        self,
        nframes: int,
        position: Any,
        transport_state: int,
        position_bbt: int,
        rolling_state: int,
        output_1,
        output_2,
    ) -> None:
        self._zero(output_1, output_2, nframes)
        settings = self._settings
        if (
            transport_state == rolling_state
            and bool(int(position.valid) & position_bbt)
        ):
            self._last_transport_state = transport_state
            self._last_bar = int(position.bar)
            self._last_beat = int(position.beat)
            self._last_tick = int(position.tick)
            self._last_tempo = float(position.beats_per_minute)
            self._last_beats_per_bar = float(position.beats_per_bar)
            self._last_beat_type = float(position.beat_type)
        if (
            not settings.enabled
            or transport_state != rolling_state
            or not bool(int(position.valid) & position_bbt)
        ):
            self._last_frame = -1
            return

        frame_rate = self._sample_rate
        tempo = float(position.beats_per_minute)
        ticks_per_beat = float(position.ticks_per_beat)
        beats_per_bar = float(position.beats_per_bar)
        if (
            not math.isfinite(frame_rate)
            or frame_rate <= 0.0
            or not math.isfinite(tempo)
            or tempo <= 0.0
            or not math.isfinite(ticks_per_beat)
            or ticks_per_beat <= 0.0
            or not math.isfinite(beats_per_bar)
            or beats_per_bar <= 0.0
        ):
            return

        frame = int(position.frame)
        if frame == self._last_frame:
            return
        self._last_frame = frame
        bar = int(position.bar)
        beat = int(position.beat)
        tick_double = float(position.tick_double)
        if not math.isfinite(tick_double):
            tick_double = float(position.tick)
        tick = int(tick_double)
        bar_ticks = beats_per_bar * ticks_per_beat
        current_tick = (beat - 1) * ticks_per_beat + tick_double
        interval_ticks = ticks_per_beat / settings.subdivision
        next_tick = current_tick
        remainder = current_tick % interval_ticks
        if remainder > 0.001:
            next_tick += interval_ticks - remainder

        frames_per_tick = frame_rate * 60.0 / (tempo * ticks_per_beat)
        frames_to_next = (next_tick - current_tick) * frames_per_tick
        volume = settings.volume
        while frames_to_next < nframes:
            event_frame = int(frames_to_next + 0.5)
            event_tick = next_tick
            event_tick_in_bar = event_tick % bar_ticks
            is_accent = (
                settings.accent_first
                and event_tick_in_bar < 0.001
            )
            if settings.sound == "digital_beep":
                click = (
                    self._beep_accent
                    if is_accent
                    else self._beep_normal
                )
            else:
                click = (
                    self._woodblock_accent
                    if is_accent
                    else self._woodblock_normal
                )
            click_length = len(click)
            for sample in range(click_length):
                output_frame = event_frame + sample
                if output_frame >= nframes:
                    break
                value = click[sample] * volume
                output_1[output_frame] += value
                output_2[output_frame] += value
            self._last_click = "accent" if is_accent else "normal"
            if is_accent:
                self._accent_count += 1
            self._last_bar = bar
            self._last_beat = beat
            self._last_tick = int(event_tick_in_bar)
            next_tick += interval_ticks
            frames_to_next += interval_ticks * frames_per_tick


    def status(self) -> dict[str, object]:
        return {
            "enabled": self._settings.enabled,
            "volume": self._settings.volume,
            "subdivision": self._settings.subdivision,
            "accent_first": self._settings.accent_first,
            "sound": self._settings.sound,
            "transport_state": self._last_transport_state,
            "bar": self._last_bar,
            "beat": self._last_beat,
            "tick": self._last_tick,
            "tempo": self._last_tempo,
            "meter": (
                f"{int(self._last_beats_per_bar)}"
                f"/{int(self._last_beat_type)}"
            ),
            "last_click": self._last_click,
            "accent_count": self._accent_count,
        }


class MetronomeJackClient:
    """Own JACK client that queries the existing transport timebase."""

    def __init__(
        self,
        jack_module: Any,
        settings: MetronomeSettings,
        shutdown_event: threading.Event | None = None,
    ) -> None:
        self._jack = jack_module
        self._settings = settings
        self._shutdown_event = shutdown_event or threading.Event()
        self._client = None
        self._transport_api = None
        self._engine = None
        self._position = JackPosition()
        self._position_pointer = ctypes.pointer(self._position)
        self._frame_rate = 0.0
        self._last_error = "Connexion JACK métronome en attente."
        self._callback_error = False
        self._last_callback_state = -1
        self._last_callback_valid = 0
        self._last_callback_frame = -1

    def connect(self) -> None:
        client = self._jack.Client(
            "LooperPiMetronome",
            no_start_server=True,
        )
        try:
            client.set_shutdown_callback(self._jack_shutdown)
            client.set_process_callback(self._process)
            client.outports.register("out_1")
            client.outports.register("out_2")
            transport_api = JackTransportAPI(self._jack, client)
            engine = MetronomeEngine(self._settings, float(client.samplerate))
            self._client = client
            self._transport_api = transport_api
            self._engine = engine
            self._frame_rate = float(client.samplerate)
            client.activate()
            self._connect_output_ports(client)
            self._shutdown_event.clear()
            self._last_error = ""
        except (OSError, RuntimeError, self._jack.JackError):
            client.deactivate(ignore_errors=True)
            client.close(ignore_errors=True)
            self._client = None
            self._transport_api = None
            self._engine = None
            raise

    def _connect_output_ports(self, client: Any) -> None:
        destinations = (
            ("system:playback_1", 0),
            ("system:playback_2", 1),
        )
        for attempt in range(30):
            try:
                for destination, port_index in destinations:
                    port = client.outports[port_index]
                    if not port.is_connected_to(destination):
                        client.connect(port, destination)
                return
            except (OSError, RuntimeError, self._jack.JackError):
                if attempt + 1 == 30:
                    raise
                time.sleep(0.1)

    def _jack_shutdown(self, status: object, reason: str) -> None:
        self._shutdown_event.set()

    def _process(self, nframes: int) -> None:
        client = self._client
        engine = self._engine
        transport_api = self._transport_api
        if client is None or engine is None or transport_api is None:
            return
        output_1 = memoryview(client.outports[0].get_buffer()).cast("f")
        output_2 = memoryview(client.outports[1].get_buffer()).cast("f")
        try:
            state = transport_api.query_state_into(
                self._position,
                self._position_pointer,
            )
            self._last_callback_state = state
            self._last_callback_valid = int(self._position.valid)
            self._last_callback_frame = int(self._position.frame)
            engine.render_block(
                nframes,
                self._position,
                state,
                self._jack.POSITION_BBT,
                self._jack.ROLLING,
                output_1,
                output_2,
            )
        except (OSError, RuntimeError, AttributeError, TypeError, ValueError):
            self._callback_error = True
            engine._zero(output_1, output_2, nframes)

    def disconnect(self) -> None:
        client = self._client
        if client is None:
            return
        client.deactivate(ignore_errors=True)
        client.close(ignore_errors=True)
        self._client = None
        self._transport_api = None
        self._engine = None

    def set_settings(self, settings: MetronomeSettings) -> None:
        self._settings = settings
        if self._engine is not None:
            self._engine.set_settings(settings)

    def status(self) -> dict[str, object]:
        if self._client is None or self._engine is None:
            return {
                "status": "unavailable",
                "enabled": self._settings.enabled,
                "error": self._last_error,
            }
        result = self._engine.status()
        result.update(
            {
                "status": "active",
                "connected": True,
                "transport_running": result["transport_state"] == self._jack.ROLLING,
                "callback_error": self._callback_error,
                "callback_state": self._last_callback_state,
                "callback_valid": self._last_callback_valid,
                "callback_frame": self._last_callback_frame,
            }
        )
        return result


class MetronomeService:
    def __init__(self, settings_path: Path | None = None) -> None:
        self.settings_path = settings_path or default_settings_path()
        self.client: MetronomeJackClient | None = None
        self.settings = load_settings(self.settings_path)
        self.shutdown_event = threading.Event()
        self.last_error = "Connexion JACK métronome en attente."

    def connect(self, jack_module: Any) -> None:
        client = MetronomeJackClient(
            jack_module,
            self.settings,
            self.shutdown_event,
        )
        client.connect()
        self.client = client
        self.last_error = ""

    def disconnect(self) -> None:
        if self.client is not None:
            self.client.disconnect()
            self.client = None

    def dispatch(self, request: object) -> dict[str, object]:
        if not isinstance(request, dict):
            raise ValueError("La requête doit être un objet JSON.")
        command = request.get("command")
        if command == "status":
            if self.client is None:
                return {
                    "ok": True,
                    "status": "unavailable",
                    "enabled": self.settings.enabled,
                    "error": self.last_error,
                }
            return {"ok": True, **self.client.status()}
        if command == "set_settings":
            settings = MetronomeSettings.create(
                request.get("enabled"),
                request.get("volume"),
                request.get("subdivision"),
                request.get("accent_first"),
                request.get("sound", "woodblock"),
            )
            runtime_applied = self.client is not None
            if self.client is not None:
                self.client.set_settings(settings)
            self.settings = settings
            persisted = True
            persistence_error = ""
            try:
                save_settings(self.settings_path, settings)
            except OSError as exc:
                persisted = False
                persistence_error = str(exc)
            return {
                "ok": True,
                "status": "runtime_applied" if runtime_applied else "unavailable",
                "runtime_applied": runtime_applied,
                "persisted": persisted,
                "enabled": settings.enabled,
                "volume": settings.volume,
                "subdivision": settings.subdivision,
                "accent_first": settings.accent_first,
                "sound": settings.sound,
                "error": persistence_error or None,
            }
        raise ValueError("Commande métronome inconnue.")


def default_settings_path() -> Path:
    return Path.home() / ".config" / "looper-pi" / "metronome.json"


def serve(stop_event: threading.Event) -> int:
    import jack

    path = metronome_socket_path()
    service = MetronomeService()
    last_connect_attempt = 0.0
    last_logged_error = ""
    server = prepare_socket(path)
    print(f"Socket métronome locale : {path}", flush=True)
    try:
        while not stop_event.is_set():
            if service.shutdown_event.is_set():
                service.disconnect()
                service.last_error = "Le serveur JACK s'est arrêté."
                last_connect_attempt = 0.0
            now = time.monotonic()
            if service.client is None and now >= last_connect_attempt:
                last_connect_attempt = now + RECONNECT_INTERVAL
                try:
                    service.connect(jack)
                except (
                    OSError,
                    RuntimeError,
                    MetronomeValidationError,
                    jack.JackError,
                ) as exc:
                    service.last_error = f"Connexion JACK impossible : {exc}"
                    if service.last_error != last_logged_error:
                        print(service.last_error, flush=True)
                        last_logged_error = service.last_error
            try:
                connection, _ = server.accept()
            except TimeoutError:
                continue
            with connection:
                connection.settimeout(1.0)
                try:
                    request = read_request(connection)
                    response = service.dispatch(request)
                except (
                    OSError,
                    RuntimeError,
                    MetronomeValidationError,
                    ValueError,
                    jack.JackError,
                ) as exc:
                    response = {"ok": False, "error": str(exc)}
                try:
                    send_response(connection, response)
                except OSError:
                    pass
    finally:
        service.disconnect()
        server.close()
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    return 0


def main() -> int:
    stop_event = threading.Event()

    def request_shutdown(signum: int, frame: object) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, request_shutdown)
    signal.signal(signal.SIGINT, request_shutdown)
    return serve(stop_event)


if __name__ == "__main__":
    raise SystemExit(main())
