#!/usr/bin/env python3
"""JACK-synchronous metronome sample playback."""

from __future__ import annotations

import math
import struct
from array import array
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from callback_timing import CallbackTiming
from jack_transport_api import JACK_BBT_FRAME_OFFSET, JACK_TICK_DOUBLE

_STAT_CALLBACKS = 0
_STAT_ROLLING_CALLBACKS = 1
_STAT_INVALID_BBT = 2
_STAT_INCONSISTENT_BBT = 3
_STAT_QUERY_ERRORS = 4
_STAT_CALLBACKS_WITH_CLICK = 5
_STAT_CLICKS_WRITTEN = 6
_STAT_COUNT = 7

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
VOLUME_RAMP_MILLISECONDS = 5
JACK_FRAME_MASK = 0xFFFFFFFF
JACK_FRAME_HALF_RANGE = 0x80000000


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
    last_nonzero_frame: int | None = None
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
        right_value = frame_values[1] if channels == 2 else frame_values[0]
        if frame_values[0] != 0.0 or right_value != 0.0:
            last_nonzero_frame = len(left)
        left.append(frame_values[0])
        right.append(right_value)

    if not left:
        raise ValueError(f"Le son du métronome est vide: {path.name}.")
    retained_frames = (
        last_nonzero_frame + 1 if last_nonzero_frame is not None else 1
    )
    del left[retained_frames:]
    del right[retained_frames:]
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


