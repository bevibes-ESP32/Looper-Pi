#!/usr/bin/env python3
"""Persistent JACK timebase master and local transport command service."""

from __future__ import annotations

import json
import math
import os
import signal
import socket
import stat
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from transport_protocol import (
    DEFAULT_METER,
    DEFAULT_TEMPO,
    TransportValidationError,
    meter_parts,
    transport_socket_path,
    validate_meter,
    validate_metronome_volume,
    validate_tempo,
)
from callback_timing import CallbackTiming
from jack_transport_api import (
    JACK_BBT_FRAME_OFFSET,
    JACK_TICK_DOUBLE,
    JackTransportAPI,
)
from metronome import DEFAULT_SOUND, SOUND_KITS, MetronomePlayer

TICKS_PER_BEAT = 1920.0
TICKS_PER_BEAT_INT = 1920
MAX_REQUEST_SIZE = 4096
RECONNECT_INTERVAL = 2.0
POSITION_CONFIRM_TIMEOUT = 1.0
POSITION_CONFIRM_INTERVAL = 0.005
POSITION_QUERY_RETRIES = 16
POSITION_QUERY_RETRY_INTERVAL = 0.001


@dataclass(frozen=True)
class TransportSettings:
    tempo: float
    meter: str
    beats_per_bar: int
    beat_type: int
    metronome_volume: int
    metronome_sound: str

    @classmethod
    def create(
        cls,
        tempo: object,
        meter: object,
        metronome_volume: object = 100,
        metronome_sound: object = DEFAULT_SOUND,
    ) -> TransportSettings:
        validated_meter = validate_meter(meter)
        beats_per_bar, beat_type = meter_parts(validated_meter)
        if (
            not isinstance(metronome_sound, str)
            or metronome_sound not in SOUND_KITS
        ):
            raise TransportValidationError(
                "Le son du métronome enregistré n'est pas pris en charge."
            )
        return cls(
            validate_tempo(tempo),
            validated_meter,
            beats_per_bar,
            beat_type,
            validate_metronome_volume(metronome_volume),
            metronome_sound,
        )


@dataclass(frozen=True)
class PendingSettings:
    settings: TransportSettings
    target_bar: int


class TransportUnavailable(RuntimeError):
    """Raised when JACK transport is not ready to accept a command."""


def query_transport(
    transport_api: JackTransportAPI, jack_module: Any
) -> tuple[Any, dict[str, object]]:
    for attempt in range(POSITION_QUERY_RETRIES):
        state, position = transport_api.query()
        if position.unique_1 == position.unique_2:
            result: dict[str, object] = {"frame": int(position.frame)}
            if position.valid & jack_module.POSITION_BBT:
                result.update(
                    {
                        "bar": int(position.bar),
                        "beat": int(position.beat),
                        "tick": int(position.tick),
                        "ticks_per_beat": float(position.ticks_per_beat),
                        "beats_per_bar": float(position.beats_per_bar),
                        "beat_type": float(position.beat_type),
                        "beats_per_minute": float(position.beats_per_minute),
                    }
                )
            return state, result
        if attempt + 1 < POSITION_QUERY_RETRIES:
            time.sleep(POSITION_QUERY_RETRY_INTERVAL)

    raise TransportUnavailable(
        "La position JACK changeait pendant toutes les tentatives de lecture."
    )


def default_settings_path() -> Path:
    return Path.home() / ".config" / "looper-pi" / "transport.json"


def load_settings(path: Path) -> TransportSettings:
    if not path.exists():
        return TransportSettings.create(DEFAULT_TEMPO, DEFAULT_METER)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TransportValidationError(
            f"Impossible de lire la configuration transport {path}: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise TransportValidationError(
            f"La configuration transport {path} doit contenir un objet JSON."
        )
    return TransportSettings.create(
        DEFAULT_TEMPO,
        DEFAULT_METER,
        data.get("metronome_volume", 100),
        data.get("metronome_sound", DEFAULT_SOUND),
    )


