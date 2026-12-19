import json
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import web.server as web_server
from looper.sooperlooper_settings import load_sooperlooper_settings
from web.server import (
    LOOP_ACTIONS,
    LooperRequestHandler,
    RequestError,
    _jack_state,
    _is_local_address,
    _looper_states,
    _cpu_percent_from_counters,
    _parse_cpu_counters,
    _parse_memory_metrics,
    _validate_loop_settings,
    _validate_looper_options,
    create_server,
)


class FakeLooperClient:
    def __init__(self):
        self.closed = False
        self.calls = []
        self.fail_on = None

    def get_parameter(self, loop_index, control, timeout):
        self.calls.append((loop_index, control, timeout))
        if self.fail_on == (loop_index, control):
            raise TimeoutError(f"{control} is unavailable")
        values = {
            "state": {0: 0.0, 1: 2.0, 2: 4.0, 3: 10.0},
            "loop_pos": {1: 1.25, 2: 2.5, 3: 0.5},
            "loop_len": {1: 4.0, 2: 5.0, 3: 2.0},
            "wet": {0: 0.75, 1: 0.5, 2: 0.5, 3: 0.5},
            "pan_1": {0: 0.5, 1: 0.3, 2: 0.5, 3: 0.5},
            "pan_2": {0: 0.5, 1: 0.7, 2: 0.5, 3: 0.5},
            "quantize": {0: 0.0, 1: 2.0, 2: 0.0, 3: 0.0},
            "round": {0: 1.0, 1: 0.0, 2: 0.0, 3: 0.0},
            "sync": {0: 0.0, 1: 1.0, 2: 0.0, 3: 0.0},
            "playback_sync": {0: 0.0, 1: 1.0, 2: 0.0, 3: 0.0},
            "overdub_quantized": {0: 0.0, 1: 1.0, 2: 0.0, 3: 0.0},
            "relative_sync": {0: 0.0, 1: 1.0, 2: 0.0, 3: 0.0},
            "feedback": {0: 0.8, 1: 0.75, 2: 0.5, 3: 0.5},
            "input_gain": {0: 0.6, 1: 0.8, 2: 0.5, 3: 0.5},
        }
        return values[control][loop_index]

    def get_global_parameter(self, control, timeout):
        if not hasattr(self, "global_calls"):
            self.global_calls = []
        self.global_calls.append((control, timeout))
        return {"tempo": 0.0, "sync_source": -1.0}[control]

    def set_parameter(self, loop_index, control, value):
        if not hasattr(self, "set_calls"):
            self.set_calls = []
        self.set_calls.append((loop_index, control, value))

    def set_global_parameter(self, control, value):
        if not hasattr(self, "global_set_calls"):
            self.global_set_calls = []
        self.global_set_calls.append((control, value))

    def hit(self, loop_index, command):
        if not hasattr(self, "hit_calls"):
            self.hit_calls = []
        self.hit_calls.append((loop_index, command))

    def close(self):
        self.closed = True


class FakeSooperLooperMonitor:
    def __init__(self, loop_count, snapshots):
        self.loop_count = loop_count
        self.snapshots = snapshots
        self.started = False
        self.closed = False

    def start(self):
        self.started = True

    def snapshot(self):
        return self.snapshots

    def close(self):
        self.closed = True


