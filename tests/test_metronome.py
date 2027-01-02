import struct
import sys
import tempfile
import unittest
from array import array
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "audio"))

import metronome
import jack_transport_api
import transport_coordinator


SAMPLE_DIRECTORY = ROOT / "assets" / "Metronome"


class FakePort:
    def __init__(self, name):
        self.name = name
        self.buffer = FakeBuffer()

    def get_array(self):
        return self.buffer


class FakeBuffer(list):
    def __setitem__(self, index, value):
        if isinstance(index, int) and index >= len(self):
            self.extend([0.0] * (index + 1 - len(self)))
        super().__setitem__(index, value)


class FillBuffer:
    def __init__(self, values):
        self.values = list(values)
        self.fill_calls = 0
        self.index_writes = 0

    def __len__(self):
        return len(self.values)

    def __getitem__(self, index):
        return self.values[index]

    def __setitem__(self, index, value):
        if isinstance(index, slice):
            raise AssertionError("Expected indexed fallback writes")
        self.index_writes += 1
        self.values[index] = value

    def fill(self, value):
        self.fill_calls += 1
        self.values[:] = [value] * len(self.values)


class NoAccessBuffer:
    def __getitem__(self, _index):
        raise AssertionError("Silent volume application read an audio buffer")

    def __setitem__(self, _index, _value):
        raise AssertionError("Silent volume application wrote an audio buffer")


class FakeClient:
    def __init__(self, samplerate=48000):
        self.samplerate = samplerate
        self.ports = {}
        self.connections = []
        self.outports = SimpleNamespace(register=self.register_port)
        self.process_callback = None
        self.activated = False
        self.connect_failure = None
        self.xrun_callback = None
        self.xrun_callback_error = None
        self.lifecycle_events = []
        self.transport_frame = 24000

    def set_shutdown_callback(self, _callback):
        pass

    def activate(self):
        self.lifecycle_events.append("activate")
        self.activated = True

    def transport_stop(self):
        self.lifecycle_events.append("transport_stop")

    def deactivate(self, **_kwargs):
        self.activated = False

    def close(self, **_kwargs):
        pass

    def register_port(self, name):
        port = FakePort(f"LooperPiTransport:{name}")
        self.ports[name] = port
        return port

    def set_process_callback(self, callback):
        self.process_callback = callback

    def set_xrun_callback(self, callback):
        self.lifecycle_events.append("set_xrun_callback")
        if self.xrun_callback_error is not None:
            raise self.xrun_callback_error
        self.xrun_callback = callback

    def connect(self, source, destination):
        if self.connect_failure is not None:
            raise self.connect_failure
        self.connections.append((source, destination))

    def disconnect(self, source, destination):
        self.connections.remove((source, destination))


class FakeJack:
    class JackError(Exception):
        pass

    ROLLING = 1
    STOPPED = 0
    STARTING = 2
    NETSTARTING = 3
    POSITION_BBT = 16

    @classmethod
    def Client(cls, *_args, **_kwargs):
        cls.client = FakeClient(samplerate=44100)
        return cls.client


class FakeTransportAPI:
    def set_timebase_callback(self, *_args, **_kwargs):
        return True

    def release_timebase(self):
        pass

    def query(self):
        return FakeJack.STOPPED, make_position()