def save_settings(path: Path, settings: TransportSettings) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=path.parent
    )
    try:
        with os.fdopen(file_descriptor, "w", encoding="utf-8") as temporary_file:
            json.dump(
                {
                    "metronome_sound": settings.metronome_sound,
                    "metronome_volume": settings.metronome_volume,
                },
                temporary_file,
                separators=(",", ":"),
            )
            temporary_file.write("\n")
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        os.replace(temporary_name, path)
    except OSError:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


class TransportClock:
    """JACK BBT timebase callback state; callback work is kept bounded."""

    def __init__(self, jack_module: Any, settings: TransportSettings) -> None:
        self.jack_module = jack_module
        self.active_settings = settings
        self.pending_settings: PendingSettings | None = None
        self._tick = 0.0

    def timebase_callback(
        self, state: int, nframes: int, position: Any, new_position: bool
    ) -> None:
        settings = self.active_settings
        beats_per_bar = settings.beats_per_bar
        ticks_per_beat = TICKS_PER_BEAT
        frame_rate = float(position.frame_rate)
        if not math.isfinite(frame_rate) or frame_rate <= 0.0:
            return

        position.beats_per_bar = float(beats_per_bar)
        position.beat_type = float(settings.beat_type)
        position.beats_per_minute = settings.tempo
        position.ticks_per_beat = ticks_per_beat
        position.valid |= self.jack_module.POSITION_BBT

        if new_position:
            absolute_ticks = (
                max(0.0, float(position.frame))
                * settings.tempo
                * ticks_per_beat
                / (frame_rate * 60.0)
            )
            absolute_beat = int(absolute_ticks // ticks_per_beat)
            bar_index, beat_index = divmod(absolute_beat, beats_per_bar)
            self._tick = absolute_ticks - absolute_beat * ticks_per_beat
            position.bar = bar_index + 1
            position.beat = beat_index + 1
            position.tick = int(self._tick)
            position.tick_double = self._tick
            position.bbt_offset = 0
            position.valid |= JACK_TICK_DOUBLE | JACK_BBT_FRAME_OFFSET
            position.bar_start_tick = (
                bar_index * beats_per_bar * TICKS_PER_BEAT_INT
            )
            return

        remaining_frames = float(nframes)
        while remaining_frames > 0.0:
            settings = self.active_settings
            beats_per_bar = settings.beats_per_bar
            ticks_per_frame = (
                ticks_per_beat * settings.tempo / (frame_rate * 60.0)
            )
            frames_to_next_beat = (ticks_per_beat - self._tick) / ticks_per_frame
            if remaining_frames < frames_to_next_beat:
                self._tick += remaining_frames * ticks_per_frame
                break

            remaining_frames -= frames_to_next_beat
            self._tick = 0.0
            position.beat += 1
            if position.beat > beats_per_bar:
                position.beat = 1
                position.bar += 1
                position.bar_start_tick += (
                    beats_per_bar * TICKS_PER_BEAT_INT
                )
                pending = self.pending_settings
                if pending and position.bar >= pending.target_bar:
                    self.active_settings = pending.settings
                    self.pending_settings = None
                    position.beats_per_bar = float(
                        pending.settings.beats_per_bar
                    )
                    position.beat_type = float(pending.settings.beat_type)
                    position.beats_per_minute = pending.settings.tempo

        position.tick = int(self._tick)
        position.tick_double = self._tick
        position.bbt_offset = 0
        position.valid |= JACK_TICK_DOUBLE | JACK_BBT_FRAME_OFFSET


class TransportCoordinator:
    def __init__(self, settings_path: Path | None = None) -> None:
        self.settings_path = settings_path or default_settings_path()
        self.clock: TransportClock | None = None
        self.client: Any | None = None
        self.transport_api: JackTransportAPI | None = None
        self.jack_module: Any | None = None
        self.metronome_player: MetronomePlayer | None = None
        self.callback_timing = CallbackTiming()
        self.metronome_enabled = False
        self.metronome_sound = DEFAULT_SOUND
        self.metronome_volume = 100
        self.metronome_error = ""
        self.shutdown_event = threading.Event()
        self.last_error = "Connexion à JACK en attente."
        self._active_timebase = False
        self._xrun_lock = threading.Lock()
        self._xrun_state: tuple[int, float | None] = (0, None)
        self._xrun_callback_available = False
        self._xrun_callback_error = ""

    def connect(self, jack_module: Any) -> None:
        settings = load_settings(self.settings_path)
        self.metronome_volume = settings.metronome_volume
        self.metronome_sound = settings.metronome_sound
        client = jack_module.Client("LooperPiTransport", no_start_server=True)
        try:
            client.set_shutdown_callback(self._jack_shutdown)
            xrun_callback = getattr(client, "set_xrun_callback", None)
            xrun_callback_error = ""
            if callable(xrun_callback):
                try:
                    xrun_callback(self._record_xrun)
                    xrun_callback_available = True
                except (RuntimeError, TypeError, jack_module.JackError) as exc:
                    xrun_callback_available = False
                    xrun_callback_error = (
                        f"Enregistrement du callback XRUN JACK impossible : {exc}"
                    )
            else:
                xrun_callback_available = False
                xrun_callback_error = (
                    "Le binding JACK ne fournit pas set_xrun_callback."
                )
            with self._xrun_lock:
                self._xrun_callback_available = xrun_callback_available
                self._xrun_callback_error = xrun_callback_error
            if xrun_callback_error:
                print(f"Transport JACK : {xrun_callback_error}", flush=True)
            transport_api = JackTransportAPI(jack_module, client)
            metronome_player = None
            metronome_error = ""
            try:
                metronome_player = MetronomePlayer(
                    client,
                    transport_api,
                    jack_module,
                    sound=self.metronome_sound,
                    volume_percent=self.metronome_volume,
                    callback_timing=self.callback_timing,
                )
            except (
                OSError,
                RuntimeError,
                ValueError,
                jack_module.JackError,
            ) as exc:
                metronome_error = f"Initialisation du métronome impossible : {exc}"
                print(metronome_error, flush=True)
            client.activate()
            client.transport_stop()
            client.transport_frame = 0
            deadline = time.monotonic() + POSITION_CONFIRM_TIMEOUT
            while True:
                state, position = query_transport(transport_api, jack_module)
                if (
                    state == jack_module.STOPPED
                    and int(position.get("frame", -1)) == 0
                ):
                    break
                if time.monotonic() >= deadline:
                    raise TransportUnavailable(
                        "JACK n'a pas confirmé stopped/frame 0 au démarrage."
                    )
                time.sleep(POSITION_CONFIRM_INTERVAL)
            clock = TransportClock(jack_module, settings)
            is_master = transport_api.set_timebase_callback(
                self.callback_timing.wrap_timebase(clock.timebase_callback),
                conditional=True,
            )
            if not is_master:
                raise TransportUnavailable(
                    "Un autre client JACK détient déjà le maître timebase."
                )
            if metronome_player is not None:
                if metronome_player.connect_outputs():
                    if self.metronome_enabled:
                        if metronome_player.ready:
                            metronome_player.set_enabled(True)
                        else:
                            print(metronome_player.error, flush=True)
                            self.metronome_enabled = False
                else:
                    print(metronome_player.error, flush=True)
                    self.metronome_enabled = False
        except (OSError, RuntimeError, jack_module.JackError):
            client.deactivate(ignore_errors=True)
            client.close(ignore_errors=True)
            raise

        self.client = client
        self.transport_api = transport_api
        self.clock = clock
        self.jack_module = jack_module
        self.metronome_player = metronome_player
        self.metronome_error = metronome_error
        self.shutdown_event.clear()
        self.last_error = ""
        self._active_timebase = True
        print("Transport JACK connecté; maître timebase actif.", flush=True)

    def _record_xrun(self, delayed_usecs: float) -> None:
        # python-jack-client serializes these notifications on its event thread.
        count, _last_delay_us = self._xrun_state
        self._xrun_state = (count + 1, delayed_usecs)

    def _xrun_snapshot(self) -> tuple[int, float | None, bool, str]:
        count, last_delay_us = self._xrun_state
        with self._xrun_lock:
            return (
                count,
                last_delay_us,
                self._xrun_callback_available,
                self._xrun_callback_error,
            )

    def disconnect(self) -> None:
        client = self.client
        if client is None:
            return
        if self._active_timebase:
            try:
                self.transport_api.release_timebase()
            except (OSError, self.jack_module.JackError) as exc:
                print(f"Transport JACK: libération timebase impossible: {exc}", flush=True)
        client.deactivate(ignore_errors=True)
        client.close(ignore_errors=True)
        self.client = None
        self.transport_api = None
        self.clock = None
        self.jack_module = None
        self.metronome_player = None
        self._active_timebase = False

    def _jack_shutdown(self, status: object, reason: str) -> None:
        self.shutdown_event.set()

    def _require_client(self) -> tuple[Any, TransportClock, Any, JackTransportAPI]:
        if (
            self.client is None
            or self.clock is None
            or self.jack_module is None
            or self.transport_api is None
        ):
            raise TransportUnavailable(self.last_error)
        return self.client, self.clock, self.jack_module, self.transport_api

    def _promote_pending(self, clock: TransportClock) -> None:
        pending = clock.pending_settings
        if pending is None:
            return
        clock.active_settings = pending.settings
        clock.pending_settings = None

    def prepare_play(self) -> dict[str, object]:
        client, clock, jack_module, transport_api = self._require_client()
        self._promote_pending(clock)
        client.transport_stop()
        client.transport_frame = 0
        deadline = time.monotonic() + POSITION_CONFIRM_TIMEOUT
        while True:
            state, position = query_transport(transport_api, jack_module)
            if state == jack_module.STOPPED and int(position.get("frame", -1)) == 0:
                break
            if time.monotonic() >= deadline:
                raise TransportUnavailable(
                    "JACK n'a pas confirmé le retour à la frame zéro; lecture non démarrée."
                )
            time.sleep(POSITION_CONFIRM_INTERVAL)
        return {"message": "Transport préparé à la frame zéro."}

    def start(self) -> dict[str, object]:
        client, _, jack_module, transport_api = self._require_client()
        state, position = query_transport(transport_api, jack_module)
        if state != jack_module.STOPPED or int(position.get("frame", -1)) != 0:
            raise TransportUnavailable(
                "JACK n'était plus arrêté à la frame zéro; lecture non démarrée."
            )
        client.transport_start()
        return {"message": "Transport démarré depuis la frame zéro."}

    def play(self) -> dict[str, object]:
        self.prepare_play()
        client, _, _, _ = self._require_client()
        client.transport_start()
        return {"message": "Transport démarré depuis le début."}

    def stop(self) -> dict[str, object]:
        client, clock, _, _ = self._require_client()
        client.transport_stop()
        self._promote_pending(clock)
        client.transport_frame = client.transport_frame
        return {"message": "Transport arrêté."}

    def set_settings(self, tempo: object, meter: object) -> dict[str, object]:
        client, clock, jack_module, transport_api = self._require_client()
        settings = TransportSettings.create(
            tempo,
            meter,
            self.metronome_volume,
            self.metronome_sound,
        )
        state, position = query_transport(transport_api, jack_module)
        if state in (jack_module.ROLLING, jack_module.STARTING):
            if "bar" not in position:
                raise TransportUnavailable("JACK n'a pas encore publié la position BBT.")
            target_bar = int(position["bar"]) + 1
            clock.pending_settings = PendingSettings(settings, target_bar)
            return {
                "message": f"Réglages prévus à la mesure {target_bar}.",
                "effective": "next_bar",
                "target_bar": target_bar,
            }

        clock.active_settings = settings
        clock.pending_settings = None
        client.transport_frame = int(position.get("frame", client.transport_frame))
        return {
            "message": "Réglages appliqués.",
            "effective": "now",
        }

    def set_metronome(
        self, enabled: object, sound: object, volume: object
    ) -> dict[str, object]:
        self._require_client()
        player = self.metronome_player
        if player is None:
            raise TransportUnavailable("Le métronome JACK n'est pas disponible.")
        if not isinstance(enabled, bool):
            raise ValueError("L'état du métronome doit être booléen.")
        if not isinstance(sound, str):
            raise ValueError("Le type de son du métronome doit être une chaîne.")
        volume_percent = validate_metronome_volume(volume)
        if not enabled:
            player.set_enabled(False)
            self.metronome_enabled = False
        if sound != player.sound:
            player.select_sound(sound)
        preferences_changed = (
            volume_percent != self.metronome_volume
            or sound != self.metronome_sound
        )
        if preferences_changed:
            previous_volume = self.metronome_volume
            previous_sound = self.metronome_sound
            player.set_volume(volume_percent)
            clock = self.clock
            settings = (
                clock.pending_settings.settings
                if clock.pending_settings is not None
                else clock.active_settings
            )
            persisted_settings = TransportSettings.create(
                settings.tempo,
                settings.meter,
                volume_percent,
                sound,
            )
            try:
                save_settings(self.settings_path, persisted_settings)
            except OSError:
                player.set_volume(previous_volume)
                if sound != previous_sound:
                    player.select_sound(previous_sound)
                raise
            self.metronome_volume = volume_percent
            self.metronome_sound = sound
        if enabled:
            player.set_enabled(True)
        self.metronome_enabled = enabled
        self.metronome_sound = sound
        return {
            "message": "Métronome activé." if enabled else "Métronome désactivé.",
            "metronome": player.status(),
        }

    def status(self) -> dict[str, object]:
        client, clock, jack_module, transport_api = self._require_client()
        state, position = query_transport(transport_api, jack_module)
        required_position_fields = {
            "bar",
            "beat",
            "tick",
            "ticks_per_beat",
            "beats_per_bar",
            "beat_type",
            "beats_per_minute",
        }
        missing_fields = required_position_fields.difference(position)
        if missing_fields:
            missing = ", ".join(sorted(missing_fields))
            raise TransportUnavailable(
                f"JACK n'a pas encore publié les champs BBT requis : {missing}."
            )
        beats_per_bar = clock.active_settings.beats_per_bar
        beat = int(position["beat"])
        tick = int(position["tick"])
        ticks_per_beat = float(position["ticks_per_beat"])
        if (
            not math.isfinite(ticks_per_beat)
            or ticks_per_beat <= 0.0
            or not 1 <= beat <= beats_per_bar
            or not 0 <= tick < ticks_per_beat
        ):
            raise TransportUnavailable("JACK a publié une position BBT incohérente.")
        progress = ((beat - 1 + tick / ticks_per_beat) / beats_per_bar) % 1.0
        state_names = {
            jack_module.STOPPED: "stopped",
            jack_module.ROLLING: "rolling",
            jack_module.STARTING: "starting",
            jack_module.NETSTARTING: "network-starting",
        }
        state_name = state_names.get(state, "unknown")
        pending = clock.pending_settings
        (
            xrun_count,
            last_xrun_delay_us,
            xrun_callback_available,
            xrun_callback_error,
        ) = self._xrun_snapshot()
        result: dict[str, object] = {
            "frame": int(position["frame"]),
            "state": state_name,
            "running": state
            in (
                jack_module.ROLLING,
                jack_module.STARTING,
                jack_module.NETSTARTING,
            ),
            "bar": int(position["bar"]),
            "beat": beat,
            "tick": tick,
            "ticks_per_beat": ticks_per_beat,
            "beat_type": float(position["beat_type"]),
            "beats_per_minute": float(position["beats_per_minute"]),
            "progress": progress,
            "tempo": clock.active_settings.tempo,
            "meter": clock.active_settings.meter,
            "beats_per_bar": beats_per_bar,
            "subdivisions": beats_per_bar * 2,
            "metronome": (
                self.metronome_player.status()
                if self.metronome_player is not None
                else {
                    "available": False,
                    "enabled": False,
                    "sound": self.metronome_sound,
                    "volume": self.metronome_volume,
                    "sounds": [],
                    "sample_rate": None,
                    "error": self.metronome_error
                    or "Le client JACK du métronome est indisponible.",
                }
            ),
            "callback_timing": self.callback_timing.snapshot(),
            "xrun_count": xrun_count,
            "last_xrun_delay_us": last_xrun_delay_us,
            "xrun_callback_available": xrun_callback_available,
        }
        if xrun_callback_error:
            result["xrun_callback_error"] = xrun_callback_error
        if pending:
            result["pending"] = {
                "tempo": pending.settings.tempo,
                "meter": pending.settings.meter,
                "target_bar": pending.target_bar,
            }
        return result

    def dispatch(self, request: object) -> dict[str, object]:
        if not isinstance(request, dict):
            raise ValueError("La requête doit être un objet JSON.")
        command = request.get("command")
        if command == "status":
            result = self.status()
        elif command == "play":
            result = self.play()
        elif command == "prepare_play":
            result = self.prepare_play()
        elif command == "start":
            result = self.start()
        elif command == "stop":
            result = self.stop()
        elif command == "set_settings":
            result = self.set_settings(request.get("tempo"), request.get("meter"))
        elif command == "set_metronome":
            result = self.set_metronome(
                request.get("enabled"),
                request.get("sound"),
                request.get("volume"),
            )
        else:
            raise ValueError("Commande de transport inconnue.")
        return {"ok": True, **result}


def read_request(connection: socket.socket) -> object:
    received = bytearray()
    while b"\n" not in received:
        chunk = connection.recv(1024)
        if not chunk:
            raise ValueError("La requête transport est incomplète.")
        received.extend(chunk)
        if len(received) > MAX_REQUEST_SIZE:
            raise ValueError("La requête transport dépasse la taille autorisée.")
    try:
        return json.loads(received.split(b"\n", 1)[0].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("La requête transport n'est pas un JSON valide.") from exc


def send_response(connection: socket.socket, response: dict[str, object]) -> None:
    connection.sendall(
        json.dumps(response, separators=(",", ":")).encode("utf-8") + b"\n"
    )


def prepare_socket(path: Path) -> socket.socket:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        existing = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISSOCK(existing.st_mode):
            raise RuntimeError(f"Le chemin de socket transport existe déjà : {path}")
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.settimeout(0.2)
            probe.connect(str(path))
        except (ConnectionRefusedError, FileNotFoundError):
            path.unlink()
        else:
            raise RuntimeError(f"Un service transport écoute déjà sur {path}.")
        finally:
            probe.close()
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    os.chmod(path, 0o600)
    server.listen(8)
    server.settimeout(0.2)
    return server


def serve(stop_event: threading.Event) -> int:
    import jack

    path = transport_socket_path()
    coordinator = TransportCoordinator()
    timing_signal = getattr(signal, "SIGUSR1", None)
    if timing_signal is None:
        print("Mesure des callbacks indisponible : SIGUSR1 absent.", flush=True)
    else:
        try:
            signal.signal(timing_signal, coordinator.callback_timing.handle_signal)
        except ValueError as exc:
            print(f"Mesure des callbacks indisponible : {exc}", flush=True)
    last_connect_attempt = 0.0
    last_logged_error = ""
    server = prepare_socket(path)
    print(f"Socket transport locale : {path}", flush=True)
    try:
        while not stop_event.is_set():
            if coordinator.shutdown_event.is_set():
                coordinator.disconnect()
                coordinator.last_error = "Le serveur JACK s'est arrêté."
                last_connect_attempt = 0.0

            now = time.monotonic()
            if coordinator.client is None and now >= last_connect_attempt:
                last_connect_attempt = now + RECONNECT_INTERVAL
                try:
                    coordinator.connect(jack)
                except (
                    OSError,
                    RuntimeError,
                    TransportValidationError,
                    jack.JackError,
                ) as exc:
                    coordinator.last_error = f"Connexion JACK impossible : {exc}"
                    if coordinator.last_error != last_logged_error:
                        print(coordinator.last_error, flush=True)
                        last_logged_error = coordinator.last_error

            try:
                connection, _ = server.accept()
            except TimeoutError:
                continue
            with connection:
                connection.settimeout(1.0)
                try:
                    request = read_request(connection)
                    response = coordinator.dispatch(request)
                except (
                    OSError,
                    RuntimeError,
                    TransportValidationError,
                    ValueError,
                    jack.JackError,
                ) as exc:
                    if isinstance(exc, jack.JackError):
                        coordinator.last_error = f"Erreur JACK : {exc}"
                        coordinator.disconnect()
                        last_connect_attempt = 0.0
                    response = {"ok": False, "error": str(exc)}
                try:
                    send_response(connection, response)
                except OSError:
                    pass
    finally:
        coordinator.disconnect()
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