def _ceil_frame_offset(offset: float) -> int:
    nearest_frame = round(offset)
    if math.isclose(offset, nearest_frame, rel_tol=0.0, abs_tol=1e-9):
        return int(nearest_frame)
    return math.ceil(offset)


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

    valid = int(position.valid)
    beats_per_bar_value = float(position.beats_per_bar)
    if not math.isfinite(beats_per_bar_value) or beats_per_bar_value < 1:
        return ()
    beats_per_bar = int(round(beats_per_bar_value))
    ticks_per_beat = float(position.ticks_per_beat)
    tempo = float(position.beats_per_minute)
    frame_rate = float(position.frame_rate)
    bar = int(position.bar)
    beat = int(position.beat)
    tick = (
        float(position.tick_double)
        if valid & JACK_TICK_DOUBLE
        else float(position.tick)
    )
    bbt_offset = (
        int(position.bbt_offset)
        if valid & JACK_BBT_FRAME_OFFSET
        else 0
    )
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
        or bbt_offset < 0
        or frame_count <= 0
        or sample_rate <= 0
    ):
        return ()

    frames_per_beat = frame_rate * 60.0 / tempo
    tick_at_cycle_start = tick + bbt_offset * ticks_per_beat / frames_per_beat
    beats_advanced = int(tick_at_cycle_start // ticks_per_beat)
    tick = tick_at_cycle_start - beats_advanced * ticks_per_beat
    absolute_beat_index = (
        (bar - 1) * beats_per_bar + beat - 1 + beats_advanced
    )
    bar = absolute_beat_index // beats_per_bar + 1
    beat = absolute_beat_index % beats_per_bar + 1
    if tick == 0:
        first_offset = 0.0
        first_beat = beat
    else:
        first_offset = (ticks_per_beat - tick) * frames_per_beat / ticks_per_beat
        first_beat = beat + 1
    events = []
    event_index = 0
    while (
        _ceil_frame_offset(first_offset + event_index * frames_per_beat)
        <= frame_count
    ):
        offset = _ceil_frame_offset(
            first_offset + event_index * frames_per_beat
        )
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
        callback_timing: CallbackTiming | None = None,
        volume_percent: int = 100,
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
        if (
            isinstance(volume_percent, bool)
            or not isinstance(volume_percent, int)
            or not 0 <= volume_percent <= 100
        ):
            raise ValueError("Le volume du métronome doit être un entier entre 0 et 100.")
        self._volume_command = (volume_percent, volume_percent / 100.0)
        self._active_volume_command = self._volume_command
        self._volume_gain = volume_percent / 100.0
        self._volume_ramp_start = self._volume_gain
        self._volume_ramp_target = self._volume_gain
        self._volume_ramp_position = 0
        self._volume_ramp_frames = max(
            1, self.sample_rate * VOLUME_RAMP_MILLISECONDS // 1000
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
        self._pending_click: tuple[int, bool, tuple[int, int]] | None = None
        self._last_position_frame: int | None = None
        self._last_frame_count = 0
        self._callback_stats = array("Q", [0]) * _STAT_COUNT

        self.left_port = client.outports.register(OUTPUT_PORTS[0])
        self.right_port = client.outports.register(OUTPUT_PORTS[1])
        process_callback = self.process
        if callback_timing is not None:
            process_callback = callback_timing.wrap_audio(process_callback)
        client.set_process_callback(process_callback)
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

    def set_volume(self, volume_percent: object) -> None:
        if (
            isinstance(volume_percent, bool)
            or not isinstance(volume_percent, int)
            or not 0 <= volume_percent <= 100
        ):
            raise ValueError("Le volume du métronome doit être un entier entre 0 et 100.")
        self._volume_command = (volume_percent, volume_percent / 100.0)

    def status(self) -> dict[str, object]:
        return {
            "available": self.ready,
            "enabled": self.enabled,
            "sound": self.sound,
            "volume": self._volume_command[0],
            "sounds": list(self.sounds),
            "sample_rate": self.sample_rate,
            "error": self._query_error or self.error,
            "diagnostics": self.diagnostics(),
        }

    def diagnostics(self) -> dict[str, int]:
        """Return cumulative callback counters."""
        stats = self._callback_stats
        return {
            "callbacks": stats[_STAT_CALLBACKS],
            "rolling_callbacks": stats[_STAT_ROLLING_CALLBACKS],
            "invalid_bbt_positions": stats[_STAT_INVALID_BBT],
            "inconsistent_bbt_positions": stats[_STAT_INCONSISTENT_BBT],
            "position_query_errors": stats[_STAT_QUERY_ERRORS],
            "callbacks_with_click": stats[_STAT_CALLBACKS_WITH_CLICK],
            "clicks_written": stats[_STAT_CLICKS_WRITTEN],
        }

    def _buffers(self, frame_count: int) -> tuple[Any, Any]:
        left = self.left_port.get_array()
        right = self.right_port.get_array()
        left_fill = getattr(type(left), "fill", None)
        right_fill = getattr(type(right), "fill", None)
        if (
            frame_count > 0
            and callable(left_fill)
            and callable(right_fill)
            and len(left) == frame_count
            and len(right) == frame_count
        ):
            left.fill(0.0)
            right.fill(0.0)
            return left, right

        for index in range(frame_count):
            left[index] = 0.0
            right[index] = 0.0
        return left, right

    def _apply_volume(
        self, left: Any, right: Any, frame_count: int, has_signal: bool
    ) -> None:
        command = self._volume_command
        if command is not self._active_volume_command:
            self._active_volume_command = command
            self._volume_ramp_start = self._volume_gain
            self._volume_ramp_target = command[1]
            self._volume_ramp_position = 0

        if not has_signal:
            if frame_count > 0:
                self._volume_ramp_position = min(
                    self._volume_ramp_position + frame_count,
                    self._volume_ramp_frames,
                )
                if self._volume_ramp_position < self._volume_ramp_frames:
                    progress = (
                        self._volume_ramp_position / self._volume_ramp_frames
                    )
                    self._volume_gain = self._volume_ramp_start + (
                        self._volume_ramp_target - self._volume_ramp_start
                    ) * progress
                else:
                    self._volume_gain = self._volume_ramp_target
            return

        if (
            self._volume_gain == 1.0
            and self._volume_ramp_target == 1.0
            and self._volume_ramp_position >= self._volume_ramp_frames
        ):
            return

        for index in range(frame_count):
            if self._volume_ramp_position < self._volume_ramp_frames:
                self._volume_ramp_position += 1
                progress = (
                    self._volume_ramp_position / self._volume_ramp_frames
                )
                self._volume_gain = self._volume_ramp_start + (
                    self._volume_ramp_target - self._volume_ramp_start
                ) * progress
            else:
                self._volume_gain = self._volume_ramp_target
            left[index] *= self._volume_gain
            right[index] *= self._volume_gain

    def _render_voices(
        self,
        left: Any,
        right: Any,
        frame_count: int,
        fade_frames: int | None = None,
    ) -> bool:
        remaining_voices = []
        rendered_voice = False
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
            if count > 0:
                rendered_voice = True
            sample_offset += count
            if sample_offset < len(sample.left):
                remaining_voices.append((sample, sample_offset))
        self._voices = remaining_voices
        return rendered_voice

    def process(self, frame_count: int) -> None:
        self._callback_stats[_STAT_CALLBACKS] += 1
        self._process_audio_block(frame_count)

    def _process_audio_block(self, frame_count: int) -> None:
        left, right = self._buffers(frame_count)
        try:
            state, position = self.transport_api.query()
        except (OSError, RuntimeError, self.jack_module.JackError) as exc:
            self._callback_stats[_STAT_QUERY_ERRORS] += 1
            self._query_error = f"Lecture de la position JACK impossible: {exc}"
            self.enabled = False
            self._voices.clear()
            self._release_remaining = 0
            self._reset_schedule()
            return
        self._query_error = ""

        if state == self.jack_module.ROLLING:
            self._observe_position(position.frame, frame_count)
        else:
            self._reset_schedule()

        if state == self.jack_module.ROLLING:
            self._callback_stats[_STAT_ROLLING_CALLBACKS] += 1
            if not (position.valid & self.jack_module.POSITION_BBT):
                self._callback_stats[_STAT_INVALID_BBT] += 1
            if position.unique_1 != position.unique_2:
                self._callback_stats[_STAT_INCONSISTENT_BBT] += 1

        if not self.enabled or state != self.jack_module.ROLLING:
            if not self.enabled:
                if (
                    self._pending_click is not None
                    and self._last_scheduled_beat
                    == self._pending_click[2]
                ):
                    self._last_scheduled_beat = None
                self._pending_click = None
            if self._voices and self._release_remaining == 0:
                self._release_remaining = self._release_frames
            callback_has_click = False
            if self._release_remaining:
                callback_has_click = self._render_voices(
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
            self._apply_volume(left, right, frame_count, callback_has_click)
            if callback_has_click:
                self._callback_stats[_STAT_CALLBACKS_WITH_CLICK] += 1
                self._clip_buffers(left, right, frame_count)
            return

        if self._release_remaining:
            self._voices.clear()
        self._release_remaining = 0
        callback_has_click = self._render_voices(left, right, frame_count)
        if self._samples is not None:
            current_frame = int(position.frame) & JACK_FRAME_MASK
            pending_event = self._take_pending_click(current_frame, frame_count)
            if pending_event is not None:
                pending_offset, pending_accented, pending_key = pending_event
                events = (
                    (pending_offset, pending_accented, pending_key),
                ) + click_events(
                    state,
                    position,
                    frame_count,
                    self.sample_rate,
                    self.jack_module.ROLLING,
                    self.jack_module.POSITION_BBT,
                    self._last_scheduled_beat,
                )
            elif self._pending_click is None:
                events = click_events(
                    state,
                    position,
                    frame_count,
                    self.sample_rate,
                    self.jack_module.ROLLING,
                    self.jack_module.POSITION_BBT,
                    self._last_scheduled_beat,
                )
            else:
                events = ()
            for offset, accented, absolute_beat in events:
                if offset == frame_count:
                    self._pending_click = (
                        (current_frame + frame_count) & JACK_FRAME_MASK,
                        accented,
                        absolute_beat,
                    )
                    self._last_scheduled_beat = absolute_beat
                    continue
                sample = self._samples.accent if accented else self._samples.regular
                count = min(frame_count - offset, len(sample.left))
                for index in range(count):
                    left[offset + index] += sample.left[index]
                    right[offset + index] += sample.right[index]
                if count > 0:
                    self._callback_stats[_STAT_CLICKS_WRITTEN] += 1
                    callback_has_click = True
                if count < len(sample.left):
                    self._voices.append((sample, count))
                self._last_scheduled_beat = absolute_beat

        self._apply_volume(left, right, frame_count, callback_has_click)
        if callback_has_click:
            self._callback_stats[_STAT_CALLBACKS_WITH_CLICK] += 1
            self._clip_buffers(left, right, frame_count)

    def _observe_position(self, frame: int, frame_count: int) -> None:
        current_frame = int(frame) & JACK_FRAME_MASK
        if self._last_position_frame is not None:
            expected_frame = (
                self._last_position_frame + self._last_frame_count
            ) & JACK_FRAME_MASK
            if current_frame != expected_frame:
                self._pending_click = None
                self._last_scheduled_beat = None
        self._last_position_frame = current_frame
        self._last_frame_count = frame_count

    def _take_pending_click(
        self, current_frame: int, frame_count: int
    ) -> tuple[int, bool, tuple[int, int]] | None:
        pending = self._pending_click
        if pending is None:
            return None

        target_frame, accented, beat_key = pending
        offset = (target_frame - current_frame) & JACK_FRAME_MASK
        if offset < JACK_FRAME_HALF_RANGE:
            if offset < frame_count:
                self._pending_click = None
                return offset, accented, beat_key
            return None

        self._pending_click = None
        if self._last_scheduled_beat == beat_key:
            self._last_scheduled_beat = None
        return None

    def _reset_schedule(self) -> None:
        self._pending_click = None
        self._last_scheduled_beat = None
        self._last_position_frame = None
        self._last_frame_count = 0

    @staticmethod
    def _clip_buffers(left: Any, right: Any, frame_count: int) -> None:
        for index in range(frame_count):
            left[index] = min(1.0, max(-1.0, left[index]))
            right[index] = min(1.0, max(-1.0, right[index]))