def make_position(**overrides):
    values = {
        "unique_1": 1,
        "unique_2": 1,
        "valid": FakeJack.POSITION_BBT,
        "frame_rate": 48000,
        "frame": 0,
        "bar": 1,
        "beat": 1,
        "tick": 0,
        "beats_per_bar": 4.0,
        "beat_type": 4.0,
        "ticks_per_beat": 1920.0,
        "beats_per_minute": 120.0,
        "tick_double": 0.0,
        "bbt_offset": 0,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class MetronomeWavTests(unittest.TestCase):
    @staticmethod
    def write_pcm16_wav(path, frames):
        channels = len(frames[0])
        block_align = channels * 2
        format_data = struct.pack(
            "<HHIIHH",
            1,
            channels,
            48000,
            48000 * block_align,
            block_align,
            16,
        )
        data = b"".join(
            struct.pack(f"<{channels}h", *frame) for frame in frames
        )
        format_chunk = b"fmt " + struct.pack("<I", len(format_data)) + format_data
        data_chunk = b"data" + struct.pack("<I", len(data)) + data
        riff_data = b"WAVE" + format_chunk + data_chunk
        path.write_bytes(b"RIFF" + struct.pack("<I", len(riff_data)) + riff_data)
        return path

    def test_read_wav_trims_stereo_tail_and_preserves_last_samples(self):
        frames = [
            (0, 0),
            (16384, -8192),
            (0, 0),
            (-8192, 16384),
            (0, 0),
            (0, 0),
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_pcm16_wav(Path(directory) / "stereo.wav", frames)

            sample = metronome._read_wav(path, 48000)

        self.assertEqual(list(sample.left), [0.0, 0.5, 0.0, -0.25])
        self.assertEqual(list(sample.right), [0.0, -0.25, 0.0, 0.5])
        self.assertEqual((sample.left[-1], sample.right[-1]), (-0.25, 0.5))

    def test_read_wav_trims_mono_tail_and_duplicates_both_channels(self):
        frames = [(8192,), (0,), (-4096,), (0,), (0,)]
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_pcm16_wav(Path(directory) / "mono.wav", frames)

            sample = metronome._read_wav(path, 48000)

        self.assertEqual(list(sample.left), [0.25, 0.0, -0.125])
        self.assertEqual(list(sample.right), [0.25, 0.0, -0.125])

    def test_read_wav_keeps_one_frame_for_an_entirely_silent_file(self):
        frames = [(0, 0), (0, 0), (0, 0)]
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_pcm16_wav(Path(directory) / "silent.wav", frames)

            sample = metronome._read_wav(path, 48000)

        self.assertEqual(list(sample.left), [0.0])
        self.assertEqual(list(sample.right), [0.0])

    def test_read_wav_preserves_a_nonzero_final_frame_and_internal_silence(self):
        frames = [(1024, -1024), (0, 0), (32767, -16384)]
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_pcm16_wav(Path(directory) / "no-tail.wav", frames)

            sample = metronome._read_wav(path, 48000)

        self.assertEqual(list(sample.left), [0.03125, 0.0, 32767 / 32768])
        self.assertEqual(list(sample.right), [-0.03125, 0.0, -0.5])

    def test_trimmed_sample_ends_voice_without_changing_click_schedule(self):
        audible_frames = [
            (16384, -8192),
            (-16384, 8192),
            (0, 0),
            (8192, 16384),
        ]
        frames = audible_frames + [(0, 0)] * 124

        with tempfile.TemporaryDirectory() as directory:
            sample_directory = Path(directory)
            for name in ("Ableton_Metronome", "Ableton_MetronomeUp"):
                self.write_pcm16_wav(
                    sample_directory / f"{name}_48000Hz.wav", frames
                )

            client = FakeClient()
            api = SimpleNamespace(
                query=mock.Mock(
                    side_effect=[
                        (FakeJack.ROLLING, make_position(frame=0, tick=0)),
                        (FakeJack.ROLLING, make_position(frame=64, tick=5)),
                    ]
                )
            )
            player = metronome.MetronomePlayer(
                client, api, FakeJack, directory=sample_directory
            )
            self.assertTrue(player.connect_outputs())
            player.set_enabled(True)

            player.process(64)
            first_left = client.ports["metronome_L"].buffer[:64]
            first_right = client.ports["metronome_R"].buffer[:64]
            self.assertEqual(len(player._voices), 0)

            player.process(64)
            second_left = client.ports["metronome_L"].buffer[:64]
            second_right = client.ports["metronome_R"].buffer[:64]

        self.assertEqual(
            first_left,
            [0.5, -0.5, 0.0, 0.25] + [0.0] * 60,
        )
        self.assertEqual(
            first_right,
            [-0.25, 0.25, 0.0, 0.5] + [0.0] * 60,
        )
        self.assertEqual(second_left, [0.0] * 64)
        self.assertEqual(second_right, [0.0] * 64)
        self.assertEqual(player._last_scheduled_beat, (1, 1))
        self.assertIsNone(player._pending_click)
        diagnostics = player.status()["diagnostics"]
        self.assertEqual(diagnostics["clicks_written"], 1)
        self.assertEqual(diagnostics["callbacks_with_click"], 1)
        self.assertEqual(api.query.call_count, 2)


class MetronomeScheduleTests(unittest.TestCase):
    def make_enabled_player(self, responses, samplerate=48000):
        api = SimpleNamespace(query=mock.Mock(side_effect=responses))
        player = metronome.MetronomePlayer(
            FakeClient(samplerate), api, FakeJack, directory=SAMPLE_DIRECTORY
        )
        self.assertTrue(player.connect_outputs())
        player.set_enabled(True)
        return player

    def make_timebase_position(self, clock, frame):
        position = make_position(frame=frame, frame_rate=44100)
        clock.timebase_callback(FakeJack.ROLLING, 0, position, True)
        return position

    @staticmethod
    def make_test_sample(value=0.25):
        sample = SimpleNamespace(left=(value,), right=(value,))
        return SimpleNamespace(regular=sample, accent=sample)

    def make_volume_player(self, volume, beat=1):
        client = FakeClient()
        position = make_position(frame=(beat - 1) * 24000, beat=beat)
        api = SimpleNamespace(query=mock.Mock(return_value=(FakeJack.ROLLING, position)))
        player = metronome.MetronomePlayer(
            client,
            api,
            FakeJack,
            directory=SAMPLE_DIRECTORY,
            volume_percent=volume,
        )
        self.assertTrue(player.connect_outputs())
        player.set_enabled(True)
        regular = metronome.StereoSample(
            array("f", [0.2] * 64), array("f", [0.1] * 64)
        )
        accent = metronome.StereoSample(
            array("f", [0.4] * 64), array("f", [0.3] * 64)
        )
        player._samples = metronome.SoundPair(regular, accent)
        return player, client, api, regular, accent

    def process_click_blocks(
        self, player, client, api, beat, block_count, start_block=0
    ):
        block_size = 128
        left_output = []
        right_output = []
        beat_frame = (beat - 1) * 24000
        for block_index in range(start_block, start_block + block_count):
            frame_offset = block_index * block_size
            position = make_position(
                frame=beat_frame + frame_offset,
                beat=beat,
                tick=round(frame_offset * 1920 / 24000),
            )
            api.query.return_value = (FakeJack.ROLLING, position)
            player.process(block_size)
            left_output.extend(client.ports["metronome_L"].buffer[:block_size])
            right_output.extend(client.ports["metronome_R"].buffer[:block_size])
        return left_output, right_output

    def test_coordinator_initializes_ready_player_at_jack_sample_rate(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            settings_path = Path(temporary_directory) / "transport.json"
            coordinator = transport_coordinator.TransportCoordinator(settings_path)
            api = FakeTransportAPI()
            with mock.patch.object(
                transport_coordinator, "JackTransportAPI", return_value=api
            ):
                coordinator.connect(FakeJack)

            self.assertTrue(FakeJack.client.activated)
            self.assertLess(
                FakeJack.client.lifecycle_events.index("set_xrun_callback"),
                FakeJack.client.lifecycle_events.index("activate"),
            )
            self.assertLess(
                FakeJack.client.lifecycle_events.index("activate"),
                FakeJack.client.lifecycle_events.index("transport_stop"),
            )
            self.assertEqual(FakeJack.client.transport_frame, 0)
            self.assertTrue(coordinator.status()["xrun_callback_available"])
            self.assertTrue(coordinator.metronome_player.ready)
            self.assertEqual(coordinator.metronome_player.sample_rate, 44100)
            self.assertEqual(coordinator.metronome_player.status()["volume"], 100)
            self.assertEqual(coordinator.status()["metronome"]["volume"], 100)
            self.assertIn("Ableton", coordinator.metronome_player.sounds)
            FakeJack.client.xrun_callback(125.5)
            FakeJack.client.xrun_callback(240.25)
            status = coordinator.status()
            self.assertEqual(status["xrun_count"], 2)
            self.assertEqual(status["last_xrun_delay_us"], 240.25)
            coordinator.disconnect()
            self.assertFalse(FakeJack.client.activated)

    def test_coordinator_restores_persisted_metronome_volume_on_connect(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            settings_path = Path(temporary_directory) / "transport.json"
            transport_coordinator.save_settings(
                settings_path,
                transport_coordinator.TransportSettings.create(
                    120, "4/4", 37, "Cubase"
                ),
            )
            coordinator = transport_coordinator.TransportCoordinator(settings_path)
            api = FakeTransportAPI()
            with mock.patch.object(
                transport_coordinator, "JackTransportAPI", return_value=api
            ):
                coordinator.connect(FakeJack)

            self.assertEqual(coordinator.metronome_player.status()["volume"], 37)
            self.assertEqual(coordinator.status()["metronome"]["volume"], 37)
            self.assertEqual(coordinator.metronome_player.status()["sound"], "Cubase")
            coordinator.disconnect()

    def test_xrun_callback_unavailability_is_reported_without_stopping_transport(self):
        coordinator = transport_coordinator.TransportCoordinator()
        with (
            mock.patch.object(
                transport_coordinator,
                "JackTransportAPI",
                return_value=FakeTransportAPI(),
            ),
            mock.patch.object(FakeClient, "set_xrun_callback", None),
        ):
            coordinator.connect(FakeJack)

        status = coordinator.status()
        self.assertTrue(FakeJack.client.activated)
        self.assertFalse(status["xrun_callback_available"])
        self.assertIn("set_xrun_callback", status["xrun_callback_error"])
        coordinator.disconnect()

    def test_xrun_callback_registration_failure_is_not_reported_available(self):
        coordinator = transport_coordinator.TransportCoordinator()
        FakeJack.client = FakeClient(samplerate=44100)
        FakeJack.client.xrun_callback_error = FakeJack.JackError("registration failed")
        with (
            mock.patch.object(
                transport_coordinator,
                "JackTransportAPI",
                return_value=FakeTransportAPI(),
            ),
            mock.patch.object(FakeJack, "Client", return_value=FakeJack.client),
        ):
            coordinator.connect(FakeJack)

        status = coordinator.status()
        self.assertTrue(FakeJack.client.activated)
        self.assertFalse(status["xrun_callback_available"])
        self.assertIn("registration failed", status["xrun_callback_error"])
        coordinator.disconnect()

    def test_player_initialization_failure_is_returned_as_status_error(self):
        coordinator = transport_coordinator.TransportCoordinator()
        with (
            mock.patch.object(
                transport_coordinator, "JackTransportAPI",
                return_value=FakeTransportAPI(),
            ),
            mock.patch.object(
                transport_coordinator,
                "MetronomePlayer",
                side_effect=RuntimeError("sortie JACK introuvable"),
            ),
        ):
            coordinator.connect(FakeJack)

        status = coordinator.status()
        self.assertFalse(status["metronome"]["available"])
        self.assertIn("sortie JACK introuvable", status["metronome"]["error"])
        coordinator.disconnect()

    def test_unavailable_rate_and_output_connection_keep_player_disabled_with_error(self):
        no_sample_client = FakeClient(samplerate=22050)
        no_sample_player = metronome.MetronomePlayer(
            no_sample_client,
            SimpleNamespace(query=mock.Mock()),
            FakeJack,
            directory=SAMPLE_DIRECTORY,
        )
        self.assertTrue(no_sample_player.connect_outputs())
        self.assertFalse(no_sample_player.ready)
        self.assertIn("22050 Hz", no_sample_player.status()["error"])
        with self.assertRaises(RuntimeError):
            no_sample_player.set_enabled(True)

        failed_client = FakeClient()
        failed_client.connect_failure = FakeJack.JackError("sortie introuvable")
        failed_player = metronome.MetronomePlayer(
            failed_client,
            SimpleNamespace(query=mock.Mock()),
            FakeJack,
            directory=SAMPLE_DIRECTORY,
        )
        self.assertFalse(failed_player.connect_outputs())
        self.assertFalse(failed_player.ready)
        self.assertIn("sortie introuvable", failed_player.status()["error"])

    def test_clicks_follow_bbt_and_accent_each_measure_first_beat(self):
        first_beat = make_position()
        second_beat = make_position(beat=2)
        next_measure = make_position(bar=2)
        last_beat_halfway = make_position(beat=4, tick=960)

        self.assertEqual(
            metronome.click_events(1, first_beat, 128, 48000, 1, 16),
            ((0, True, (1, 1)),),
        )
        self.assertEqual(
            metronome.click_events(
                1, first_beat, 128, 48000, 1, 16, last_scheduled_beat=(1, 1)
            ),
            (),
        )
        self.assertEqual(
            metronome.click_events(1, second_beat, 128, 48000, 1, 16),
            ((0, False, (1, 2)),),
        )
        self.assertEqual(
            metronome.click_events(1, next_measure, 128, 48000, 1, 16),
            ((0, True, (2, 1)),),
        )
        self.assertEqual(
            metronome.click_events(
                1, last_beat_halfway, 12001, 48000, 1, 16
            ),
            ((12000, True, (2, 1)),),
        )
        changed_meter = make_position(bar=2, beats_per_bar=3.0, beat=1)
        self.assertEqual(
            metronome.click_events(
                1,
                changed_meter,
                128,
                48000,
                1,
                16,
                last_scheduled_beat=(1, 4),
            ),
            ((0, True, (2, 1)),),
        )
        six_eight = make_position(beats_per_bar=6.0, beat=6)
        self.assertEqual(
            metronome.click_events(1, six_eight, 24001, 48000, 1, 16),
            ((0, False, (1, 6)), (24000, True, (2, 1))),
        )

    def test_fractional_tick_schedules_the_reproduced_frame_286592_click(self):
        settings = transport_coordinator.TransportSettings.create(240, "4/4")
        clock = transport_coordinator.TransportClock(
            SimpleNamespace(POSITION_BBT=FakeJack.POSITION_BBT), settings
        )
        first = self.make_timebase_position(clock, 286592)
        second = make_position(**vars(first))
        clock.timebase_callback(FakeJack.ROLLING, 64, second, False)
        second.frame = 286656

        player = self.make_enabled_player(
            [
                (FakeJack.ROLLING, first),
                (FakeJack.ROLLING, second),
            ],
            samplerate=44100,
        )
        player._samples = self.make_test_sample()

        player.process(64)
        first_output = list(player.left_port.buffer)
        player.process(64)
        second_output = list(player.left_port.buffer)

        self.assertEqual((first.bar, first.beat, first.tick), (7, 2, 1909))
        self.assertAlmostEqual(first.tick_double, 1909.8993197278912)
        self.assertEqual(first.bbt_offset, 0)
        self.assertTrue(first.valid & jack_transport_api.JACK_TICK_DOUBLE)
        self.assertEqual(first_output[58], 0.25)
        self.assertEqual(sum(value != 0.0 for value in first_output), 1)
        self.assertFalse(any(second_output))
        self.assertEqual(player.status()["diagnostics"]["clicks_written"], 1)

    def test_event_one_frame_before_on_and_after_block_boundary_is_written_once(self):
        for boundary_delta, expected_offset in ((63, 63), (64, 0), (65, 1)):
            with self.subTest(boundary_delta=boundary_delta):
                settings = transport_coordinator.TransportSettings.create(
                    240, "4/4"
                )
                clock = transport_coordinator.TransportClock(
                    SimpleNamespace(POSITION_BBT=FakeJack.POSITION_BBT),
                    settings,
                )
                frame = 26 * 11025 - boundary_delta
                first = self.make_timebase_position(clock, frame)
                second = make_position(**vars(first))
                clock.timebase_callback(FakeJack.ROLLING, 64, second, False)
                second.frame = frame + 64
                player = self.make_enabled_player(
                    [
                        (FakeJack.ROLLING, first),
                        (FakeJack.ROLLING, second),
                    ],
                    samplerate=44100,
                )
                player._samples = self.make_test_sample()

                player.process(64)
                first_output = list(player.left_port.buffer)
                player.process(64)
                second_output = list(player.left_port.buffer)

                self.assertEqual(
                    sum(value != 0.0 for value in first_output + second_output),
                    1,
                )
                actual_output = (
                    first_output
                    if boundary_delta == 63
                    else second_output
                )
                self.assertEqual(actual_output[expected_offset], 0.25)
                self.assertEqual(
                    player.status()["diagnostics"]["clicks_written"], 1
                )

    def test_boundary_deferred_click_is_cleared_by_stop_before_resume(self):
        settings = transport_coordinator.TransportSettings.create(240, "4/4")
        clock = transport_coordinator.TransportClock(
            SimpleNamespace(POSITION_BBT=FakeJack.POSITION_BBT), settings
        )
        first = self.make_timebase_position(clock, 286586)
        stopped = make_position(frame=286650, frame_rate=44100)
        resumed = self.make_timebase_position(clock, 0)
        player = self.make_enabled_player(
            [
                (FakeJack.ROLLING, first),
                (FakeJack.STOPPED, stopped),
                (FakeJack.ROLLING, resumed),
            ],
            samplerate=44100,
        )
        player._samples = self.make_test_sample()

        player.process(64)
        self.assertIsNotNone(player._pending_click)
        player.process(64)
        self.assertIsNone(player._pending_click)
        player.process(64)

        self.assertEqual(player.left_port.buffer[0], 0.25)
        self.assertEqual(player.status()["diagnostics"]["clicks_written"], 1)

    def test_forward_and_backward_rolling_locates_reset_scheduled_beat(self):
        for initial_frame, locate_frame in ((0, 192000), (192000, 0)):
            with self.subTest(
                initial_frame=initial_frame, locate_frame=locate_frame
            ):
                settings = transport_coordinator.TransportSettings.create(
                    120, "4/4"
                )
                clock = transport_coordinator.TransportClock(
                    SimpleNamespace(POSITION_BBT=FakeJack.POSITION_BBT),
                    settings,
                )
                initial = make_position(
                    frame=initial_frame, frame_rate=48000
                )
                clock.timebase_callback(
                    FakeJack.ROLLING, 0, initial, True
                )
                located = make_position(
                    frame=locate_frame, frame_rate=48000
                )
                clock.timebase_callback(
                    FakeJack.ROLLING, 0, located, True
                )
                player = self.make_enabled_player(
                    [
                        (FakeJack.ROLLING, initial),
                        (FakeJack.ROLLING, located),
                    ]
                )
                player._samples = self.make_test_sample()

                player.process(64)
                first_output = list(player.left_port.buffer)
                player.process(64)
                second_output = list(player.left_port.buffer)

                self.assertEqual(first_output[0], 0.25)
                self.assertEqual(second_output[0], 0.25)
                self.assertEqual(
                    player.status()["diagnostics"]["clicks_written"], 2
                )

    def test_forward_and_backward_locates_discard_pending_boundary_click(self):
        for locate_frame in (0, 441000):
            with self.subTest(locate_frame=locate_frame):
                clock = transport_coordinator.TransportClock(
                    SimpleNamespace(POSITION_BBT=FakeJack.POSITION_BBT),
                    transport_coordinator.TransportSettings.create(240, "4/4"),
                )
                first = self.make_timebase_position(clock, 286586)
                located = self.make_timebase_position(clock, locate_frame)
                player = self.make_enabled_player(
                    [
                        (FakeJack.ROLLING, first),
                        (FakeJack.ROLLING, located),
                    ],
                    samplerate=44100,
                )
                player._samples = self.make_test_sample()

                player.process(64)
                self.assertIsNotNone(player._pending_click)
                player.process(64)

                self.assertIsNone(player._pending_click)
                self.assertEqual(player.left_port.buffer[0], 0.25)
                self.assertEqual(
                    player.status()["diagnostics"]["clicks_written"], 1
                )

    def test_tick_double_and_bbt_offset_are_used_only_with_valid_flags(self):
        fractional = make_position(
            frame_rate=44100,
            beats_per_minute=240.0,
            bar=7,
            beat=2,
            tick=1909,
            tick_double=1909.8993197278912,
            bbt_offset=100,
            valid=(
                FakeJack.POSITION_BBT
                | jack_transport_api.JACK_TICK_DOUBLE
            ),
        )
        self.assertEqual(
            metronome.click_events(
                1, fractional, 64, 44100, 1, FakeJack.POSITION_BBT, (7, 2)
            ),
            ((58, False, (7, 3)),),
        )

        integer_fallback = make_position(
            frame_rate=44100,
            beats_per_minute=240.0,
            bar=7,
            beat=2,
            tick=1909,
            tick_double=1919.5,
            bbt_offset=1000,
        )
        self.assertEqual(
            metronome.click_events(
                1,
                integer_fallback,
                64,
                44100,
                1,
                FakeJack.POSITION_BBT,
                (7, 2),
            ),
            ((64, False, (7, 3)),),
        )

        offset_position = make_position(
            bar=1,
            beat=1,
            tick=1919,
            tick_double=1919.5,
            bbt_offset=10,
            valid=(
                FakeJack.POSITION_BBT
                | jack_transport_api.JACK_TICK_DOUBLE
                | jack_transport_api.JACK_BBT_FRAME_OFFSET
            ),
        )
        self.assertEqual(
            metronome.click_events(
                1, offset_position, 24000, 48000, 1, FakeJack.POSITION_BBT
            ),
            ((23997, False, (1, 3)),),
        )

        offset_ignored = make_position(
            tick=1919,
            tick_double=1919.5,
            bbt_offset=10,
        )
        self.assertEqual(
            metronome.click_events(
                1, offset_ignored, 24000, 48000, 1, FakeJack.POSITION_BBT
            ),
            ((13, False, (1, 2)),),
        )

    def test_invalid_bbt_does_not_schedule_a_fractional_click(self):
        position = make_position(
            valid=(
                jack_transport_api.JACK_TICK_DOUBLE
                | jack_transport_api.JACK_BBT_FRAME_OFFSET
            ),
            tick_double=100.5,
            bbt_offset=3,
        )

        self.assertEqual(
            metronome.click_events(1, position, 64, 48000, 1, 16), ()
        )

    def test_changed_tempo_and_meter_are_used_for_new_measure_click(self):
        position = make_position(
            bar=2,
            beat=1,
            tick=0,
            beats_per_bar=3.0,
            beats_per_minute=90.0,
            tick_double=0.0,
            valid=(
                FakeJack.POSITION_BBT
                | jack_transport_api.JACK_TICK_DOUBLE
                | jack_transport_api.JACK_BBT_FRAME_OFFSET
            ),
        )

        self.assertEqual(
            metronome.click_events(
                1, position, 64, 48000, 1, FakeJack.POSITION_BBT
            ),
            ((0, True, (2, 1)),),
        )

    def test_scheduler_ignores_stopped_invalid_and_inconsistent_positions(self):
        position = make_position()
        self.assertEqual(
            metronome.click_events(0, position, 256, 48000, 1, 16), ()
        )
        self.assertEqual(
            metronome.click_events(
                1, make_position(valid=0), 256, 48000, 1, 16
            ),
            (),
        )
        self.assertEqual(
            metronome.click_events(
                1, make_position(unique_2=2), 256, 48000, 1, 16
            ),
            (),
        )

    def test_callback_diagnostics_count_only_requested_transport_events(self):
        api = SimpleNamespace(
            query=mock.Mock(
                side_effect=[
                    (FakeJack.ROLLING, make_position(tick=100)),
                    (FakeJack.ROLLING, make_position(valid=0)),
                    (FakeJack.ROLLING, make_position(unique_2=2)),
                    FakeJack.JackError("position unavailable"),
                ]
            )
        )
        player = metronome.MetronomePlayer(
            FakeClient(), api, FakeJack, directory=SAMPLE_DIRECTORY
        )
        player.connect_outputs()
        player.set_enabled(True)

        for _ in range(4):
            player.process(32)

        diagnostics = player.status()["diagnostics"]
        self.assertEqual(
            diagnostics,
            {
                "callbacks": 4,
                "rolling_callbacks": 3,
                "invalid_bbt_positions": 1,
                "inconsistent_bbt_positions": 1,
                "position_query_errors": 1,
                "callbacks_with_click": 0,
                "clicks_written": 0,
            },
        )

    def test_fully_contained_click_is_counted_once(self):
        api = SimpleNamespace(query=mock.Mock())
        player = metronome.MetronomePlayer(
            FakeClient(), api, FakeJack, directory=SAMPLE_DIRECTORY
        )
        self.assertTrue(player.connect_outputs())
        player.set_enabled(True)
        click_length = len(player._samples.accent.left)
        api.query.return_value = (
            FakeJack.ROLLING,
            make_position(
                beats_per_minute=48000 * 60 / (click_length + 2)
            ),
        )

        player.process(click_length)

        diagnostics = player.status()["diagnostics"]
        self.assertEqual(diagnostics["callbacks_with_click"], 1)
        self.assertEqual(diagnostics["clicks_written"], 1)

    def test_click_split_across_buffers_counts_each_buffer_but_one_click(self):
        player = self.make_enabled_player(
            [
                (FakeJack.ROLLING, make_position()),
                (FakeJack.ROLLING, make_position(tick=1, frame=1)),
                (FakeJack.ROLLING, make_position(tick=2, frame=2)),
            ]
        )
        click_length = len(player._samples.accent.left)
        self.assertGreater(click_length, 2)
        first_buffer = 1
        second_buffer = 1
        third_buffer = click_length - first_buffer - second_buffer

        player.process(first_buffer)
        player.process(second_buffer)
        player.process(third_buffer)

        diagnostics = player.status()["diagnostics"]
        self.assertEqual(diagnostics["callbacks_with_click"], 3)
        self.assertEqual(diagnostics["clicks_written"], 1)

    def test_multiple_clicks_in_one_buffer_count_once_per_callback(self):
        player = self.make_enabled_player(
            [
                (
                    FakeJack.ROLLING,
                    make_position(beats_per_minute=60000),
                ),
                (
                    FakeJack.ROLLING,
                    make_position(frame=128, beats_per_minute=60000),
                ),
            ]
        )
        sample = SimpleNamespace(
            left=(0.25,) * 256,
            right=(0.25,) * 256,
        )
        player._samples = SimpleNamespace(regular=sample, accent=sample)

        player.process(128)
        first_diagnostics = player.status()["diagnostics"]
        self.assertEqual(first_diagnostics["callbacks_with_click"], 1)
        self.assertEqual(first_diagnostics["clicks_written"], 3)
        self.assertEqual(len(player._voices), 3)

        player.process(128)

        diagnostics = player.status()["diagnostics"]
        self.assertEqual(diagnostics["callbacks_with_click"], 2)
        self.assertEqual(diagnostics["clicks_written"], 3)

    def test_continuation_without_new_click_counts_only_callback(self):
        player = self.make_enabled_player(
            [
                (FakeJack.ROLLING, make_position()),
                (FakeJack.ROLLING, make_position(tick=1, frame=1)),
            ]
        )

        player.process(1)
        player.process(1)

        diagnostics = player.status()["diagnostics"]
        self.assertEqual(diagnostics["callbacks_with_click"], 2)
        self.assertEqual(diagnostics["clicks_written"], 1)

    def test_click_release_after_disabling_counts_buffer_only(self):
        player = self.make_enabled_player(
            [
                (FakeJack.ROLLING, make_position()),
                (FakeJack.ROLLING, make_position(tick=1, frame=1)),
            ]
        )

        player.process(1)
        player.set_enabled(False)
        player.process(1)

        diagnostics = player.status()["diagnostics"]
        self.assertEqual(diagnostics["callbacks_with_click"], 2)
        self.assertEqual(diagnostics["clicks_written"], 1)

    def test_silent_block_skips_clipping(self):
        player = self.make_enabled_player(
            [(FakeJack.STOPPED, make_position())]
        )

        with mock.patch.object(player, "_clip_buffers") as clip_buffers:
            player.process(64)

        clip_buffers.assert_not_called()
        self.assertEqual(player.left_port.buffer, [0.0] * 64)
        self.assertEqual(player.right_port.buffer, [0.0] * 64)

    def test_buffers_bulk_fill_exact_blocks_on_both_channels(self):
        player = self.make_enabled_player([])

        for frame_count in (1, 32, 64, 128, 256):
            with self.subTest(frame_count=frame_count):
                left = FillBuffer([0.25] * frame_count)
                right = FillBuffer([-0.5] * frame_count)
                player.left_port = SimpleNamespace(get_array=lambda: left)
                player.right_port = SimpleNamespace(get_array=lambda: right)

                result_left, result_right = player._buffers(frame_count)

                self.assertIs(result_left, left)
                self.assertIs(result_right, right)
                self.assertEqual(left.values, [0.0] * frame_count)
                self.assertEqual(right.values, [0.0] * frame_count)
                self.assertEqual(left.fill_calls, 1)
                self.assertEqual(right.fill_calls, 1)
                self.assertEqual(left.index_writes, 0)
                self.assertEqual(right.index_writes, 0)

    def test_buffers_preserve_fallback_for_simulated_and_unexpected_sizes(self):
        player = self.make_enabled_player([])
        left = FakeBuffer([0.25, 0.5, -0.5, 0.75, 1.0])
        right = FakeBuffer([-0.25, -0.5, 0.5, -0.75, -1.0])
        player.left_port = SimpleNamespace(get_array=lambda: left)
        player.right_port = SimpleNamespace(get_array=lambda: right)

        player._buffers(4)

        self.assertEqual(left, [0.0, 0.0, 0.0, 0.0, 1.0])
        self.assertEqual(right, [0.0, 0.0, 0.0, 0.0, -1.0])

        left = FillBuffer([0.25] * 5)
        right = FillBuffer([-0.5] * 5)
        player.left_port = SimpleNamespace(get_array=lambda: left)
        player.right_port = SimpleNamespace(get_array=lambda: right)

        player._buffers(4)

        self.assertEqual(left.values, [0.0, 0.0, 0.0, 0.0, 0.25])
        self.assertEqual(right.values, [0.0, 0.0, 0.0, 0.0, -0.5])
        self.assertEqual(left.fill_calls, 0)
        self.assertEqual(right.fill_calls, 0)
        self.assertEqual(left.index_writes, 4)
        self.assertEqual(right.index_writes, 4)

    def test_buffers_keep_short_and_empty_buffer_behavior(self):
        player = self.make_enabled_player([])
        left = [0.25]
        right = [-0.5]
        player.left_port = SimpleNamespace(get_array=lambda: left)
        player.right_port = SimpleNamespace(get_array=lambda: right)

        with self.assertRaises(IndexError):
            player._buffers(2)

        self.assertEqual(left, [0.0])
        self.assertEqual(right, [0.0])

        left = []
        right = []
        player.left_port = SimpleNamespace(get_array=lambda: left)
        player.right_port = SimpleNamespace(get_array=lambda: right)
        self.assertEqual(player._buffers(0), (left, right))
        self.assertEqual(left, [])
        self.assertEqual(right, [])

    def test_new_voice_triggers_clipping(self):
        player = self.make_enabled_player(
            [(FakeJack.ROLLING, make_position())]
        )
        sample = SimpleNamespace(left=(0.25, 0.5), right=(0.25, 0.5))
        player._samples = SimpleNamespace(regular=sample, accent=sample)

        with mock.patch.object(player, "_clip_buffers") as clip_buffers:
            player.process(1)

        clip_buffers.assert_called_once_with(
            player.left_port.buffer, player.right_port.buffer, 1
        )
        self.assertEqual(player.left_port.buffer, [0.25])
        self.assertEqual(player.right_port.buffer, [0.25])

    def test_continuing_voice_triggers_clipping(self):
        player = self.make_enabled_player(
            [
                (FakeJack.ROLLING, make_position()),
                (FakeJack.ROLLING, make_position(tick=1)),
            ]
        )
        sample = SimpleNamespace(
            left=(0.25, 0.5, 0.75),
            right=(0.25, 0.5, 0.75),
        )
        player._samples = SimpleNamespace(regular=sample, accent=sample)
        player.process(1)

        with mock.patch.object(player, "_clip_buffers") as clip_buffers:
            player.process(1)

        clip_buffers.assert_called_once_with(
            player.left_port.buffer, player.right_port.buffer, 1
        )
        self.assertEqual(player.left_port.buffer, [0.5])
        self.assertEqual(player.right_port.buffer, [0.5])

    def test_release_queue_triggers_clipping_while_writing_samples(self):
        player = self.make_enabled_player(
            [
                (FakeJack.ROLLING, make_position()),
                (FakeJack.ROLLING, make_position(tick=1)),
            ]
        )
        sample = SimpleNamespace(
            left=(0.25, 0.5, 0.75),
            right=(0.25, 0.5, 0.75),
        )
        player._samples = SimpleNamespace(regular=sample, accent=sample)
        player.process(1)
        player.set_enabled(False)

        with mock.patch.object(player, "_clip_buffers") as clip_buffers:
            player.process(1)

        clip_buffers.assert_called_once_with(
            player.left_port.buffer, player.right_port.buffer, 1
        )
        self.assertEqual(player.left_port.buffer, [0.5])
        self.assertEqual(player.right_port.buffer, [0.5])

    def test_finished_voice_skips_clipping_on_following_silent_block(self):
        player = self.make_enabled_player(
            [
                (FakeJack.ROLLING, make_position()),
                (FakeJack.ROLLING, make_position(tick=1)),
                (FakeJack.ROLLING, make_position(tick=2)),
            ]
        )
        sample = SimpleNamespace(left=(0.25, 0.5), right=(0.25, 0.5))
        player._samples = SimpleNamespace(regular=sample, accent=sample)

        with mock.patch.object(player, "_clip_buffers") as clip_buffers:
            player.process(1)
            player.process(1)
            player.process(1)

        self.assertEqual(clip_buffers.call_count, 2)
        self.assertEqual(player.left_port.buffer, [0.0])
        self.assertEqual(player.right_port.buffer, [0.0])

    def test_written_samples_remain_clamped(self):
        player = self.make_enabled_player(
            [(FakeJack.ROLLING, make_position())]
        )
        sample = SimpleNamespace(
            left=(1.5, -1.5),
            right=(-2.0, 2.0),
        )
        player._samples = SimpleNamespace(regular=sample, accent=sample)

        player.process(2)

        self.assertEqual(player.left_port.buffer, [1.0, -1.0])
        self.assertEqual(player.right_port.buffer, [-1.0, 1.0])

    def test_click_release_after_transport_stop_counts_buffer_only(self):
        player = self.make_enabled_player(
            [
                (FakeJack.ROLLING, make_position()),
                (FakeJack.STOPPED, make_position()),
            ]
        )

        with mock.patch.object(player, "_clip_buffers") as clip_buffers:
            player.process(1)
            player.process(1)

        diagnostics = player.status()["diagnostics"]
        self.assertEqual(diagnostics["callbacks_with_click"], 2)
        self.assertEqual(diagnostics["clicks_written"], 1)
        self.assertEqual(clip_buffers.call_count, 2)

    def test_callback_without_click_or_voice_does_not_increment_click_counters(self):
        player = self.make_enabled_player(
            [
                (
                    FakeJack.ROLLING,
                    make_position(tick=1, beats_per_minute=1.0),
                )
            ]
        )

        player.process(32)

        diagnostics = player.status()["diagnostics"]
        self.assertEqual(diagnostics["callbacks_with_click"], 0)
        self.assertEqual(diagnostics["clicks_written"], 0)

    def test_click_without_sample_frames_does_not_increment_click_counters(self):
        player = self.make_enabled_player(
            [(FakeJack.ROLLING, make_position())]
        )
        empty_sample = SimpleNamespace(left=(), right=())
        player._samples = SimpleNamespace(
            regular=empty_sample,
            accent=empty_sample,
        )

        player.process(32)

        diagnostics = player.status()["diagnostics"]
        self.assertEqual(diagnostics["callbacks_with_click"], 0)
        self.assertEqual(diagnostics["clicks_written"], 0)

    def test_position_query_error_does_not_increment_click_counters(self):
        player = self.make_enabled_player(
            [FakeJack.JackError("position unavailable")]
        )

        player.process(32)

        diagnostics = player.status()["diagnostics"]
        self.assertEqual(diagnostics["callbacks_with_click"], 0)
        self.assertEqual(diagnostics["clicks_written"], 0)

    def test_sample_sets_match_jack_sample_rates_and_decode_all_48khz_presets(self):
        rates = (32000, 44100, 48000, 88200, 96000, 176400, 192000)
        removed_sounds = {"FL_Studio", "Logic", "Maschine", "Reason"}
        for sample_rate in rates:
            with self.subTest(sample_rate=sample_rate):
                available = metronome.available_sounds(SAMPLE_DIRECTORY, sample_rate)
                self.assertIn(
                    metronome.DEFAULT_SOUND,
                    available,
                )
                self.assertTrue(removed_sounds.isdisjoint(available))
                pair = metronome.load_sound_pair(
                    SAMPLE_DIRECTORY, metronome.DEFAULT_SOUND, sample_rate
                )
                self.assertTrue(pair.regular.left)
                self.assertTrue(pair.accent.left)

        for sound in metronome.available_sounds(SAMPLE_DIRECTORY, 48000):
            with self.subTest(sound=sound):
                self.assertTrue(
                    metronome.load_sound_pair(
                        SAMPLE_DIRECTORY, sound, 48000
                    ).accent.left
                )

    def test_live_enable_waits_for_next_beat_and_disable_stops_new_clicks(self):
        client = FakeClient()
        position = make_position(tick=960)
        api = SimpleNamespace(query=mock.Mock(return_value=(FakeJack.ROLLING, position)))
        player = metronome.MetronomePlayer(
            client, api, FakeJack, directory=SAMPLE_DIRECTORY
        )
        self.assertTrue(player.connect_outputs())
        self.assertTrue(player.ready)
        self.assertEqual(player.sample_rate, 48000)
        self.assertEqual(
            client.connections,
            [
                ("LooperPiTransport:metronome_L", "system:playback_1"),
                ("LooperPiTransport:metronome_R", "system:playback_2"),
            ],
        )

        player.process(32)
        self.assertFalse(any(client.ports["metronome_L"].buffer))
        player.set_enabled(True)
        accent = player._samples.regular
        first_audible = next(
            index for index, value in enumerate(accent.left) if value != 0
        )
        frame_count = 12000 + first_audible + 1
        player.process(frame_count)
        output = client.ports["metronome_L"].buffer
        self.assertFalse(any(output[:12000]))
        self.assertNotEqual(output[12000 + first_audible], 0)

        player.set_enabled(False)
        player.process(256)
        self.assertFalse(any(client.ports["metronome_L"].buffer[144:256]))
        self.assertTrue(player.enabled is False)
        self.assertEqual(api.query.call_count, 3)

    def test_volume_scales_complete_clicks_after_ramp_on_both_channels(self):
        block_size = 128
        sample_frames = block_size * 6
        regular = metronome.StereoSample(
            array("f", [0.2] * sample_frames),
            array("f", [0.1] * sample_frames),
        )
        accent = metronome.StereoSample(
            array("f", [0.4] * sample_frames),
            array("f", [0.3] * sample_frames),
        )

        for beat, accented in ((1, True), (2, False)):
            for volume in (0, 25, 50, 75, 100):
                with self.subTest(beat=beat, volume=volume):
                    player, client, api, _regular, _accent = self.make_volume_player(
                        volume, beat
                    )
                    sample = accent if accented else regular
                    player._samples = metronome.SoundPair(regular, accent)
                    left, right = self.process_click_blocks(
                        player, client, api, beat, 6
                    )
                    gain = volume / 100
                    expected_left = [value * gain for value in sample.left]
                    expected_right = [value * gain for value in sample.right]
                    self.assertEqual(left, expected_left)
                    self.assertEqual(right, expected_right)
                    self.assertEqual(
                        player.status()["diagnostics"]["clicks_written"], 1
                    )
                    self.assertEqual(player._last_scheduled_beat, (1, beat))
                    self.assertEqual(player.status()["volume"], volume)
                    self.assertTrue(player.enabled)

    def test_stable_unity_gain_does_not_access_audio_buffers(self):
        player, _client, _api, _regular, _accent = self.make_volume_player(100)
        player._volume_ramp_position = player._volume_ramp_frames
        left = NoAccessBuffer()
        right = NoAccessBuffer()

        player._apply_volume(left, right, 64, has_signal=True)

        self.assertEqual(player._volume_gain, 1.0)
        self.assertEqual(
            player._volume_ramp_position, player._volume_ramp_frames
        )

    def test_transition_to_unity_preserves_ramp_from_zero_and_50_percent(self):
        ramp_frames = 240
        block_size = 64
        sample_frames = 256

        for start_volume in (0, 50):
            with self.subTest(start_volume=start_volume):
                player, client, api, _regular, _accent = self.make_volume_player(
                    start_volume
                )
                sample = metronome.StereoSample(
                    array("f", [0.5] * sample_frames),
                    array("f", [0.25] * sample_frames),
                )
                player._samples = metronome.SoundPair(sample, sample)
                player.set_volume(100)

                left_output = []
                right_output = []
                for block_index in range(sample_frames // block_size):
                    frame = block_index * block_size
                    api.query.return_value = (
                        FakeJack.ROLLING,
                        make_position(
                            frame=frame,
                            tick=round(frame * 1920 / 24000),
                        ),
                    )
                    player.process(block_size)
                    left_output.extend(
                        client.ports["metronome_L"].buffer[:block_size]
                    )
                    right_output.extend(
                        client.ports["metronome_R"].buffer[:block_size]
                    )

                start_gain = start_volume / 100
                expected_gains = []
                for frame_index in range(sample_frames):
                    position = min(frame_index + 1, ramp_frames)
                    progress = position / ramp_frames
                    expected_gains.append(
                        start_gain + (1.0 - start_gain) * progress
                    )
                expected_left = [
                    value * gain
                    for value, gain in zip(sample.left, expected_gains)
                ]
                expected_right = [
                    value * gain
                    for value, gain in zip(sample.right, expected_gains)
                ]

                self.assertEqual(left_output, expected_left)
                self.assertEqual(right_output, expected_right)
                self.assertEqual(player._volume_gain, 1.0)
                self.assertEqual(
                    player._volume_ramp_position, ramp_frames
                )
                self.assertEqual(player._last_scheduled_beat, (1, 1))
                diagnostics = player.status()["diagnostics"]
                self.assertEqual(diagnostics["clicks_written"], 1)
                self.assertEqual(
                    diagnostics["callbacks_with_click"], sample_frames // block_size
                )

    def test_volume_change_applies_target_after_transition_to_both_channels(self):
        block_size = 128
        sample_frames = block_size * 5
        regular = metronome.StereoSample(
            array("f", [0.4] * sample_frames),
            array("f", [0.2] * sample_frames),
        )
        accent = metronome.StereoSample(
            array("f", [0.6] * sample_frames),
            array("f", [0.3] * sample_frames),
        )
        player, client, api, _regular, _accent = self.make_volume_player(100)
        player._samples = metronome.SoundPair(regular, accent)

        self.process_click_blocks(player, client, api, 1, 1)
        player.set_volume(25)
        self.process_click_blocks(player, client, api, 1, 2, start_block=1)
        left, right = self.process_click_blocks(
            player, client, api, 1, 1, start_block=3
        )

        self.assertEqual(left, [value * 0.25 for value in accent.left[384:512]])
        self.assertEqual(right, [value * 0.25 for value in accent.right[384:512]])
        self.assertEqual(player.status()["volume"], 25)

    def test_volume_change_during_playback_keeps_click_schedule_running(self):
        player, client, api, _regular, _accent = self.make_volume_player(100)
        player.process(8)
        self.assertEqual(player.status()["diagnostics"]["clicks_written"], 1)
        self.assertEqual(player._last_scheduled_beat, (1, 1))

        player.set_volume(0)
        api.query.return_value = (
            FakeJack.ROLLING,
            make_position(frame=8, tick=38),
        )
        player.process(player._volume_ramp_frames)

        self.assertTrue(player.enabled)
        self.assertEqual(player.status()["volume"], 0)
        self.assertEqual(player._last_scheduled_beat, (1, 1))
        self.assertEqual(player.status()["diagnostics"]["clicks_written"], 1)
        self.assertFalse(any(client.ports["metronome_L"].buffer[64:]))
        self.assertEqual(api.query.call_count, 2)

    def test_silent_callbacks_advance_volume_ramp_without_buffer_access(self):
        ramp_frames = 240
        block_sizes = (64, 64, 64, 64)

        for volume in (0, 25, 50, 100):
            with self.subTest(volume=volume):
                api = SimpleNamespace(
                    query=mock.Mock(
                        return_value=(FakeJack.STOPPED, make_position())
                    )
                )
                player = metronome.MetronomePlayer(
                    FakeClient(),
                    api,
                    FakeJack,
                    directory=SAMPLE_DIRECTORY,
                    volume_percent=100,
                )
                player.set_volume(volume)
                player._buffers = mock.Mock(
                    return_value=(NoAccessBuffer(), NoAccessBuffer())
                )

                elapsed_frames = 0
                target_gain = volume / 100
                for block_size in block_sizes:
                    player.process(block_size)
                    elapsed_frames += block_size
                    expected_position = min(elapsed_frames, ramp_frames)
                    progress = expected_position / ramp_frames
                    expected_gain = (
                        1.0 + (target_gain - 1.0) * progress
                        if expected_position < ramp_frames
                        else target_gain
                    )
                    self.assertEqual(
                        player._volume_ramp_position, expected_position
                    )
                    self.assertEqual(player._volume_gain, expected_gain)

                diagnostics = player.status()["diagnostics"]
                self.assertEqual(diagnostics["callbacks_with_click"], 0)
                self.assertEqual(diagnostics["clicks_written"], 0)
                self.assertIsNone(player._last_scheduled_beat)
                self.assertIsNone(player._pending_click)
                self.assertEqual(api.query.call_count, len(block_sizes))

    def test_sound_appearing_during_silent_ramp_uses_elapsed_gain(self):
        client = FakeClient()
        api = SimpleNamespace(
            query=mock.Mock(
                return_value=(FakeJack.STOPPED, make_position())
            )
        )
        player = metronome.MetronomePlayer(
            client, api, FakeJack, directory=SAMPLE_DIRECTORY
        )
        player.connect_outputs()
        sample = metronome.StereoSample(
            array("f", [0.5] * 64), array("f", [0.25] * 64)
        )
        player._samples = metronome.SoundPair(sample, sample)
        player.set_volume(0)

        player.process(64)
        player.process(64)
        self.assertEqual(player._volume_ramp_position, 128)

        api.query.return_value = (
            FakeJack.ROLLING,
            make_position(frame=0, tick=0),
        )
        player.set_enabled(True)
        player.process(64)

        expected_gains = [
            1.0 - (129 + index) / player._volume_ramp_frames
            for index in range(64)
        ]
        self.assertEqual(
            client.ports["metronome_L"].buffer[:64],
            [value * gain for value, gain in zip(sample.left, expected_gains)],
        )
        self.assertEqual(
            client.ports["metronome_R"].buffer[:64],
            [value * gain for value, gain in zip(sample.right, expected_gains)],
        )
        self.assertEqual(player._volume_ramp_position, 192)
        self.assertEqual(player._last_scheduled_beat, (1, 1))
        self.assertEqual(player.status()["diagnostics"]["clicks_written"], 1)
        self.assertEqual(
            player.status()["diagnostics"]["callbacks_with_click"], 1
        )

    def test_silent_block_after_voice_ends_continues_ramp(self):
        client = FakeClient()
        api = SimpleNamespace(
            query=mock.Mock(
                return_value=(
                    FakeJack.ROLLING,
                    make_position(frame=0, tick=0),
                )
            )
        )
        player = metronome.MetronomePlayer(
            client, api, FakeJack, directory=SAMPLE_DIRECTORY
        )
        player.connect_outputs()
        sample = metronome.StereoSample(
            array("f", [0.4] * 128), array("f", [0.2] * 128)
        )
        player._samples = metronome.SoundPair(sample, sample)
        player.set_enabled(True)
        player.process(64)
        self.assertEqual(player._last_scheduled_beat, (1, 1))

        player.set_volume(0)
        api.query.return_value = (
            FakeJack.ROLLING,
            make_position(frame=64, tick=5),
        )
        player.process(64)
        expected_gains = [
            1.0 - (index + 1) / player._volume_ramp_frames
            for index in range(64)
        ]
        self.assertEqual(
            client.ports["metronome_L"].buffer[:64],
            [value * gain for value, gain in zip(sample.left[64:], expected_gains)],
        )
        self.assertEqual(
            client.ports["metronome_R"].buffer[:64],
            [value * gain for value, gain in zip(sample.right[64:], expected_gains)],
        )
        self.assertEqual(player._volume_ramp_position, 64)

        api.query.return_value = (
            FakeJack.ROLLING,
            make_position(frame=128, tick=10),
        )
        player._buffers = mock.Mock(
            return_value=(NoAccessBuffer(), NoAccessBuffer())
        )
        player.process(64)

        self.assertEqual(player._volume_ramp_position, 128)
        self.assertEqual(player._last_scheduled_beat, (1, 1))
        self.assertIsNone(player._pending_click)
        diagnostics = player.status()["diagnostics"]
        self.assertEqual(diagnostics["clicks_written"], 1)
        self.assertEqual(diagnostics["callbacks_with_click"], 2)

    def test_volume_rejects_non_integer_and_out_of_range_values(self):
        player, _client, _api, _regular, _accent = self.make_volume_player(100)
        for volume in (True, -1, 101, 50.0, "50"):
            with self.subTest(volume=volume):
                with self.assertRaises(ValueError):
                    player.set_volume(volume)

    def test_selecting_sound_loads_new_samples_and_updates_status(self):
        player = metronome.MetronomePlayer(
            FakeClient(), SimpleNamespace(query=mock.Mock()), FakeJack,
            directory=SAMPLE_DIRECTORY,
        )
        original = player._samples.regular.left

        player.select_sound("Cubase")

        self.assertEqual(player.status()["sound"], "Cubase")
        self.assertEqual(player.sample_rate, 48000)
        self.assertIsNot(player._samples.regular.left, original)
        self.assertEqual(
            list(player._samples.regular.left),
            list(
                metronome.load_sound_pair(
                    SAMPLE_DIRECTORY, "Cubase", 48000
                ).regular.left
            ),
        )

    def test_stop_releases_current_sample_and_then_outputs_silence(self):
        client = FakeClient()
        transport_state = {"state": FakeJack.ROLLING}
        api = SimpleNamespace(
            query=mock.Mock(
                side_effect=lambda: (
                    transport_state["state"],
                    make_position(),
                )
            )
        )
        player = metronome.MetronomePlayer(
            client, api, FakeJack, directory=SAMPLE_DIRECTORY
        )
        player.connect_outputs()
        player.set_enabled(True)
        player.process(256)

        transport_state["state"] = FakeJack.STOPPED
        player.process(256)
        self.assertFalse(any(client.ports["metronome_L"].buffer[144:]))
        player.process(256)
        self.assertFalse(any(client.ports["metronome_L"].buffer))


if __name__ == "__main__":
    unittest.main()
