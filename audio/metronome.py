#!/usr/bin/env python3
"""JACK-synchronous metronome sample playback."""

from __future__ import annotations

import math
import struct
import time
from array import array
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_STAT_CALLBACKS = 0
_STAT_ROLLING_CALLBACKS = 1
_STAT_INVALID_BBT = 2
_STAT_INCONSISTENT_BBT = 3
_STAT_NO_POSITION = 4
_STAT_QUERY_ERRORS = 5
_STAT_NO_CLICK_DUE = 6
_STAT_EXPECTED_BEATS = 7
_STAT_SCHEDULED_CLICKS = 8
_STAT_POTENTIAL_MISSES = 9
_STAT_OVERRUNS = 10
_STAT_MAX_DURATION_NS = 11
_STAT_COUNT = 12

SOUND_KITS = (
    "Ableton",
    "Cubase",
    "MPC",
    "Pro_Tools_Default",
    "Pro_Tools_Marimba",
    "Sonar",
)
DEFAULT_SOUND = "Ableton"
OUTPUT_PORTS = ("metronome_L", "metronome_R")
RELEASE_MILLISECONDS = 3


@dataclass(frozen=True)
class StereoSample:
    left: array
    right: array


@dataclass(frozen=True)
class SoundPair:
    regular: StereoSample
    accent: StereoSample


def sample_directory() -> Path:
    application_root = Path(__file__).resolve().parent.parent
    installed_samples = application_root / "metronome"
    if installed_samples.is_dir():
        return installed_samples
    return application_root / "assets" / "Metronome"


def available_sounds(directory: Path, sample_rate: int) -> tuple[str, ...]:
    return tuple(
        sound
        for sound in SOUND_KITS
        if (
            directory / f"{sound}_Metronome_{sample_rate}Hz.wav"
        ).is_file()
        and (
            directory / f"{sound}_MetronomeUp_{sample_rate}Hz.wav"
        ).is_file()
    )


def _read_wav(path: Path, expected_rate: int) -> StereoSample:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"Impossible de lire le son du métronome {path.name}: {exc}") from exc
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError(f"Fichier WAV invalide: {path.name}.")

    audio_format = channels = sample_rate = block_align = bits_per_sample = None
    samples = None
    offset = 12
    while offset + 8 <= len(data):
        chunk_name, chunk_size = struct.unpack_from("<4sI", data, offset)
        chunk_start = offset + 8
        chunk_end = chunk_start + chunk_size
        if chunk_end > len(data):
            raise ValueError(f"Chunk WAV tronqué: {path.name}.")
        chunk = data[chunk_start:chunk_end]
        if chunk_name == b"fmt ":
            if len(chunk) < 16:
                raise ValueError(f"En-tête WAV invalide: {path.name}.")
            (
                audio_format,
                channels,
                sample_rate,
                _byte_rate,
                block_align,
                bits_per_sample,
            ) = struct.unpack_from("<HHIIHH", chunk)
            if audio_format == 0xFFFE:
                if len(chunk) < 40:
                    raise ValueError(f"Format WAV extensible invalide: {path.name}.")
                audio_format = struct.unpack_from("<H", chunk, 24)[0]
        elif chunk_name == b"data":
            samples = chunk
        offset = chunk_end + (chunk_size & 1)

    if samples is None or audio_format is None:
        raise ValueError(f"Le fichier WAV ne contient pas les données attendues: {path.name}.")
    if sample_rate != expected_rate:
        raise ValueError(
            f"Fréquence incorrecte pour {path.name}: {sample_rate} Hz, "
            f"{expected_rate} Hz attendus."
        )
    if channels not in (1, 2):
        raise ValueError(f"Nombre de canaux non pris en charge dans {path.name}.")
    if audio_format == 1 and bits_per_sample in (16, 24, 32):
        convert_float = False
    elif audio_format == 3 and bits_per_sample == 32:
        convert_float = True
    else:
        raise ValueError(f"Encodage WAV non pris en charge dans {path.name}.")
    bytes_per_sample = bits_per_sample // 8
    if block_align != channels * bytes_per_sample or len(samples) % block_align:
        raise ValueError(f"Alignement des échantillons WAV invalide dans {path.name}.")

    left = array("f")
    right = array("f")
    divisor = float(1 << (bits_per_sample - 1))
    for frame_start in range(0, len(samples), block_align):
        frame_values = []
        for channel in range(channels):
            sample_start = frame_start + channel * bytes_per_sample
            if convert_float:
                value = struct.unpack_from("<f", samples, sample_start)[0]
                if not math.isfinite(value):
                    raise ValueError(f"Échantillon non fini dans {path.name}.")
            else:
                value = int.from_bytes(
                    samples[sample_start : sample_start + bytes_per_sample],
                    "little",
                    signed=True,
                ) / divisor
            frame_values.append(float(value))
        left.append(frame_values[0])
        right.append(frame_values[1] if channels == 2 else frame_values[0])

    if not left:
        raise ValueError(f"Le son du métronome est vide: {path.name}.")
    return StereoSample(left, right)


