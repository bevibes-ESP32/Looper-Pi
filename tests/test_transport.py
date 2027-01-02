import ctypes
import json
import re
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from unittest import mock
from xml.etree import ElementTree


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "audio"))
sys.path.insert(0, str(ROOT / "web"))

import jack_transport_api
import transport_client
import transport_protocol
import transport_coordinator
import web
from looper_controller import LooperController, jack_bar_eighths


class TransportProtocolTests(unittest.TestCase):
    def test_web_waits_for_backend_runtime_without_initializing(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_path = Path(temporary_directory) / "runtime.json"
            controller = LooperController(
                client=mock.Mock(),
                transport_request=mock.Mock(),
                runtime_state_path=state_path,
            )
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":123,'
                '"sooperlooper_start_time":100}\n',
                encoding="utf-8",
            )
            proc_root = Path(temporary_directory) / "proc"
            (proc_root / "123").mkdir(parents=True)
            fields = ["S"] + ["0"] * 18 + ["100"]
            (proc_root / "123" / "stat").write_text(
                "123 (sooperlooper) " + " ".join(fields) + "\n",
                encoding="ascii",
            )
            with (
                mock.patch.object(web, "request_transport") as request,
                mock.patch.object(
                    controller,
                    "reset_to_startup_defaults",
                ) as reset,
            ):
                web.wait_for_backend_initialization(
                    state_path=state_path,
                    proc_root=proc_root,
                    timeout=0.01,
                    controller=controller,
                )

            request.assert_not_called()
            reset.assert_not_called()
            self.assertEqual(controller._runtime_sooperlooper_pid, 123)
            self.assertEqual(controller._runtime_sooperlooper_start_time, 100)

    def test_web_does_not_open_if_backend_runtime_state_is_not_loaded(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_path = Path(temporary_directory) / "runtime.json"
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":123,'
                '"sooperlooper_start_time":101}\n',
                encoding="utf-8",
            )
            proc_root = Path(temporary_directory) / "proc"
            (proc_root / "123").mkdir(parents=True)
            fields = ["S"] + ["0"] * 18 + ["100"]
            (proc_root / "123" / "stat").write_text(
                "123 (sooperlooper) " + " ".join(fields) + "\n",
                encoding="ascii",
            )
            controller = LooperController(
                client=mock.Mock(),
                transport_request=mock.Mock(),
                runtime_state_path=state_path,
            )
            with self.subTest():
                with self.assertRaisesRegex(
                    web.WebConfigurationError,
                    "ne correspond plus",
                ):
                    web.wait_for_backend_initialization(
                        state_path=state_path,
                        proc_root=proc_root,
                        timeout=0.001,
                        controller=controller,
                    )

    def test_web_started_after_backend_hydrates_runtime_identity(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_path = Path(temporary_directory) / "runtime.json"
            state_path.write_text(
                '{"mode":"single","sync_enabled":false,'
                '"sooperlooper_pid":123,'
                '"sooperlooper_start_time":100}\n',
                encoding="utf-8",
            )
            proc_root = Path(temporary_directory) / "proc"
            (proc_root / "123").mkdir(parents=True)
            fields = ["S"] + ["0"] * 18 + ["100"]
            (proc_root / "123" / "stat").write_text(
                "123 (sooperlooper) " + " ".join(fields) + "\n",
                encoding="ascii",
            )
            controller = LooperController(
                client=mock.Mock(),
                transport_request=mock.Mock(),
                runtime_state_path=state_path,
            )

            web.wait_for_backend_initialization(
                state_path=state_path,
                proc_root=proc_root,
                timeout=0.01,
                controller=controller,
            )

            self.assertEqual(controller._mode, "single")
            self.assertFalse(controller._desired_sync_enabled)
            self.assertEqual(controller._runtime_sooperlooper_pid, 123)
            self.assertEqual(controller._runtime_sooperlooper_start_time, 100)

    def test_tempo_and_meter_validation_rejects_out_of_range_values(self):
        self.assertEqual(transport_protocol.validate_tempo("120.5"), 120.5)
        self.assertEqual(transport_protocol.meter_parts("6/8"), (6, 8))
        for tempo in ("nan", "inf", "0", "301", "not-a-number"):
            with self.subTest(tempo=tempo):
                with self.assertRaises(transport_protocol.TransportValidationError):
                    transport_protocol.validate_tempo(tempo)
        with self.assertRaises(transport_protocol.TransportValidationError):
            transport_protocol.validate_meter("4/16")

    def test_metronome_volume_validation_accepts_only_integer_percentages(self):
        for volume in (0, 50, 100, "0", "50", "100"):
            with self.subTest(volume=volume):
                self.assertEqual(
                    transport_protocol.validate_metronome_volume(volume),
                    int(volume),
                )
        for volume in (True, -1, 101, 50.0, "50.0", "050", "invalid"):
            with self.subTest(volume=volume):
                with self.assertRaises(transport_protocol.TransportValidationError):
                    transport_protocol.validate_metronome_volume(volume)

    def test_timebase_calculates_bbt_after_a_locate(self):
        jack = SimpleNamespace(POSITION_BBT=16)
        clock = transport_coordinator.TransportClock(
            jack, transport_coordinator.TransportSettings.create(120, "4/4")
        )
        position = make_position(frame=96000)

        clock.timebase_callback(0, 0, position, True)

        self.assertEqual((position.bar, position.beat, position.tick), (2, 1, 0))
        self.assertEqual(position.bar_start_tick, 7680)
        self.assertEqual(
            position.valid,
            16
            | jack_transport_api.JACK_TICK_DOUBLE
            | jack_transport_api.JACK_BBT_FRAME_OFFSET,
        )
        self.assertEqual(position.tick_double, 0.0)
        self.assertEqual(position.bbt_offset, 0)

    def test_timebase_publishes_fractional_tick_at_reproduced_frame(self):
        jack = SimpleNamespace(POSITION_BBT=16)
        clock = transport_coordinator.TransportClock(
            jack, transport_coordinator.TransportSettings.create(240, "4/4")
        )
        position = make_position(frame=286592)
        position.frame_rate = 44100

        clock.timebase_callback(1, 0, position, True)

        self.assertEqual((position.bar, position.beat, position.tick), (7, 2, 1909))
        self.assertAlmostEqual(position.tick_double, 1909.8993197278912)
        self.assertEqual(position.bbt_offset, 0)
        self.assertTrue(position.valid & jack_transport_api.JACK_TICK_DOUBLE)
        self.assertTrue(
            position.valid & jack_transport_api.JACK_BBT_FRAME_OFFSET
        )

    def test_live_settings_take_effect_at_the_next_bar_boundary(self):
        jack = SimpleNamespace(POSITION_BBT=16)
        clock = transport_coordinator.TransportClock(
            jack, transport_coordinator.TransportSettings.create(120, "4/4")
        )
        position = make_position()
        clock.timebase_callback(0, 0, position, True)
        clock.pending_settings = transport_coordinator.PendingSettings(
            transport_coordinator.TransportSettings.create(90, "3/4"), 2
        )

        for _ in range(4):
            clock.timebase_callback(0, 24000, position, False)

        self.assertEqual((position.bar, position.beat), (2, 1))
        self.assertEqual(position.beats_per_bar, 3.0)
        self.assertEqual(position.beats_per_minute, 90.0)
        self.assertEqual(clock.active_settings.meter, "3/4")
        self.assertIsNone(clock.pending_settings)

    def test_play_rewinds_transport_and_stop_only_stops_transport(self):
        client = SimpleNamespace(
            transport_frame=24000,
            transport_start=mock.Mock(),
            transport_stop=mock.Mock(),
        )
        transport_api = SimpleNamespace(
            query=mock.Mock(
                side_effect=[
                    (0, make_position(frame=24000)),
                    (0, make_position(frame=0)),
                ]
            ),
        )
        coordinator = transport_coordinator.TransportCoordinator()
        coordinator.client = client
        coordinator.clock = transport_coordinator.TransportClock(
            SimpleNamespace(POSITION_BBT=16),
            transport_coordinator.TransportSettings.create(120, "4/4"),
        )
        coordinator.transport_api = transport_api
        coordinator.jack_module = SimpleNamespace(STOPPED=0, POSITION_BBT=16)

        coordinator.play()
        self.assertEqual(client.transport_frame, 0)
        client.transport_stop.assert_called_once_with()
        client.transport_start.assert_called_once_with()

        client.transport_frame = 24000
        coordinator.stop()
        self.assertEqual(client.transport_frame, 24000)
        self.assertEqual(client.transport_stop.call_count, 2)

    def test_prepare_play_and_start_are_separate_transport_phases(self):
        client = SimpleNamespace(
            transport_frame=24000,
            transport_start=mock.Mock(),
            transport_stop=mock.Mock(),
        )
        transport_api = SimpleNamespace(
            query=mock.Mock(
                side_effect=[
                    (0, make_position(frame=24000)),
                    (0, make_position(frame=0)),
                    (0, make_position(frame=0)),
                ]
            ),
        )
        coordinator = transport_coordinator.TransportCoordinator()
        coordinator.client = client
        coordinator.clock = transport_coordinator.TransportClock(
            SimpleNamespace(POSITION_BBT=16),
            transport_coordinator.TransportSettings.create(120, "4/4"),
        )
        coordinator.transport_api = transport_api
        coordinator.jack_module = SimpleNamespace(STOPPED=0, POSITION_BBT=16)

        coordinator.prepare_play()

        self.assertEqual(client.transport_frame, 0)
        client.transport_stop.assert_called_once_with()
        client.transport_start.assert_not_called()

        coordinator.start()

        client.transport_start.assert_called_once_with()

    def test_start_refuses_transport_no_longer_prepared_at_frame_zero(self):
        client = SimpleNamespace(transport_start=mock.Mock())
        coordinator = transport_coordinator.TransportCoordinator()
        coordinator.client = client
        coordinator.clock = SimpleNamespace()
        coordinator.transport_api = SimpleNamespace(
            query=mock.Mock(return_value=(0, make_position(frame=128)))
        )
        coordinator.jack_module = SimpleNamespace(STOPPED=0, POSITION_BBT=16)

        with self.assertRaisesRegex(
            transport_coordinator.TransportUnavailable,
            "frame zéro",
        ):
            coordinator.start()

        client.transport_start.assert_not_called()

    def test_metronome_command_changes_only_metronome_state(self):
        player = SimpleNamespace(
            sound="Ableton",
            select_sound=mock.Mock(),
            set_enabled=mock.Mock(),
            set_volume=mock.Mock(),
            status=mock.Mock(
                return_value={
                    "available": True,
                    "enabled": True,
                    "sound": "Cubase",
                    "volume": 62,
                    "sounds": ["Ableton", "Cubase"],
                }
            ),
        )
        client = SimpleNamespace(
            transport_start=mock.Mock(),
            transport_stop=mock.Mock(),
        )
        coordinator = transport_coordinator.TransportCoordinator()
        coordinator.client = client
        coordinator.clock = SimpleNamespace(
            active_settings=transport_coordinator.TransportSettings.create(120, "4/4"),
            pending_settings=transport_coordinator.PendingSettings(
                transport_coordinator.TransportSettings.create(123.5, "6/8"),
                2,
            ),
        )
        coordinator.jack_module = object()
        coordinator.transport_api = object()
        coordinator.metronome_player = player

        with mock.patch.object(transport_coordinator, "save_settings") as save:
            result = coordinator.dispatch(
                {
                    "command": "set_metronome",
                    "enabled": True,
                    "sound": "Cubase",
                    "volume": 62,
                }
            )

        self.assertTrue(result["ok"])
        player.select_sound.assert_called_once_with("Cubase")
        player.set_enabled.assert_called_once_with(True)
        player.set_volume.assert_called_once_with(62)
        self.assertEqual(result["metronome"]["volume"], 62)
        save.assert_called_once_with(
            coordinator.settings_path,
            transport_coordinator.TransportSettings.create(
                123.5, "6/8", 62, "Cubase"
            ),
        )
        client.transport_start.assert_not_called()
        client.transport_stop.assert_not_called()

    def test_metronome_volume_persistence_failure_restores_previous_gain(self):
        player = SimpleNamespace(
            sound="Ableton",
            select_sound=mock.Mock(),
            set_enabled=mock.Mock(),
            set_volume=mock.Mock(),
            status=mock.Mock(return_value={"volume": 100}),
        )
        coordinator = transport_coordinator.TransportCoordinator()
        coordinator.client = SimpleNamespace()
        coordinator.clock = SimpleNamespace(
            active_settings=transport_coordinator.TransportSettings.create(120, "4/4"),
            pending_settings=None,
        )
        coordinator.jack_module = object()
        coordinator.transport_api = object()
        coordinator.metronome_player = player

        with mock.patch.object(
            transport_coordinator, "save_settings", side_effect=OSError("disk full")
        ):
            with self.assertRaises(OSError):
                coordinator.set_metronome(False, "Ableton", 50)

        self.assertEqual(
            player.set_volume.call_args_list,
            [mock.call(50), mock.call(100)],
        )
        self.assertEqual(coordinator.metronome_volume, 100)

    def test_zero_volume_is_applied_before_enabling_the_metronome(self):
        call_order = []
        player = SimpleNamespace(
            sound="Ableton",
            select_sound=mock.Mock(),
            set_enabled=mock.Mock(
                side_effect=lambda enabled: call_order.append(("enabled", enabled))
            ),
            set_volume=mock.Mock(
                side_effect=lambda volume: call_order.append(("volume", volume))
            ),
            status=mock.Mock(return_value={"volume": 0}),
        )
        coordinator = transport_coordinator.TransportCoordinator()
        coordinator.client = SimpleNamespace(
            transport_start=mock.Mock(),
            transport_stop=mock.Mock(),
        )
        coordinator.clock = SimpleNamespace(
            active_settings=transport_coordinator.TransportSettings.create(120, "4/4"),
            pending_settings=None,
        )
        coordinator.jack_module = object()
        coordinator.transport_api = object()
        coordinator.metronome_player = player

        with mock.patch.object(transport_coordinator, "save_settings"):
            coordinator.set_metronome(True, "Ableton", 0)

        self.assertEqual(call_order, [("volume", 0), ("enabled", True)])
        coordinator.client.transport_start.assert_not_called()
        coordinator.client.transport_stop.assert_not_called()

    def test_settings_are_saved_atomically_and_loaded(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "transport.json"
            settings = transport_coordinator.TransportSettings.create(
                123.5, "6/8", 42, "Cubase"
            )

            transport_coordinator.save_settings(path, settings)

            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(
                saved,
                {
                    "metronome_sound": "Cubase",
                    "metronome_volume": 42,
                },
            )
            loaded = transport_coordinator.load_settings(path)
            self.assertEqual((loaded.tempo, loaded.meter), (120.0, "4/4"))
            self.assertEqual(loaded.metronome_volume, 42)
            self.assertEqual(loaded.metronome_sound, "Cubase")

    def test_old_transport_settings_only_restore_metronome_preferences(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "transport.json"
            path.write_text(
                json.dumps({"tempo": 123.5, "meter": "6/8"}),
                encoding="utf-8",
            )

            settings = transport_coordinator.load_settings(path)

        self.assertEqual(settings.metronome_volume, 100)
        self.assertEqual(settings.metronome_sound, "Ableton")
        self.assertEqual((settings.tempo, settings.meter), (120.0, "4/4"))

    def test_tempo_and_meter_updates_are_session_only(self):
        client = SimpleNamespace(transport_frame=0)
        position = make_position(frame=0)
        coordinator = transport_coordinator.TransportCoordinator()
        coordinator.client = client
        coordinator.clock = transport_coordinator.TransportClock(
            SimpleNamespace(POSITION_BBT=16),
            transport_coordinator.TransportSettings.create(120, "4/4", 37),
        )
        coordinator.jack_module = SimpleNamespace(
            STOPPED=0,
            ROLLING=1,
            STARTING=2,
            POSITION_BBT=16,
        )
        coordinator.transport_api = SimpleNamespace(
            query=mock.Mock(return_value=(0, position))
        )
        coordinator.metronome_volume = 37

        with mock.patch.object(transport_coordinator, "save_settings") as save:
            coordinator.set_settings(123, "3/4")

        save.assert_not_called()
        self.assertEqual(
            (coordinator.clock.active_settings.tempo, coordinator.clock.active_settings.meter),
            (123.0, "3/4"),
        )
        self.assertEqual(coordinator.clock.active_settings.metronome_volume, 37)

    def test_rolling_settings_are_scheduled_but_not_persisted(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "transport.json"
            transport_api = SimpleNamespace(
                query=mock.Mock(
                    return_value=(1, make_position(bar=8))
                ),
            )
            coordinator = transport_coordinator.TransportCoordinator(path)
            coordinator.client = SimpleNamespace(transport_frame=0)
            coordinator.transport_api = transport_api
            coordinator.clock = transport_coordinator.TransportClock(
                SimpleNamespace(POSITION_BBT=16),
                transport_coordinator.TransportSettings.create(120, "4/4"),
            )
            coordinator.jack_module = SimpleNamespace(
                POSITION_BBT=16, ROLLING=1, STARTING=3
            )

            with mock.patch.object(
                transport_coordinator,
                "save_settings",
            ) as save:
                result = coordinator.set_settings(90, "3/4")

            self.assertEqual(result["target_bar"], 9)
            self.assertEqual(coordinator.clock.pending_settings.target_bar, 9)
            save.assert_not_called()
            self.assertFalse(path.exists())

    def test_status_returns_live_bbt_and_subdivision_progress(self):
        position = make_position()
        position.bar = 2
        position.beat = 2
        position.tick = 960
        coordinator = transport_coordinator.TransportCoordinator()
        coordinator.client = SimpleNamespace()
        coordinator.transport_api = SimpleNamespace(
            query=mock.Mock(return_value=(1, position))
        )
        coordinator.clock = transport_coordinator.TransportClock(
            SimpleNamespace(POSITION_BBT=16),
            transport_coordinator.TransportSettings.create(120, "4/4"),
        )
        coordinator.jack_module = SimpleNamespace(
            POSITION_BBT=16, STOPPED=0, ROLLING=1, STARTING=3, NETSTARTING=4
        )

        result = coordinator.status()

        self.assertEqual(result["frame"], position.frame)
        self.assertEqual(result["bar"], 2)
        self.assertEqual(result["subdivisions"], 8)
        self.assertEqual(result["beat_type"], position.beat_type)
        self.assertEqual(result["beats_per_minute"], position.beats_per_minute)
        self.assertAlmostEqual(result["progress"], 0.375)
        self.assertTrue(result["running"])
        self.assertEqual(result["xrun_count"], 0)
        self.assertIsNone(result["last_xrun_delay_us"])
        self.assertFalse(result["xrun_callback_available"])

    def test_status_rejects_missing_bbt_fields_without_defaults(self):
        position = make_position()
        position.valid = 0
        coordinator = transport_coordinator.TransportCoordinator()
        coordinator.client = SimpleNamespace()
        coordinator.transport_api = SimpleNamespace(
            query=mock.Mock(return_value=(0, position))
        )
        coordinator.clock = transport_coordinator.TransportClock(
            SimpleNamespace(POSITION_BBT=16),
            transport_coordinator.TransportSettings.create(120, "4/4"),
        )
        coordinator.jack_module = SimpleNamespace(
            POSITION_BBT=16, STOPPED=0, ROLLING=1, STARTING=3, NETSTARTING=4
        )

        with self.assertRaisesRegex(
            transport_coordinator.TransportUnavailable,
            "champs BBT requis",
        ):
            coordinator.status()

    def test_xrun_count_and_last_delay_are_read_coherently_from_another_thread(self):
        coordinator = transport_coordinator.TransportCoordinator()
        expected_count = 2000
        finished = threading.Event()
        invalid_snapshots = []

        def send_notifications():
            for notification_index in range(expected_count):
                coordinator._record_xrun(float(notification_index))

        def read_snapshots():
            while not finished.is_set():
                count, delay_us, _available, _error = coordinator._xrun_snapshot()
                if not 0 <= count <= expected_count:
                    invalid_snapshots.append(count)
                if count == 0 and delay_us is not None:
                    invalid_snapshots.append((count, delay_us))
                elif count > 0 and delay_us != float(count - 1):
                    invalid_snapshots.append((count, delay_us))

        reader = threading.Thread(target=read_snapshots)
        writer = threading.Thread(target=send_notifications)
        reader.start()
        writer.start()
        writer.join()
        finished.set()
        reader.join()

        count, delay_us, _available, _error = coordinator._xrun_snapshot()
        self.assertEqual(count, expected_count)
        self.assertIsInstance(delay_us, float)
        self.assertEqual(invalid_snapshots, [])

    def test_transport_query_retries_inconsistent_jack_snapshots(self):
        inconsistent = make_position()
        inconsistent.unique_2 = 2
        consistent = make_position(frame=48000)
        transport_api = SimpleNamespace(
            query=mock.Mock(
                side_effect=[(1, inconsistent), (1, consistent)]
            )
        )
        jack = SimpleNamespace(POSITION_BBT=16)

        with mock.patch.object(transport_coordinator.time, "sleep"):
            state, position = transport_coordinator.query_transport(
                transport_api, jack
            )

        self.assertEqual(state, 1)
        self.assertEqual(position["frame"], 48000)
        self.assertEqual(position["bar"], 1)
        self.assertEqual(transport_api.query.call_count, 2)

    def test_transport_query_reports_unstable_jack_snapshots(self):
        inconsistent = make_position()
        inconsistent.unique_2 = 2
        transport_api = SimpleNamespace(
            query=mock.Mock(return_value=(1, inconsistent))
        )
        jack = SimpleNamespace(POSITION_BBT=16)

        with (
            mock.patch.object(transport_coordinator.time, "sleep"),
            self.assertRaises(transport_coordinator.TransportUnavailable),
        ):
            transport_coordinator.query_transport(transport_api, jack)

        self.assertEqual(
            transport_api.query.call_count,
            transport_coordinator.POSITION_QUERY_RETRIES,
        )

    def test_native_jack_transport_api_uses_platform_position_layout(self):
        class FakeFFI:
            @staticmethod
            def cast(_type, pointer):
                return pointer

        class FakeFunction:
            def __init__(self, function):
                self.function = function
                self.argtypes = None
                self.restype = None

            def __call__(self, *arguments):
                return self.function(*arguments)

        calls = {}

        def query(_client, position_pointer):
            position = position_pointer._obj
            position.unique_1 = 7
            position.unique_2 = 7
            position.valid = 16
            position.frame = 96000
            position.bar = 2
            position.beat = 1
            calls["query"] = True
            return 1

        def set_timebase(_client, conditional, callback, _argument):
            calls["conditional"] = conditional
            calls["callback"] = callback
            return 0

        library = SimpleNamespace(
            jack_transport_query=FakeFunction(query),
            jack_set_timebase_callback=FakeFunction(set_timebase),
            jack_release_timebase=FakeFunction(lambda _client: 0),
        )
        fake_jack = SimpleNamespace(_ffi=FakeFFI())
        fake_client = SimpleNamespace(_ptr=1234)

        with (
            mock.patch.object(
                jack_transport_api.ctypes.util,
                "find_library",
                return_value="libjack.so.0",
            ),
            mock.patch.object(
                jack_transport_api.ctypes,
                "CDLL",
                return_value=library,
            ),
        ):
            api = jack_transport_api.JackTransportAPI(fake_jack, fake_client)
            state, position = api.query()
            callback_calls = []
            self.assertTrue(
                api.set_timebase_callback(
                    lambda *args: callback_calls.append(args), conditional=True
                )
            )
            native_position = jack_transport_api.JackPosition()
            calls["callback"](
                1, 256, ctypes.pointer(native_position), 1, None
            )
            api.release_timebase()

        self.assertTrue(calls["query"])
        self.assertEqual(calls["conditional"], 1)
        self.assertEqual(state, 1)
        self.assertEqual(position.frame, 96000)
        self.assertEqual(position.unique_1, position.unique_2)
        self.assertEqual(len(callback_calls), 1)
        self.assertTrue(callback_calls[0][3])
        expected_size = (
            144 if jack_transport_api._IS_UNPACKED_JACK_ARCH else 136
        )
        self.assertEqual(
            ctypes.sizeof(jack_transport_api.JackPosition), expected_size
        )

    def test_transport_client_uses_the_local_json_line_protocol(self):
        class FakeSocket:
            def __init__(self):
                self.sent = b""
                self.response = bytearray(b'{"ok":true,"state":"stopped"}\n')
                self.path = ""

            def __enter__(self):
                return self

            def __exit__(self, exception_type, exception, traceback):
                return False

            def settimeout(self, timeout):
                self.timeout = timeout

            def connect(self, path):
                self.path = path

            def sendall(self, value):
                self.sent = value

            def recv(self, size):
                value = bytes(self.response[:size])
                del self.response[:size]
                return value

        fake_socket = FakeSocket()
        socket_path = Path("transport.sock")
        with (
            mock.patch.object(
                transport_client.socket, "AF_UNIX", 1, create=True
            ),
            mock.patch.object(
                transport_client.socket, "socket", return_value=fake_socket
            ),
            mock.patch.object(
                transport_client, "transport_socket_path", return_value=socket_path
            ),
        ):
            result = transport_client.request_transport("status")

        self.assertEqual(result["state"], "stopped")
        self.assertEqual(fake_socket.path, str(socket_path))
        self.assertEqual(
            json.loads(fake_socket.sent.split(b"\n", 1)[0])["command"], "status"
        )


class TransportWebTests(unittest.TestCase):
    def setUp(self):
        self.server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.AudioWebHandler)
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.worker.join, 2)
        self.addCleanup(self.server.shutdown)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    def test_transport_controls_render_with_defaults_and_nonce(self):
        page = web.render_page(
            {"capture_devices": [], "playback_devices": [], "capture_sources": {}},
            minimal_audio_settings(),
            "token",
        )

        self.assertIn('id="transport-play"', page)
        self.assertIn('id="transport-stop"', page)
        self.assertIn('id="transport-tap-tempo"', page)
        tap_button = page.split('id="transport-tap-tempo"', 1)[1].split(
            "</button>", 1
        )[0]
        self.assertIn(">TAP", tap_button)
        self.assertNotIn("icon-tabler-", tap_button)
        self.assertIn('id="transport-beat"', page)
        self.assertIn('value="120"', page)
        self.assertIn('<option value="4/4" selected>4/4</option>', page)
        self.assertNotIn("<h2>TEMPO</h2>", page)
        self.assertNotIn("<h2>POSITION / MÉTRONOME</h2>", page)
        self.assertIn('id="transport-timeline"', page)
        self.assertIn('id="metronome-toggle"', page)
        self.assertIn('id="metronome-status" class="visually-hidden"', page)
        self.assertIn('id="metronome-sound"', page)
        self.assertIn(
            'id="metronome-volume" type="range" min="0" max="100" step="1" value="100"',
            page,
        )
        self.assertIn('id="metronome-volume-value"', page)
        control_stack = page.index('<div class="metronome-control-stack">')
        metronome_toggle = page.index('id="metronome-toggle"', control_stack)
        settings_group = page.index('<details class="metronome-settings">')
        self.assertLess(control_stack, metronome_toggle)
        self.assertLess(metronome_toggle, settings_group)
        settings_summary = page.split(
            '<summary aria-label="Réglages du métronome"', 1
        )[1].split("</summary>", 1)[0]
        self.assertEqual(settings_summary.count("<i></i>"), 3)
        self.assertNotIn("icon-tabler-", settings_summary)
        for meter in web.SUPPORTED_METERS:
            self.assertIn(f'<option value="{meter}"', page)
        sound_menu = page.index('<select id="metronome-sound"')
        volume_control = page.index('<div class="metronome-volume">')
        self.assertLess(settings_group, sound_menu)
        self.assertLess(sound_menu, volume_control)
        self.assertIn(
            ".metronome-settings select {\n    width: 100%;",
            page,
        )
        self.assertIn(
            ".metronome-volume input {\n    grid-column: 1 / -1;",
            page,
        )
        self.assertIn("}, 300);", page)
        for removed_sound in ("FL_Studio", "Logic", "Maschine", "Reason"):
            self.assertNotIn(f'<option value="{removed_sound}"', page)
        self.assertIn("result.metronome", page)
        self.assertIn("Le service transport n'a pas publié l'état du métronome.", page)
        self.assertIn("function medianInterval(intervals)", page)
        self.assertIn("function acceptTapInterval(interval)", page)
        self.assertIn('await sendCommand("/transport/settings"', page)
        self.assertIn('fetch("/transport/status"', page)
        self.assertEqual(page.count('fetch("/transport/status"'), 1)
        self.assertIn('<script nonce="token">', page)
        self.assertIn('class="brand-mark"', page)
        self.assertIn('icon-tabler-stack-plus', page)
        self.assertIn('aria-label="Looper-Pi waveform"', page)
        self.assertIn("Loop. Create. Perform.", page)
        self.assertIn('id="xrun-count"', page)
        self.assertIn('id="xrun-reset"', page)
        header = page.split('<header class="app-header">', 1)[1].split(
            "</header>", 1
        )[0]
        self.assertIn('class="xrun-counter"', header)
        self.assertIn('id="xrun-count"', header)
        self.assertIn('id="xrun-reset"', header)
        self.assertLess(
            header.index('class="xrun-counter"'),
            header.index('<nav class="page-navigation"'),
        )
        self.assertNotIn("Looper Pi · Accès prévu au réseau local uniquement.", page)
        self.assertIn(
            ".xrun-details {\n    position: absolute;",
            page,
        )
        footer_position = page.index('<footer class="app-footer">')
        self.assertGreater(page.index('id="jack-status"'), footer_position)
        self.assertGreater(page.index('id="transport-state"'), footer_position)
        self.assertGreater(page.index('id="jack-restart"'), footer_position)
        self.assertGreater(page.index('id="xrun-status"'), footer_position)
        self.assertGreater(page.index('id="jack-action-status"'), footer_position)

    def test_transport_icons_are_local_tabler_svgs(self):
        page = web.render_page(
            {"capture_devices": [], "playback_devices": [], "capture_sources": {}},
            minimal_audio_settings(),
            "token",
        )

        icon_directory = (
            Path(web.__file__).resolve().parent / "static" / "icons" / "tabler"
        )
        icon_names = (
            "player-record",
            "player-play",
            "stack-plus",
            "arrow-back-up",
            "arrow-forward-up",
            "eraser",
            "player-stop",
            "player-pause",
            "refresh",
            "arrows-left-right-bars",
            "hand-click",
            "metronome",
            "music",
            "volume-2",
            "volume-off",
        )
        for name in icon_names:
            with self.subTest(icon=name):
                icon_path = icon_directory / f"{name}.svg"
                root = ElementTree.parse(icon_path).getroot()
                self.assertEqual(root.tag.rsplit("}", 1)[-1], "svg")
        for name in (
            "player-play",
            "player-stop",
            "metronome",
            "volume-off",
            "refresh",
            "arrows-left-right-bars",
        ):
            self.assertIn(f"icon-tabler-{name}", page)
        self.assertNotIn("icon-tabler-hand-click", page)
        self.assertNotIn("icon-tabler-music", page)
        metronome_button = page.split('id="metronome-toggle"', 1)[1].split(
            "</button>", 1
        )[0]
        self.assertIn("icon-tabler-metronome", metronome_button)
        self.assertNotIn("icon-tabler-volume-off", metronome_button)
        tap_button = page.split('id="transport-tap-tempo"', 1)[1].split(
            "</button>", 1
        )[0]
        self.assertNotIn("icon-tabler-", tap_button)
        self.assertNotIn("cdn.jsdelivr.net", page)

    def test_custom_waveform_logo_is_local_and_reduced_motion_aware(self):
        logo_path = (
            Path(web.__file__).resolve().parent / "static" / "logo-waveform.svg"
        )
        root = ElementTree.parse(logo_path).getroot()

        self.assertEqual(root.attrib.get("viewBox"), "0 0 72 48")
        logo = logo_path.read_text(encoding="utf-8")
        self.assertIn("looper-wave", logo)
        self.assertIn("prefers-reduced-motion", logo)
        self.assertIn("animation-delay", logo)

    def test_looper_track_commands_use_local_accessible_tabler_icons(self):
        page = web.render_page(
            {"capture_devices": [], "playback_devices": [], "capture_sources": {}},
            minimal_audio_settings(),
            "token",
        )

        self.assertEqual(page.count('class="track-row '), 4)
        self.assertEqual(
            page.count('class="track-command track-command--primary"'), 4
        )
        self.assertEqual(page.count('class="track-command"'), 4)
        self.assertNotIn('class="track-sync"', page)
        self.assertEqual(page.count('id="transport-sync"'), 1)
        commands = page.split(
            '<div class="transport-zone transport-zone--commands">',
            1,
        )[1].split("</div></div>", 1)[0]
        self.assertIn('id="transport-play"', commands)
        self.assertIn('id="transport-stop"', commands)
        self.assertIn('id="transport-sync"', commands)
        self.assertIn('aria-pressed="false"', commands)
        self.assertIn('aria-label="Mode SINGLE / MULTI indisponible"', page)
        self.assertIn('class="single-multi-divider"', page)
        for name in (
            "player-record",
            "stack-plus",
            "arrow-back-up",
            "arrow-forward-up",
            "eraser",
        ):
            with self.subTest(icon=name):
                self.assertEqual(
                    page.count(f"icon-tabler-{name}"), 4
                )
        self.assertEqual(page.count("icon-tabler-arrows-left-right-bars"), 1)
        self.assertEqual(page.count("icon-tabler-refresh"), 1)
        self.assertEqual(
            page.count('aria-label="REC / PLAY / OVERDUB indisponibles"'), 4
        )
        self.assertEqual(page.count('aria-label="STOP / MUTE indisponibles"'), 4)
        self.assertNotIn(">REC / PLAY / OVERDUB</button>", page)
        self.assertNotIn(">STOP / MUTE</button>", page)
        self.assertEqual(
            page.count('data-track-button="primary" type="button"'), 4
        )
        self.assertEqual(
            page.count('data-track-button="secondary" type="button"'), 4
        )
        self.assertEqual(page.count('class="track-vu" data-vu-meter'), 4)
        self.assertEqual(page.count('class="track-vu-fill" data-vu-fill'), 4)
        self.assertEqual(page.count('class="track-vu-value" data-vu-value'), 4)
        self.assertEqual(page.count('data-track-volume role="slider"'), 4)
        self.assertEqual(page.count('data-track-volume role="slider" tabindex="-1" aria-orientation="vertical"'), 4)
        self.assertEqual(page.count('data-track-pan type="button"'), 4)
        self.assertEqual(page.count('data-track-pan type="button" role="slider"'), 4)
        self.assertIn('aria-orientation="horizontal"', page)
        self.assertIn('aria-valuemin="0" aria-valuemax="100"', page)
        self.assertIn('postForm(path, values)', page)
        self.assertIn('"/looper/volume"', page)
        self.assertIn('"/looper/pan"', page)
        self.assertIn('volume.addEventListener("pointermove"', page)
        self.assertIn('pan.addEventListener("pointermove"', page)
        self.assertIn('commitMixControl(volume, "volume"', page)
        self.assertIn('commitMixControl(pan, "pan"', page)
        self.assertIn('volume.addEventListener("lostpointercapture"', page)
        self.assertIn('pan.addEventListener("lostpointercapture"', page)
        self.assertIn('if (event.repeat || mixPending.has(volume)) return;', page)
        self.assertIn('if (event.repeat || mixPending.has(pan)) return;', page)
        self.assertIn(
            'control.setAttribute("aria-valuenow", (value * 100).toFixed(1));',
            page,
        )
        self.assertEqual(
            page.count('class="track-command-icon" data-primary-icon="record"'),
            4,
        )
        self.assertEqual(
            page.count('class="track-command-icon" data-primary-icon="play"'),
            4,
        )
        self.assertEqual(
            page.count('class="track-command-icon" data-primary-icon="overdub"'),
            4,
        )
        self.assertEqual(
            page.count('class="track-command-icon" data-primary-icon="unmute"'),
            4,
        )
        self.assertEqual(page.count('data-history-icon="undo"'), 4)
        self.assertEqual(page.count('data-history-icon="redo"'), 4)
        self.assertIn(
            "icon.hidden = !canAct || icon.dataset.primaryIcon !== "
            "track.primary_action;",
            page,
        )
        self.assertIn(
            "icon.hidden = !canAct || icon.dataset.historyIcon !== "
            "track.next_history;",
            page,
        )
        self.assertIn("icon.hidden = !canAct;", page)
        self.assertIn(
            "button.querySelectorAll(",
            page,
        )
        self.assertIn(
            '".track-command-icon, .track-command-badge"',
            page,
        )
        self.assertIn(
            'button.title = "SooperLooper indisponible; commande désactivée.";',
            page,
        )
        self.assertIn(
            "Appui court : ${primaryAction}; appui long : ${nextHistory}.",
            page,
        )
        self.assertIn("Appui court : MUTE; appui long : CLEAR.", page)
        self.assertEqual(page.count('data-loop-index="'), 4)
        self.assertIn('id="single-multi"', page)
        self.assertIn("longPressMilliseconds = 650", page)
        self.assertIn('button.addEventListener("pointerup"', page)
        self.assertIn('fetch("/looper/status"', page)
        self.assertIn('postForm("/looper/sync"', page)
        self.assertIn('syncButton.classList.toggle(', page)
        self.assertIn('"is-active",', page)
        self.assertIn('syncButton.classList.toggle("is-mixed"', page)
        self.assertIn('syncButton.classList.add("is-unknown")', page)
        unavailable = page.split(
            "function renderUnavailable(errorText)",
            1,
        )[1].split("async function updateStatus", 1)[0]
        self.assertNotIn(
            'syncButton.classList.remove("is-active")',
            unavailable,
        )
        self.assertIn('message.dataset.owner === "looper-status"', page)
        self.assertIn(
            'setMessage(String(error.message || error), "error", "looper-action")',
            page,
        )
        self.assertNotIn('"/down"', page)
        self.assertNotIn('"/up"', page)

    def test_looper_peak_meters_use_native_status_and_local_smoothing(self):
        page = web.render_page(
            {"capture_devices": [], "playback_devices": [], "capture_sources": {}},
            minimal_audio_settings(),
            "token",
        )
        animation = page.split("function animateVuMeters(timestamp)", 1)[1].split(
            "\n    function setVuTarget", 1
        )[0]
        styles = (ROOT / "web" / "static" / "app.css").read_text(
            encoding="utf-8"
        )
        installer = (ROOT / "install-web.sh").read_text(encoding="utf-8")

        self.assertEqual(page.count('fetch("/looper/status"'), 1)
        self.assertIn("statusIntervalMilliseconds = 400", page)
        self.assertIn("window.requestAnimationFrame(animateVuMeters)", page)
        self.assertIn("Math.exp(-elapsed / timeConstant)", animation)
        self.assertNotIn("fetch(", animation)
        self.assertIn("track.out_peak_meter_db", page)
        self.assertIn("amplitude >= 1", page)
        self.assertIn("fill.style.transform = `scaleY(${next})`;", page)
        self.assertIn("`scaleY(${level})`", page)
        self.assertIn(".track-vu-fill", styles)
        self.assertIn("transform-origin: center bottom", styles)
        self.assertIn("repeating-linear-gradient(\n        to top,", styles)
        self.assertIn(".track-vu-clip-zone", styles)
        self.assertIn(".track-vu--clipped .track-vu-fill", styles)
        self.assertIn('class="track-vu-ticks" aria-hidden="true"', page)
        self.assertEqual(page.count("<span>-15</span>"), 4)
        self.assertIn(
            "grid-template-columns: 2.25rem minmax(0, 1fr) "
            "2.2rem 2.65rem 3.5rem;",
            styles,
        )
        self.assertIn('download "audio/sooperlooper_client.py"', installer)
        self.assertIn(
            'install -m 0644 "$TEMP_DIR/sooperlooper_client.py" '
            '"$app_dir/audio/sooperlooper_client.py"',
            installer,
        )

    def test_loop_counters_reuse_looper_and_transport_status_without_polling(self):
        page = web.render_page(
            {"capture_devices": [], "playback_devices": [], "capture_sources": {}},
            minimal_audio_settings(),
            "token",
        )
        transport_script = page.split("function transport_control_script", 1)[0]
        looper_script = page.split("function secondsPerBar", 1)[1].split(
            "function renderSyncControl", 1
        )[0]

        self.assertEqual(page.count('fetch("/transport/status"'), 1)
        self.assertEqual(page.count('fetch("/looper/status"'), 1)
        self.assertIn("window.looperPiTransportBbt", page)
        self.assertIn("beatsPerBar: Number(result.beats_per_bar)", page)
        self.assertIn("beatType: Number(result.beat_type)", page)
        self.assertIn("tempo: Number(result.beats_per_minute)", page)
        self.assertIn("window.looperPiMusicalLoopValue", looper_script)
        self.assertIn("window.looperPiLoopCounterPosition", looper_script)
        self.assertIn(
            "beatsPerBar * 60 / tempo",
            looper_script,
        )
        self.assertIn(
            "Math.abs(totalBars - roundedBars) > 0.01",
            looper_script,
        )
        self.assertIn(
            "barIndex + 1}.${beat}/${roundedBars}",
            looper_script,
        )
        self.assertIn(
            "((Math.max(0, position) % length) + length) % length",
            looper_script,
        )
        self.assertIn(
            'track.state === 10',
            looper_script,
        )
        self.assertIn(
            '!track.transition_pending',
            looper_script,
        )
        self.assertIn(
            'transport.state === "rolling"',
            looper_script,
        )
        self.assertIn(
            "transportState !== trackCounterTransportState",
            looper_script,
        )
        self.assertIn(
            "anchor.receivedAt = now",
            looper_script,
        )
        self.assertIn(
            'track.state === 14',
            looper_script,
        )
        self.assertNotIn("fetch(", looper_script)
        self.assertNotIn("setInterval(", looper_script)
        self.assertIn(
            "window.requestAnimationFrame(animateTrackCounters)",
            looper_script,
        )
        self.assertNotIn("transport-status-inline", transport_script)

    def test_loop_counter_bar_duration_matches_sooperlooper_cycle(self):
        for meter in transport_protocol.SUPPORTED_METERS:
            beats_per_bar, beat_type = transport_protocol.meter_parts(meter)
            eighths = jack_bar_eighths(beats_per_bar, beat_type)
            for tempo in (40.0, 60.0, 90.0, 120.0):
                with self.subTest(meter=meter, tempo=tempo):
                    jack_bar_seconds = beats_per_bar * 60.0 / tempo
                    sooperlooper_cycle_seconds = eighths * 30.0 / tempo
                    self.assertAlmostEqual(
                        sooperlooper_cycle_seconds,
                        jack_bar_seconds,
                        places=10,
                    )
                    self.assertAlmostEqual(
                        sooperlooper_cycle_seconds / jack_bar_seconds,
                        1.0,
                        places=10,
                    )

    def test_loop_counter_selects_seconds_only_for_sync_off(self):
        page = web.render_page(
            {"capture_devices": [], "playback_devices": [], "capture_sources": {}},
            minimal_audio_settings(),
            "token",
        )
        render = page.split("function renderTrackCounter", 1)[1].split(
            "function animateTrackCounters", 1
        )[0]
        update = page.split("function updateTrackCounter", 1)[1].split(
            "function renderTrack", 1
        )[0]

        self.assertIn('anchor.syncState !== "on"', render)
        self.assertIn(
            'anchor.syncState === "off" && anchor.length > 0',
            render,
        )
        self.assertIn("syncState,", update)
        self.assertIn("track.state === 4", update)
        self.assertIn("track.state === 5", update)
        self.assertIn("track.state === 10", update)
        self.assertNotIn('track.state === 2', update)
        self.assertNotIn('track.state === 14', update)
        self.assertIn("result.sync_state", page)
        self.assertIn(
            'anchor.syncState === "off" && anchor.length > 0',
            render,
        )
        self.assertIn('"—"', render)
        self.assertIn(
            "length: hasLength ? length : 0",
            update,
        )

    def test_loop_counter_handle_states_without_extra_audio_behavior(self):
        page = web.render_page(
            {"capture_devices": [], "playback_devices": [], "capture_sources": {}},
            minimal_audio_settings(),
            "token",
        )
        looper_script = page.split("function secondsPerBar", 1)[1].split(
            "function renderSyncControl", 1
        )[0]

        self.assertIn(
            "const advancing = (",
            looper_script,
        )
        self.assertIn(
            "track.state === 4 ||",
            looper_script,
        )
        self.assertIn(
            "track.state === 5 ||",
            looper_script,
        )
        self.assertIn(
            "track.state === 10",
            looper_script,
        )
        self.assertIn(
            "&& !track.transition_pending;",
            looper_script,
        )
        self.assertIn(
            'output.textContent = value || "—";',
            looper_script,
        )
        self.assertIn("result.sync_state", page)
        self.assertNotIn("/looper/hit", looper_script)

    def test_track_led_uses_each_rows_color_in_every_visual_state(self):
        page = web.render_page(
            {"capture_devices": [], "playback_devices": [], "capture_sources": {}},
            minimal_audio_settings(),
            "token",
        )
        styles = (ROOT / "web" / "static" / "app.css").read_text(
            encoding="utf-8"
        )
        track_colors = re.findall(
            r'class="track-row (track-tone--[^ "]+)"',
            page,
        )

        self.assertEqual(len(track_colors), 4)
        self.assertEqual(len(set(track_colors)), 4)
        for selector in (
            ".track-led",
            ".track-led--playing",
            ".track-led--recording",
            ".track-led--overdubbing",
            ".track-led--muted",
            ".track-led--pending",
            ".track-led--paused",
        ):
            with self.subTest(selector=selector):
                rule = styles.split(selector, 1)[1].split("}", 1)[0]
                self.assertIn("var(--track-color)", rule)
                self.assertNotIn("#c7ccd2", rule)
                self.assertNotIn("#f2f3f5", rule)
                self.assertNotIn("#e4e7eb", rule)

    def test_shared_shell_separates_pages_and_keeps_audio_settings_in_setup(self):
        page = web.render_page(
            {"capture_devices": [], "playback_devices": [], "capture_sources": {}},
            minimal_audio_settings(),
            "token",
        )

        for page_name in ("looper", "drummer", "setup"):
            self.assertIn(f'href="#{page_name}"', page)
            self.assertIn(f'data-page-view="{page_name}"', page)
        self.assertNotIn("SONGS", page)
        self.assertNotIn('href="#songs"', page)
        self.assertNotIn('data-page-view="songs"', page)
        setup = page.split('data-page-view="setup"', 1)[1].split("</section>", 1)[0]
        self.assertIn('id="audio-settings-form"', setup)
        self.assertIn('id="audio-settings-status"', setup)
        self.assertIn('id="software-monitor"', setup)
        notification_zone = page.split(
            '<section class="notification-zone"', 1
        )[1].split("</section>", 1)[0]
        self.assertNotIn('id="audio-settings-status"', notification_zone)
        self.assertIn('id="transport-play"', page)
        self.assertIn('id="xrun-count"', page)
        self.assertIn('id="jack-status"', page)
        self.assertIn('aria-label="Notifications"', page)
        self.assertIn("Le module Drummer sera ajouté", page)
        self.assertEqual(page.count('id="transport-play"'), 1)
        self.assertEqual(page.count('id="transport-timeline"'), 1)

    def test_page_navigation_does_not_add_network_polling(self):
        page = web.render_page(
            {"capture_devices": [], "playback_devices": [], "capture_sources": {}},
            minimal_audio_settings(),
            "token",
        )
        navigation_script = page.split("const pageNames = new Set", 1)[1].split(
            "</script>", 1
        )[0]

        self.assertNotIn("fetch(", navigation_script)
        self.assertNotIn("XMLHttpRequest", navigation_script)
        self.assertEqual(page.count('fetch("/transport/status"'), 1)
        self.assertIn("window.requestAnimationFrame(renderTimelineFrame)", page)

    def test_timeline_interpolates_one_anchor_without_polling_per_frame(self):
        page = web.render_page(
            {"capture_devices": [], "playback_devices": [], "capture_sources": {}},
            minimal_audio_settings(),
            "token",
        )
        interpolation = page.split(
            "function interpolatedTimelinePosition(anchor, now)", 1
        )[1].split("\n    function renderTimelineFrame", 1)[0]
        frame = page.split("function renderTimelineFrame(now)", 1)[1].split(
            "\n    function synchronizeTimeline", 1
        )[0]
        synchronization = page.split(
            "function synchronizeTimeline(result, count, progress)", 1
        )[1].split("\n    async function updateStatus", 1)[0]

        self.assertEqual(
            page.count("window.requestAnimationFrame(renderTimelineFrame)"),
            1,
        )
        self.assertEqual(page.count('fetch("/transport/status"'), 1)
        self.assertIn("performance.now()", page)
        self.assertIn("now - anchor.receivedAt", interpolation)
        self.assertIn("anchor.progress + beatsElapsed / anchor.beatsPerBar", interpolation)
        self.assertIn("elapsed * anchor.tempo / 60", interpolation)
        self.assertNotIn("anchor.progress +=", interpolation)
        self.assertNotIn("fetch(", frame)
        for field in (
            "bar: Number(result.bar)",
            "progress,",
            "tempo: Number(result.tempo)",
            "beatsPerBar: Number(result.beats_per_bar)",
            "state: result.state",
            "receivedAt: performance.now()",
        ):
            self.assertIn(field, synchronization)
        self.assertIn("stopTimelineAnimation();", synchronization)
        self.assertIn('cell.style.setProperty("--cell-fill", currentFill);', page)
        self.assertIn("renderTimeline(timelineCellCount, 0, false);", page)
        self.assertIn("if (document.hidden) {\n            stopTimelineAnimation();", page)
        self.assertIn("nextDelay = result.running ? 100 : 1000;", page)

    def test_transport_status_endpoint_reports_service_state(self):
        result = {"ok": True, "state": "rolling", "bar": 3}
        with mock.patch.object(web, "request_transport", return_value=result) as request:
            with urlopen(f"{self.base_url}/transport/status", timeout=2) as response:
                self.assertEqual(json.load(response), result)

        request.assert_called_once_with("status")

    def test_looper_status_and_controls_are_csrf_protected(self):
        status_result = {
            "available": True,
            "mode": "single",
            "sync_enabled": True,
            "sync_state": "on",
            "sync_persistence_error": None,
            "peak_meter_error": None,
            "tracks": [
                {
                    "index": index,
                    "out_peak_meter": 0.5,
                    "out_peak_meter_db": -6.0206,
                }
                for index in range(4)
            ],
        }
        controller = mock.Mock()
        controller.status.return_value = status_result
        controller.dispatch.return_value = {
            "ok": True,
            "command": "record",
            "message": "Commande envoyée.",
        }
        controller.set_mode.return_value = {**status_result, "mode": "multi"}
        controller.set_volume.return_value = {
            **status_result,
            "volume_percent": 40.0,
        }
        controller.set_pan.return_value = {
            **status_result,
            "pan_position": 0.75,
        }
        controller.set_sync_enabled.return_value = {
            **status_result,
            "sync_enabled": False,
            "sync_state": "off",
        }

        def post(path, values, token="valid-token"):
            form = {"csrf_token": token, **values}
            return Request(
                f"{self.base_url}{path}",
                data=urlencode(form).encode(),
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Cookie": "looper_pi_csrf=valid-token",
                },
            )

        with mock.patch.object(web, "LOOPER_CONTROLLER", controller):
            with urlopen(f"{self.base_url}/looper/status", timeout=2) as response:
                self.assertEqual(json.load(response), status_result)
            with urlopen(
                post(
                    "/looper/action",
                    {"track": "2", "button": "primary", "gesture": "short"},
                ),
                timeout=2,
            ) as response:
                self.assertEqual(json.load(response)["command"], "record")
            with urlopen(
                post("/looper/mode", {"mode": "multi"}),
                timeout=2,
            ) as response:
                self.assertEqual(json.load(response)["mode"], "multi")
            with urlopen(
                post(
                    "/looper/volume",
                    {"track": "1", "volume": "40"},
                ),
                timeout=2,
            ) as response:
                self.assertEqual(json.load(response)["volume_percent"], 40.0)
            with urlopen(
                post(
                    "/looper/pan",
                    {"track": "3", "position": "0.75"},
                ),
                timeout=2,
            ) as response:
                self.assertEqual(json.load(response)["pan_position"], 0.75)
            with urlopen(
                post(
                    "/looper/sync",
                    {"enabled": "false"},
                ),
                timeout=2,
            ) as response:
                result = json.load(response)
                self.assertFalse(result["sync_enabled"])
                self.assertEqual(result["sync_state"], "off")
            for path, values in (
                ("/looper/volume", {"track": "1", "volume": "101"}),
                ("/looper/pan", {"track": "1", "position": "-0.1"}),
                ("/looper/sync", {"enabled": "maybe"}),
            ):
                with self.subTest(path=path):
                    with self.assertRaises(HTTPError) as raised:
                        urlopen(post(path, values), timeout=2)
                    self.assertEqual(raised.exception.code, 400)
            with self.assertRaises(HTTPError) as raised:
                urlopen(
                    post(
                        "/looper/action",
                        {"track": "2", "button": "primary", "gesture": "short"},
                        token="wrong-token",
                    ),
                    timeout=2,
                )
            self.assertEqual(raised.exception.code, 400)
            with self.assertRaises(HTTPError) as raised:
                urlopen(
                    post(
                        "/looper/sync",
                        {"enabled": "false"},
                        token="wrong-token",
                    ),
                    timeout=2,
                )
            self.assertEqual(raised.exception.code, 400)

        controller.status.assert_called_once_with()
        controller.dispatch.assert_called_once_with(2, "primary", "short")
        controller.set_mode.assert_called_once_with("multi")
        controller.set_volume.assert_called_once_with(1, 40.0)
        controller.set_pan.assert_called_once_with(3, 0.75)
        controller.set_sync_enabled.assert_called_once_with(False)

    def test_transport_buttons_dispatch_commands_and_report_unavailable(self):
        def post(path):
            return Request(
                f"{self.base_url}{path}",
                data=urlencode({"csrf_token": "valid-token"}).encode(),
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Cookie": "looper_pi_csrf=valid-token",
                },
            )

        with mock.patch.object(
            web, "request_transport", return_value={"ok": True}
        ) as request:
            for path in ("/transport/play", "/transport/stop"):
                with urlopen(post(path), timeout=2) as response:
                    self.assertEqual(response.status, 200)

        self.assertEqual(
            request.call_args_list,
            [mock.call("play"), mock.call("stop")],
        )

        with mock.patch.object(
            web,
            "request_transport",
            side_effect=web.TransportClientError("JACK indisponible"),
        ):
            with self.assertRaises(HTTPError) as raised:
                urlopen(f"{self.base_url}/transport/status", timeout=2)
        self.assertEqual(raised.exception.code, 503)
        self.assertEqual(json.load(raised.exception)["error"], "JACK indisponible")

    def test_metronome_route_dispatches_without_restarting_jack(self):
        def post(enabled, sound, volume=100):
            return Request(
                f"{self.base_url}/transport/metronome",
                data=urlencode(
                    {
                        "csrf_token": "valid-token",
                        "enabled": enabled,
                        "sound": sound,
                        "volume": volume,
                    }
                ).encode(),
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Cookie": "looper_pi_csrf=valid-token",
                },
            )

        responses = [
            {
                "ok": True,
                "metronome": {
                    "available": True,
                    "enabled": True,
                    "sound": "Ableton",
                    "volume": 100,
                    "sounds": ["Ableton", "Cubase"],
                },
            },
            {
                "ok": True,
                "metronome": {
                    "available": True,
                    "enabled": True,
                    "sound": "Cubase",
                    "volume": 100,
                    "sounds": ["Ableton", "Cubase"],
                },
            },
            {
                "ok": True,
                "metronome": {
                    "available": True,
                    "enabled": False,
                    "sound": "Cubase",
                    "volume": 100,
                    "sounds": ["Ableton", "Cubase"],
                },
            },
            {
                "ok": True,
                "metronome": {
                    "available": True,
                    "enabled": True,
                    "sound": "Cubase",
                    "volume": 50,
                    "sounds": ["Ableton", "Cubase"],
                },
            },
        ]
        with (
            mock.patch.object(
                web,
                "request_transport",
                side_effect=responses,
            ) as transport_request,
            mock.patch.object(web, "restart_audio_service") as restart,
        ):
            for enabled, sound in (
                ("true", "Ableton"),
                ("true", "Cubase"),
                ("false", "Cubase"),
                ("true", "Cubase"),
            ):
                volume = 50 if len(transport_request.call_args_list) == 3 else 100
                with urlopen(post(enabled, sound, volume), timeout=2) as response:
                    result = json.load(response)
                    self.assertEqual(response.status, 200)
                    self.assertEqual(
                        result["metronome"]["sound"], sound
                    )
                    self.assertEqual(result["metronome"]["volume"], volume)
                    self.assertEqual(
                        result["metronome"]["enabled"], enabled == "true"
                    )

        self.assertEqual(
            transport_request.call_args_list,
            [
                mock.call(
                    "set_metronome", enabled=True, sound="Ableton", volume=100
                ),
                mock.call(
                    "set_metronome", enabled=True, sound="Cubase", volume=100
                ),
                mock.call(
                    "set_metronome", enabled=False, sound="Cubase", volume=100
                ),
                mock.call(
                    "set_metronome", enabled=True, sound="Cubase", volume=50
                ),
            ],
        )
        restart.assert_not_called()

    def test_metronome_route_rejects_invalid_volume_before_transport_command(self):
        def post(token, volume):
            return Request(
                f"{self.base_url}/transport/metronome",
                data=urlencode(
                    {
                        "csrf_token": token,
                        "enabled": "true",
                        "sound": "Ableton",
                        "volume": volume,
                    }
                ).encode(),
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Cookie": "looper_pi_csrf=valid-token",
                },
            )

        with mock.patch.object(web, "request_transport") as transport_request:
            for token, volume in (("valid-token", "101"), ("wrong-token", "50")):
                with self.subTest(token=token, volume=volume):
                    with self.assertRaises(HTTPError) as raised:
                        urlopen(post(token, volume), timeout=2)
                    self.assertEqual(raised.exception.code, 400)

        transport_request.assert_not_called()

    def test_transport_commands_require_csrf_and_validate_settings(self):
        def post(path, values, token="valid-token"):
            return Request(
                f"{self.base_url}{path}",
                data=urlencode(values).encode(),
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Cookie": "looper_pi_csrf=valid-token",
                },
            )

        with mock.patch.object(
            web, "request_transport", return_value={"ok": True, "message": "OK"}
        ) as request:
            with urlopen(
                post(
                    "/transport/settings",
                    {"csrf_token": "valid-token", "tempo": "123.5", "meter": "6/8"},
                ),
                timeout=2,
            ) as response:
                self.assertEqual(json.load(response)["message"], "OK")

            with self.assertRaises(HTTPError) as raised:
                urlopen(
                    post(
                        "/transport/settings",
                        {"csrf_token": "wrong-token", "tempo": "123", "meter": "4/4"},
                    ),
                    timeout=2,
                )
            self.assertEqual(raised.exception.code, 400)

            with self.assertRaises(HTTPError) as raised:
                urlopen(
                    post(
                        "/transport/settings",
                        {"csrf_token": "valid-token", "tempo": "301", "meter": "4/4"},
                    ),
                    timeout=2,
                )
            self.assertEqual(raised.exception.code, 400)

        request.assert_called_once_with("set_settings", tempo=123.5, meter="6/8")


def make_position(frame=0, bar=1):
    return SimpleNamespace(
        unique_1=1,
        unique_2=1,
        valid=16,
        frame_rate=48000,
        frame=frame,
        bar=bar,
        beat=1,
        tick=0,
        bar_start_tick=0,
        beats_per_bar=4.0,
        beat_type=4.0,
        beats_per_minute=120.0,
        ticks_per_beat=1920.0,
        tick_double=0.0,
        bbt_offset=0,
    )


def minimal_audio_settings():
    return {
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


if __name__ == "__main__":
    unittest.main()
