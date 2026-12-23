import json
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
import metronome_client
import metronome_protocol


def position(
    *,
    bar=1,
    beat=1,
    tick=0,
    tick_double=None,
    frame=0,
    tempo=120.0,
    beats_per_bar=4.0,
    beat_type=4.0,
    ticks_per_beat=1920.0,
    valid=16,
):
    return SimpleNamespace(
        bar=bar,
        beat=beat,
        tick=tick,
        tick_double=float(tick if tick_double is None else tick_double),
        frame=frame,
        beats_per_minute=tempo,
        beats_per_bar=beats_per_bar,
        beat_type=beat_type,
        ticks_per_beat=ticks_per_beat,
        valid=valid,
    )


class MetronomeEngineTests(unittest.TestCase):
    def make_engine(self, settings=None, sample_rate=48000):
        settings = settings or metronome_protocol.MetronomeSettings.create(
            True,
            0.5,
            1,
            True,
        )
        return metronome.MetronomeEngine(settings, sample_rate)

    def render(self, engine, nframes, bbt, transport_state=1):
        output_1 = array("f", [0.0]) * nframes
        output_2 = array("f", [0.0]) * nframes
        engine.render_block(
            nframes,
            bbt,
            transport_state,
            16,
            1,
            output_1,
            output_2,
        )
        return output_1, output_2

    def test_accent_and_normal_clicks_are_distinct(self):
        engine = self.make_engine()
        accent, _ = self.render(engine, 1000, position())
        self.assertEqual(engine.status()["last_click"], "accent")
        self.assertGreater(max(abs(value) for value in accent), 0.1)

        normal_engine = self.make_engine()
        normal, _ = self.render(
            normal_engine,
            1000,
            position(beat=2),
        )
        self.assertEqual(normal_engine.status()["last_click"], "normal")
        self.assertGreater(max(abs(value) for value in normal), 0.1)
        self.assertNotEqual(
            engine._woodblock_accent,
            engine._woodblock_normal,
        )

    def test_subdivision_schedules_eighths_at_the_expected_frames(self):
        settings = metronome_protocol.MetronomeSettings.create(
            True,
            0.5,
            2,
            True,
        )
        engine = self.make_engine(settings)
        output, _ = self.render(engine, 13000, position())

        self.assertGreater(max(abs(value) for value in output[:1000]), 0.0)
        self.assertGreater(
            max(abs(value) for value in output[12000:13000]),
            0.0,
        )

    def test_tempo_change_changes_the_next_click_frame(self):
        engine = self.make_engine()
        output, _ = self.render(
            engine,
            33200,
            position(beat=1, tick=0, tempo=90.0),
        )

        self.assertGreater(
            max(abs(value) for value in output[32000:33000]),
            0.0,
        )

    def test_fractional_tick_and_block_boundary_position_are_used(self):
        engine = self.make_engine()
        output, _ = self.render(
            engine,
            8,
            position(tick=1919, tick_double=1919.5),
        )

        self.assertGreater(
            max(abs(value) for value in output[6:8]),
            0.0,
        )

    def test_block_crossing_measure_boundary_has_only_one_accent(self):
        settings = metronome_protocol.MetronomeSettings.create(
            True,
            0.5,
            4,
            True,
        )
        engine = self.make_engine(settings)
        self.render(
            engine,
            20000,
            position(beat=4, tick=1919, tick_double=1919.5),
        )

        self.assertEqual(engine.status()["accent_count"], 1)

    def test_same_transport_frame_does_not_duplicate_a_click(self):
        engine = self.make_engine()
        first, _ = self.render(engine, 100, position(frame=10))
        duplicate, _ = self.render(engine, 100, position(frame=10))

        self.assertGreater(max(abs(value) for value in first), 0.0)
        self.assertTrue(all(value == 0.0 for value in duplicate))

    def test_meter_change_updates_the_reported_bar_signature(self):
        engine = self.make_engine()
        self.render(
            engine,
            100,
            position(beats_per_bar=3.0, beat_type=4.0),
        )

        self.assertEqual(engine.status()["meter"], "3/4")

    def test_stop_and_hot_disable_zero_the_output(self):
        engine = self.make_engine()
        stopped, _ = self.render(engine, 100, position(), transport_state=0)
        self.assertTrue(all(value == 0.0 for value in stopped))

        enabled, _ = self.render(engine, 100, position())
        self.assertGreater(max(abs(value) for value in enabled), 0.0)
        engine.set_settings(
            metronome_protocol.MetronomeSettings.create(
                False,
                0.5,
                1,
                True,
            )
        )
        disabled, _ = self.render(engine, 100, position())
        self.assertTrue(all(value == 0.0 for value in disabled))
        self.assertEqual(engine.status()["transport_state"], 1)
        self.assertEqual(engine.status()["bar"], 1)

    def test_transport_stop_then_resume_restarts_click_scheduling(self):
        engine = self.make_engine()
        stopped, _ = self.render(engine, 100, position(), transport_state=0)
        resumed, _ = self.render(engine, 100, position(), transport_state=1)

        self.assertTrue(all(value == 0.0 for value in stopped))
        self.assertGreater(max(abs(value) for value in resumed), 0.0)

    def test_invalid_bbt_does_not_render_a_click(self):
        engine = self.make_engine()
        output, _ = self.render(engine, 100, position(valid=0))

        self.assertTrue(all(value == 0.0 for value in output))

    def test_woodblock_and_beep_profiles_are_safe_and_distinct(self):
        engine = self.make_engine()
        profiles = [
            engine._woodblock_normal,
            engine._woodblock_accent,
            engine._beep_normal,
            engine._beep_accent,
        ]

        for profile in profiles:
            self.assertEqual(profile[-1], 0.0)
            self.assertLessEqual(max(abs(value) for value in profile), 0.451)
        self.assertNotEqual(engine._woodblock_normal, engine._beep_normal)
        self.assertNotEqual(
            engine._woodblock_accent,
            engine._woodblock_normal,
        )

    def test_subdivision_overlap_does_not_clip_and_stereo_is_identical(self):
        settings = metronome_protocol.MetronomeSettings.create(
            True,
            0.5,
            4,
            True,
            "digital_beep",
        )
        engine = self.make_engine(settings, sample_rate=48000)
        output_1, output_2 = self.render(
            engine,
            48000,
            position(tempo=300.0),
        )

        self.assertEqual(output_1, output_2)
        self.assertLessEqual(max(abs(value) for value in output_1), 1.0)

    def test_hot_sound_change_updates_the_selected_profile(self):
        engine = self.make_engine()
        engine.set_settings(
            metronome_protocol.MetronomeSettings.create(
                True,
                0.5,
                1,
                True,
                "digital_beep",
            )
        )

        self.assertEqual(engine.status()["sound"], "digital_beep")