def load_sound_pair(
    directory: Path, sound: str, sample_rate: int
) -> SoundPair:
    if sound not in SOUND_KITS:
        raise ValueError("Type de son de métronome inconnu.")
    regular = _read_wav(
        directory / f"{sound}_Metronome_{sample_rate}Hz.wav", sample_rate
    )
    accent = _read_wav(
        directory / f"{sound}_MetronomeUp_{sample_rate}Hz.wav", sample_rate
    )
    return SoundPair(regular, accent)


def click_events(
    state: int,
    position: Any,
    frame_count: int,
    sample_rate: int,
    rolling_state: int,
    position_bbt_flag: int,
    last_scheduled_beat: tuple[int, int] | None = None,
) -> tuple[tuple[int, bool, tuple[int, int]], ...]:
    if state != rolling_state or not (position.valid & position_bbt_flag):
        return ()
    if getattr(position, "unique_1", 1) != getattr(position, "unique_2", 1):
        return ()

    beats_per_bar_value = float(position.beats_per_bar)
    if not math.isfinite(beats_per_bar_value) or beats_per_bar_value < 1:
        return ()
    beats_per_bar = int(round(beats_per_bar_value))
    ticks_per_beat = float(position.ticks_per_beat)
    tempo = float(position.beats_per_minute)
    frame_rate = float(position.frame_rate)
    bar = int(position.bar)
    beat = int(position.beat)
    tick = float(position.tick)
    if (
        beats_per_bar < 1
        or bar < 1
        or not 1 <= beat <= beats_per_bar
        or not math.isfinite(ticks_per_beat)
        or ticks_per_beat <= 0
        or not math.isfinite(tempo)
        or tempo <= 0
        or not math.isfinite(frame_rate)
        or frame_rate <= 0
        or abs(frame_rate - sample_rate) >= 0.5
        or not math.isfinite(tick)
        or not 0 <= tick < ticks_per_beat
        or frame_count <= 0
        or sample_rate <= 0
    ):
        return ()

    frames_per_beat = frame_rate * 60.0 / tempo
    if tick == 0:
        first_offset = 0.0
        first_beat = beat
    else:
        first_offset = (ticks_per_beat - tick) * frames_per_beat / ticks_per_beat
        first_beat = beat + 1
    events = []
    event_index = 0
    while math.ceil(first_offset + event_index * frames_per_beat) < frame_count:
        offset = int(math.ceil(first_offset + event_index * frames_per_beat))
        beat_index = first_beat - 1 + event_index
        event_bar = bar + beat_index // beats_per_bar
        event_beat = beat_index % beats_per_bar + 1
        beat_key = (event_bar, event_beat)
        if last_scheduled_beat is None or beat_key > last_scheduled_beat:
            events.append((offset, event_beat == 1, beat_key))
        event_index += 1
    return tuple(events)