class WebServerTests(unittest.TestCase):
    def _post(self, path, payload, headers=()):
        server = create_server("127.0.0.1", 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            body = json.dumps(payload).encode("utf-8")
            request = (
                f"POST {path} HTTP/1.1\r\n"
                f"Host: localhost\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n"
            ).encode("ascii")
            request += b"".join(
                f"{name}: {value}\r\n".encode("ascii") for name, value in headers
            )
            request += b"\r\n" + body
            with socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=3) as client:
                client.sendall(request)
                response = b""
                while True:
                    chunk = client.recv(4096)
                    if not chunk:
                        break
                    response += chunk
            return response
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_loop_status_uses_documented_sooperlooper_states(self):
        monitor = FakeSooperLooperMonitor(
            4,
            [
                {"state": 0.0, "loop_pos": None, "loop_len": None, "out_peak_meter": 0.0},
                {"state": 2.0, "loop_pos": 1.25, "loop_len": 4.0, "out_peak_meter": 0.2},
                {"state": 4.0, "loop_pos": 2.5, "loop_len": 5.0, "out_peak_meter": 0.3},
                {"state": 10.0, "loop_pos": 0.5, "loop_len": 2.0, "out_peak_meter": 0.4},
            ],
        )
        with (
            patch("web.server._looper_monitor", None),
            patch("web.server.SooperLooperMonitor", return_value=monitor),
        ):
            loops = _looper_states(4)

        self.assertEqual(
            [loop["state"] for loop in loops],
            ["Off", "Recording", "Playing", "Muted"],
        )
        self.assertIsNone(loops[0]["position"])
        self.assertEqual(loops[1]["position"], 1.25)
        self.assertEqual(loops[1]["length"], 4.0)
        self.assertTrue(monitor.started)

    def test_loop_settings_accept_wet_gain_up_to_two_hundred_percent(self):
        client = FakeLooperClient()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sooperlooper.json"
            with (
                patch("web.server._service_state", return_value={"state": "active"}),
                patch("web.server.load_settings", return_value={"loop_count": 1, "channels": 1}),
                patch("web.server.SooperLooperOscClient", return_value=client),
                patch("web.server.SOOPERLOOPER_SETTINGS_PATH", path),
            ):
                response = self._post(
                    "/api/looper/settings",
                    {"loop": 0, "wet": 2.0, "pan": 0.5},
                    (("X-Looper-Pi-Request", "web-ui"),),
                )

        self.assertIn(b"HTTP/1.0 200", response)
        self.assertIn((0, "wet", 2.0), client.set_calls)

    def test_loop_status_skips_osc_queries_when_audio_is_stopped(self):
        with patch("web.server.SooperLooperMonitor") as monitor_factory:
            loops = _looper_states(2, audio_active=False)

        monitor_factory.assert_not_called()
        self.assertEqual([loop["state"] for loop in loops], ["Unavailable", "Unavailable"])
        self.assertTrue(all(loop["position"] is None for loop in loops))

    def test_loop_status_preserves_state_when_timeline_data_is_unavailable(self):
        monitor = FakeSooperLooperMonitor(
            2,
            [
                {"state": 0.0, "loop_pos": None, "loop_len": None, "out_peak_meter": 0.0},
                {"state": 2.0, "loop_pos": None, "loop_len": None, "out_peak_meter": 0.2},
            ],
        )
        with (
            patch("web.server._looper_monitor", None),
            patch("web.server.SooperLooperMonitor", return_value=monitor),
        ):
            loops = _looper_states(2)

        self.assertEqual(loops[1]["state"], "Recording")
        self.assertIsNone(loops[1]["position"])
        self.assertIsNone(loops[1]["length"])

    def test_cpu_usage_is_calculated_from_total_cpu_counters(self):
        previous = _parse_cpu_counters("cpu 100 10 20 800 30 2 3 0 50 2\n")
        current = _parse_cpu_counters("cpu 150 12 28 900 32 4 5 1 60 3\n")

        self.assertAlmostEqual(
            _cpu_percent_from_counters(previous, current),
            38.9,
            places=1,
        )

    def test_memory_usage_uses_memavailable_and_reports_used_and_total_bytes(self):
        metrics = _parse_memory_metrics(
            "MemTotal:       1048576 kB\n"
            "MemAvailable:    524288 kB\n"
        )

        self.assertEqual(metrics["percent"], 50.0)
        self.assertEqual(metrics["used_bytes"], 536870912)
        self.assertEqual(metrics["total_bytes"], 1073741824)

    def test_system_status_includes_resources_and_skips_inactive_looper_queries(self):
        handler = object.__new__(LooperRequestHandler)
        resources = {
            "cpu": {"percent": 42.0},
            "memory": {"percent": 67.0, "used_bytes": 670, "total_bytes": 1000},
        }
        with (
            patch("web.server.load_settings", return_value={"loop_count": 2}),
            patch("web.server._service_state", return_value={"state": "inactive"}),
            patch("web.server._drummer_service_state", return_value={"state": "inactive"}),
            patch("web.server._jack_state", return_value={"state": "stopped"}),
            patch("web.server._system_resources", return_value=resources),
        ):
            status = handler._system_status()

        self.assertEqual(status["system_resources"], resources)
        self.assertEqual(status["drummer_service"], {"state": "inactive"})

    def test_loop_settings_get_reads_documented_wet_and_pan_parameters(self):
        handler = object.__new__(LooperRequestHandler)
        handler.path = "/api/looper/settings?loop=1"
        client = FakeLooperClient()
        with (
            patch("web.server._service_state", return_value={"state": "active"}),
            patch("web.server.load_settings", return_value={"loop_count": 4, "channels": 1}),
            patch("web.server.SooperLooperOscClient", return_value=client),
        ):
            settings = handler._loop_settings()

        self.assertEqual(settings, {"loop": 1, "wet": 0.5, "pan": 0.3})
        self.assertEqual(
            [control for _, control, _ in client.calls],
            ["wet", "pan_1"],
        )

    def test_stereo_loop_settings_use_linked_pan_parameters(self):
        handler = object.__new__(LooperRequestHandler)
        handler.path = "/api/looper/settings?loop=1"
        client = FakeLooperClient()
        with (
            patch("web.server._service_state", return_value={"state": "active"}),
            patch("web.server.load_settings", return_value={"loop_count": 4, "channels": 2}),
            patch("web.server.SooperLooperOscClient", return_value=client),
        ):
            settings = handler._loop_settings()

        self.assertEqual(settings, {"loop": 1, "wet": 0.5, "pan": 0.5})
        self.assertEqual(
            [control for _, control, _ in client.calls],
            ["wet", "pan_1", "pan_2"],
        )

    def test_loop_settings_post_updates_only_supported_parameters(self):
        client = FakeLooperClient()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sooperlooper.json"
            with (
                patch("web.server._service_state", return_value={"state": "active"}),
                patch("web.server.load_settings", return_value={"loop_count": 4, "channels": 1}),
                patch("web.server.SooperLooperOscClient", return_value=client),
                patch("web.server.SOOPERLOOPER_SETTINGS_PATH", path),
            ):
                response = self._post(
                    "/api/looper/settings",
                    {"loop": 2, "wet": 0.7, "pan": 0.25},
                    (("X-Looper-Pi-Request", "web-ui"),),
                )
            saved = load_sooperlooper_settings(path)

        self.assertIn(b"HTTP/1.0 200", response)
        self.assertEqual(saved["loops"]["2"], {"wet": 0.7, "pan": 0.25})
        self.assertEqual(
            client.set_calls,
            [(2, "wet", 0.7), (2, "pan_1", 0.25)],
        )
        self.assertTrue(client.closed)

    def test_stereo_loop_pan_preserves_width_at_center_and_moves_both_channels(self):
        client = FakeLooperClient()
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch("web.server._service_state", return_value={"state": "active"}),
                patch("web.server.load_settings", return_value={"loop_count": 4, "channels": 2}),
                patch("web.server.SooperLooperOscClient", return_value=client),
                patch(
                    "web.server.SOOPERLOOPER_SETTINGS_PATH",
                    Path(directory) / "sooperlooper.json",
                ),
            ):
                response = self._post(
                    "/api/looper/settings",
                    {"loop": 2, "wet": 0.7, "pan": 0.25},
                    (("X-Looper-Pi-Request", "web-ui"),),
                )

        self.assertIn(b"HTTP/1.0 200", response)
        self.assertEqual(
            client.set_calls,
            [(2, "wet", 0.7), (2, "pan_1", 0.0), (2, "pan_2", 0.5)],
        )

    def test_loop_settings_reject_invalid_ranges_and_unknown_parameters(self):
        for payload in (
            {"loop": 4, "wet": 0.5, "pan": 0.5},
            {"loop": 0, "wet": 2.1, "pan": 0.5},
            {"loop": 0, "wet": 0.5, "pan": float("nan")},
            {"loop": 0, "wet": 0.5, "pan": 0.5, "rate": 1.0},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    _validate_loop_settings(payload, loop_count=4)

    def test_looper_options_get_reads_global_and_per_loop_controls(self):
        handler = object.__new__(LooperRequestHandler)
        handler.path = "/api/looper/options?loop=1"
        client = FakeLooperClient()
        with (
            patch("web.server._service_state", return_value={"state": "active"}),
            patch("web.server.load_settings", return_value={"loop_count": 4}),
            patch(
                "web.server.load_sooperlooper_settings",
                return_value={
                    "global": {
                        "tempo": 120.0,
                        "sync_source": -1,
                        "time_signature": "4/4",
                    },
                    "loops": {},
                },
            ),
            patch("web.server.SooperLooperOscClient", return_value=client),
        ):
            options = handler._loop_options()

        self.assertEqual(
            options,
            {
                "loop": 1,
                "global": {
                    "tempo": 120.0,
                    "sync_source": -1,
                    "time_signature": "4/4",
                },
                "track": {
                    "quantize": 2,
                    "round": False,
                    "sync": True,
                    "playback_sync": True,
                    "overdub_quantized": True,
                    "relative_sync": True,
                    "feedback": 0.75,
                    "input_gain": 0.8,
                },
            },
        )
        self.assertEqual(
            client.global_calls,
            [("sync_source", 0.2)],
        )
        self.assertTrue(client.closed)

    def test_looper_options_surfaces_unavailable_relative_sync(self):
        handler = object.__new__(LooperRequestHandler)
        handler.path = "/api/looper/options?loop=1"
        client = FakeLooperClient()
        client.fail_on = (1, "relative_sync")
        with (
            patch("web.server._service_state", return_value={"state": "active"}),
            patch("web.server.load_settings", return_value={"loop_count": 4}),
            patch(
                "web.server.load_sooperlooper_settings",
                return_value={
                    "global": {
                        "tempo": 120.0,
                        "sync_source": -1,
                        "time_signature": "4/4",
                    },
                    "loops": {"1": {"relative_sync": True}},
                },
            ),
            patch("web.server.SooperLooperOscClient", return_value=client),
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "Could not read SooperLooper options",
            ):
                handler._loop_options()

        self.assertTrue(client.closed)

    def test_looper_options_post_sets_global_and_per_loop_controls(self):
        client = FakeLooperClient()
        payload = {
            "loop": 1,
            "global": {
                "tempo": 128.0,
                "sync_source": -1,
                "time_signature": "3/4",
            },
            "track": {
                "quantize": 2,
                "round": False,
                "sync": True,
                "playback_sync": True,
                "overdub_quantized": False,
                "relative_sync": True,
                "feedback": 0.9,
                "input_gain": 0.7,
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sooperlooper.json"
            with (
                patch("web.server._service_state", return_value={"state": "active"}),
                patch("web.server.load_settings", return_value={"loop_count": 4}),
                patch("web.server.SooperLooperOscClient", return_value=client),
                patch("drummer.hydrogen.HydrogenOscClient") as hydrogen_client,
                patch("web.server.SOOPERLOOPER_SETTINGS_PATH", path),
            ):
                response = self._post(
                    "/api/looper/options",
                    payload,
                    (("X-Looper-Pi-Request", "web-ui"),),
                )
            saved = load_sooperlooper_settings(path)

        self.assertIn(b"HTTP/1.0 200", response)
        self.assertEqual(saved["global"], payload["global"])
        self.assertEqual(saved["loops"]["1"], payload["track"])
        self.assertEqual(
            client.global_set_calls,
            [
                ("sync_source", -1),
                ("eighth_per_cycle", 6),
            ],
        )
        hydrogen_client.return_value.set_tempo.assert_called_once_with(128.0)
        self.assertEqual(
            client.set_calls,
            [
                (1, "quantize", 2),
                (1, "round", 0.0),
                (1, "sync", 1.0),
                (1, "playback_sync", 1.0),
                (1, "overdub_quantized", 0.0),
                (1, "relative_sync", 1.0),
                (1, "feedback", 0.9),
                (1, "input_gain", 0.7),
            ],
        )
        self.assertTrue(client.closed)

    def test_looper_options_reject_unsupported_values(self):
        payload = {
            "loop": 0,
            "global": {
                "tempo": 120,
                "sync_source": -1,
                "time_signature": "4/4",
            },
            "track": {
                "quantize": 0,
                "round": False,
                "sync": False,
                "playback_sync": False,
                "overdub_quantized": False,
                "relative_sync": False,
                "feedback": 0.5,
                "input_gain": 0.5,
            },
        }
        invalid_updates = (
            {
                "global": {
                    "tempo": 301,
                    "sync_source": -1,
                    "time_signature": "4/4",
                }
            },
            {
                "global": {
                    "tempo": 120,
                    "sync_source": 5,
                    "time_signature": "4/4",
                }
            },
            {
                "global": {
                    "tempo": 120,
                    "sync_source": -3,
                    "time_signature": "4/4",
                }
            },
            {
                "global": {
                    "tempo": 120,
                    "sync_source": -3.0,
                    "time_signature": "4/4",
                }
            },
            {
                "global": {
                    "tempo": 120,
                    "sync_source": -1,
                    "time_signature": "13/4",
                }
            },
            {"track": {**payload["track"], "quantize": 4}},
            {"track": {**payload["track"], "feedback": float("nan")}},
            {"track": {**payload["track"], "sync": 1}},
        )
        for update in invalid_updates:
            invalid_payload = {**payload, **update}
            with self.subTest(update=update):
                with self.assertRaises(ValueError):
                    _validate_looper_options(invalid_payload, loop_count=4)

    def test_action_mapping_uses_documented_engine_commands(self):
        self.assertEqual(LOOP_ACTIONS["play"], "trigger")
        self.assertEqual(LOOP_ACTIONS["pause"], "pause")
        self.assertEqual(LOOP_ACTIONS["clear"], "undo_all")
        self.assertEqual(LOOP_ACTIONS["undo"], "undo")

    def test_record_and_play_commands_use_live_loop_settings(self):
        for action in ("record", "play"):
            with self.subTest(action=action):
                handler = object.__new__(LooperRequestHandler)
                handler._read_json = lambda action=action: {
                    "loop": 1,
                    "action": action,
                }
                client = FakeLooperClient()
                with (
                    patch("web.server.load_settings", return_value={"loop_count": 4}),
                    patch("web.server.SooperLooperOscClient", return_value=client),
                    patch("web.server.request_transport") as request_transport,
                ):
                    result = handler._looper_command()

                self.assertEqual(result, {"loop": 1, "action": action})
                request_transport.assert_called_once_with(
                    "start_looper",
                    loop=1,
                    action=action,
                )

    def test_jack_status_uses_the_user_dbus_session(self):
        result = subprocess.CompletedProcess(
            ["jack_control", "status"],
            0,
            stdout="started\n",
            stderr="",
        )
        with (
            patch("web.server.os.getuid", return_value=1000, create=True),
            patch("web.server.subprocess.run", return_value=result) as run,
        ):
            status = _jack_state()

        self.assertEqual(status, {"state": "started"})
        environment = run.call_args.kwargs["env"]
        self.assertEqual(environment["XDG_RUNTIME_DIR"], "/run/user/1000")
        self.assertEqual(
            environment["DBUS_SESSION_BUS_ADDRESS"],
            "unix:path=/run/user/1000/bus",
        )

    def test_network_filter_accepts_private_and_rejects_public_addresses(self):
        self.assertTrue(_is_local_address("192.168.1.2"))
        self.assertTrue(_is_local_address("127.0.0.1"))
        self.assertFalse(_is_local_address("8.8.8.8"))

    def test_mutation_requires_same_site_web_request_header(self):
        response = self._post(
            "/api/looper/command",
            {"loop": 0, "action": "not-supported"},
            (("X-Looper-Pi-Request", "web-ui"),),
        )
        self.assertIn(b"HTTP/1.0 400", response)
        self.assertIn(b"Unsupported SooperLooper action.", response)

        rejected = self._post("/api/looper/command", {"loop": 0, "action": "record"})
        self.assertIn(b"HTTP/1.0 403", rejected)
        self.assertIn(b"Missing web-interface request header.", rejected)

    @patch("web.server._drummer_service_state", return_value={"state": "active"})
    @patch("web.server.set_shared_tempo")
    @patch("web.server.request_transport")
    def test_drummer_tempo_command_uses_the_shared_tempo_controller(
        self,
        request_transport,
        set_shared_tempo_mock,
        _service_state,
    ):
        response = self._post(
            "/api/drummer/command",
            {"command": "tempo", "value": 140},
            headers=(("X-Looper-Pi-Request", "web-ui"),),
        )

        self.assertIn(b"HTTP/1.0 200", response)
        set_shared_tempo_mock.assert_called_once_with(140.0)
        request_transport.assert_called_once_with(
            "set_global",
            tempo=140.0,
            meter="4/4",
        )

    def test_drummer_song_selection_loads_song_kit_and_loop_mode(self):
        handler = object.__new__(LooperRequestHandler)
        handler._read_json = lambda: {"command": "select_song", "value": "demo.h2song"}
        options = {
            "songs": [{"id": "demo.h2song", "name": "Demo", "path": "/songs/demo.h2song"}],
            "kits": [{"id": "RockKit", "name": "RockKit", "path": "/kits/RockKit"}],
        }
        selection = {
            "song": "demo.h2song",
            "kit": "RockKit",
            "loop": True,
            "humanization": {"swing": 20, "timing": 40, "velocity": 60},
        }
        client = Mock()
        with (
            patch("web.server._drummer_service_state", return_value={"state": "active"}),
            patch("web.server.discover_drummer_options", return_value=options),
            patch("web.server.load_drummer_selection", return_value=selection.copy()),
            patch("web.server.save_drummer_selection") as save,
            patch(
                "web.server.prepare_hydrogen_song",
                return_value=Path("/cache/prepared.h2song"),
            ) as prepare,
            patch(
                "web.server.load_sooperlooper_settings",
                return_value={
                    "global": {"tempo": 120.0, "sync_source": -1, "time_signature": "4/4"},
                    "loops": {},
                },
            ),
            patch("drummer.hydrogen.HydrogenOscClient", return_value=client),
        ):
            result = handler._drummer_command()

        self.assertEqual(result["selection"]["song"], "demo.h2song")
        prepare.assert_called_once_with(
            Path("/songs/demo.h2song"), selection["humanization"]
        )
        client.open_song.assert_called_once_with(str(Path("/cache/prepared.h2song")))
        client.load_drumkit.assert_called_once_with("/kits/RockKit")
        client.set_loop_mode.assert_called_once_with(True)
        client.set_tempo.assert_called_once_with(120.0)
        save.assert_called_once()
        client.close.assert_called_once_with()

    def test_drummer_options_endpoint_hides_local_paths(self):
        handler = object.__new__(LooperRequestHandler)
        options = {
            "songs": [{"id": "demo.h2song", "name": "Demo", "path": "/private/demo.h2song"}],
            "kits": [{"id": "RockKit", "name": "RockKit", "path": "/private/RockKit"}],
        }
        selection = {
            "song": "demo.h2song",
            "kit": "RockKit",
            "loop": True,
            "humanization": {"swing": 0, "timing": 0, "velocity": 0},
        }
        with (
            patch("web.server.discover_drummer_options", return_value=options),
            patch("web.server.load_drummer_selection", return_value=selection),
            patch(
                "web.server.load_sooperlooper_settings",
                return_value={
                    "global": {
                        "tempo": 120.0,
                        "sync_source": -1,
                        "time_signature": "4/4",
                    },
                    "loops": {},
                },
            ),
        ):
            result = handler._drummer_options()

        self.assertEqual(result["songs"], [{"id": "demo.h2song", "name": "Demo"}])
        self.assertEqual(result["kits"], [{"id": "RockKit", "name": "RockKit"}])
        self.assertEqual(result["selection"], selection)
        self.assertEqual(result["shared_tempo"], 120.0)

    def test_drummer_midi_library_uses_saved_tempo_and_time_signature(self):
        handler = object.__new__(LooperRequestHandler)
        handler.path = "/api/drummer/midi-library"
        result_payload = {"available": True, "arrangements": []}
        with (
            patch(
                "web.server.load_sooperlooper_settings",
                return_value={
                    "global": {"tempo": 124.0, "time_signature": "6/8"},
                    "loops": {},
                },
            ),
            patch("web.server.get_midi_library", return_value=result_payload) as get_library,
        ):
            result = handler._drummer_midi_library()

        self.assertEqual(result, result_payload)
        self.assertEqual(get_library.call_args.args, (124.0, "6/8"))

    def test_global_transport_reads_saved_tempo_and_meter(self):
        handler = object.__new__(LooperRequestHandler)
        with patch(
            "web.server.load_sooperlooper_settings",
            return_value={
                "global": {"tempo": 128.5, "time_signature": "6/8"},
                "loops": {},
            },
        ):
            result = handler._global_options()

        self.assertEqual(
            result,
            {"tempo": 128.5, "time_signature": "6/8"},
        )

    def test_global_transport_save_persists_tempo_and_meter(self):
        handler = object.__new__(LooperRequestHandler)
        handler._read_json = lambda: {"tempo": 132.5, "time_signature": "3/4"}
        with (
            patch("web.server._service_state", return_value={"state": "inactive"}),
            patch("web.server.save_sooperlooper_global_settings") as save_global,
            patch("web.server.request_transport") as request_transport,
        ):
            result = handler._save_global_options()

        self.assertEqual(
            result,
            {"tempo": 132.5, "time_signature": "3/4"},
        )
        save_global.assert_called_once_with(
            web_server.SOOPERLOOPER_SETTINGS_PATH,
            {
                "tempo": 132.5,
                "sync_source": -1,
                "time_signature": "3/4",
            },
        )
        request_transport.assert_not_called()

    def test_reset_xruns_returns_zero_counter(self):
        handler = object.__new__(LooperRequestHandler)
        with patch("web.server._reset_jack_xruns", return_value={"count": 0}) as reset:
            result = handler._reset_xruns()

        self.assertEqual(result, {"count": 0})
        reset.assert_called_once_with()

    def test_transport_status_returns_unavailable_payload_when_coordinator_is_missing(self):
        handler = object.__new__(LooperRequestHandler)
        with patch(
            "web.server.request_transport",
            side_effect=RuntimeError("Transport coordinator unavailable"),
        ):
            result = handler._transport_status()

        self.assertFalse(result["ok"])
        self.assertFalse(result["transport_running"])
        self.assertEqual(result["progress"], 0.0)

    def test_midi_events_reads_json_lines_and_counts_invalid_lines(self):
        handler = object.__new__(LooperRequestHandler)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "midi-events.jsonl"
            path.write_text(
                '{"direction":"RX","channel":10,"kind":"control_change","data1":3,"data2":127}\n'
                "invalid\n",
                encoding="utf-8",
            )
            with patch("web.server.MIDI_LOG_PATH", path):
                result = handler._midi_events()

        self.assertTrue(result["available"])
        self.assertEqual(result["invalid_lines"], 1)
        self.assertEqual(result["events"][0]["direction"], "RX")

    def test_drummer_midi_selection_saves_using_current_session_filters(self):
        handler = object.__new__(LooperRequestHandler)
        payload = {"arrangement_id": "arrangement", "style_id": "genre:rock", "sections": {}}
        handler._read_json = lambda: payload
        selection = {"arrangement_id": "arrangement", "random_each_loop": False}
        with (
            patch(
                "web.server.load_sooperlooper_settings",
                return_value={
                    "global": {"tempo": 120.0, "time_signature": "4/4"},
                    "loops": {},
                },
            ),
            patch("web.server.save_midi_selection", return_value=selection) as save_selection,
        ):
            result = handler._save_drummer_midi_selection()

        self.assertEqual(result, {"selection": selection})
        self.assertEqual(save_selection.call_args.args, (payload, 120.0, "4/4"))

    def test_drummer_humanization_reloads_prepared_song_and_persists_values(self):
        handler = object.__new__(LooperRequestHandler)
        value = {"swing": 24, "timing": 48, "velocity": 96}
        handler._read_json = lambda: {"command": "humanization", "value": value}
        options = {
            "songs": [{"id": "demo.h2song", "name": "Demo", "path": "/songs/demo.h2song"}],
            "kits": [],
        }
        selection = {
            "song": "demo.h2song",
            "kit": None,
            "loop": True,
            "humanization": {"swing": 0, "timing": 0, "velocity": 0},
        }
        client = Mock()
        with (
            patch("web.server._drummer_service_state", return_value={"state": "active"}),
            patch("web.server.discover_drummer_options", return_value=options),
            patch("web.server.load_drummer_selection", return_value=selection),
            patch(
                "web.server.prepare_hydrogen_song",
                return_value=Path("/cache/prepared.h2song"),
            ) as prepare,
            patch("web.server.save_drummer_selection") as save,
            patch("drummer.hydrogen.HydrogenOscClient", return_value=client),
        ):
            result = handler._drummer_command()

        self.assertEqual(result["selection"]["humanization"], value)
        prepare.assert_called_once_with(Path("/songs/demo.h2song"), value)
        client.stop.assert_called_once_with()
        client.open_song.assert_called_once_with(str(Path("/cache/prepared.h2song")))
        client.set_loop_mode.assert_called_once_with(True)
        save.assert_called_once()

    def test_drummer_humanization_rejects_out_of_range_value(self):
        handler = object.__new__(LooperRequestHandler)
        handler._read_json = lambda: {
            "command": "humanization",
            "value": {"swing": 128, "timing": 2, "velocity": 3},
        }
        with patch("web.server._drummer_service_state", return_value={"state": "active"}):
            with self.assertRaises(RequestError):
                handler._drummer_command()

    def test_drummer_loop_mode_requires_a_boolean(self):
        handler = object.__new__(LooperRequestHandler)
        handler._read_json = lambda: {"command": "loop_mode", "value": 1}
        with (
            patch("web.server._drummer_service_state", return_value={"state": "active"}),
            patch("web.server.discover_drummer_options", return_value={"songs": [], "kits": []}),
        ):
            with self.assertRaises(ValueError):
                handler._drummer_command()

    @patch("web.server._drummer_service_state", return_value={"state": "inactive"})
    @patch("drummer.hydrogen.HydrogenOscClient")
    def test_drummer_command_requires_running_service(
        self,
        client_class,
        _service_state,
    ):
        response = self._post(
            "/api/drummer/command",
            {"command": "play"},
            headers=(("X-Looper-Pi-Request", "web-ui"),),
        )

        self.assertIn(b"HTTP/1.0 503", response)
        client_class.assert_not_called()

    def test_static_page_is_served_once_with_security_headers(self):
        server = create_server("127.0.0.1", 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        port = server.server_address[1]
        with socket.create_connection(("127.0.0.1", port), timeout=3) as client:
            client.sendall(
                b"GET / HTTP/1.1\r\n"
                b"Host: localhost\r\n"
                b"Connection: close\r\n\r\n"
            )
            response = b""
            while True:
                chunk = client.recv(4096)
                if not chunk:
                    break
                response += chunk

        self.assertEqual(response.count(b"HTTP/1.0 200"), 1)
        self.assertIn(b"Content-Security-Policy", response)
        self.assertIn(b"<h1>Looper Pi</h1>", response)
        self.assertIn(b'<html lang="en">', response)
        self.assertIn(b'role="tablist"', response)
        self.assertIn(b'aria-controls="panel-looper"', response)
        self.assertIn(b'aria-controls="panel-drummer"', response)
        self.assertIn(b'aria-controls="panel-audio"', response)
        self.assertIn(b'id="cpu-meter"', response)
        self.assertIn(b'id="memory-meter"', response)
        self.assertIn(b'id="transport-timeline"', response)
        self.assertIn(b'id="transport-bar"', response)
        self.assertIn(b'id="transport-play"', response)
        self.assertIn(b'id="transport-stop"', response)
        self.assertIn(b'id="drummer-song"', response)
        self.assertIn(b'id="drummer-kit"', response)
        self.assertIn(b'id="drummer-loop"', response)
        self.assertIn(b'id="drummer-midi-style"', response)
        self.assertIn(b'id="drummer-midi-arrangement"', response)
        self.assertIn(b'id="drummer-midi-save"', response)
        self.assertIn(b"future MIDI playback", response)
        self.assertIn(b"Red above 80%", response)
        self.assertNotIn(b"Acc\xc3\xa8s r\xc3\xa9seau local", response)
        body = response.split(b"\r\n\r\n", 1)[1]
        looper_panel = body.split(b'id="panel-looper"', 1)[1].split(b"</section>", 1)[0]
        audio_panel = body.split(b'id="panel-audio"', 1)[1].split(b"</section>", 1)[0]
        self.assertIn(b'id="loop-settings-form"', looper_panel)
        self.assertIn(b'id="loop-count"', looper_panel)
        self.assertNotIn(b"Apply loop count", looper_panel)
        self.assertNotIn(b'id="loop-count"', audio_panel)


if __name__ == "__main__":
    unittest.main()