class MetronomeProtocolTests(unittest.TestCase):
    def test_settings_are_validated_and_persisted_atomically(self):
        settings = metronome_protocol.MetronomeSettings.create(
            True,
            0.45,
            4,
            False,
            "digital_beep",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "metronome.json"
            metronome_protocol.save_settings(path, settings)
            loaded = metronome_protocol.load_settings(path)
            data = json.loads(path.read_text(encoding="utf-8"))

        self.assertEqual(loaded, settings)
        self.assertEqual(data["subdivision"], 4)
        self.assertEqual(data["sound"], "digital_beep")

    def test_invalid_settings_are_rejected(self):
        for subdivision in (0, 3, True):
            with self.subTest(subdivision=subdivision):
                with self.assertRaises(metronome_protocol.MetronomeValidationError):
                    metronome_protocol.MetronomeSettings.create(
                        True,
                        0.5,
                        subdivision,
                        True,
                    )

        with self.assertRaises(metronome_protocol.MetronomeValidationError):
            metronome_protocol.MetronomeSettings.create(
                True,
                0.5,
                1,
                True,
                "commercial_sample",
            )


class MetronomeJackClientTests(unittest.TestCase):
    def test_client_uses_its_own_jack_client_without_registering_timebase(self):
        class FakePort:
            def __init__(self, name):
                self.name = name

            def get_buffer(self):
                nframes = 256
                return bytearray((array("f", [0.0]) * nframes).tobytes())

            def is_connected_to(self, destination):
                return False

        class FakeClient:
            samplerate = 48000

            def __init__(self):
                self.process_callback = None
                self.connected = []
                self.outports = self.FakeOutPorts(
                    [
                        FakePort("LooperPiMetronome:out_1"),
                        FakePort("LooperPiMetronome:out_2"),
                    ],
                    self.register_port,
                )

            class FakeOutPorts(list):
                def __init__(self, ports, register_callback):
                    super().__init__(ports)
                    self.register_callback = register_callback

                def register(self, name, direction=None):
                    self.register_callback(name, direction)

            def set_shutdown_callback(self, callback):
                self.shutdown_callback = callback

            def set_process_callback(self, callback):
                self.process_callback = callback

            def register_port(self, name, direction=None):
                self.registered = getattr(self, "registered", []) + [name]

            def activate(self):
                self.activated = True

            def connect(self, source, destination):
                source_name = getattr(source, "name", source)
                self.connected.append((source_name, destination))

            def deactivate(self, ignore_errors=False):
                self.deactivated = True

            def close(self, ignore_errors=False):
                self.closed = True

        fake_client = FakeClient()
        fake_jack = SimpleNamespace(
            Client=mock.Mock(return_value=fake_client),
            IS_AUDIO_OUTPUT=1,
            POSITION_BBT=16,
            ROLLING=1,
            JackError=RuntimeError,
        )
        fake_api = mock.Mock()
        fake_api.query_state_into.return_value = 1
        settings = metronome_protocol.MetronomeSettings.create(
            True,
            0.5,
            1,
            True,
        )

        with mock.patch.object(
            metronome,
            "JackTransportAPI",
            return_value=fake_api,
        ):
            client = metronome.MetronomeJackClient(fake_jack, settings)
            client.connect()
            fake_client.process_callback(256)

        fake_jack.Client.assert_called_once_with(
            "LooperPiMetronome",
            no_start_server=True,
        )
        self.assertEqual(
            fake_client.connected,
            [
                ("LooperPiMetronome:out_1", "system:playback_1"),
                ("LooperPiMetronome:out_2", "system:playback_2"),
            ],
        )
        fake_api.query_state_into.assert_called_once()
        self.assertNotIn(
            "set_timebase_callback",
            [call[0] for call in fake_api.method_calls],
        )
        client.disconnect()
        self.assertTrue(fake_client.deactivated)
        self.assertTrue(fake_client.closed)


class MetronomeClientErrorTests(unittest.TestCase):
    class FakeConnection:
        def __init__(self, response=b'{"ok":true,"status":"active"}\n'):
            self.response = response
            self.sent = b""

        def __enter__(self):
            return self

        def __exit__(self, exception_type, exception, traceback):
            return False

        def settimeout(self, timeout):
            self.timeout = timeout

        def connect(self, path):
            self.path = path

        def sendall(self, data):
            self.sent = data

        def recv(self, size):
            value = self.response[:size]
            self.response = self.response[size:]
            return value

    def test_socket_missing_retries_then_reports_the_exact_cause(self):
        with (
            mock.patch.object(
                metronome_client,
                "metronome_socket_path",
                return_value=Path("/run/user/1000/looper-pi-metronome.sock"),
            ),
            mock.patch.object(
                metronome_client.socket,
                "socket",
                side_effect=FileNotFoundError("missing"),
            ),
            mock.patch.object(
                metronome_client.socket,
                "AF_UNIX",
                1,
                create=True,
            ),
            mock.patch.object(metronome_client.time, "sleep"),
        ):
            with self.assertRaises(metronome_client.MetronomeSocketMissingError):
                metronome_client.request_metronome("status")

    def test_delayed_service_start_succeeds_after_a_missing_socket(self):
        connection = self.FakeConnection()
        with (
            mock.patch.object(
                metronome_client,
                "metronome_socket_path",
                return_value=Path("/run/user/1000/looper-pi-metronome.sock"),
            ),
            mock.patch.object(
                metronome_client.socket,
                "socket",
                side_effect=[FileNotFoundError("missing"), connection],
            ),
            mock.patch.object(
                metronome_client.socket,
                "AF_UNIX",
                1,
                create=True,
            ),
            mock.patch.object(metronome_client.time, "sleep"),
        ):
            result = metronome_client.request_metronome("status")

        self.assertEqual(result["status"], "active")

    def test_restarted_service_succeeds_after_a_refused_socket(self):
        connection = self.FakeConnection()
        with (
            mock.patch.object(
                metronome_client,
                "metronome_socket_path",
                return_value=Path("/run/user/1000/looper-pi-metronome.sock"),
            ),
            mock.patch.object(
                metronome_client.socket,
                "socket",
                side_effect=[
                    ConnectionRefusedError("stale"),
                    connection,
                ],
            ),
            mock.patch.object(
                metronome_client.socket,
                "AF_UNIX",
                1,
                create=True,
            ),
            mock.patch.object(metronome_client.time, "sleep"),
        ):
            result = metronome_client.request_metronome("status")

        self.assertEqual(result["status"], "active")

    def test_refused_timeout_and_invalid_response_are_distinguished(self):
        cases = [
            (
                ConnectionRefusedError("refused"),
                metronome_client.MetronomeConnectionRefusedError,
            ),
            (
                metronome_client.socket.timeout("timeout"),
                metronome_client.MetronomeTimeoutError,
            ),
            (
                PermissionError("permission denied"),
                metronome_client.MetronomeClientError,
            ),
        ]
        for error, exception_type in cases:
            with self.subTest(exception=exception_type.__name__):
                with (
                    mock.patch.object(
                        metronome_client,
                        "metronome_socket_path",
                        return_value=Path("/run/user/1000/looper-pi-metronome.sock"),
                    ),
                    mock.patch.object(
                        metronome_client.socket,
                        "socket",
                        side_effect=error,
                    ),
                    mock.patch.object(
                        metronome_client.socket,
                        "AF_UNIX",
                        1,
                        create=True,
                    ),
                    mock.patch.object(metronome_client.time, "sleep"),
                ):
                    with self.assertRaises(exception_type):
                        metronome_client.request_metronome("status")

        with (
            mock.patch.object(
                metronome_client,
                "metronome_socket_path",
                return_value=Path("/run/user/1000/looper-pi-metronome.sock"),
            ),
            mock.patch.object(
                metronome_client.socket,
                "socket",
                return_value=self.FakeConnection(b"not-json\n"),
            ),
            mock.patch.object(
                metronome_client.socket,
                "AF_UNIX",
                1,
                create=True,
            ),
        ):
            with self.assertRaises(metronome_client.MetronomeInvalidResponseError):
                metronome_client.request_metronome("status")


class MetronomeServiceTests(unittest.TestCase):
    def test_service_persists_hot_settings_when_runtime_is_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "metronome.json"
            service = metronome.MetronomeService(path)
            result = service.dispatch(
                {
                    "command": "set_settings",
                    "enabled": True,
                    "volume": 0.6,
                    "subdivision": 4,
                    "accent_first": False,
                    "sound": "digital_beep",
                }
            )
            loaded = metronome_protocol.load_settings(path)

        self.assertEqual(result["status"], "unavailable")
        self.assertTrue(result["persisted"])
        self.assertFalse(result["runtime_applied"])
        self.assertEqual(loaded.volume, 0.6)
        self.assertEqual(loaded.subdivision, 4)
        self.assertEqual(loaded.sound, "digital_beep")


if __name__ == "__main__":
    unittest.main()