class MetronomePlayer:
    def __init__(
        self,
        client: Any,
        transport_api: Any,
        jack_module: Any,
        sound: str = DEFAULT_SOUND,
        directory: Path | None = None,
    ) -> None:
        self.client = client
        self.transport_api = transport_api
        self.jack_module = jack_module
        self.directory = directory or sample_directory()
        self.sample_rate = int(client.samplerate)
        self.sounds = available_sounds(self.directory, self.sample_rate)
        self.sound = sound if sound in self.sounds else (
            self.sounds[0] if self.sounds else sound
        )
        self.enabled = False
        self.error = ""
        self._query_error = ""
        self._ready = False
        self._release_remaining = 0
        self._release_total = self._release_frames = max(
            1, self.sample_rate * RELEASE_MILLISECONDS // 1000
        )
        self._voices: list[tuple[StereoSample, int]] = []
        self._last_scheduled_beat: tuple[int, int] | None = None
        self._callback_stats = array("Q", [0]) * _STAT_COUNT
        self._diagnostic_tracking = False
        self._diagnostic_bar = 0
        self._diagnostic_beat = 0
        self._diagnostic_beats_per_bar = 0
        self._diagnostic_frame = 0

        self.left_port = client.outports.register(OUTPUT_PORTS[0])
        self.right_port = client.outports.register(OUTPUT_PORTS[1])
        client.set_process_callback(self.process)
        try:
            self._samples = (
                load_sound_pair(self.directory, self.sound, self.sample_rate)
                if self.sounds
                else None
            )
        except (OSError, ValueError) as exc:
            self._samples = None
            self.error = f"Chargement des sons du métronome impossible : {exc}"
        if not self.sounds:
            self.error = f"Aucun son WAV disponible à {self.sample_rate} Hz."

    @property
    def ready(self) -> bool:
        return self._ready and self._samples is not None

    def connect_outputs(self) -> bool:
        connected = []
        try:
            for port in (self.left_port, self.right_port):
                destination = (
                    "system:playback_1"
                    if port is self.left_port
                    else "system:playback_2"
                )
                self.client.connect(port.name, destination)
                connected.append((port.name, destination))
        except (OSError, RuntimeError, self.jack_module.JackError) as exc:
            for source, destination in connected:
                try:
                    self.client.disconnect(source, destination)
                except (OSError, RuntimeError, self.jack_module.JackError):
                    pass
            self.error = f"Connexion des sorties du métronome impossible: {exc}"
            return False
        self._ready = True
        if self._samples is not None:
            self.error = ""
        return True

    def select_sound(self, sound: str) -> None:
        if sound not in self.sounds:
            raise ValueError(
                f"Le son {sound!r} n'est pas disponible à {self.sample_rate} Hz."
            )
        samples = load_sound_pair(self.directory, sound, self.sample_rate)
        self.sound = sound
        self._samples = samples

    def set_enabled(self, enabled: bool) -> None:
        if not isinstance(enabled, bool):
            raise ValueError("L'état du métronome doit être booléen.")
        if enabled and not self.ready:
            raise RuntimeError(self.error or "Le métronome JACK n'est pas disponible.")
        self.enabled = enabled

    def status(self) -> dict[str, object]:
        return {
            "available": self.ready,
            "enabled": self.enabled,
            "sound": self.sound,
            "sounds": list(self.sounds),
            "sample_rate": self.sample_rate,
            "error": self._query_error or self.error,
            "diagnostics": self.diagnostics(),
        }

    def diagnostics(self) -> dict[str, int]:
        """Return cumulative callback counters; inferred misses are not proof of silence."""
        stats = self._callback_stats
        return {
            "callbacks": stats[_STAT_CALLBACKS],
            "rolling_callbacks": stats[_STAT_ROLLING_CALLBACKS],
            "invalid_bbt_positions": stats[_STAT_INVALID_BBT],
            "inconsistent_bbt_positions": stats[_STAT_INCONSISTENT_BBT],
            "callbacks_without_position": stats[_STAT_NO_POSITION],
            "position_query_errors": stats[_STAT_QUERY_ERRORS],
            "callbacks_without_click_due": stats[_STAT_NO_CLICK_DUE],
            "expected_beats": stats[_STAT_EXPECTED_BEATS],
            "scheduled_clicks": stats[_STAT_SCHEDULED_CLICKS],
            "potentially_missed_events": stats[_STAT_POTENTIAL_MISSES],
            "callback_overruns": stats[_STAT_OVERRUNS],
            "max_callback_duration_ns": stats[_STAT_MAX_DURATION_NS],
        }

    def _buffers(self, frame_count: int) -> tuple[Any, Any]:
        left = self.left_port.get_array()
        right = self.right_port.get_array()
        for index in range(frame_count):
            left[index] = 0.0
            right[index] = 0.0
        return left, right

    def _render_voices(
        self,
        left: Any,
        right: Any,
        frame_count: int,
        fade_frames: int | None = None,
    ) -> None:
        remaining_voices = []
        render_count = min(frame_count, fade_frames) if fade_frames is not None else frame_count
        for sample, sample_offset in self._voices:
            count = min(render_count, len(sample.left) - sample_offset)
            for index in range(count):
                gain = (
                    max(0.0, self._release_remaining - index)
                    / self._release_total
                    if fade_frames is not None and fade_frames > 0
                    else 1.0
                )
                output_index = index
                left[output_index] += sample.left[sample_offset + index] * gain
                right[output_index] += sample.right[sample_offset + index] * gain
            sample_offset += count
            if sample_offset < len(sample.left):
                remaining_voices.append((sample, sample_offset))
        self._voices = remaining_voices

    def process(self, frame_count: int) -> None:
        started_ns = time.perf_counter_ns()
        self._callback_stats[_STAT_CALLBACKS] += 1
        try:
            self._process_audio_block(frame_count)
        finally:
            duration_ns = time.perf_counter_ns() - started_ns
            if duration_ns > self._callback_stats[_STAT_MAX_DURATION_NS]:
                self._callback_stats[_STAT_MAX_DURATION_NS] = duration_ns
            if (
                frame_count > 0
                and self.sample_rate > 0
                and duration_ns
                > frame_count * 1_000_000_000 // self.sample_rate
            ):
                self._callback_stats[_STAT_OVERRUNS] += 1

    def _position_is_usable(
        self, state: int, position: Any, frame_count: int
    ) -> bool:
        if state != self.jack_module.ROLLING:
            return False
        if not (position.valid & self.jack_module.POSITION_BBT):
            return False
        if position.unique_1 != position.unique_2:
            return False

        beats_per_bar_value = float(position.beats_per_bar)
        ticks_per_beat = float(position.ticks_per_beat)
        tempo = float(position.beats_per_minute)
        frame_rate = float(position.frame_rate)
        bar = int(position.bar)
        beat = int(position.beat)
        tick = float(position.tick)
        return (
            math.isfinite(beats_per_bar_value)
            and beats_per_bar_value >= 1
            and math.isfinite(ticks_per_beat)
            and ticks_per_beat > 0
            and math.isfinite(tempo)
            and tempo > 0
            and math.isfinite(frame_rate)
            and frame_rate > 0
            and abs(frame_rate - self.sample_rate) < 0.5
            and math.isfinite(tick)
            and 0 <= tick < ticks_per_beat
            and 1 <= beat <= int(round(beats_per_bar_value))
            and bar >= 1
            and frame_count > 0
            and self.sample_rate > 0
        )

    def _track_beat_progress(self, position: Any) -> None:
        if not self.enabled:
            self._diagnostic_tracking = False
            return

        beats_per_bar = int(round(float(position.beats_per_bar)))
        bar = int(position.bar)
        beat = int(position.beat)
        tick = float(position.tick)
        frame = int(position.frame)
        if (
            not self._diagnostic_tracking
            or beats_per_bar != self._diagnostic_beats_per_bar
            or frame < self._diagnostic_frame
            or bar < self._diagnostic_bar
            or (bar == self._diagnostic_bar and beat < self._diagnostic_beat)
        ):
            self._diagnostic_tracking = True
            self._diagnostic_beats_per_bar = beats_per_bar
            self._diagnostic_bar = bar
            self._diagnostic_beat = beat
            self._diagnostic_frame = frame
            return

        beat_delta = (
            (bar - self._diagnostic_bar) * beats_per_bar
            + beat
            - self._diagnostic_beat
        )
        if beat_delta > 0:
            last_scheduled = self._last_scheduled_beat
            current_beat_is_unscheduled = last_scheduled is None or (
                last_scheduled[0] < bar
                or (last_scheduled[0] == bar and last_scheduled[1] < beat)
            )
            # A BBT gap is only a possible miss; seeks and jumps can look the same.
            if current_beat_is_unscheduled:
                if tick > 0:
                    self._callback_stats[_STAT_POTENTIAL_MISSES] += beat_delta
                elif beat_delta > 1:
                    self._callback_stats[_STAT_POTENTIAL_MISSES] += beat_delta - 1

        self._diagnostic_beats_per_bar = beats_per_bar
        self._diagnostic_bar = bar
        self._diagnostic_beat = beat
        self._diagnostic_frame = frame

    def _process_audio_block(self, frame_count: int) -> None:
        left, right = self._buffers(frame_count)
        try:
            state, position = self.transport_api.query()
        except (OSError, RuntimeError, self.jack_module.JackError) as exc:
            self._callback_stats[_STAT_QUERY_ERRORS] += 1
            self._callback_stats[_STAT_NO_POSITION] += 1
            self._diagnostic_tracking = False
            self._query_error = f"Lecture de la position JACK impossible: {exc}"
            self.enabled = False
            self._voices.clear()
            self._release_remaining = 0
            return
        self._query_error = ""

        position_usable = False
        if state == self.jack_module.ROLLING:
            self._callback_stats[_STAT_ROLLING_CALLBACKS] += 1
            if not (position.valid & self.jack_module.POSITION_BBT):
                self._callback_stats[_STAT_INVALID_BBT] += 1
            if position.unique_1 != position.unique_2:
                self._callback_stats[_STAT_INCONSISTENT_BBT] += 1
            position_usable = self._position_is_usable(
                state, position, frame_count
            )
            if position_usable:
                self._track_beat_progress(position)
            else:
                self._callback_stats[_STAT_NO_POSITION] += 1
                self._diagnostic_tracking = False
        else:
            self._diagnostic_tracking = False

        if not self.enabled or state != self.jack_module.ROLLING:
            if state != self.jack_module.ROLLING:
                self._last_scheduled_beat = None
            if self._voices and self._release_remaining == 0:
                self._release_remaining = self._release_frames
            if self._release_remaining:
                self._render_voices(
                    left,
                    right,
                    frame_count,
                    self._release_remaining,
                )
                self._release_remaining = max(
                    0, self._release_remaining - frame_count
                )
                if self._release_remaining == 0:
                    self._voices.clear()
            else:
                self._voices.clear()
            self._clip_buffers(left, right, frame_count)
            return

        if self._release_remaining:
            self._voices.clear()
        self._release_remaining = 0
        self._render_voices(left, right, frame_count)
        if self._samples is not None:
            events = click_events(
                state,
                position,
                frame_count,
                self.sample_rate,
                self.jack_module.ROLLING,
                self.jack_module.POSITION_BBT,
                self._last_scheduled_beat,
            )
            self._callback_stats[_STAT_EXPECTED_BEATS] += len(events)
            if not events and position_usable:
                self._callback_stats[_STAT_NO_CLICK_DUE] += 1
            for offset, accented, absolute_beat in events:
                sample = self._samples.accent if accented else self._samples.regular
                count = min(frame_count - offset, len(sample.left))
                for index in range(count):
                    left[offset + index] += sample.left[index]
                    right[offset + index] += sample.right[index]
                if count < len(sample.left):
                    self._voices.append((sample, count))
                self._last_scheduled_beat = absolute_beat
                self._callback_stats[_STAT_SCHEDULED_CLICKS] += 1

        self._clip_buffers(left, right, frame_count)

    @staticmethod
    def _clip_buffers(left: Any, right: Any, frame_count: int) -> None:
        for index in range(frame_count):
            left[index] = min(1.0, max(-1.0, left[index]))
            right[index] = min(1.0, max(-1.0, right[index]))
