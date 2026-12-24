import json
import os
import signal
import socket
import sys
import tempfile
import threading
import time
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
from sooperlooper_control import SooperLooperError
import web
import routes.status_routes as status_routes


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
            if control in {"sync_source", "eighth_per_cycle"}:
                value = -1.0 if control == "sync_source" else 8.0
                response = sooperlooper_control.encode_osc_message(
                    response_path, "isf", (-2, control, value)
                )
                self.socket.sendto(response, sender)
            return
        if address == "/set":
            with self.condition:
                self.commands.append(("global", "set", arguments))
                self.condition.notify_all()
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
                "mute_quantized": 1.0,
                "overdub_quantized": 0.0,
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
        self.assertEqual(result["eighth_per_cycle"], 8)
        self.assertEqual(len(result["loops"]), 4)
        self.assertTrue(result["loop_sync"])
        self.assertTrue(result["loop_sync_requested"])
        self.assertTrue(result["loop_sync_effective"])
        self.assertTrue(result["loop_sync_confirmed"])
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
                "mute_quantized": True,
                "overdub_quantized": False,
            },
        )
        self.assertFalse(result["loops"][1]["has_loop"])

    def test_status_distinguishes_requested_loop_sync_from_effective_state(self):
        settings = sooperlooper_control.default_sooperlooper_settings()
        settings["loop_sync"] = False
        settings["loops"][0]["sync"] = False
        with mock.patch.object(
            sooperlooper_control,
            "load_sooperlooper_settings",
            return_value=settings,
        ):
            result = self.client.status()

        self.assertFalse(result["loop_sync_requested"])
        self.assertFalse(result["loop_sync_effective"])
        self.assertFalse(result["loop_sync_confirmed"])
        self.assertEqual(result["effective_sync_state"], [True, True, True, True])
        self.assertEqual(
            result["individual_sync_preferences"],
            [False, True, True, True],
        )

    def test_sync_safety_status_queries_only_transition_controls(self):
        result = self.client.sync_safety_status()

        self.assertEqual(result["loop_count"], 4)
        self.assertEqual(
            result["loops"],
            [
                {
                    "index": index,
                    "state": 4 if index == 0 else 0,
                    "next_state": -1,
                    "waiting": False,
                }
                for index in range(4)
            ],
        )
        gets = [
            command
            for command in self.server.commands
            if command[1] == "get"
        ]
        self.assertEqual(len(gets), 12)
        self.assertEqual(
            {command[2][0] for command in gets},
            {"state", "next_state", "waiting"},
        )

    def test_default_settings_match_the_confirmed_startup_preset(self):
        settings = sooperlooper_control.default_sooperlooper_settings()

        self.assertEqual(settings["play_mode"], "multi")
        self.assertTrue(settings["loop_sync"])
        self.assertEqual(
            settings["sync_source"],
            sooperlooper_control.GLOBAL_SYNC_SOURCE_JACK,
        )
        self.assertEqual(
            settings["loops"],
            [
                {
                    "sync": True,
                    "playback_sync": True,
                    "quantize": 1,
                    "round": False,
                    "relative_sync": False,
                    "mute_quantized": False,
                    "overdub_quantized": True,
                }
                for _ in range(4)
            ],
        )

    def test_commands_and_track_controls_use_the_verified_osc_paths(self):
        self.client.hit(2, "record")
        self.client.set_volume(1, 0.4)
        self.client.set_pan(3, -0.5)
        self.client.set_mute_quantized(0, True)
        self.client.set_overdub_quantized(1, False)
        self.client.set_eighth_per_cycle(8)

        self.assertTrue(self.server.wait_for_commands(7))
        commands = self.server.commands
        self.assertIn((2, "hit", ("record",)), commands)
        volume = next(command for command in commands if command[:2] == (1, "set"))
        self.assertEqual(volume[2][0], "wet")
        self.assertAlmostEqual(volume[2][1], 0.4)
        self.assertIn((3, "set", ("pan_1", 0.0)), commands)
        self.assertIn((3, "set", ("pan_2", 0.5)), commands)
        self.assertIn((0, "set", ("mute_quantized", 1.0)), commands)
        self.assertIn((1, "set", ("overdub_quantized", 0.0)), commands)
        self.assertIn(("global", "set", ("eighth_per_cycle", 8.0)), commands)

    def test_undo_all_is_not_an_allowed_web_command(self):
        with self.assertRaises(ValueError):
            self.client.hit(0, "undo_all")
        self.assertEqual(self.server.commands, [])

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

    def test_web_page_renders_four_contextual_tracks_and_one_global_sync_control(self):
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
        self.assertIn('data-button="primary"', page)
        self.assertIn('data-button="secondary"', page)
        self.assertNotIn('data-action=', page)
        self.assertNotIn('data-control="volume"', page)
        self.assertNotIn('data-control="pan"', page)
        self.assertNotIn('id="sooperlooper-sync-source"', page)
        self.assertNotIn('data-loop-sync', page)
        self.assertNotIn('data-loop-quantize', page)
        self.assertIn('id="loop-sync"', page)
        self.assertIn('id="loop-sync-status"', page)
        self.assertIn('class="track-led"', page)
        self.assertIn('class="track-position"', page)
        self.assertIn('class="track-signature"', page)
        self.assertIn('class="track-length"', page)
        self.assertNotIn('undo_all', page)
        self.assertNotIn('name="looper-play-mode"', page)
        self.assertEqual(page.count('class="looper-track"'), 4)
        self.assertEqual(page.count('data-button="primary"'), 4)
        self.assertEqual(page.count('data-button="secondary"'), 4)
        self.assertIn('src="/static/sooperlooper-ui.js?v=1"', page)
        self.assertIn('src="/static/sooperlooper.js?v=18"', page)

    def test_contextual_action_routes_require_csrf_and_use_one_native_command(self):
        status = {
            "loops": [
                {
                    "index": index,
                    "state": 0 if index == 2 else 4,
                    "next_state": -1,
                    "waiting": False,
                    "has_loop": True,
                    "loop_length": 4.0,
                }
                for index in range(4)
            ]
        }
        def hit_side_effect(index, command):
            loop = status["loops"][index]
            if command == "trigger":
                loop["state"] = 4
            elif command == "mute_on":
                loop["state"] = 10
        with (
            mock.patch.object(web.SooperLooperClient, "status", return_value=status),
            mock.patch.object(web.SooperLooperClient, "hit") as hit,
        ):
            hit.side_effect = hit_side_effect
            with urlopen(self.post("/sooperlooper/2/primary", {}), timeout=2) as response:
                self.assertEqual(json.load(response)["status"], "runtime_applied")
            with urlopen(self.post("/sooperlooper/0/secondary", {}), timeout=2) as response:
                self.assertEqual(json.load(response)["status"], "runtime_applied")

            with self.assertRaises(HTTPError) as raised:
                urlopen(self.post("/sooperlooper/0/primary", {}, token="wrong"), timeout=2)
            self.assertEqual(raised.exception.code, 400)
            with self.assertRaises(HTTPError) as raised:
                urlopen(self.post("/sooperlooper/0/clear", {}), timeout=2)
            self.assertEqual(raised.exception.code, 404)

        self.assertEqual(
            hit.call_args_list,
            [mock.call(2, "trigger"), mock.call(0, "mute_on")],
        )

    def test_single_route_skips_prerequisite_status_for_non_loop_end_actions(self):
        import routes.sooperlooper_routes as sooperlooper_routes

        settings = {
            "sync_source": -1.0,
            "play_mode": "single",
            "phrase_change": "immediate",
            "loop_sync": False,
            "loops": [],
        }
        methods = {
            "record": "record",
            "overdub": "overdub",
            "stop": "stop",
            "play": "play",
        }
        with (
            mock.patch.object(
                sooperlooper_routes,
                "load_sooperlooper_settings",
                return_value=settings,
            ),
            mock.patch.object(
                web.SooperLooperClient,
                "status",
            ) as status,
        ):
            for action, method_name in methods.items():
                with self.subTest(action=action):
                    with mock.patch.object(
                        web.LOOPER_MODE_MANAGER,
                        method_name,
                        return_value={
                            "status": "runtime_applied",
                            "confirmed": True,
                            "observed": True,
                        },
                    ) as manager_method:
                        with urlopen(
                            self.post(f"/sooperlooper/0/{action}", {}),
                            timeout=2,
                        ) as response:
                            self.assertEqual(response.status, 200)
                    manager_method.assert_called_once_with(0)
                    status.assert_not_called()

    def test_single_loop_end_play_keeps_prerequisite_status_read(self):
        import routes.sooperlooper_routes as sooperlooper_routes

        settings = {
            "sync_source": -1.0,
            "play_mode": "single",
            "phrase_change": "loop_end",
            "loop_sync": False,
            "loops": [],
        }
        status_value = {
            "loops": [
                {
                    "index": 0,
                    "state": 0,
                    "next_state": -1,
                    "waiting": False,
                    "has_loop": True,
                }
            ]
        }
        with (
            mock.patch.object(
                sooperlooper_routes,
                "load_sooperlooper_settings",
                return_value=settings,
            ),
            mock.patch.object(
                web.SooperLooperClient,
                "status",
                return_value=status_value,
            ) as status,
            mock.patch.object(
                web.LOOPER_MODE_MANAGER,
                "play",
                return_value={
                    "status": "runtime_applied",
                    "confirmed": True,
                    "observed": True,
                },
            ) as play,
        ):
            with urlopen(
                self.post("/sooperlooper/0/play", {}),
                timeout=2,
            ) as response:
                self.assertEqual(response.status, 200)

        status.assert_called_once_with()
        play.assert_called_once_with(0)

    def test_single_loop_end_play_during_recording_is_not_routed_as_phrase_change(self):
        import routes.sooperlooper_routes as sooperlooper_routes

        settings = {
            "sync_source": -1.0,
            "play_mode": "single",
            "phrase_change": "loop_end",
            "loop_sync": False,
            "loops": [],
        }
        status_value = {
            "loops": [
                {
                    "index": 0,
                    "state": 4,
                    "next_state": -1,
                    "waiting": False,
                    "has_loop": True,
                },
                {
                    "index": 1,
                    "state": 1,
                    "next_state": -1,
                    "waiting": True,
                    "has_loop": False,
                },
                {
                    "index": 2,
                    "state": 0,
                    "next_state": -1,
                    "waiting": False,
                    "has_loop": False,
                },
                {
                    "index": 3,
                    "state": 0,
                    "next_state": -1,
                    "waiting": False,
                    "has_loop": False,
                },
            ]
        }
        with (
            mock.patch.object(
                sooperlooper_routes,
                "load_sooperlooper_settings",
                return_value=settings,
            ),
            mock.patch.object(
                web.SooperLooperClient,
                "status",
                return_value=status_value,
            ),
            mock.patch.object(
                web.LOOPER_MODE_MANAGER,
                "play",
                return_value={
                    "status": "pending",
                    "confirmed": False,
                    "observed": True,
                    "pending": True,
                },
            ) as play,
            mock.patch.object(
                web.LOOPER_MODE_MANAGER,
                "request_phrase_change",
            ) as phrase_change,
        ):
            with urlopen(
                self.post("/sooperlooper/1/play", {}),
                timeout=2,
            ) as response:
                result = json.load(response)

        self.assertEqual(response.status, 202)
        self.assertEqual(result["status"], "pending")
        play.assert_called_once_with(1)
        phrase_change.assert_not_called()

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
                self.assertEqual(response.status, 202)
                self.assertEqual(pending["status"], "pending")
                self.assertTrue(pending["pending"])
                self.assertFalse(pending["confirmed"])
            with self.assertRaises(HTTPError) as raised:
                urlopen(self.post("/sooperlooper/1/play", {}), timeout=2)
            self.assertEqual(raised.exception.code, 503)
            recovery = json.load(raised.exception)
            self.assertEqual(recovery["status"], "recovery_required")
            self.assertEqual(recovery["error"], "OSC readback unavailable")

    def test_loop_sync_unconfirmed_runtime_returns_conflict_response(self):
        with mock.patch.object(
            web.LOOPER_MODE_MANAGER,
            "set_loop_sync",
            return_value={
                "status": "failed",
                "confirmed": False,
                "persisted": False,
                "error": "Sync readback did not match.",
            },
        ):
            with self.assertRaises(HTTPError) as raised:
                urlopen(
                    self.post("/sooperlooper/loop_sync", {"value": "1"}),
                    timeout=2,
                )
        self.assertEqual(raised.exception.code, 409)
        result = json.load(raised.exception)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "Sync readback did not match.")

    def test_cycle_policy_route_applies_custom_value_and_rejects_invalid(self):
        with mock.patch.object(
            web.LOOPER_MODE_MANAGER,
            "set_cycle_policy",
            return_value={
                "status": "runtime_applied",
                "confirmed": True,
                "persisted": True,
                "cycle_mode": "custom",
                "eighth_per_cycle": 10,
            },
        ) as set_cycle:
            with urlopen(
                self.post(
                    "/sooperlooper/cycle_policy",
                    {"cycle_mode": "custom", "eighth_per_cycle": "10"},
                ),
                timeout=2,
            ) as response:
                result = json.load(response)
                self.assertEqual(result["status"], "runtime_applied")

            with self.assertRaises(HTTPError) as raised:
                urlopen(
                    self.post(
                        "/sooperlooper/cycle_policy",
                        {"cycle_mode": "custom", "eighth_per_cycle": "2049"},
                    ),
                    timeout=2,
                )
            self.assertEqual(raised.exception.code, 400)

        set_cycle.assert_called_once_with("custom", 10)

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
                settings["cycle_mode"] = "custom"
                settings["eighth_per_cycle"] = 10
                settings["sync_recovery_required"] = True
                settings["sync_recovery_error"] = (
                    "loop 2 sync was not restored"
                )
                settings["loops"][0]["mute_quantized"] = True
                settings["loops"][0]["overdub_quantized"] = True
                path = sooperlooper_control.save_sooperlooper_settings(settings)
                loaded = sooperlooper_control.load_sooperlooper_settings()
                self.assertEqual(loaded["play_mode"], "single")
                self.assertEqual(loaded["phrase_change"], "loop_end")
                self.assertEqual(loaded["cycle_mode"], "custom")
                self.assertEqual(loaded["eighth_per_cycle"], 10)
                self.assertTrue(loaded["sync_recovery_required"])
                self.assertEqual(
                    loaded["sync_recovery_error"],
                    "loop 2 sync was not restored",
                )
                self.assertTrue(loaded["loops"][0]["mute_quantized"])
                self.assertTrue(loaded["loops"][0]["overdub_quantized"])
                if os.name != "nt":
                    self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            finally:
                if old_xdg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg

    def test_concurrent_settings_transactions_preserve_independent_updates(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            old_xdg = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = temporary_directory
            try:
                sooperlooper_control.save_sooperlooper_settings(
                    sooperlooper_control.default_sooperlooper_settings()
                )
                barrier = threading.Barrier(5)
                failures = []

                def update_loop(index):
                    try:
                        barrier.wait(timeout=2)
                        for _ in range(10):
                            def mutate(settings):
                                settings["loops"][index]["sync"] = False
                                settings["loops"][index]["quantize"] = index
                                return settings

                            sooperlooper_control.update_sooperlooper_settings(mutate)
                    except Exception as exc:
                        failures.append(exc)

                threads = [
                    threading.Thread(target=update_loop, args=(index,))
                    for index in range(4)
                ]
                for thread in threads:
                    thread.start()
                barrier.wait(timeout=2)
                for thread in threads:
                    thread.join(timeout=5)

                self.assertTrue(all(not thread.is_alive() for thread in threads))
                self.assertEqual(failures, [])
                loaded = sooperlooper_control.load_sooperlooper_settings()
            finally:
                if old_xdg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg

        self.assertEqual(
            [loop["sync"] for loop in loaded["loops"]],
            [False, False, False, False],
        )
        self.assertEqual(
            [loop["quantize"] for loop in loaded["loops"]],
            [0, 1, 2, 3],
        )

    def test_settings_transaction_skips_unchanged_file_replacement(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            old_xdg = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = temporary_directory
            try:
                with mock.patch.object(
                    sooperlooper_control,
                    "save_sooperlooper_settings",
                    wraps=sooperlooper_control.save_sooperlooper_settings,
                ) as save:
                    sooperlooper_control.update_sooperlooper_settings(
                        lambda settings: settings
                    )
                    save.assert_not_called()
                    sooperlooper_control.update_sooperlooper_settings(
                        lambda settings: {**settings, "play_mode": "single"}
                    )
                    save.assert_called_once()
            finally:
                if old_xdg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg

    def test_settings_transactions_serialize_read_modify_write_updates(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            old_xdg = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = temporary_directory
            try:
                sooperlooper_control.save_sooperlooper_settings(
                    sooperlooper_control.default_sooperlooper_settings()
                )
                first_mutator_entered = threading.Event()
                release_first_mutator = threading.Event()
                second_mutator_entered = threading.Event()
                failures = []

                def update_play_mode():
                    try:
                        def mutate(settings):
                            first_mutator_entered.set()
                            if not release_first_mutator.wait(timeout=2):
                                raise TimeoutError("First settings update was not released.")
                            settings["play_mode"] = "single"
                            return settings

                        sooperlooper_control.update_sooperlooper_settings(mutate)
                    except Exception as exc:
                        failures.append(exc)

                def update_phrase_change():
                    try:
                        def mutate(settings):
                            second_mutator_entered.set()
                            settings["phrase_change"] = "loop_end"
                            return settings

                        sooperlooper_control.update_sooperlooper_settings(mutate)
                    except Exception as exc:
                        failures.append(exc)

                first = threading.Thread(target=update_play_mode)
                second = threading.Thread(target=update_phrase_change)
                first.start()
                self.assertTrue(first_mutator_entered.wait(timeout=2))
                second.start()
                try:
                    self.assertFalse(second_mutator_entered.wait(timeout=0.05))
                finally:
                    release_first_mutator.set()
                first.join(timeout=3)
                second.join(timeout=3)

                self.assertFalse(first.is_alive())
                self.assertFalse(second.is_alive())
                self.assertTrue(second_mutator_entered.is_set())
                self.assertEqual(failures, [])
                settings = sooperlooper_control.load_sooperlooper_settings()
            finally:
                release_first_mutator.set()
                if old_xdg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg

        self.assertEqual(settings["play_mode"], "single")
        self.assertEqual(settings["phrase_change"], "loop_end")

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

    def test_static_script_uses_backend_actions_and_global_profile_readback(self):
        script_path = ROOT / "web" / "static" / "sooperlooper.js"
        script = script_path.read_text(encoding="utf-8")
        self.assertIn('data-button="primary"', script)
        self.assertIn('data-button="secondary"', script)
        self.assertIn("loop.buttons || {}", script)
        self.assertIn("profile.effective", script)
        self.assertIn("syncToggle.checked = Boolean(effectiveSyncProfile)", script)
        self.assertIn("syncToggle.indeterminate", script)
        self.assertIn("profile.persisted", script)
        self.assertIn("profile.last_error", script)
        self.assertIn("profile.last_requested", script)
        self.assertIn("error.syncProfile", script)
        self.assertIn("inFlightTracks", script)
        self.assertIn("SooperLooperUI.bindPressActions", script)
        self.assertIn("SooperLooperUI.historyAction", script)
        self.assertIn("CLEAR n’est pas exposé", script)
        self.assertNotIn("undo_all", script)
        self.assertIn(
            'id="loop-sync-status"',
            (ROOT / "web" / "web.py").read_text(encoding="utf-8"),
        )

    def test_loop_sync_route_returns_pending_without_claiming_effective_profile(self):
        with mock.patch.object(
            web.LOOPER_MODE_MANAGER,
            "set_loop_sync",
            return_value={
                "status": "pending",
                "pending": True,
                "confirmed": False,
                "persisted": False,
                "requested": True,
                "error": "Tracks must be stopped.",
            },
        ):
            with urlopen(
                self.post("/sooperlooper/loop_sync", {"value": "1"}),
                timeout=2,
            ) as response:
                result = json.load(response)
                self.assertEqual(response.status, 202)
                self.assertEqual(result["status"], "pending")
                self.assertFalse(result["confirmed"])
                self.assertTrue(result["pending"])

    def test_status_endpoint_exposes_profile_without_reconciling_it(self):
        last_result = {
            "status": "pending",
            "pending": True,
            "confirmed": False,
            "persisted": False,
            "requested": True,
            "error": "Tracks must be stopped.",
        }
        profile = {
            "requested": True,
            "effective": False,
            "confirmed": True,
            "pending": True,
            "persisted": False,
            "last_error": None,
            "last_result": last_result,
        }
        status = {
            "loop_count": 4,
            "version": "1.7.8",
            "sync_source": -1.0,
            "eighth_per_cycle": 8,
            "loops": [],
        }
        with (
            mock.patch.object(web.SooperLooperClient, "status", return_value=status),
            mock.patch.object(
                web,
                "request_transport",
                return_value={"meter": "4/4"},
            ),
            mock.patch.object(
                web.LOOPER_MODE_MANAGER,
                "reconcile_cycle_policy",
                return_value={"status": "idle", "observed": True},
            ),
            mock.patch.object(
                web.LOOPER_MODE_MANAGER,
                "reconcile_pending_sync_profile",
            ) as reconcile,
            mock.patch.object(
                web.LOOPER_MODE_MANAGER,
                "sync_profile_status",
                return_value=profile,
            ),
        ):
            with urlopen(
                f"{self.base_url}/sooperlooper/status",
                timeout=2,
            ) as response:
                result = json.load(response)

        reconcile.assert_not_called()
        self.assertEqual(result["sync_profile"], profile)
        self.assertEqual(result["sync_profile_result"], last_result)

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

    def test_mute_and_overdub_quantized_routes_forward_boolean_values(self):
        with mock.patch.object(
            web.LOOPER_MODE_MANAGER,
            "set_sync_control",
            return_value={
                "status": "runtime_applied",
                "confirmed": True,
                "persisted": True,
            },
        ) as set_control:
            for control in ("mute_quantized", "overdub_quantized"):
                with urlopen(
                    self.post(
                        f"/sooperlooper/0/{control}",
                        {"value": "1"},
                    ),
                    timeout=2,
                ) as response:
                    self.assertEqual(response.status, 200)

        self.assertEqual(
            set_control.call_args_list,
            [
                mock.call(0, "mute_quantized", True),
                mock.call(0, "overdub_quantized", True),
            ],
        )

    def test_volume_and_pan_routes_validate_and_forward_values(self):
        with (
            mock.patch.object(web.SooperLooperClient, "set_volume") as set_volume,
            mock.patch.object(web.SooperLooperClient, "set_pan") as set_pan,
            mock.patch.object(
                web,
                "confirm_sooperlooper_status",
                return_value=True,
            ),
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
        profile = {
            "requested": True,
            "effective": None,
            "confirmed": False,
            "pending": True,
            "persisted": False,
            "last_error": "OSC unavailable",
            "last_result": {"status": "recovery_required"},
        }
        with mock.patch.object(
            web.SooperLooperClient,
            "status",
            side_effect=sooperlooper_control.SooperLooperError("OSC unavailable"),
        ), mock.patch.object(
            web.LOOPER_MODE_MANAGER,
            "sync_profile_status",
            return_value=profile,
        ):
            with self.assertRaises(HTTPError) as raised:
                urlopen(f"{self.base_url}/sooperlooper/status", timeout=2)

        self.assertEqual(raised.exception.code, 503)
        result = json.load(raised.exception)
        self.assertEqual(result["error"], "OSC unavailable")
        self.assertEqual(result["sync_profile"], profile)
        self.assertEqual(
            result["sync_profile_result"],
            profile["last_result"],
        )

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
            with urlopen(
                f"{self.base_url}/sooperlooper/status",
                timeout=2,
            ) as response:
                result = json.load(response)

        self.assertEqual(result["selected_loop"], 2)

    def test_status_endpoint_adds_observed_musical_timing(self):
        import routes.status_routes as status_routes
        status = {
            "loop_count": 4,
            "version": "1.7.8",
            "sync_source": -1.0,
            "loops": [
                {
                    "index": 0,
                    "state": 4,
                    "next_state": -1,
                    "waiting": False,
                    "has_loop": True,
                    "loop_length": 2.5,
                    "loop_position": 0.0,
                    "cycle_len": 2.5,
                    "sync": True,
                    "playback_sync": True,
                    "quantize": 1,
                    "round": False,
                    "relative_sync": False,
                }
            ],
        }
        transport = {
            "state": "rolling",
            "running": True,
            "tempo": 120.0,
            "meter": "4/4",
            "beats_per_bar": 4.0,
            "beat_type": 4.0,
            "ticks_per_beat": 1920.0,
            "bar": 1,
            "beat": 1,
            "tick": 0,
            "frame": 0,
        }
        status_routes.LOOP_TIMING_TRACKER.reset()
        with (
            mock.patch.object(
                web.SooperLooperClient,
                "status",
                return_value=status,
            ),
            mock.patch.object(
                web,
                "request_transport",
                return_value=transport,
            ),
            mock.patch.object(
                status_routes.LOOP_TIMING_TRACKER,
                "_clock",
                side_effect=[0.0, 1.0],
            ),
        ):
            status_routes.update_loop_timing(
                status,
                transport,
                web.LOOPER_MODE_MANAGER,
            )
            with urlopen(
                f"{self.base_url}/sooperlooper/status",
                timeout=2,
            ) as response:
                initial = json.load(response)
            status_routes.update_loop_timing(
                status,
                transport,
                web.LOOPER_MODE_MANAGER,
            )
            with urlopen(
                f"{self.base_url}/sooperlooper/status",
                timeout=2,
            ) as response:
                result = json.load(response)

        self.assertEqual(result["transport"], transport)
        self.assertEqual(
            initial["loops"][0]["timing"]["fallback_reason"],
            "phase_initializing",
        )
        self.assertEqual(result["loops"][0]["timing"]["mode"], "musical")
        self.assertEqual(result["loops"][0]["timing"]["duration_bars"], 1)
        self.assertEqual(
            result["loops"][0]["timing"]["duration_remainder_beats"],
            1,
        )

    def test_status_endpoint_reports_playing_muted_audible_and_pending_tracks(self):
        status = {
            "loop_count": 4,
            "version": "1.7.8",
            "loops": [
                {
                    "index": 0,
                    "state": 4,
                    "next_state": -1,
                    "waiting": False,
                },
                {
                    "index": 1,
                    "state": 10,
                    "next_state": 4,
                    "waiting": True,
                },
                {
                    "index": 2,
                    "state": 10,
                    "next_state": -1,
                    "waiting": False,
                },
                {
                    "index": 3,
                    "state": -1,
                    "next_state": -1,
                    "waiting": False,
                },
            ],
        }
        with mock.patch.object(web.SooperLooperClient, "status", return_value=status):
            with urlopen(f"{self.base_url}/sooperlooper/status", timeout=2) as response:
                result = json.load(response)

        self.assertEqual(result["playing_loop_indices"], [0, 1, 2])
        self.assertEqual(result["muted_loop_indices"], [2])
        self.assertEqual(result["audible_loop_indices"], [0, 1, 3])
        self.assertEqual(result["pending_loop_indices"], [1])
        self.assertEqual(result["audibility_unknown_loop_indices"], [3])
        self.assertEqual(
            result["recording_play_transition"],
            {"pending": [], "last": None},
        )
        self.assertEqual(
            [
                (loop["playing"], loop["muted"], loop["audible"], loop["pending"])
                for loop in result["loops"]
            ],
            [
                (True, False, True, False),
                (True, False, True, True),
                (True, True, False, False),
                (False, False, True, False),
            ],
        )
        self.assertFalse(result["loops"][3]["audibility_known"])


class SyncProfileWorkerTests(unittest.TestCase):
    def test_worker_does_not_make_osc_requests_when_no_profile_is_pending(self):
        factory = mock.Mock()
        manager = web.LooperModeManager(
            load_settings=sooperlooper_control.default_sooperlooper_settings,
            save_settings=mock.Mock(),
            factory=factory,
        )
        worker = web.SyncProfileWorker(manager, interval=0.01, max_backoff=0.02)

        worker.start()
        time.sleep(0.04)
        worker.stop()

        self.assertFalse(worker.is_alive)
        factory.assert_not_called()

    def test_worker_retries_unavailable_engine_and_applies_once_without_browser(self):
        class PendingProfileManager:
            def __init__(self):
                self.pending = True
                self.attempts = 0
                self.applied = 0
                self.applied_event = threading.Event()

            def has_pending_sync_profile(self):
                return self.pending

            def reconcile_pending_sync_profile(self):
                self.attempts += 1
                if self.attempts == 1:
                    return {
                        "status": "recovery_required",
                        "pending": True,
                        "error": "SooperLooper unavailable.",
                    }
                self.pending = False
                self.applied += 1
                self.applied_event.set()
                return {
                    "status": "runtime_applied",
                    "pending": False,
                    "confirmed": True,
                }

        manager = PendingProfileManager()
        worker = web.SyncProfileWorker(manager, interval=0.01, max_backoff=0.02)
        with mock.patch("builtins.print"):
            worker.start()
            self.assertTrue(manager.applied_event.wait(1))
            worker.stop()

        self.assertFalse(worker.is_alive)
        self.assertEqual(manager.attempts, 2)
        self.assertEqual(manager.applied, 1)

    def test_worker_stop_interrupts_idle_wait(self):
        manager = mock.Mock()
        manager.has_pending_sync_profile.return_value = False
        worker = web.SyncProfileWorker(manager, interval=30.0, max_backoff=30.0)

        worker.start()
        worker.stop()

        self.assertFalse(worker.is_alive)
        manager.reconcile_pending_sync_profile.assert_not_called()

    def test_worker_concurrent_start_and_repeated_stop_are_atomic(self):
        manager = mock.Mock()
        manager.has_pending_sync_profile.return_value = False
        worker = web.SyncProfileWorker(manager, interval=30.0, max_backoff=30.0)
        barrier = threading.Barrier(3)
        errors = []

        def start_worker():
            try:
                barrier.wait()
                worker.start()
            except Exception as exc:
                errors.append(exc)

        starters = [threading.Thread(target=start_worker) for _ in range(2)]
        for starter in starters:
            starter.start()
        barrier.wait()
        for starter in starters:
            starter.join(timeout=1)

        self.assertEqual(errors, [])
        self.assertTrue(worker.is_alive)
        self.assertTrue(worker.stop(timeout=1))
        self.assertTrue(worker.stop(timeout=1))
        self.assertFalse(worker.is_alive)

    def test_sigterm_handler_stops_idle_worker_without_orphan_thread(self):
        self.addCleanup(web.WEB_SHUTDOWN_EVENT.clear)
        manager = mock.Mock()
        manager.has_pending_sync_profile.return_value = False
        worker = web.SyncProfileWorker(manager, interval=30.0, max_backoff=30.0)
        worker.start()
        requested = threading.Event()
        phrase_stop = threading.Event()
        maintenance_stop = threading.Event()
        web.WEB_SHUTDOWN_EVENT.clear()
        previous = signal.signal(
            signal.SIGTERM,
            lambda signum, frame: web.request_web_shutdown(
                requested,
                phrase_stop,
                maintenance_stop,
                worker,
            ),
        )
        try:
            signal.raise_signal(signal.SIGTERM)
        finally:
            signal.signal(signal.SIGTERM, previous)

        self.assertTrue(requested.is_set())
        self.assertTrue(phrase_stop.is_set())
        self.assertTrue(maintenance_stop.is_set())
        self.assertTrue(web.WEB_SHUTDOWN_EVENT.is_set())
        self.assertTrue(worker.stop(timeout=1))
        self.assertFalse(worker.is_alive)

    def test_sigterm_during_reconciliation_allows_active_transaction_to_finish(self):
        self.addCleanup(web.WEB_SHUTDOWN_EVENT.clear)
        entered = threading.Event()
        release = threading.Event()

        class InFlightManager:
            def has_pending_sync_profile(self):
                return True

            def reconcile_pending_sync_profile(self):
                entered.set()
                release.wait(2)
                return {"status": "runtime_applied", "pending": False}

        worker = web.SyncProfileWorker(
            InFlightManager(),
            interval=0.01,
            max_backoff=0.02,
        )
        worker.start()
        self.assertTrue(entered.wait(1))
        requested = threading.Event()
        phrase_stop = threading.Event()
        maintenance_stop = threading.Event()
        web.WEB_SHUTDOWN_EVENT.clear()
        previous = signal.signal(
            signal.SIGTERM,
            lambda signum, frame: web.request_web_shutdown(
                requested,
                phrase_stop,
                maintenance_stop,
                worker,
            ),
        )
        try:
            signal.raise_signal(signal.SIGTERM)
        finally:
            signal.signal(signal.SIGTERM, previous)

        self.assertFalse(worker.stop(timeout=0.01))
        self.assertTrue(worker.is_alive)
        release.set()
        self.assertTrue(worker.stop(timeout=1))
        self.assertFalse(worker.is_alive)

    def test_worker_stops_and_logs_after_unexpected_programming_error(self):
        manager = mock.Mock()
        manager.has_pending_sync_profile.return_value = True
        manager.reconcile_pending_sync_profile.side_effect = AssertionError(
            "unexpected programming error"
        )
        worker = web.SyncProfileWorker(manager, interval=0.01, max_backoff=0.02)

        with mock.patch("builtins.print") as print_mock:
            worker.start()
            deadline = time.monotonic() + 1
            while worker.is_alive and time.monotonic() < deadline:
                time.sleep(0.01)

        self.assertFalse(worker.is_alive)
        self.assertEqual(manager.reconcile_pending_sync_profile.call_count, 1)
        self.assertTrue(print_mock.called)

    def test_worker_retries_a_safe_unexpected_status_check_once(self):
        class RecoveringManager:
            def __init__(self):
                self.status_checks = 0
                self.applied = threading.Event()

            def has_pending_sync_profile(self):
                self.status_checks += 1
                if self.status_checks == 1:
                    raise AssertionError("transient status check bug")
                return True

            def reconcile_pending_sync_profile(self):
                self.applied.set()
                return {"status": "runtime_applied", "pending": False}

        manager = RecoveringManager()
        worker = web.SyncProfileWorker(manager, interval=0.01, max_backoff=0.02)
        with mock.patch("builtins.print"):
            worker.start()
            self.assertTrue(manager.applied.wait(1))
            self.assertTrue(worker.stop(timeout=1))

        self.assertGreaterEqual(manager.status_checks, 2)
        self.assertFalse(worker.is_alive)


class StatusRouteSideEffectTests(unittest.TestCase):
    def test_get_status_only_reads_status_and_cached_policy_and_timing(self):
        handler = mock.Mock()
        status = {
            "loop_count": 4,
            "sync_source": -1.0,
            "eighth_per_cycle": 8,
            "loops": [
                {
                    "index": index,
                    "state": 0,
                    "next_state": -1,
                    "waiting": False,
                    "has_loop": False,
                    "sync": True,
                    "playback_sync": True,
                    "loop_position": 0.0,
                    "loop_length": 0.0,
                    "cycle_len": 0.0,
                }
                for index in range(4)
            ],
        }
        client = mock.Mock()
        client.status.return_value = status
        manager = mock.Mock()
        manager.operation_lock.return_value = mock.MagicMock()
        manager.cycle_policy_status.return_value = {
            "status": "pending",
            "observed": False,
            "pending": True,
        }
        manager.sync_profile_status.return_value = {
            "requested": True,
            "effective": False,
            "pending": True,
            "persisted": False,
            "last_result": None,
        }
        manager.undo_uncertain_loops.return_value = set()
        manager.recording_play_status.return_value = {"pending": [], "last": None}

        with mock.patch.object(
            status_routes.LOOP_TIMING_TRACKER,
            "analyze",
        ) as analyze:
            handled = status_routes.handle_status_get(
                handler,
                "/sooperlooper/status",
                mock.Mock(),
                lambda: client,
                mock.Mock(return_value={"meter": "4/4"}),
                looper_manager=manager,
            )

        self.assertTrue(handled)
        manager.reconcile_cycle_policy.assert_not_called()
        manager.reconcile_pending_sync_profile.assert_not_called()
        analyze.assert_not_called()
        client.status.assert_called_once_with()
        payload = handler.send_json.call_args.args[1]
        self.assertEqual(
            payload["cycle_policy"],
            {"status": "pending", "observed": False, "pending": True},
        )

class SooperLooperRunnerTests(unittest.TestCase):
    @staticmethod
    def confirmed_status():
        return {
            "loop_count": 4,
            "version": "1.7.8",
            "sync_source": -1.0,
            "eighth_per_cycle": 6,
            "play_mode": "multi",
            "loop_sync_requested": True,
            "loop_sync_confirmed": True,
            "loops": [
                {
                    "sync": True,
                    "playback_sync": True,
                    "quantize": 1,
                    "round": False,
                    "relative_sync": False,
                    "mute_quantized": False,
                    "overdub_quantized": True,
                    "volume": 1.0,
                    "pan": 0.0,
                }
                for _ in range(4)
            ],
        }

    @staticmethod
    def saved_settings():
        settings = sooperlooper_control.default_sooperlooper_settings()
        settings["play_mode"] = "single"
        settings["loop_sync"] = False
        settings["sync_source"] = 0.0
        settings["loops"][0]["sync"] = False
        settings["loops"][0]["playback_sync"] = False
        settings["loops"][0]["quantize"] = 0
        settings["loops"][0]["mute_quantized"] = True
        settings["cycle_mode"] = "custom"
        settings["eighth_per_cycle"] = 12
        return settings

    def test_runner_starts_four_stereo_loops_without_discrete_ports(self):
        command = run_sooperlooper.build_command("/usr/bin/sooperlooper")

        self.assertEqual(command[0], "/usr/bin/sooperlooper")
        self.assertIn("--loopcount=4", command)
        self.assertIn("--channels=2", command)
        self.assertIn("--discrete-io=no", command)
        self.assertIn("--osc-port=9951", command)
        self.assertIn("--jack-name=sooperlooper", command)

    def test_runner_uses_active_jack_signature_for_cycle_length(self):
        with mock.patch.object(
            run_sooperlooper,
            "request_transport",
            return_value={"meter": "6/8"},
        ) as request:
            self.assertEqual(run_sooperlooper._startup_cycle_length(0.1), 6)
        request.assert_called_once_with("status")

    def test_runner_holds_shared_lock_while_applying_startup_profile(self):
        lock = mock.MagicMock()
        locked_verify = mock.Mock()
        with mock.patch.object(
            run_sooperlooper,
            "sooperlooper_mutation_lock",
            return_value=lock,
        ) as lock_factory, mock.patch.object(
            run_sooperlooper,
            "_verify_osc_service_locked",
            locked_verify,
        ):
            run_sooperlooper.verify_osc_service()

        lock_factory.assert_called_once_with()
        locked_verify.assert_called_once_with()
        lock.__enter__.assert_called_once_with()
        lock.__exit__.assert_called_once()

    def test_runner_applies_and_confirms_startup_defaults_on_each_initialization(self):
        client = mock.Mock()
        good_status = self.confirmed_status()
        client.status.side_effect = [
            {"loop_count": 4, "version": "1.7.8"},
            good_status,
            good_status,
            {"loop_count": 4, "version": "1.7.8"},
            good_status,
            good_status,
        ]
        settings = self.saved_settings()

        def persist(mutator):
            return mutator(settings)

        with mock.patch.object(
            run_sooperlooper,
            "SooperLooperClient",
            return_value=client,
        ), mock.patch.object(
            run_sooperlooper,
            "load_sooperlooper_settings",
            return_value=settings,
        ), mock.patch.object(
            run_sooperlooper,
            "update_sooperlooper_settings",
            side_effect=persist,
        ) as update, mock.patch.object(
            run_sooperlooper,
            "_startup_cycle_length",
            return_value=6,
        ):
            run_sooperlooper.verify_osc_service()
            run_sooperlooper.verify_osc_service()

        self.assertEqual(client.status.call_count, 6)
        client.set_global.assert_has_calls(
            [
                mock.call("sync_source", -1.0),
                mock.call("sync_source", -1.0),
            ]
        )
        self.assertEqual(client.set_eighth_per_cycle.call_args_list, [mock.call(6)] * 2)
        for method, value in (
            (client.set_sync, True),
            (client.set_playback_sync, True),
            (client.set_quantize, 1),
            (client.set_round, False),
            (client.set_relative_sync, False),
            (client.set_mute_quantized, False),
            (client.set_overdub_quantized, True),
        ):
            self.assertEqual(
                method.call_args_list,
                [mock.call(index, value) for index in range(4)] * 2,
            )
        self.assertEqual(
            client.set_volume.call_args_list,
            [mock.call(index, 1.0) for index in range(4)] * 2,
        )
        self.assertEqual(
            client.set_pan.call_args_list,
            [mock.call(index, 0.0) for index in range(4)] * 2,
        )
        self.assertEqual(update.call_count, 2)
        self.assertEqual(settings["play_mode"], "multi")
        self.assertTrue(settings["loop_sync"])
        self.assertEqual(settings["sync_source"], -1.0)
        self.assertTrue(all(loop["sync"] for loop in settings["loops"]))
        self.assertTrue(all(loop["playback_sync"] for loop in settings["loops"]))
        self.assertTrue(all(loop["quantize"] == 1 for loop in settings["loops"]))
        self.assertTrue(all(not loop["round"] for loop in settings["loops"]))
        self.assertTrue(all(not loop["relative_sync"] for loop in settings["loops"]))
        self.assertFalse(settings["loops"][0]["mute_quantized"])
        self.assertTrue(settings["loops"][0]["overdub_quantized"])
        self.assertEqual(settings["cycle_mode"], "measure")
        self.assertEqual(settings["eighth_per_cycle"], 6)
        client.hit.assert_not_called()
        client.undo_all.assert_not_called()

    def test_runner_does_not_persist_defaults_without_engine_readback(self):
        client = mock.Mock()
        invalid_status = self.confirmed_status()
        invalid_status["loops"][2]["playback_sync"] = False
        settings = self.saved_settings()
        client.status.side_effect = [
            {"loop_count": 4, "version": "1.7.8"},
            invalid_status,
        ]

        with mock.patch.object(
            run_sooperlooper,
            "SooperLooperClient",
            return_value=client,
        ), mock.patch.object(
            run_sooperlooper,
            "load_sooperlooper_settings",
            return_value=settings,
        ), mock.patch.object(
            run_sooperlooper,
            "update_sooperlooper_settings",
        ) as update, mock.patch.object(
            run_sooperlooper,
            "_startup_cycle_length",
            return_value=6,
        ):
            with self.assertRaisesRegex(RuntimeError, "loop 3 playback_sync"):
                run_sooperlooper.verify_osc_service()

        update.assert_not_called()
        client.hit.assert_not_called()
        client.undo_all.assert_not_called()

    def test_runner_stops_on_osc_write_error_without_persisting_defaults(self):
        client = mock.Mock()
        client.status.return_value = {"loop_count": 4, "version": "1.7.8"}
        client.set_quantize.side_effect = OSError("OSC send failed")

        with mock.patch.object(
            run_sooperlooper,
            "SooperLooperClient",
            return_value=client,
        ), mock.patch.object(
            run_sooperlooper,
            "load_sooperlooper_settings",
            return_value=self.saved_settings(),
        ), mock.patch.object(
            run_sooperlooper,
            "update_sooperlooper_settings",
        ) as update, mock.patch.object(
            run_sooperlooper,
            "_startup_cycle_length",
            return_value=6,
        ):
            with self.assertRaisesRegex(OSError, "OSC send failed"):
                run_sooperlooper.verify_osc_service()

        update.assert_not_called()
        client.hit.assert_not_called()
        client.undo_all.assert_not_called()

    def test_runner_rejects_an_osc_server_with_the_wrong_loop_count(self):
        client = mock.Mock()
        client.status.return_value = {"loop_count": 3, "version": "1.7.8"}
        with mock.patch.object(
            run_sooperlooper,
            "SooperLooperClient",
            return_value=client,
        ), mock.patch.object(
            run_sooperlooper,
            "_startup_cycle_length",
            return_value=6,
        ):
            with self.assertRaisesRegex(RuntimeError, "expected four"):
                run_sooperlooper.verify_osc_service()
        client.set_sync.assert_not_called()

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
            mock.patch.object(
                run_sooperlooper,
                "wait_for_ports",
                side_effect=lambda _process: events.append("sooperlooper-ready"),
            ),
            mock.patch.object(
                run_sooperlooper,
                "connect_audio_ports",
                side_effect=lambda: events.append("audio-routed"),
            ),
            mock.patch.object(
                run_sooperlooper,
                "verify_osc_service",
                side_effect=lambda: events.append("startup-preset-confirmed"),
            ),
        ):
            self.assertEqual(run_sooperlooper.main(), 0)

        self.assertEqual(
            events,
            [
                "jack-ready",
                "sooperlooper-started",
                "sooperlooper-ready",
                "audio-routed",
                "startup-preset-confirmed",
            ],
        )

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
