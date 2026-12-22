import json
import os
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


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "audio"))
sys.path.insert(0, str(ROOT / "web"))

import run_sooperlooper
import sooperlooper_control
import web


class FakeSooperLooper:
    def __init__(self, loop_count=4, drop_controls=False):
        self.loop_count = loop_count
        self.drop_controls = drop_controls
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.socket.bind(("127.0.0.1", 0))
        self.port = self.socket.getsockname()[1]
        self.socket.settimeout(0.1)
        self.condition = threading.Condition()
        self.commands = []
        self.stop_event = threading.Event()
        self.worker = threading.Thread(target=self._serve, daemon=True)
        self.worker.start()

    def close(self):
        self.stop_event.set()
        self.socket.close()
        self.worker.join(timeout=1)

    def wait_for_commands(self, count):
        with self.condition:
            return self.condition.wait_for(lambda: len(self.commands) >= count, timeout=1)

    def _serve(self):
        while not self.stop_event.is_set():
            try:
                packet, sender = self.socket.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                return

            try:
                address, _, arguments = sooperlooper_control.decode_osc_message(packet)
                self._handle(address, arguments, sender)
            except (OSError, ValueError):
                return

    def _handle(self, address, arguments, sender):
        if address == "/ping":
            response_path = arguments[1]
            response = sooperlooper_control.encode_osc_message(
                response_path,
                "ssi",
                ("osc.udp://127.0.0.1:9951/", "1.7.8", self.loop_count),
            )
            self.socket.sendto(response, sender)
            return
        if address == "/get":
            control, _, response_path = arguments
            if control == "sync_source":
                response = sooperlooper_control.encode_osc_message(
                    response_path, "isf", (-2, control, -1.0)
                )
                self.socket.sendto(response, sender)
            return
        if address == "/set":
            return

        parts = address.split("/")
        if len(parts) != 4 or parts[1] != "sl":
            return
        loop_index = int(parts[2])
        operation = parts[3]
        with self.condition:
            self.commands.append((loop_index, operation, arguments))
            self.condition.notify_all()

        if operation == "get":
            if self.drop_controls:
                return
            control, _, response_path = arguments
            values = {
                "state": 4.0 if loop_index == 0 else 0.0,
                "next_state": -1.0,
                "waiting": 0.0,
                "loop_len": 2.5 if loop_index == 0 else 0.0,
                "loop_pos": 1.0,
                "cycle_len": 2.5,
                "wet": 0.75,
                "pan_1": 0.0,
                "pan_2": 1.0,
                "sync": 1.0,
                "playback_sync": 0.0,
                "quantize": 1.0,
                "round": 0.0,
                "relative_sync": 0.0,
            }
            response = sooperlooper_control.encode_osc_message(
                response_path, "isf", (loop_index, control, values[control])
            )
            self.socket.sendto(response, sender)


class SooperLooperOSCClientTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeSooperLooper()
        self.addCleanup(self.server.close)
        self.client = sooperlooper_control.SooperLooperClient(
            port=self.server.port, timeout=0.5
        )

    def test_osc_messages_round_trip_supported_argument_types(self):
        packet = sooperlooper_control.encode_osc_message(
            "/test/message", "isf", (3, "wet", 0.5)
        )

        self.assertEqual(
            sooperlooper_control.decode_osc_message(packet),
            ("/test/message", "isf", (3, "wet", 0.5)),
        )

    def test_status_reports_all_four_loops_and_supported_controls(self):
        result = self.client.status()

        self.assertEqual(result["status"], "active")
        self.assertEqual(result["version"], "1.7.8")
        self.assertEqual(result["loop_count"], 4)
        self.assertEqual(result["sync_source"], -1.0)
        self.assertEqual(len(result["loops"]), 4)
        self.assertTrue(result["loop_sync"])
        self.assertTrue(result["loop_sync_requested"])
        self.assertEqual(result["effective_sync_state"], [True, True, True, True])
        self.assertEqual(result["individual_sync_preferences"], [True, True, True, True])
        self.assertEqual(
            result["loops"][0],
            {
                "index": 0,
                "state": 4,
                "next_state": -1,
                "waiting": False,
                "loop_length": 2.5,
                "loop_position": 1.0,
                "cycle_len": 2.5,
                "has_loop": True,
                "volume": 0.75,
                "pan": 0.0,
                "sync": True,
                "playback_sync": False,
                "quantize": 1,
                "round": False,
                "relative_sync": False,
            },
        )
        self.assertFalse(result["loops"][1]["has_loop"])

    def test_commands_and_track_controls_use_the_verified_osc_paths(self):
        self.client.hit(2, "record")
        self.client.set_volume(1, 0.4)
        self.client.set_pan(3, -0.5)

        self.assertTrue(self.server.wait_for_commands(4))
        commands = self.server.commands
        self.assertIn((2, "hit", ("record",)), commands)
        volume = next(command for command in commands if command[:2] == (1, "set"))
        self.assertEqual(volume[2][0], "wet")
        self.assertAlmostEqual(volume[2][1], 0.4)
        self.assertIn((3, "set", ("pan_1", 0.0)), commands)
        self.assertIn((3, "set", ("pan_2", 0.5)), commands)

    def test_invalid_loop_indices_commands_and_control_values_are_rejected(self):
        with self.assertRaises(sooperlooper_control.SooperLooperValidationError):
            self.client.hit(4, "record")
        with self.assertRaises(sooperlooper_control.SooperLooperValidationError):
            self.client.hit(0, "play")
        with self.assertRaises(sooperlooper_control.SooperLooperValidationError):
            self.client.set_volume(0, 1.1)
        with self.assertRaises(sooperlooper_control.SooperLooperValidationError):
            self.client.set_pan(0, float("nan"))

    def test_pause_hit_is_supported_and_recorded_in_fake_osc(self):
        self.client.hit(0, "pause")
        self.assertTrue(self.server.wait_for_commands(1))
        self.assertIn((0, "hit", ("pause",)), self.server.commands)

    def test_missing_osc_service_reports_unavailable(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as unused_socket:
            unused_socket.bind(("127.0.0.1", 0))
            port = unused_socket.getsockname()[1]
        client = sooperlooper_control.SooperLooperClient(port=port, timeout=0.05)

        with self.assertRaisesRegex(sooperlooper_control.SooperLooperError, "did not answer OSC ping"):
            client.status()

    def test_incomplete_osc_status_reports_the_missing_loop_controls(self):
        server = FakeSooperLooper(drop_controls=True)
        self.addCleanup(server.close)
        client = sooperlooper_control.SooperLooperClient(
            port=server.port, timeout=0.05
        )

        with self.assertRaisesRegex(
            sooperlooper_control.SooperLooperError,
            "Timed out waiting for SooperLooper loop status",
        ):
            client.status()


class SooperLooperWebTests(unittest.TestCase):
    def setUp(self):
        self.server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.AudioWebHandler)
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.worker.join, 2)
        self.addCleanup(self.server.shutdown)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    def post(self, path, values, token="valid-token"):
        return Request(
            f"{self.base_url}{path}",
            data=urlencode({"csrf_token": token, **values}).encode(),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": "looper_pi_csrf=valid-token",
            },
        )

    def test_web_page_renders_four_independent_loop_controls(self):
        settings = {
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
        page = web.render_page(
            {"capture_devices": [], "playback_devices": [], "capture_sources": {}},
            settings,
            "token",
        )

        self.assertIn('id="sooperlooper-status"', page)
        self.assertIn('data-action="record"', page)
        self.assertIn('data-action="overdub"', page)
        self.assertIn('data-action="clear"', page)
        self.assertIn(">Annuler</button>", page)
        self.assertNotIn(">Effacer</button>", page)
        self.assertIn('data-control="volume"', page)
        self.assertIn('data-control="pan"', page)
        self.assertIn('id="sooperlooper-sync-source"', page)
        self.assertIn('data-loop-sync', page)
        self.assertIn('data-loop-quantize', page)
        self.assertIn('aria-label="À propos de Sync"', page)
        self.assertIn('aria-label="À propos de Playback Sync"', page)
        self.assertIn('aria-label="À propos de Round"', page)
        self.assertIn('aria-label="À propos de Relative Sync"', page)
        self.assertIn('data-loop-round', page)
        self.assertIn('data-loop-relative-sync', page)
        self.assertIn('data-action="select"', page)
        self.assertIn('data-action="select"', page)
        self.assertIn('name="looper-play-mode"', page)
        self.assertEqual(page.count('class="looper-track"'), 4)
        self.assertIn('src="/static/sooperlooper.js?v=15"', page)

    def test_action_routes_require_csrf_and_map_play_and_clear_to_supported_commands(self):
        status = {
            "loops": [
                {"index": index, "state": 0, "next_state": -1, "has_loop": True}
                for index in range(4)
            ]
        }
        def hit_side_effect(index, command):
            loop = status["loops"][index]
            if command == "mute_off":
                loop["state"] = 4
            if command == "undo_all":
                loop["has_loop"] = False
        with (
            mock.patch.object(web.SooperLooperClient, "status", return_value=status),
            mock.patch.object(web.SooperLooperClient, "hit") as hit,
        ):
            hit.side_effect = hit_side_effect
            with urlopen(self.post("/sooperlooper/2/play", {}), timeout=2) as response:
                self.assertEqual(json.load(response)["status"], "runtime_applied")
            with urlopen(self.post("/sooperlooper/0/clear", {}), timeout=2) as response:
                self.assertEqual(json.load(response)["status"], "runtime_applied")

            with self.assertRaises(HTTPError) as raised:
                urlopen(self.post("/sooperlooper/0/record", {}, token="wrong"), timeout=2)
            self.assertEqual(raised.exception.code, 400)

        self.assertEqual(
            hit.call_args_list,
            [mock.call(2, "mute_off"), mock.call(0, "undo_all")],
        )

    def test_action_route_preserves_pending_and_recovery_required_results(self):
        settings = {
            "sync_source": -1.0,
            "play_mode": "multi",
            "phrase_change": "immediate",
            "loop_sync": False,
            "loops": [
                {"sync": False, "playback_sync": False, "quantize": 0,
                 "round": False, "relative_sync": False}
                for _ in range(4)
            ],
        }
        import routes.sooperlooper_routes as sooperlooper_routes
        manager = web.LOOPER_MODE_MANAGER
        with (
            mock.patch.object(
                sooperlooper_routes,
                "load_sooperlooper_settings",
                return_value=settings,
            ),
            mock.patch.object(
                manager,
                "play",
                side_effect=[
                    {
                        "playing": 1,
                        "confirmed": False,
                        "observed": True,
                        "status": "pending",
                        "pending": True,
                    },
                    {
                        "playing": 1,
                        "confirmed": False,
                        "observed": False,
                        "status": "recovery_required",
                        "error": "OSC readback unavailable",
                    },
                ],
            ),
        ):
            with urlopen(self.post("/sooperlooper/1/play", {}), timeout=2) as response:
                pending = json.load(response)
                self.assertEqual(pending["status"], "pending")
                self.assertTrue(pending["pending"])
                self.assertFalse(pending["confirmed"])
            with urlopen(self.post("/sooperlooper/1/play", {}), timeout=2) as response:
                recovery = json.load(response)
                self.assertEqual(recovery["status"], "recovery_required")
                self.assertEqual(recovery["error"], "OSC readback unavailable")

    def test_action_route_maps_sooperlooper_unavailability_to_http_503(self):
        settings = {
            "sync_source": -1.0,
            "play_mode": "multi",
            "phrase_change": "immediate",
            "loop_sync": False,
            "loops": [
                {"sync": False, "playback_sync": False, "quantize": 0,
                 "round": False, "relative_sync": False}
                for _ in range(4)
            ],
        }
        import routes.sooperlooper_routes as sooperlooper_routes
        with (
            mock.patch.object(
                sooperlooper_routes,
                "load_sooperlooper_settings",
                return_value=settings,
            ),
            mock.patch.object(
                web.LOOPER_MODE_MANAGER,
                "play",
                side_effect=sooperlooper_control.SooperLooperError("OSC offline"),
            ),
        ):
            with self.assertRaises(HTTPError) as raised:
                urlopen(self.post("/sooperlooper/1/play", {}), timeout=2)
        self.assertEqual(raised.exception.code, 503)

    def test_loop_sync_route_maps_osc_unavailability_to_http_503(self):
        settings = sooperlooper_control.default_sooperlooper_settings()
        with (
            mock.patch.object(
                web.SooperLooperClient,
                "status",
                side_effect=sooperlooper_control.SooperLooperError("OSC offline"),
            ),
            mock.patch.object(web.LOOPER_MODE_MANAGER, "_load_settings", return_value=settings),
        ):
            with self.assertRaises(HTTPError) as raised:
                urlopen(
                    self.post("/sooperlooper/loop_sync", {"value": "1"}),
                    timeout=2,
                )

        self.assertEqual(raised.exception.code, 503)

    def test_play_mode_route_rejects_mode_change_during_overdub(self):
        settings = {
            "sync_source": -1.0,
            "play_mode": "multi",
            "phrase_change": "immediate",
            "loop_sync": True,
            "loop_sync_before": None,
            "loops": [
                {"sync": True, "playback_sync": False, "quantize": 0,
                 "round": False, "relative_sync": False}
                for _ in range(4)
            ],
        }
        status = {
            "loops": [
                {"index": index, "state": 5 if index == 0 else 0}
                for index in range(4)
            ]
        }
        import routes.sooperlooper_routes as sooperlooper_routes
        with (
            mock.patch.object(sooperlooper_routes, "load_sooperlooper_settings", return_value=settings),
            mock.patch.object(web.SooperLooperClient, "status", return_value=status),
        ):
            with self.assertRaises(HTTPError) as raised:
                urlopen(
                    self.post("/sooperlooper/play_mode", {"value": "single"}),
                    timeout=2,
                )
        self.assertEqual(raised.exception.code, 409)

    def test_settings_persistence_is_atomic_and_uses_restrictive_permissions(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            old_xdg = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = temporary_directory
            try:
                settings = sooperlooper_control.default_sooperlooper_settings()
                settings["play_mode"] = "single"
                settings["phrase_change"] = "loop_end"
                path = sooperlooper_control.save_sooperlooper_settings(settings)
                loaded = sooperlooper_control.load_sooperlooper_settings()
                self.assertEqual(loaded["play_mode"], "single")
                self.assertEqual(loaded["phrase_change"], "loop_end")
                if os.name != "nt":
                    self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            finally:
                if old_xdg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg

    def test_invalid_settings_json_is_preserved_and_safe_defaults_are_loaded(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            old_xdg = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = temporary_directory
            try:
                path = sooperlooper_control.sooperlooper_settings_path()
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("{invalid", encoding="utf-8")
                loaded = sooperlooper_control.load_sooperlooper_settings()
                self.assertEqual(loaded["play_mode"], "multi")
                self.assertEqual(path.read_text(encoding="utf-8"), "{invalid")
                self.assertTrue(sooperlooper_control.SOOPERLOOPER_SETTINGS_WARNING)
            finally:
                if old_xdg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg

    def test_single_select_selects_without_starting_a_loop(self):
        status = {
            "loops": [
                {"index": index, "has_loop": True, "state": 0, "next_state": -1}
                for index in range(4)
            ]
        }
        settings = {
            "sync_source": -1.0,
            "play_mode": "single",
            "phrase_change": "immediate",
            "loop_sync": True,
            "loop_sync_before": None,
            "loops": [
                {"sync": True, "playback_sync": False, "quantize": 0,
                 "round": False, "relative_sync": False}
                for _ in range(4)
            ],
        }
        import routes.sooperlooper_routes as sooperlooper_routes
        def hit_side_effect(index, command):
            loop = status["loops"][index]
            if command == "mute_on":
                loop["state"] = 10
            elif command == "mute_off":
                loop["state"] = 4
        with (
            mock.patch.object(sooperlooper_routes, "load_sooperlooper_settings", return_value=settings),
            mock.patch.object(web.SooperLooperClient, "status", return_value=status),
            mock.patch.object(web.SooperLooperClient, "hit") as hit,
            mock.patch.object(web.LOOPER_MODE_MANAGER, "_load_settings", return_value=settings),
        ):
            hit.side_effect = hit_side_effect
            with urlopen(
                self.post("/sooperlooper/2/select", {}),
                timeout=2,
            ) as response:
                self.assertEqual(json.load(response)["status"], "runtime_applied")
        hit.assert_not_called()

    def test_multi_select_does_not_mute_other_loops(self):
        status = {
            "loops": [
                {"index": index, "has_loop": True}
                for index in range(4)
            ]
        }
        settings = {
            "sync_source": -1.0,
            "play_mode": "multi",
            "phrase_change": "immediate",
            "loop_sync": True,
            "loop_sync_before": None,
            "loops": [
                {"sync": True, "playback_sync": False, "quantize": 0,
                 "round": False, "relative_sync": False}
                for _ in range(4)
            ],
        }
        import routes.sooperlooper_routes as sooperlooper_routes
        with (
            mock.patch.object(sooperlooper_routes, "load_sooperlooper_settings", return_value=settings),
            mock.patch.object(web.SooperLooperClient, "status", return_value=status),
            mock.patch.object(web.SooperLooperClient, "hit") as hit,
        ):
            with urlopen(
                self.post("/sooperlooper/2/select", {}),
                timeout=2,
            ) as response:
                self.assertEqual(json.load(response)["status"], "runtime_applied")
        hit.assert_not_called()

    def test_stop_action_routes_to_supported_pause_hit(self):
        status = {
            "loops": [
                {"index": index, "state": 4, "next_state": -1, "has_loop": True}
                for index in range(4)
            ]
        }
        def hit_side_effect(index, command):
            if command == "pause":
                status["loops"][index]["state"] = 14
        with (
            mock.patch.object(web.SooperLooperClient, "status", return_value=status),
            mock.patch.object(web.SooperLooperClient, "hit") as hit,
        ):
            hit.side_effect = hit_side_effect
            with urlopen(self.post("/sooperlooper/1/stop", {}), timeout=2) as response:
                json.load(response)
        hit.assert_called_with(1, "pause")

    def test_static_script_does_not_disable_all_loop_controls(self):
        script_path = ROOT / "web" / "static" / "sooperlooper.js"
        script = script_path.read_text(encoding="utf-8")
        self.assertIn("if (control) control.disabled = true;", script)
        self.assertNotIn(
            "loops.forEach(card =>",
            script,
        )
        self.assertIn("sync.disabled = false;", script)
        self.assertIn("relativeSync.disabled = false;", script)

    def test_loop_sync_route_preserves_and_restores_individual_sync_values(self):
        status = {
            "loops": [
                {"index": index, "sync": index != 1}
                for index in range(4)
            ]
        }
        settings = {
            "sync_source": -1.0,
            "play_mode": "multi",
            "phrase_change": "immediate",
            "loop_sync": False,
            "loop_sync_before": None,
            "loops": [
                {"sync": index != 1, "playback_sync": False, "quantize": 0,
                 "round": False, "relative_sync": False}
                for index in range(4)
            ],
        }
        import routes.sooperlooper_routes as sooperlooper_routes
        with (
            mock.patch.object(sooperlooper_routes, "load_sooperlooper_settings", return_value=settings),
            mock.patch.object(web.SooperLooperClient, "status", return_value=status),
            mock.patch.object(web.SooperLooperClient, "set_sync") as set_sync,
            mock.patch.object(sooperlooper_routes, "save_sooperlooper_settings"),
            mock.patch.object(web.LOOPER_MODE_MANAGER, "_load_settings", return_value=settings),
            mock.patch.object(web.LOOPER_MODE_MANAGER, "_save_settings"),
            mock.patch.object(web.LOOPER_MODE_MANAGER, "_update_settings_callback", None),
        ):
            def set_sync_side_effect(index, enabled):
                status["loops"][index]["sync"] = enabled
            set_sync.side_effect = set_sync_side_effect
            with urlopen(
                self.post("/sooperlooper/loop_sync", {"value": "1"}),
                timeout=2,
            ) as response:
                result = json.load(response)
                self.assertEqual(result["status"], "runtime_applied")
                self.assertTrue(result["confirmed"])
                self.assertTrue(result["loop_sync"])
            self.assertEqual(
                [call.args[1] for call in set_sync.call_args_list],
                [True, True, True, True],
            )
            with urlopen(
                self.post("/sooperlooper/loop_sync", {"value": "0"}),
                timeout=2,
            ) as response:
                result = json.load(response)
                self.assertEqual(result["status"], "runtime_applied")
                self.assertTrue(result["confirmed"])
                self.assertFalse(result["loop_sync"])

    def test_loop_end_pending_requires_real_cycle_boundary_and_replaces_only_same_target(self):
        import looper_mode_manager
        now = [0.0]
        status = {
            "loops": [
                {
                    "index": 0,
                    "has_loop": True,
                    "loop_position": 1.0,
                    "cycle_len": 2.5,
                    "state": 4,
                    "next_state": -1,
                },
                {
                    "index": 1,
                    "has_loop": True,
                    "loop_position": 0.0,
                    "cycle_len": 2.5,
                    "state": 0,
                    "next_state": -1,
                },
            ]
        }
        client = mock.Mock()
        client.status.return_value = status
        def hit(index, command):
            if command == "mute_on":
                status["loops"][0]["state"] = 10
            elif command == "mute_off":
                status["loops"][1]["state"] = 4
        client.hit.side_effect = hit
        manager = looper_mode_manager.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=lambda value: None,
            factory=lambda: client,
            clock=lambda: now[0],
        )
        manager.request_phrase_change(0, 1)
        manager.reconcile_pending_phrase()
        client.hit.assert_not_called()

        now[0] = 1.0
        status["loops"][0]["loop_position"] = 2.0
        manager.reconcile_pending_phrase()
        client.hit.assert_not_called()

        now[0] = 1.5
        status["loops"][0]["loop_position"] = 0.0
        self.assertEqual(
            manager.reconcile_pending_phrase()["reason"],
            "source_mute_sent",
        )
        self.assertEqual(
            manager.reconcile_pending_phrase()["reason"],
            "target_unmute_sent",
        )
        self.assertEqual(
            manager.reconcile_pending_phrase()["status"],
            "runtime_applied",
        )
        client.hit.assert_any_call(0, "mute_on")
        client.hit.assert_any_call(1, "mute_off")

    def test_quantize_rejects_fractional_and_out_of_range_values(self):
        for value in ("1.8", "4", "-1"):
            with self.subTest(value=value):
                with self.assertRaises(HTTPError) as raised:
                    urlopen(
                        self.post("/sooperlooper/0/quantize", {"value": value}),
                        timeout=2,
                    )
                self.assertEqual(raised.exception.code, 400)

    def test_volume_and_pan_routes_validate_and_forward_values(self):
        with (
            mock.patch.object(web.SooperLooperClient, "set_volume") as set_volume,
            mock.patch.object(web.SooperLooperClient, "set_pan") as set_pan,
        ):
            with urlopen(
                self.post("/sooperlooper/1/volume", {"value": "0.35"}),
                timeout=2,
            ) as response:
                self.assertEqual(response.status, 200)
            with urlopen(
                self.post("/sooperlooper/1/pan", {"value": "-0.25"}),
                timeout=2,
            ) as response:
                self.assertEqual(response.status, 200)
            with self.assertRaises(HTTPError) as raised:
                urlopen(
                    self.post("/sooperlooper/1/volume", {"value": "2"}),
                    timeout=2,
                )
            self.assertEqual(raised.exception.code, 400)

        set_volume.assert_called_once_with(1, 0.35)
        set_pan.assert_called_once_with(1, -0.25)

    def test_status_endpoint_reports_osc_unavailability(self):
        with mock.patch.object(
            web.SooperLooperClient,
            "status",
            side_effect=sooperlooper_control.SooperLooperError("OSC unavailable"),
        ):
            with self.assertRaises(HTTPError) as raised:
                urlopen(f"{self.base_url}/sooperlooper/status", timeout=2)

        self.assertEqual(raised.exception.code, 503)
        self.assertEqual(json.load(raised.exception)["error"], "OSC unavailable")

    def test_status_endpoint_includes_selected_loop(self):
        status = {
            "loop_count": 4,
            "version": "1.7.8",
            "loops": [],
        }
        with (
            mock.patch.object(web.SooperLooperClient, "status", return_value=status),
            mock.patch.object(web.LOOPER_MODE_MANAGER, "selected_loop", return_value=2),
        ):
            with urlopen(f"{self.base_url}/sooperlooper/status", timeout=2) as response:
                result = json.load(response)

        self.assertEqual(result["selected_loop"], 2)


class SooperLooperRunnerTests(unittest.TestCase):
    def test_runner_starts_four_stereo_loops_without_discrete_ports(self):
        command = run_sooperlooper.build_command("/usr/bin/sooperlooper")

        self.assertEqual(command[0], "/usr/bin/sooperlooper")
        self.assertIn("--loopcount=4", command)
        self.assertIn("--channels=2", command)
        self.assertIn("--discrete-io=no", command)
        self.assertIn("--osc-port=9951", command)
        self.assertIn("--jack-name=sooperlooper", command)

    def test_runner_requires_a_responding_four_loop_osc_server(self):
        status = {"loop_count": 4, "version": "1.7.8"}
        with mock.patch.object(
            run_sooperlooper.SooperLooperClient,
            "status",
            return_value=status,
        ), mock.patch.object(
            run_sooperlooper.SooperLooperClient,
            "set_global",
        ), mock.patch.object(
            run_sooperlooper.SooperLooperClient,
            "set_sync",
        ), mock.patch.object(
            run_sooperlooper.SooperLooperClient,
            "set_playback_sync",
        ), mock.patch.object(
            run_sooperlooper.SooperLooperClient,
            "set_quantize",
        ), mock.patch.object(
            run_sooperlooper.SooperLooperClient,
            "set_round",
        ), mock.patch.object(
            run_sooperlooper.SooperLooperClient,
            "set_relative_sync",
        ):
            run_sooperlooper.verify_osc_service()

        with mock.patch.object(
            run_sooperlooper.SooperLooperClient,
            "status",
            return_value={"loop_count": 3, "version": "1.7.8"},
        ):
            with self.assertRaisesRegex(RuntimeError, "expected four"):
                run_sooperlooper.verify_osc_service()

    def test_runner_waits_for_jack_before_starting_sooperlooper(self):
        events = []
        process = SimpleNamespace(wait=mock.Mock(return_value=0))

        with (
            mock.patch.object(
                run_sooperlooper.shutil,
                "which",
                side_effect=lambda executable: f"/usr/bin/{executable}",
            ),
            mock.patch.object(
                run_sooperlooper,
                "wait_for_jack_ports",
                side_effect=lambda: events.append("jack-ready"),
            ),
            mock.patch.object(
                run_sooperlooper.subprocess,
                "Popen",
                side_effect=lambda command: events.append("sooperlooper-started")
                or process,
            ),
            mock.patch.object(run_sooperlooper, "wait_for_ports"),
            mock.patch.object(run_sooperlooper, "connect_audio_ports"),
            mock.patch.object(run_sooperlooper, "verify_osc_service"),
        ):
            self.assertEqual(run_sooperlooper.main(), 0)

        self.assertEqual(events, ["jack-ready", "sooperlooper-started"])

    def test_runner_connects_common_stereo_ports_without_touching_transport(self):
        with mock.patch.object(
            run_sooperlooper.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=0, stderr="", stdout=""),
        ) as run:
            run_sooperlooper.connect_audio_ports()

        self.assertEqual(
            run.call_args_list,
            [
                mock.call(
                    ["jack_connect", "system:capture_1", "sooperlooper:common_in_1"],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=3,
                ),
                mock.call(
                    ["jack_connect", "sooperlooper:common_out_1", "system:playback_1"],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=3,
                ),
                mock.call(
                    ["jack_connect", "system:capture_2", "sooperlooper:common_in_2"],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=3,
                ),
                mock.call(
                    ["jack_connect", "sooperlooper:common_out_2", "system:playback_2"],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=3,
                ),
            ],
        )


if __name__ == "__main__":
    unittest.main()
