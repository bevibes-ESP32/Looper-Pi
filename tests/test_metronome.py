import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "audio"))

import metronome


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


class FakeClient:
    def __init__(self):
        self.samplerate = 48000
        self.ports = {}
        self.connections = []
        self.outports = SimpleNamespace(register=self.register_port)
        self.process_callback = None

    def register_port(self, name):
        port = FakePort(f"LooperPiTransport:{name}")
        self.ports[name] = port
        return port

    def set_process_callback(self, callback):
        self.process_callback = callback

    def connect(self, source, destination):
        self.connections.append((source, destination))

    def disconnect(self, source, destination):
        self.connections.remove((source, destination))


class FakeJack:
    class JackError(Exception):
        pass

    ROLLING = 1
    STOPPED = 0
    POSITION_BBT = 16


def make_position(**overrides):
    values = {
        "unique_1": 1,
        "unique_2": 1,
        "valid": FakeJack.POSITION_BBT,
        "frame_rate": 48000,
        "bar": 1,
        "beat": 1,
        "tick": 0,
        "beats_per_bar": 4.0,
        "ticks_per_beat": 1920.0,
        "beats_per_minute": 120.0,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class MetronomeScheduleTests(unittest.TestCase):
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

    def test_sample_sets_match_jack_sample_rates_and_decode_all_48khz_presets(self):
        rates = (32000, 44100, 48000, 88200, 96000, 176400, 192000)
        for sample_rate in rates:
            with self.subTest(sample_rate=sample_rate):
                self.assertIn(
                    metronome.DEFAULT_SOUND,
                    metronome.available_sounds(SAMPLE_DIRECTORY, sample_rate),
                )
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
