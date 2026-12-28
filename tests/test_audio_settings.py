import ctypes
import json
import subprocess
import sys
import threading
import tempfile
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

import audio_settings
import run_audio
import web


class AudioSettingsTests(unittest.TestCase):
    CAPTURE_SOURCE_CONTENTS = """numid=5,iface=MIXER,name='PCM Capture Source'
  ; type=ENUMERATED,access=rw------,values=1,items=4
  ; Item #0 'Microphone'
  ; Item #1 'Line'
  ; Item #2 'Instrument'
  ; Item #3 'Inst & Mic'
  : values=0
"""
    MONITOR_VOLUME_CONTENTS = """numid=4,iface=MIXER,name='Monitor Playback Volume'
  ; type=INTEGER,access=rw------,values=1,min=0,max=256,step=0
  : values=255
"""

    def start_web_server(self, handler=web.AudioWebHandler):
        server = web.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def secure_post(self, base_url, path, fields, token="valid-token"):
        return Request(
            f"{base_url}{path}",
            data=urlencode(fields).encode(),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": f"looper_pi_csrf={token}",
            },
        )

    def test_parse_capture_source_controls_extracts_enum_items_and_current_value(self):
        controls = audio_settings.parse_capture_source_controls(
            self.CAPTURE_SOURCE_CONTENTS
        )

        self.assertEqual(controls[0]["numid"], 5)
        self.assertEqual(controls[0]["control"], "PCM Capture Source")
        self.assertEqual(
            [item["label"] for item in controls[0]["items"]],
            ["Microphone", "Line", "Instrument", "Inst & Mic"],
        )
        self.assertEqual(controls[0]["current"], 0)

    def test_set_capture_source_uses_the_discovered_enum_item_index(self):
        results = [
            subprocess.CompletedProcess(
                ["amixer"], 0, stdout=self.CAPTURE_SOURCE_CONTENTS, stderr=""
            ),
            subprocess.CompletedProcess(["amixer"], 0, stdout="", stderr=""),
        ]

        with mock.patch.object(
            audio_settings.subprocess, "run", side_effect=results
        ) as run:
            audio_settings.set_capture_source(
                "PODStudioUX1", "PCM Capture Source", "Instrument"
            )

        self.assertEqual(
            run.call_args_list[1].args[0],
            ["amixer", "-c", "PODStudioUX1", "cset", "numid=5", "2"],
        )

    def test_get_capture_source_reads_the_current_enum_item(self):
        with mock.patch.object(
            audio_settings.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                ["amixer"], 0, stdout=self.CAPTURE_SOURCE_CONTENTS, stderr=""
            ),
        ) as run:
            source = audio_settings.get_capture_source(
                "PODStudioUX1", "PCM Capture Source"
            )

        self.assertEqual(source, "Microphone")
        self.assertEqual(
            run.call_args.args[0],
            ["amixer", "-c", "PODStudioUX1", "contents"],
        )

    def test_parse_monitor_playback_volume_extracts_scalar_level_and_range(self):
        control = audio_settings.parse_monitor_playback_volume(
            self.MONITOR_VOLUME_CONTENTS
        )

        self.assertEqual(
            control,
            {"numid": 4, "value": 255, "min": 0, "max": 256},
        )

    def test_parse_monitor_playback_volume_returns_none_when_control_is_absent(self):
        self.assertIsNone(
            audio_settings.parse_monitor_playback_volume(self.CAPTURE_SOURCE_CONTENTS)
        )

    def test_set_monitor_playback_volume_uses_alsa_control_number(self):
        with mock.patch.object(
            audio_settings.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["amixer"], 0, stdout="", stderr=""),
        ) as run:
            audio_settings.set_monitor_playback_volume("PODStudioUX1", 4, 0)

        self.assertEqual(
            run.call_args.args[0],
            ["amixer", "-c", "PODStudioUX1", "cset", "numid=4", "0"],
        )

    def test_saved_settings_without_source_selector_remain_valid(self):
        settings = valid_settings()
        settings.pop("input_source_control")
        settings.pop("input_source")

        validated = audio_settings.validate_saved_settings(settings)

        self.assertEqual(validated["input_source_control"], "")
        self.assertEqual(validated["input_source"], "")

    def test_audio_service_applies_capture_source_before_starting_jack(self):
        settings = valid_settings()
        settings["input_source_control"] = "PCM Capture Source"
        settings["input_source"] = "Instrument"
        calls = []
        process = mock.Mock()
        process.wait.return_value = 0

        with (
            mock.patch.object(run_audio, "load_settings", return_value=settings),
            mock.patch.object(run_audio.shutil, "which", return_value="/usr/bin/jackd"),
            mock.patch.object(
                run_audio,
                "set_capture_source",
                side_effect=lambda *args: calls.append(("source", args)),
            ),
            mock.patch.object(
                run_audio,
                "configure_hardware_monitor",
                side_effect=lambda settings: calls.append(("hardware_monitor", settings)),
            ),
            mock.patch.object(
                run_audio.subprocess,
                "Popen",
                side_effect=lambda command: calls.append(("jack", command)) or process,
            ),
            mock.patch.object(
                run_audio,
                "configure_software_monitor",
                side_effect=lambda *args: calls.append(("monitor", args)),
            ),
        ):
            self.assertEqual(run_audio.main(), 0)

        self.assertEqual(calls[0], ("source", ("USB", "PCM Capture Source", "Instrument")))
        self.assertEqual(calls[1], ("hardware_monitor", settings))
        self.assertEqual(calls[2][0], "jack")
        self.assertEqual(
            calls[3],
            ("monitor", (process, False, 2, 2)),
        )

    def test_audio_service_retries_timed_out_jack_port_query(self):
        process = mock.Mock()
        process.poll.return_value = None
        ports = "\n".join(sorted(audio_settings.REQUIRED_JACK_STEREO_PORTS))
        results = [
            subprocess.TimeoutExpired(cmd=["jack_lsp"], timeout=2),
            subprocess.CompletedProcess(["jack_lsp"], 0, stdout=ports, stderr=""),
        ]
        with (
            mock.patch.object(run_audio.subprocess, "run", side_effect=results) as run,
            mock.patch.object(run_audio.time, "sleep"),
        ):
            available = run_audio.wait_for_jack_ports(process)

        self.assertEqual(available, audio_settings.REQUIRED_JACK_STEREO_PORTS)
        self.assertEqual(run.call_count, 2)

    def test_disabled_hardware_monitor_saves_level_then_mutes_card(self):
        settings = valid_settings()
        settings["hardware_monitor_volumes"] = {}
        with (
            mock.patch.object(
                run_audio,
                "get_monitor_playback_volume",
                return_value={"numid": 4, "value": 255, "min": 0, "max": 256},
            ),
            mock.patch.object(run_audio, "set_monitor_playback_volume") as set_volume,
            mock.patch.object(run_audio, "save_settings") as save,
        ):
            run_audio.configure_hardware_monitor(settings)

        self.assertEqual(settings["hardware_monitor_volumes"], {"USB": 255})
        set_volume.assert_called_once_with("USB", 4, 0)
        save.assert_called_once_with(settings)

    def test_hardware_monitor_control_is_optional_for_other_cards(self):
        settings = valid_settings()
        with (
            mock.patch.object(run_audio, "get_monitor_playback_volume", return_value=None),
            mock.patch.object(run_audio, "set_monitor_playback_volume") as set_volume,
            mock.patch.object(run_audio, "save_settings") as save,
        ):
            run_audio.configure_hardware_monitor(settings)

        set_volume.assert_not_called()
        save.assert_not_called()

    def test_enabled_software_monitor_keeps_hardware_monitor_muted(self):
        settings = valid_settings()
        settings["software_monitor"] = True
        settings["hardware_monitor_volumes"] = {"USB": 255}
        with (
            mock.patch.object(
                run_audio,
                "get_monitor_playback_volume",
                return_value={"numid": 4, "value": 0, "min": 0, "max": 256},
            ),
            mock.patch.object(run_audio, "set_monitor_playback_volume") as set_volume,
            mock.patch.object(run_audio, "save_settings") as save,
        ):
            run_audio.configure_hardware_monitor(settings)

        self.assertEqual(settings["hardware_monitor_volumes"], {"USB": 255})
        set_volume.assert_not_called()
        save.assert_not_called()

    def test_software_monitor_enabled_connects_stereo_capture_ports(self):
        process = mock.Mock()
        commands = []
        with (
            mock.patch.object(
                run_audio,
                "wait_for_jack_ports",
                return_value=audio_settings.REQUIRED_JACK_STEREO_PORTS,
            ),
            mock.patch.object(
                run_audio.subprocess,
                "run",
                side_effect=lambda command, **_kwargs: (
                    commands.append(command)
                    or subprocess.CompletedProcess(command, 0, stdout="", stderr="")
                ),
            ),
        ):
            run_audio.configure_software_monitor(process, True, 2, 2)

        self.assertEqual(
            commands,
            [
                ["jack_connect", "system:capture_1", "system:playback_1"],
                ["jack_connect", "system:capture_2", "system:playback_2"],
            ],
        )

    def test_software_monitor_disabled_disconnects_only_capture_playback_routes(self):
        process = mock.Mock()
        commands = []
        connections = (
            "system:capture_1\n"
            "   system:playback_1\n"
            "system:capture_2\n"
            "   system:playback_2\n"
            "other:source\n"
            "   system:playback_1\n"
        )

        def fake_run(command, **_kwargs):
            commands.append(command)
            if command == ["jack_lsp", "-c"]:
                return subprocess.CompletedProcess(command, 0, stdout=connections, stderr="")
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        with (
            mock.patch.object(
                run_audio,
                "wait_for_jack_ports",
                return_value=audio_settings.REQUIRED_JACK_STEREO_PORTS,
            ),
            mock.patch.object(run_audio.subprocess, "run", side_effect=fake_run),
        ):
            run_audio.configure_software_monitor(process, False, 2, 2)

        self.assertEqual(
            commands,
            [
                ["jack_lsp", "-c"],
                ["jack_disconnect", "system:capture_1", "system:playback_1"],
                ["jack_disconnect", "system:capture_2", "system:playback_2"],
            ],
        )

    def test_software_monitor_disabled_leaves_unrelated_connections_alone(self):
        process = mock.Mock()
        commands = []
        graph = "system:capture_1\nsystem:capture_2\nother:source\n   other:sink\n"
        with (
            mock.patch.object(
                run_audio,
                "wait_for_jack_ports",
                return_value=audio_settings.REQUIRED_JACK_STEREO_PORTS,
            ),
            mock.patch.object(
                run_audio.subprocess,
                "run",
                side_effect=lambda command, **_kwargs: (
                    commands.append(command)
                    or subprocess.CompletedProcess(command, 0, stdout=graph, stderr="")
                ),
            ),
        ):
            run_audio.configure_software_monitor(process, False, 2, 2)

        self.assertEqual(commands, [["jack_lsp", "-c"]])

    def test_software_monitor_endpoint_applies_stereo_and_preserves_other_settings(self):
        base_url = self.start_web_server()
        foreign_route = ("other:source", "system:playback_1")
        state = {foreign_route}
        settings = valid_settings()
        stored_settings = dict(settings)
        commands = []
        ports = "\n".join(sorted(web.REQUIRED_JACK_STEREO_PORTS))

        def run_jack_command(arguments, timeout=5.0):
            commands.append(arguments)
            if arguments == ["jack_lsp"]:
                return subprocess.CompletedProcess(arguments, 0, stdout=ports, stderr="")
            command, source, destination = arguments
            route = (source, destination)
            if command == "jack_connect":
                state.add(route)
            else:
                state.discard(route)
            return subprocess.CompletedProcess(arguments, 0, stdout="", stderr="")

        def load_settings():
            return dict(stored_settings), None

        def save(settings_to_save):
            desired_routes = (
                set(web.DIRECT_MONITOR_ROUTES)
                if settings_to_save["software_monitor"]
                else set()
            )
            self.assertEqual(state - {foreign_route}, desired_routes)
            stored_settings.clear()
            stored_settings.update(settings_to_save)
            return Path("/tmp/audio.json")

        with (
            mock.patch.object(web, "run_command", side_effect=run_jack_command),
            mock.patch.object(web, "jack_connections", side_effect=lambda: set(state)),
            mock.patch.object(web, "current_settings", side_effect=load_settings),
            mock.patch.object(web, "verify_candidate_devices"),
            mock.patch.object(web, "audio_service_is_active", return_value=True),
            mock.patch.object(web, "require_transport_stopped"),
            mock.patch.object(web, "save_settings", side_effect=save) as save_settings,
            mock.patch.object(web, "restart_audio_service") as restart,
        ):
            with urlopen(
                self.secure_post(
                    base_url, "/software-monitor", {"csrf_token": "valid-token", "enabled": "true"}
                ),
                timeout=2,
            ) as response:
                self.assertEqual(json.load(response), {"enabled": True})

            expected_settings = dict(settings)
            expected_settings["software_monitor"] = True
            self.assertEqual(stored_settings, expected_settings)
            self.assertEqual(
                state,
                {
                    foreign_route,
                    ("system:capture_1", "system:playback_1"),
                    ("system:capture_2", "system:playback_2"),
                },
            )

            with urlopen(
                self.secure_post(
                    base_url, "/software-monitor", {"csrf_token": "valid-token", "enabled": "false"}
                ),
                timeout=2,
            ) as response:
                self.assertEqual(json.load(response), {"enabled": False})

        expected_settings["software_monitor"] = False
        self.assertEqual(stored_settings, expected_settings)
        self.assertEqual(state, {foreign_route})
        self.assertEqual(save_settings.call_count, 2)
        restart.assert_not_called()
        self.assertFalse(any(command[0] == "systemctl" for command in commands))

    def test_software_monitor_endpoint_rolls_back_first_or_second_connect_failure(self):
        base_url = self.start_web_server()
        ports = "\n".join(sorted(web.REQUIRED_JACK_STEREO_PORTS))
        for command_to_fail, failed_route, enabled in (
            ("jack_connect", ("system:capture_1", "system:playback_1"), True),
            ("jack_connect", ("system:capture_2", "system:playback_2"), True),
            ("jack_disconnect", ("system:capture_1", "system:playback_1"), False),
            ("jack_disconnect", ("system:capture_2", "system:playback_2"), False),
        ):
            with self.subTest(command=command_to_fail, failed_route=failed_route):
                settings = valid_settings()
                settings["software_monitor"] = not enabled
                initial_state = (
                    set(web.DIRECT_MONITOR_ROUTES)
                    if command_to_fail == "jack_disconnect"
                    else set()
                )
                state = set(initial_state)
                fail_once = [True]

                def run_jack_command(arguments, timeout=5.0):
                    if arguments == ["jack_lsp"]:
                        return subprocess.CompletedProcess(arguments, 0, stdout=ports, stderr="")
                    command, source, destination = arguments
                    route = (source, destination)
                    if (
                        command == command_to_fail
                        and route == failed_route
                        and fail_once[0]
                    ):
                        fail_once[0] = False
                        raise web.WebConfigurationError("simulated route failure")
                    if command == "jack_connect":
                        state.add(route)
                    else:
                        state.discard(route)
                    return subprocess.CompletedProcess(arguments, 0, stdout="", stderr="")

                with (
                    mock.patch.object(web, "run_command", side_effect=run_jack_command),
                    mock.patch.object(web, "jack_connections", side_effect=lambda: set(state)),
                    mock.patch.object(web, "current_settings", return_value=(settings, None)),
                    mock.patch.object(web, "verify_candidate_devices"),
                    mock.patch.object(web, "audio_service_is_active", return_value=True),
                    mock.patch.object(web, "require_transport_stopped"),
                    mock.patch.object(web, "save_settings") as save,
                    mock.patch.object(web, "restart_audio_service") as restart,
                ):
                    with self.assertRaises(HTTPError) as raised:
                        urlopen(
                            self.secure_post(
                                base_url,
                                "/software-monitor",
                                {
                                    "csrf_token": "valid-token",
                                    "enabled": str(enabled).lower(),
                                },
                            ),
                            timeout=2,
                        )
                    self.assertEqual(raised.exception.code, 503)
                    self.assertIn(
                        "simulated route failure",
                        json.loads(raised.exception.read())["error"],
                    )

                self.assertEqual(state, initial_state)
                self.assertEqual(settings["software_monitor"], not enabled)
                save.assert_not_called()
                restart.assert_not_called()

    def test_software_monitor_endpoint_rolls_back_when_graph_verification_fails(self):
        base_url = self.start_web_server()
        state = set()
        graph_reads = [0]
        ports = "\n".join(sorted(web.REQUIRED_JACK_STEREO_PORTS))
        settings = valid_settings()

        def read_graph():
            graph_reads[0] += 1
            if graph_reads[0] == 2:
                return {("system:capture_1", "system:playback_1")}
            return set(state)

        def run_jack_command(arguments, timeout=5.0):
            if arguments == ["jack_lsp"]:
                return subprocess.CompletedProcess(arguments, 0, stdout=ports, stderr="")
            command, source, destination = arguments
            route = (source, destination)
            if command == "jack_connect":
                state.add(route)
            else:
                state.discard(route)
            return subprocess.CompletedProcess(arguments, 0, stdout="", stderr="")

        with (
            mock.patch.object(web, "run_command", side_effect=run_jack_command),
            mock.patch.object(web, "jack_connections", side_effect=read_graph),
            mock.patch.object(web, "current_settings", return_value=(settings, None)),
            mock.patch.object(web, "verify_candidate_devices"),
            mock.patch.object(web, "audio_service_is_active", return_value=True),
            mock.patch.object(web, "require_transport_stopped"),
            mock.patch.object(web, "save_settings") as save,
            mock.patch.object(web, "restart_audio_service") as restart,
        ):
            with self.assertRaises(HTTPError) as raised:
                urlopen(
                    self.secure_post(
                        base_url,
                        "/software-monitor",
                        {"csrf_token": "valid-token", "enabled": "true"},
                    ),
                    timeout=2,
                )

        self.assertEqual(raised.exception.code, 503)
        self.assertIn(
            "graphe JACK ne correspond pas",
            json.loads(raised.exception.read())["error"],
        )
        self.assertEqual(state, set())
        save.assert_not_called()
        restart.assert_not_called()

    def test_software_monitor_endpoint_reports_failed_rollback_explicitly(self):
        base_url = self.start_web_server()
        state = set()
        ports = "\n".join(sorted(web.REQUIRED_JACK_STEREO_PORTS))
        settings = valid_settings()
        second_connect_failed = [False]

        def run_jack_command(arguments, timeout=5.0):
            if arguments == ["jack_lsp"]:
                return subprocess.CompletedProcess(arguments, 0, stdout=ports, stderr="")
            command, source, destination = arguments
            route = (source, destination)
            if command == "jack_connect" and destination == "system:playback_2":
                second_connect_failed[0] = True
                raise web.WebConfigurationError("second connection failed")
            if (
                command == "jack_disconnect"
                and destination == "system:playback_1"
                and second_connect_failed[0]
            ):
                raise web.WebConfigurationError("rollback disconnect failed")
            if command == "jack_connect":
                state.add(route)
            else:
                state.discard(route)
            return subprocess.CompletedProcess(arguments, 0, stdout="", stderr="")

        with (
            mock.patch.object(web, "run_command", side_effect=run_jack_command),
            mock.patch.object(web, "jack_connections", side_effect=lambda: set(state)),
            mock.patch.object(web, "current_settings", return_value=(settings, None)),
            mock.patch.object(web, "verify_candidate_devices"),
            mock.patch.object(web, "audio_service_is_active", return_value=True),
            mock.patch.object(web, "require_transport_stopped"),
            mock.patch.object(web, "save_settings") as save,
        ):
            with self.assertRaises(HTTPError) as raised:
                urlopen(
                    self.secure_post(
                        base_url,
                        "/software-monitor",
                        {"csrf_token": "valid-token", "enabled": "true"},
                    ),
                    timeout=2,
                )

        error = json.loads(raised.exception.read())["error"]
        self.assertEqual(raised.exception.code, 503)
        self.assertIn("Échec du rollback", error)
        self.assertIn("rollback disconnect failed", error)
        self.assertEqual(state, {("system:capture_1", "system:playback_1")})
        save.assert_not_called()

    def test_software_monitor_endpoint_rolls_back_if_settings_cannot_be_saved(self):
        base_url = self.start_web_server()
        state = set()
        ports = "\n".join(sorted(web.REQUIRED_JACK_STEREO_PORTS))
        settings = valid_settings()
        commands = []

        def run_jack_command(arguments, timeout=5.0):
            commands.append(arguments)
            if arguments == ["jack_lsp"]:
                return subprocess.CompletedProcess(arguments, 0, stdout=ports, stderr="")
            command, source, destination = arguments
            route = (source, destination)
            if command == "jack_connect":
                state.add(route)
            else:
                state.discard(route)
            return subprocess.CompletedProcess(arguments, 0, stdout="", stderr="")

        with (
            mock.patch.object(web, "run_command", side_effect=run_jack_command),
            mock.patch.object(web, "jack_connections", side_effect=lambda: set(state)),
            mock.patch.object(web, "current_settings", return_value=(settings, None)),
            mock.patch.object(web, "verify_candidate_devices"),
            mock.patch.object(web, "audio_service_is_active", return_value=True),
            mock.patch.object(web, "require_transport_stopped"),
            mock.patch.object(
                web, "save_settings", side_effect=audio_settings.AudioSettingsError("disk full")
            ),
            mock.patch.object(web, "restart_audio_service") as restart,
        ):
            with self.assertRaises(HTTPError) as raised:
                urlopen(
                    self.secure_post(
                        base_url,
                        "/software-monitor",
                        {"csrf_token": "valid-token", "enabled": "true"},
                    ),
                    timeout=2,
                )

        error = json.loads(raised.exception.read())["error"]
        self.assertEqual(raised.exception.code, 503)
        self.assertIn("disk full", error)
        self.assertIn("états matériels précédents ont été restaurés", error)
        self.assertEqual(state, set())
        self.assertFalse(settings["software_monitor"])
        self.assertFalse(any(command[0] == "systemctl" for command in commands))
        restart.assert_not_called()

    def test_software_monitor_endpoint_requires_csrf_and_strict_boolean(self):
        base_url = self.start_web_server()
        settings = valid_settings()
        with (
            mock.patch.object(web, "run_command") as run_command,
            mock.patch.object(web, "jack_connections") as jack_connections,
            mock.patch.object(web, "current_settings", return_value=(settings, None)),
            mock.patch.object(web, "verify_candidate_devices"),
            mock.patch.object(web, "audio_service_is_active", return_value=False),
            mock.patch.object(web, "require_transport_stopped"),
            mock.patch.object(web, "save_settings") as save,
        ):
            for fields, token in (
                ({"csrf_token": "wrong-token", "enabled": "true"}, "valid-token"),
                ({"csrf_token": "valid-token", "enabled": "yes"}, "valid-token"),
                ({"csrf_token": "valid-token"}, "valid-token"),
            ):
                with self.subTest(fields=fields, token=token):
                    with self.assertRaises(HTTPError) as raised:
                        urlopen(
                            self.secure_post(
                                base_url,
                                "/software-monitor",
                                fields,
                                token=token,
                            ),
                            timeout=2,
                        )
                    self.assertEqual(raised.exception.code, 400)

        run_command.assert_not_called()
        jack_connections.assert_not_called()
        save.assert_not_called()

    def test_software_monitor_endpoint_waits_for_apply_audio_lock(self):
        monitor_request_received = threading.Event()

        class TrackingHandler(web.AudioWebHandler):
            def do_POST(self):
                if self.path == "/software-monitor":
                    monitor_request_received.set()
                super().do_POST()

        base_url = self.start_web_server(TrackingHandler)
        settings = valid_settings()
        devices = {
            "capture_devices": [
                {"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB", "label": "USB"}
            ],
            "playback_devices": [
                {"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB", "label": "USB"}
            ],
            "capture_sources": {},
        }
        ports = "\n".join(sorted(web.REQUIRED_JACK_STEREO_PORTS))
        state = set()
        commands = []
        apply_save_entered = threading.Event()
        release_apply_save = threading.Event()
        graph_read = threading.Event()
        apply_save_count = [0]
        apply_result = {}
        monitor_result = {}

        def run_jack_command(arguments, timeout=5.0):
            commands.append(arguments)
            if arguments == ["jack_lsp"]:
                return subprocess.CompletedProcess(arguments, 0, stdout=ports, stderr="")
            command, source, destination = arguments
            route = (source, destination)
            if command == "jack_connect":
                state.add(route)
            else:
                state.discard(route)
            return subprocess.CompletedProcess(arguments, 0, stdout="", stderr="")

        def save(settings_to_save):
            apply_save_count[0] += 1
            if apply_save_count[0] == 1:
                apply_save_entered.set()
                if not release_apply_save.wait(2):
                    raise AssertionError("timed out waiting to release /apply")
            return Path("/tmp/audio.json")

        def read_graph():
            graph_read.set()
            return set(state)

        apply_request = self.secure_post(
            base_url,
            "/apply",
            {
                "csrf_token": "valid-token",
                "audio_card": "USB",
                "sample_rate": "48000",
                "buffer_size": "256",
                "periods": "3",
                "input_source": "",
            },
        )
        monitor_request = self.secure_post(
            base_url,
            "/software-monitor",
            {"csrf_token": "valid-token", "enabled": "true"},
        )

        def post_request(request, result):
            try:
                with urlopen(request, timeout=3) as response:
                    result["status"] = response.status
                    result["body"] = response.read()
            except Exception as exc:
                result["error"] = exc

        with (
            mock.patch.object(web, "discover_audio", return_value=devices),
            mock.patch.object(web, "current_settings", return_value=(settings, None)),
            mock.patch.object(web, "verify_candidate_devices"),
            mock.patch.object(web, "audio_service_is_active", return_value=True),
            mock.patch.object(web, "require_transport_stopped"),
            mock.patch.object(web, "verify_runtime_configuration"),
            mock.patch.object(
                web,
                "cached_sample_rates",
                return_value={
                    "capture_rates": [48000],
                    "playback_rates": [48000],
                    "rates": [48000],
                },
            ),
            mock.patch.object(web, "save_settings", side_effect=save),
            mock.patch.object(web, "stop_audio_service"),
            mock.patch.object(web, "apply_capture_source"),
            mock.patch.object(web, "restart_audio_service") as restart,
            mock.patch.object(web, "run_command", side_effect=run_jack_command),
            mock.patch.object(web, "jack_connections", side_effect=read_graph),
        ):
            apply_thread = threading.Thread(
                target=post_request, args=(apply_request, apply_result)
            )
            apply_thread.start()
            self.assertTrue(apply_save_entered.wait(2))

            monitor_thread = threading.Thread(
                target=post_request, args=(monitor_request, monitor_result)
            )
            monitor_thread.start()
            self.assertTrue(monitor_request_received.wait(2))
            self.assertFalse(graph_read.wait(0.05))
            self.assertEqual(commands, [])

            release_apply_save.set()
            apply_thread.join(3)
            monitor_thread.join(3)

        self.assertFalse(apply_thread.is_alive())
        self.assertFalse(monitor_thread.is_alive())
        self.assertNotIn("error", apply_result)
        self.assertNotIn("error", monitor_result)
        self.assertEqual(monitor_result["status"], 200)
        self.assertEqual(json.loads(monitor_result["body"]), {"enabled": True})
        self.assertEqual(
            state,
            {
                ("system:capture_1", "system:playback_1"),
                ("system:capture_2", "system:playback_2"),
            },
        )
        restart.assert_called_once_with()

    def test_software_monitor_checkbox_posts_immediately_and_reports_status(self):
        page = web.render_page(
            {"capture_devices": [], "playback_devices": [], "capture_sources": {}},
            valid_settings(),
            "csrf-token",
        )

        self.assertIn('id="software-monitor"', page)
        self.assertIn('id="software-monitor-status" aria-live="polite"', page)
        self.assertIn('softwareMonitor.addEventListener("change"', page)
        self.assertIn('fetch("/software-monitor"', page)
        self.assertIn("Application du monitoring direct…", page)
        self.assertIn("softwareMonitor.checked = confirmedSoftwareMonitor;", page)
        self.assertIn("Monitoring direct activé sans redémarrage.", page)

    def test_probe_alsa_sample_rates_uses_channels_and_supported_hardware_rates(self):
        class FakeFunction:
            def __init__(self, callback):
                self.callback = callback

            def __call__(self, *arguments):
                return self.callback(*arguments)

        def assign_pointer(pointer, value):
            ctypes.cast(pointer, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.c_void_p(value)
            return 0

        library = SimpleNamespace(
            snd_pcm_open=FakeFunction(lambda pointer, *_: assign_pointer(pointer, 1)),
            snd_pcm_hw_params_malloc=FakeFunction(
                lambda pointer: assign_pointer(pointer, 2)
            ),
            snd_pcm_hw_params_any=FakeFunction(lambda *_: 0),
            snd_pcm_hw_params_set_channels=FakeFunction(
                lambda _pcm, _params, channels: 0 if channels == 2 else -22
            ),
            snd_pcm_hw_params_test_rate=FakeFunction(
                lambda _pcm, _params, rate, _direction: 0
                if rate in (44100, 96000)
                else -22
            ),
            snd_pcm_hw_params_free=FakeFunction(lambda *_: None),
            snd_pcm_close=FakeFunction(lambda *_: 0),
            snd_strerror=FakeFunction(lambda _error: b"unsupported"),
        )

        with (
            mock.patch.object(audio_settings.ctypes.util, "find_library", return_value="libasound.so.2"),
            mock.patch.object(audio_settings.ctypes, "CDLL", return_value=library),
        ):
            rates = audio_settings.probe_alsa_sample_rates(
                "hw:CARD=USB,DEV=0", "capture", 2
            )

        self.assertEqual(rates, [44100, 96000])

    def test_parse_alsa_devices_extracts_card_and_device_ids(self):
        devices = audio_settings.parse_alsa_devices(
            "card 2: USB [USB Audio], device 0: USB Audio [USB Audio #0]\n"
        )

        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0]["alsa_name"], "hw:CARD=USB,DEV=0")
        self.assertEqual(devices[0]["card_number"], 2)
        self.assertEqual(devices[0]["label"], "USB Audio #0")

    def test_friendly_alsa_label_uses_udev_vendor_and_alsa_model(self):
        device = audio_settings.parse_alsa_devices(
            "card 3: PODStudioUX1 [POD Studio UX1], device 0: "
            "POD Studio UX1 [POD Studio UX1]\n"
        )[0]
        properties = audio_settings.parse_udev_properties(
            "ID_VENDOR_FROM_DATABASE=Line6, Inc.\n"
        )

        label = audio_settings.friendly_alsa_label(device, properties)

        self.assertEqual(label, "Line6, Inc. — POD Studio UX1")
        self.assertNotIn("hw:CARD=", label)

    def test_audio_discovery_applies_udev_vendor_to_capture_and_playback_labels(self):
        devices = audio_settings.parse_alsa_devices(
            "card 3: PODStudioUX1 [POD Studio UX1], device 0: "
            "POD Studio UX1 [POD Studio UX1]\n"
        )
        udev_result = subprocess.CompletedProcess(
            ["udevadm"],
            0,
            stdout="ID_VENDOR_FROM_DATABASE=Line6, Inc.\n",
            stderr="",
        )
        source_result = subprocess.CompletedProcess(
            ["amixer"],
            0,
            stdout=self.CAPTURE_SOURCE_CONTENTS,
            stderr="",
        )

        def fake_run_command(arguments, **_kwargs):
            return udev_result if arguments[0] == "udevadm" else source_result

        with (
            mock.patch.object(web, "list_devices", side_effect=[devices, devices]),
            mock.patch.object(web, "run_command", side_effect=fake_run_command) as run_command,
        ):
            discovered = web.discover_audio()

        self.assertEqual(
            discovered["capture_devices"][0]["label"],
            "Line6, Inc. — POD Studio UX1",
        )
        self.assertEqual(
            discovered["playback_devices"][0]["label"],
            "Line6, Inc. — POD Studio UX1",
        )
        self.assertEqual(
            [item["label"] for item in discovered["capture_sources"]["PODStudioUX1"][0]["items"]],
            ["Microphone", "Line", "Instrument", "Inst & Mic"],
        )
        self.assertEqual(run_command.call_count, 2)

    def test_build_jack_command_uses_validated_device_and_latency_options(self):
        settings = valid_settings()

        command = audio_settings.build_jack_command(settings, "/usr/bin/jackd")

        self.assertEqual(
            command,
            [
                "/usr/bin/jackd",
                "-R",
                "-d",
                "alsa",
                "-C",
                "hw:CARD=USB,DEV=0",
                "-P",
                "hw:CARD=USB,DEV=0",
                "-r",
                "48000",
                "-p",
                "256",
                "-n",
                "3",
                "-i",
                "2",
                "-o",
                "2",
            ],
        )

    def test_rejects_unverified_alsa_device_names(self):
        settings = valid_settings()
        settings["capture_device"] = "default; touch /tmp/invalid"

        with self.assertRaises(audio_settings.AudioSettingsError):
            audio_settings.build_jack_command(settings)

    def test_save_and_load_settings_round_trip(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "audio.json"
            expected = valid_settings()

            audio_settings.save_settings(expected, path)

            self.assertEqual(audio_settings.load_settings(path), expected)


class WebConfigurationTests(unittest.TestCase):
    def start_web_server(self):
        server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.AudioWebHandler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def secure_post(self, base_url, path, fields, token="valid-token"):
        return Request(
            f"{base_url}{path}",
            data=urlencode(fields).encode(),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": f"looper_pi_csrf={token}",
            },
        )

    def test_automatic_settings_endpoint_requires_csrf_and_batches_full_candidate(self):
        base_url = self.start_web_server()
        devices = {
            "capture_devices": [{"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB"}],
            "playback_devices": [{"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB"}],
            "capture_sources": {},
        }
        batcher = web.AudioSettingsBatcher(debounce_seconds=60)
        self.addCleanup(
            lambda: batcher._timer.cancel() if batcher._timer is not None else None
        )
        fields = {
            "csrf_token": "valid-token",
            "audio_card": "USB",
            "input_source": "",
            "sample_rate": "48000",
            "buffer_size": "512",
            "periods": "3",
            "software_monitor": "on",
        }

        with (
            mock.patch.object(web, "AUDIO_SETTINGS_BATCHER", batcher),
            mock.patch.object(web, "discover_audio", return_value=devices),
            mock.patch.object(web, "current_settings", return_value=(valid_settings(), None)),
        ):
            with self.assertRaises(HTTPError) as raised:
                urlopen(
                    self.secure_post(
                        base_url, "/audio/settings", fields, token="wrong-token"
                    ),
                    timeout=2,
                )
            self.assertEqual(raised.exception.code, 400)

            invalid_monitor_fields = dict(fields, software_monitor="yes")
            with self.assertRaises(HTTPError) as raised:
                urlopen(
                    self.secure_post(
                        base_url, "/audio/settings", invalid_monitor_fields
                    ),
                    timeout=2,
                )
            self.assertEqual(raised.exception.code, 400)

            with urlopen(
                self.secure_post(base_url, "/audio/settings", fields), timeout=2
            ) as response:
                self.assertEqual(response.status, 202)
                status = json.load(response)
            self.assertEqual(status["state"], "pending")

            with urlopen(f"{base_url}/audio/settings/status", timeout=2) as response:
                self.assertEqual(json.load(response), status)

        self.assertEqual(
            batcher._pending_settings,
            {
                **valid_settings(),
                "buffer_size": 512,
                "software_monitor": True,
                "hardware_monitor_volumes": {},
            },
        )

    def test_hot_capture_source_is_applied_immediately_without_jack_restart(self):
        base_url = self.start_web_server()
        previous = dict(
            valid_settings(),
            input_source_control="PCM Capture Source",
            input_source="Microphone",
        )
        devices = {
            "capture_devices": [{"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB"}],
            "playback_devices": [{"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB"}],
            "capture_sources": {
                "USB": [
                    {
                        "control": "PCM Capture Source",
                        "items": [
                            {"index": 0, "label": "Microphone"},
                            {"index": 1, "label": "Line"},
                        ],
                        "current": 0,
                    }
                ]
            },
        }
        fields = {
            "csrf_token": "valid-token",
            "audio_card": "USB",
            "input_source": json.dumps(["PCM Capture Source", "Line"]),
            "sample_rate": "48000",
            "buffer_size": "256",
            "periods": "3",
        }
        with mock.patch.object(web, "current_settings", return_value=(previous, None)):
            batcher = web.AudioSettingsBatcher(debounce_seconds=60)
        with (
            mock.patch.object(web, "AUDIO_SETTINGS_BATCHER", batcher),
            mock.patch.object(web, "discover_audio", return_value=devices),
            mock.patch.object(web, "current_settings", return_value=(previous, None)),
            mock.patch.object(
                web,
                "apply_audio_configuration",
                return_value={"status": "applied", "restarted": False},
            ) as apply_audio,
        ):
            with urlopen(
                self.secure_post(base_url, "/audio/settings", fields), timeout=2
            ) as response:
                self.assertEqual(response.status, 200)
                status = json.load(response)

        self.assertEqual(status["state"], "complete")
        self.assertFalse(status["restarted"])
        self.assertIsNone(batcher._timer)
        applied = apply_audio.call_args.args[0]
        self.assertEqual(applied["input_source"], "Line")
        self.assertEqual(applied["sample_rate"], previous["sample_rate"])
        self.assertEqual(applied["buffer_size"], previous["buffer_size"])

    def test_audio_settings_batcher_combines_changes_into_one_application(self):
        batcher = web.AudioSettingsBatcher(debounce_seconds=0.03)
        first = valid_settings()
        latest = dict(first, sample_rate=96000, buffer_size=512, periods=2)
        applied = []

        with mock.patch.object(
            web,
            "apply_audio_configuration",
            side_effect=lambda settings, force_restart=False: (
                applied.append((settings, force_restart))
                or {"status": "applied", "restarted": True}
            ),
        ):
            batcher.submit(first)
            batcher.submit(latest)
            deadline = threading.Event()
            for _ in range(100):
                if batcher.status()["state"] != "pending":
                    break
                deadline.wait(0.01)

        self.assertEqual(batcher.status()["state"], "complete")
        self.assertEqual(len(applied), 1)
        self.assertEqual(applied[0], (latest, False))
        self.assertTrue(batcher.status()["restarted"])

    def test_transaction_restarts_once_and_commits_only_after_runtime_verification(self):
        previous = valid_settings()
        candidate = dict(previous, sample_rate=96000, buffer_size=512, periods=2)
        persisted = [dict(previous)]

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "audio.json"
            path.touch()

            def save(settings):
                persisted[0] = dict(settings)
                return path

            with (
                mock.patch.object(web, "settings_path", return_value=path),
                mock.patch.object(
                    web, "current_settings", side_effect=lambda: (dict(persisted[0]), None)
                ),
                mock.patch.object(web, "save_settings", side_effect=save),
                mock.patch.object(web, "verify_candidate_devices"),
                mock.patch.object(web, "audio_service_is_active", return_value=True),
                mock.patch.object(web, "require_transport_stopped"),
                mock.patch.object(
                    web,
                    "cached_sample_rates",
                    return_value={
                        "capture_rates": [96000],
                        "playback_rates": [96000],
                        "rates": [96000],
                    },
                ),
                mock.patch.object(web, "stop_audio_service") as stop,
                mock.patch.object(web, "restart_audio_service") as restart,
                mock.patch.object(web, "verify_runtime_configuration") as verify,
            ):
                result = web.apply_audio_configuration(candidate)

        self.assertEqual(result, {"status": "applied", "restarted": True})
        self.assertEqual(persisted[0], candidate)
        stop.assert_called_once_with()
        restart.assert_called_once_with()
        verify.assert_called_once_with(candidate)

    def test_transaction_rolls_back_old_configuration_after_jack_failure(self):
        previous = valid_settings()
        candidate = dict(previous, buffer_size=512)
        persisted = [dict(previous)]

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "audio.json"
            path.touch()

            def save(settings):
                persisted[0] = dict(settings)
                return path

            with (
                mock.patch.object(web, "settings_path", return_value=path),
                mock.patch.object(
                    web, "current_settings", side_effect=lambda: (dict(persisted[0]), None)
                ),
                mock.patch.object(web, "save_settings", side_effect=save),
                mock.patch.object(web, "verify_candidate_devices"),
                mock.patch.object(web, "audio_service_is_active", return_value=True),
                mock.patch.object(web, "require_transport_stopped"),
                mock.patch.object(
                    web,
                    "cached_sample_rates",
                    return_value={
                        "capture_rates": [48000],
                        "playback_rates": [48000],
                        "rates": [48000],
                    },
                ),
                mock.patch.object(web, "stop_audio_service"),
                mock.patch.object(
                    web,
                    "restart_audio_service",
                    side_effect=[
                        web.WebConfigurationError("candidate JACK failed"),
                        None,
                    ],
                ) as restart,
                mock.patch.object(web, "verify_runtime_configuration") as verify,
            ):
                with self.assertRaises(web.WebConfigurationError) as raised:
                    web.apply_audio_configuration(candidate)

        self.assertIn("configuration précédente", str(raised.exception))
        self.assertEqual(persisted[0], previous)
        self.assertEqual(restart.call_count, 2)
        verify.assert_called_once_with(previous)

    def test_transport_verification_failure_restores_previous_audio_configuration(self):
        previous = valid_settings()
        candidate = dict(previous, buffer_size=512)
        persisted = [dict(previous)]

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "audio.json"
            path.touch()

            def save(settings):
                persisted[0] = dict(settings)
                return path

            with (
                mock.patch.object(web, "settings_path", return_value=path),
                mock.patch.object(
                    web, "current_settings", side_effect=lambda: (dict(persisted[0]), None)
                ),
                mock.patch.object(web, "save_settings", side_effect=save),
                mock.patch.object(web, "verify_candidate_devices"),
                mock.patch.object(web, "audio_service_is_active", return_value=True),
                mock.patch.object(web, "require_transport_stopped"),
                mock.patch.object(
                    web,
                    "cached_sample_rates",
                    return_value={
                        "capture_rates": [48000],
                        "playback_rates": [48000],
                        "rates": [48000],
                    },
                ),
                mock.patch.object(web, "stop_audio_service"),
                mock.patch.object(web, "restart_audio_service") as restart,
                mock.patch.object(
                    web,
                    "verify_runtime_configuration",
                    side_effect=[
                        web.WebConfigurationError("transport did not start"),
                        None,
                    ],
                ) as verify,
            ):
                with self.assertRaisesRegex(
                    web.WebConfigurationError, "transport did not start"
                ):
                    web.apply_audio_configuration(candidate)

        self.assertEqual(persisted[0], previous)
        self.assertEqual(restart.call_count, 2)
        self.assertEqual(verify.call_args_list, [mock.call(candidate), mock.call(previous)])

    def test_transport_active_blocks_audio_transaction_before_mutation(self):
        previous = valid_settings()
        candidate = dict(previous, buffer_size=512)
        with (
            mock.patch.object(web, "verify_candidate_devices"),
            mock.patch.object(web, "audio_service_is_active", return_value=True),
            mock.patch.object(
                web,
                "require_transport_stopped",
                side_effect=web.WebConfigurationError("transport running"),
            ),
            mock.patch.object(web, "save_settings") as save,
            mock.patch.object(web, "restart_audio_service") as restart,
        ):
            with self.assertRaisesRegex(web.WebConfigurationError, "transport running"):
                web.apply_audio_configuration(candidate)

        save.assert_not_called()
        restart.assert_not_called()

    def test_candidate_validation_fails_before_service_or_persistence_changes(self):
        candidate = dict(valid_settings(), buffer_size=16)
        with (
            mock.patch.object(web, "current_settings", return_value=(valid_settings(), None)),
            mock.patch.object(web, "verify_candidate_devices") as verify_devices,
            mock.patch.object(web, "audio_service_is_active") as audio_status,
            mock.patch.object(web, "save_settings") as save,
            mock.patch.object(web, "restart_audio_service") as restart,
        ):
            with self.assertRaises(web.WebConfigurationError):
                web.apply_audio_configuration(candidate)

        verify_devices.assert_not_called()
        audio_status.assert_not_called()
        save.assert_not_called()
        restart.assert_not_called()

    def test_hot_capture_source_is_verified_and_saved_without_restart(self):
        previous = valid_settings()
        candidate = dict(
            previous,
            input_source_control="Capture Source",
            input_source="Line",
        )
        selected_source = ["Microphone"]
        persisted = []

        def set_source(_card_id, _control, source):
            selected_source[0] = source

        with (
            mock.patch.object(web, "current_settings", return_value=(previous, None)),
            mock.patch.object(web, "verify_candidate_devices"),
            mock.patch.object(web, "audio_service_is_active", return_value=True),
            mock.patch.object(web, "require_transport_stopped"),
            mock.patch.object(
                web, "get_capture_source", side_effect=lambda *_args: selected_source[0]
            ),
            mock.patch.object(web, "set_capture_source", side_effect=set_source),
            mock.patch.object(
                web, "save_settings", side_effect=lambda settings: persisted.append(dict(settings))
            ),
            mock.patch.object(web, "set_direct_monitor_routes") as monitor_routes,
            mock.patch.object(web, "restart_audio_service") as restart,
        ):
            result = web.apply_audio_configuration(candidate)

        self.assertEqual(result, {"status": "applied", "restarted": False})
        self.assertEqual(selected_source, ["Line"])
        self.assertEqual(persisted, [candidate])
        monitor_routes.assert_not_called()
        restart.assert_not_called()

    def test_hot_settings_are_rejected_when_jack_is_inactive(self):
        previous = valid_settings()
        candidate = dict(
            previous,
            input_source_control="Capture Source",
            input_source="Line",
        )
        with (
            mock.patch.object(web, "current_settings", return_value=(previous, None)),
            mock.patch.object(web, "verify_candidate_devices"),
            mock.patch.object(web, "audio_service_is_active", return_value=False),
            mock.patch.object(web, "require_transport_stopped"),
            mock.patch.object(web, "set_capture_source") as set_source,
            mock.patch.object(web, "save_settings") as save,
        ):
            with self.assertRaisesRegex(
                web.WebConfigurationError, "service audio JACK est inactif"
            ):
                web.apply_audio_configuration(candidate)

        set_source.assert_not_called()
        save.assert_not_called()

    def test_rollback_failure_reports_audio_system_not_restored(self):
        previous = valid_settings()
        candidate = dict(previous, buffer_size=512)
        persisted = [dict(previous)]

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "audio.json"
            path.touch()

            def save(settings):
                persisted[0] = dict(settings)
                return path

            with (
                mock.patch.object(web, "settings_path", return_value=path),
                mock.patch.object(
                    web, "current_settings", side_effect=lambda: (dict(persisted[0]), None)
                ),
                mock.patch.object(web, "save_settings", side_effect=save),
                mock.patch.object(web, "verify_candidate_devices"),
                mock.patch.object(web, "audio_service_is_active", return_value=True),
                mock.patch.object(web, "require_transport_stopped"),
                mock.patch.object(
                    web,
                    "cached_sample_rates",
                    return_value={
                        "capture_rates": [48000],
                        "playback_rates": [48000],
                        "rates": [48000],
                    },
                ),
                mock.patch.object(web, "stop_audio_service"),
                mock.patch.object(
                    web,
                    "restart_audio_service",
                    side_effect=web.WebConfigurationError("JACK remains down"),
                ),
            ):
                with self.assertRaises(web.WebConfigurationError) as raised:
                    web.apply_audio_configuration(candidate)

        self.assertIn("système audio n’a pas pu être rétabli", str(raised.exception))
        self.assertIn("JACK remains down", str(raised.exception))
        self.assertEqual(persisted[0], previous)

    def test_unverified_page_keeps_frequency_selection_disabled_until_detection(self):
        devices = {
            "capture_devices": [{"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB"}],
            "playback_devices": [{"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB"}],
            "capture_sources": {},
        }
        page = web.render_page(devices, valid_settings(), "csrf-token")

        self.assertIn('detectButton.addEventListener("click", detectSampleRates);', page)
        self.assertIn("Aucun sondage n'est lancé automatiquement", page)
        self.assertNotIn('detectSampleRates();\n    });', page)
        self.assertIn("const verifiedOnLoad = false;", page)
        self.assertIn(
            "let verifiedKey = verifiedOnLoad === true ? audioCard.value : \"\";",
            page,
        )
        self.assertIn(
            "if (verifiedOnLoad === true && audioCard.value && sampleRate.options.length > 0)",
            page,
        )
        self.assertIn(
            "sampleRate.disabled =\n            controlsLocked || verifiedKey !== audioCard.value ||",
            page,
        )

    def test_validated_cache_enables_initial_frequency_selection(self):
        devices = {
            "capture_devices": [{"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB"}],
            "playback_devices": [{"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB"}],
            "capture_sources": {},
        }
        page = web.render_page(
            devices,
            valid_settings(),
            "csrf-token",
            available_sample_rates=[44100, 48000],
        )

        self.assertIn("const verifiedOnLoad = true;", page)
        self.assertIn(
            "verifiedKey = currentKey();\n        rateStatus.className = \"success\";",
            page,
        )

    def test_changing_audio_card_queues_automatic_application_and_frequency_check(self):
        devices = {
            "capture_devices": [{"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB"}],
            "playback_devices": [{"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB"}],
            "capture_sources": {},
        }
        page = web.render_page(
            devices,
            valid_settings(),
            "csrf-token",
            available_sample_rates=[44100, 48000],
        )

        change_handler = page.split('audioCard.addEventListener("change", () => {', 1)[1].split(
            "});", 1
        )[0]
        self.assertIn('verifiedKey = "";', change_handler)
        self.assertIn("La fréquence sera vérifiée avec la nouvelle carte", change_handler)
        self.assertIn("scheduleApply();", change_handler)
        self.assertNotIn("detectSampleRates()", change_handler)

    def test_audio_settings_page_automatically_applies_changes_without_general_button(self):
        page = web.render_page(
            {
                "capture_devices": [{"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB"}],
                "playback_devices": [{"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB"}],
                "capture_sources": {},
            },
            valid_settings(),
            "csrf-token",
        )

        self.assertIn('id="audio-settings-form"', page)
        self.assertIn('id="audio-settings-status"', page)
        self.assertIn('id="active-audio-configuration"', page)
        self.assertNotIn("Enregistrer et appliquer maintenant", page)
        self.assertNotIn('<form method="post" action="/apply">', page)
        self.assertNotIn('fetch("/apply"', page)
        self.assertNotIn('<button type="submit">', page)
        self.assertIn("function scheduleApply(delay = 1000)", page)
        self.assertIn("window.setTimeout(() => {", page)
        self.assertIn('fetch("/audio/settings"', page)
        self.assertIn('fetch("/audio/settings/status"', page)
        self.assertIn('fetch("/software-monitor"', page)
        self.assertIn("Échec de l'application", page)
        self.assertIn("Ancienne configuration restaurée", page)
        self.assertIn("result.active_settings", page)
        self.assertIn('form.addEventListener("submit", event => event.preventDefault());', page)
        self.assertIn('inputSource.addEventListener("change"', page)
        self.assertIn("sendSettings(candidate);", page)
        self.assertIn('bufferSize.addEventListener("change"', page)
        self.assertIn('periods.addEventListener("change"', page)
        self.assertIn('sampleRate.addEventListener("change"', page)

    def test_apply_automatically_probes_sample_rates_when_cache_is_missing(self):
        devices = {
            "capture_devices": [{"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB"}],
            "playback_devices": [{"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB"}],
            "capture_sources": {},
        }
        server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.AudioWebHandler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        base_url = f"http://127.0.0.1:{server.server_port}"
        request = Request(
            f"{base_url}/apply",
            data=urlencode({
                "csrf_token": "valid-token",
                "audio_card": "USB",
                "sample_rate": "48000",
                "buffer_size": "256",
                "periods": "3",
                "input_source": "",
            }).encode(),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": "looper_pi_csrf=valid-token",
            },
        )

        with (
            mock.patch.object(web, "discover_audio", return_value=devices),
            mock.patch.object(web, "current_settings", return_value=(valid_settings(), None)),
            mock.patch.object(web, "cached_sample_rates", return_value=None),
            mock.patch.object(
                web,
                "probe_common_sample_rates",
                return_value={
                    "capture_rates": [48000],
                    "playback_rates": [48000],
                    "rates": [48000],
                    "cached": False,
                },
            ) as probe,
            mock.patch.object(web, "verify_candidate_devices"),
            mock.patch.object(web, "audio_service_is_active", return_value=False),
            mock.patch.object(web, "require_transport_stopped"),
            mock.patch.object(web, "verify_runtime_configuration"),
            mock.patch.object(web, "restart_audio_service"),
            mock.patch.object(web, "save_settings") as save,
        ):
            with urlopen(request, timeout=2) as response:
                self.assertEqual(response.status, 200)

        probe.assert_called_once_with("hw:CARD=USB,DEV=0", "hw:CARD=USB,DEV=0", 2, 2)
        self.assertEqual(save.call_count, 2)

    def test_probe_error_still_attempts_to_restore_jack(self):
        with (
            mock.patch.object(web, "SAMPLE_RATE_CACHE", {}),
            mock.patch.object(
                web.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["systemctl"], 0, stdout="", stderr=""),
            ),
            mock.patch.object(web, "run_command") as run,
            mock.patch.object(
                web,
                "probe_alsa_sample_rates",
                side_effect=audio_settings.AudioSettingsError("ALSA probe failed"),
            ),
            mock.patch.object(
                web,
                "request_transport",
                return_value={"state": "stopped", "running": False},
            ),
            mock.patch.object(web, "restart_audio_service") as restart,
        ):
            with self.assertRaises(web.WebConfigurationError):
                web.detect_common_sample_rates(
                    "hw:CARD=USB,DEV=0",
                    "hw:CARD=USB,DEV=0",
                    2,
                    2,
                )

        self.assertTrue(
            any(call.args[0] == ["systemctl", "--user", "stop", "looper-pi-audio.service"]
                for call in run.call_args_list)
        )
        restart.assert_called_once_with()

    def test_apply_error_releases_the_audio_lock(self):
        devices = {
            "capture_devices": [{"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB"}],
            "playback_devices": [{"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB"}],
            "capture_sources": {},
        }
        server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.AudioWebHandler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        base_url = f"http://127.0.0.1:{server.server_port}"
        request = Request(
            f"{base_url}/apply",
            data=urlencode({
                "csrf_token": "valid-token",
                "audio_card": "USB",
                "sample_rate": "48000",
                "buffer_size": "256",
                "periods": "3",
                "input_source": "",
            }).encode(),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": "looper_pi_csrf=valid-token",
            },
        )

        with (
            mock.patch.object(web, "discover_audio", return_value=devices),
            mock.patch.object(web, "current_settings", return_value=(valid_settings(), None)),
            mock.patch.object(
                web,
                "cached_sample_rates",
                return_value={"capture_rates": [48000], "playback_rates": [48000], "rates": [48000]},
            ),
            mock.patch.object(web, "verify_candidate_devices"),
            mock.patch.object(web, "audio_service_is_active", return_value=False),
            mock.patch.object(web, "require_transport_stopped"),
            mock.patch.object(web, "save_settings", side_effect=web.WebConfigurationError("disk full")),
        ):
            with self.assertRaises(HTTPError) as raised:
                urlopen(request, timeout=2)

        self.assertEqual(raised.exception.code, 503)
        acquired = False
        for _ in range(20):
            acquired = web.AUDIO_OPERATION_LOCK.acquire(blocking=False)
            if acquired:
                break
            threading.Event().wait(0.01)
        self.assertTrue(acquired)
        if acquired:
            web.AUDIO_OPERATION_LOCK.release()

    def test_transport_play_waits_for_the_audio_lock(self):
        server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.AudioWebHandler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        base_url = f"http://127.0.0.1:{server.server_port}"
        request = Request(
            f"{base_url}/transport/play",
            data=urlencode({"csrf_token": "valid-token"}).encode(),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": "looper_pi_csrf=valid-token",
            },
        )

        response_result = {}
        transport_call = threading.Event()

        def request_transport(*_args, **_kwargs):
            transport_call.set()
            return {"status": "playing"}

        def send_request():
            try:
                with urlopen(request, timeout=2) as response:
                    response_result["body"] = json.load(response)
            except Exception as exc:
                response_result["error"] = exc

        transport_patcher = mock.patch.object(
            web, "request_transport", side_effect=request_transport
        )
        transport_patcher.start()
        try:
            with web.AUDIO_OPERATION_LOCK:
                thread = threading.Thread(target=send_request)
                thread.start()
                threading.Event().wait(0.05)
                self.assertFalse(transport_call.is_set())
            thread.join(2)
        finally:
            transport_patcher.stop()

        self.assertFalse(thread.is_alive())
        self.assertNotIn("error", response_result)
        self.assertEqual(response_result["body"], {"status": "playing"})
        self.assertTrue(transport_call.is_set())

    def test_concurrent_audio_probe_waits_for_the_audio_lock(self):
        entered = threading.Event()
        release_probe = threading.Event()

        def probe(*args):
            entered.set()
            release_probe.wait(2)
            return [48000]

        worker_result = {}
        def worker():
            try:
                worker_result["result"] = web.detect_common_sample_rates(
                    "hw:CARD=USB,DEV=0",
                    "hw:CARD=USB,DEV=0",
                    2,
                    2,
                )
            except BaseException as exc:
                worker_result["error"] = exc

        with (
            mock.patch.object(web, "SAMPLE_RATE_CACHE", {}),
            mock.patch.object(
                web.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["systemctl"], 3, stdout="", stderr=""),
            ),
            mock.patch.object(web, "probe_alsa_sample_rates", side_effect=probe),
            mock.patch.object(
                web,
                "request_transport",
                return_value={"state": "stopped", "running": False},
            ),
        ):
            with web.AUDIO_OPERATION_LOCK:
                thread = threading.Thread(target=worker)
                thread.start()
                entered.wait(0.15)
                self.assertFalse(entered.is_set())

            release_probe.set()
            thread.join(2)

        self.assertFalse(thread.is_alive())
        self.assertIn("result", worker_result)

    def test_sample_rate_detection_probes_both_devices_and_returns_common_rates(self):
        subprocess_results = [
            subprocess.CompletedProcess(["systemctl"], 0, stdout="", stderr=""),
            subprocess.CompletedProcess(["systemctl"], 0, stdout="", stderr=""),
            subprocess.CompletedProcess(
                ["jack_lsp"],
                0,
                stdout="system:capture_1\nsystem:capture_2\n"
                "system:playback_1\nsystem:playback_2\n",
                stderr="",
            ),
        ]
        with (
            mock.patch.object(web, "SAMPLE_RATE_CACHE", {}),
            mock.patch.object(web, "run_command") as run_command,
            mock.patch.object(
                web,
                "probe_alsa_sample_rates",
                side_effect=[[44100, 48000, 96000], [44100, 88200, 96000]],
            ) as probe,
            mock.patch.object(
                web,
                "request_transport",
                return_value={"state": "stopped", "running": False},
            ),
            mock.patch.object(web.subprocess, "run", side_effect=subprocess_results),
        ):
            result = web.detect_common_sample_rates(
                "hw:CARD=USB,DEV=0",
                "hw:CARD=USB,DEV=0",
                2,
                2,
            )

        self.assertEqual(result["capture_rates"], [44100, 48000, 96000])
        self.assertEqual(result["playback_rates"], [44100, 88200, 96000])
        self.assertEqual(result["rates"], [44100, 96000])
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(run_command.call_count, 3)

    def test_rendered_page_uses_one_stereo_card_and_exposes_restart(self):
        devices = {
            "capture_devices": [
                {
                    "alsa_name": "hw:CARD=USB,DEV=0",
                    "card_id": "USB",
                    "label": "USB input",
                },
                {
                    "alsa_name": "hw:CARD=ALT,DEV=0",
                    "card_id": "ALT",
                    "label": "Alternate input",
                },
            ],
            "playback_devices": [
                {"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB", "label": "USB output"},
                {"alsa_name": "hw:CARD=ALT,DEV=0", "card_id": "ALT", "label": "Alternate output"},
            ],
            "capture_sources": {
                "USB": [
                    {
                        "control": "PCM Capture Source",
                        "items": [
                            {"index": 0, "label": "Microphone"},
                            {"index": 1, "label": "Line"},
                            {"index": 2, "label": "Instrument"},
                            {"index": 3, "label": "Inst & Mic"},
                        ],
                        "current": 0,
                    }
                ]
            },
        }

        page = web.render_page(devices, valid_settings(), "csrf-token")

        self.assertIn('fetch("/sample-rates"', page)
        self.assertIn('audioCard.addEventListener("change"', page)
        self.assertIn('detectButton.addEventListener("click", detectSampleRates);', page)
        self.assertNotIn('detectSampleRates();\n    });', page)
        self.assertIn("Aucun sondage n'est lancé automatiquement", page)
        self.assertIn("Instrument (Guitar In)", page)
        self.assertIn("Line In", page)
        self.assertIn('name="audio_card"', page)
        self.assertIn('name="input_source"', page)
        self.assertIn('id="jack-restart"', page)
        self.assertIn('fetch("/jack/restart"', page)
        self.assertIn('id="theoretical-latency"', page)
        self.assertIn("(frames * periodCount * 1000) / rate", page)
        self.assertNotIn('name="capture_device"', page)
        self.assertNotIn('name="playback_device"', page)
        self.assertNotIn('name="input_channels"', page)
        self.assertNotIn('name="output_channels"', page)
        self.assertNotIn("Niveaux ALSA", page)
        self.assertNotIn("Contrôle matériel ALSA", page)
        self.assertIn('<script nonce="csrf-token">', page)
        self.assertIn("16,00", page)
        self.assertNotIn('value="16"', page)
        self.assertNotIn('value="32"', page)
        self.assertIn('id="xrun-count"', page)
        self.assertIn('id="xrun-journal-count"', page)
        self.assertIn('fetch("/xruns"', page)
        self.assertIn('fetch("/xruns/reset"', page)
        self.assertIn("Notifications XRUN natives JACK actives", page)
        self.assertIn("}, 5000);", page)

    def test_apply_redirects_to_get_so_refresh_does_not_repeat_jack_restart(self):
        devices = {
            "capture_devices": [
                {"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB", "label": "USB"}
            ],
            "playback_devices": [
                {"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB", "label": "USB"}
            ],
            "capture_sources": {},
        }
        settings = valid_settings()
        server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.AudioWebHandler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        base_url = f"http://127.0.0.1:{server.server_port}"
        request = Request(
            f"{base_url}/apply",
            data=urlencode(
                {
                    "csrf_token": "valid-token",
                    "audio_card": "USB",
                    "sample_rate": "48000",
                    "buffer_size": "256",
                    "periods": "3",
                    "input_source": "",
                }
            ).encode(),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": "looper_pi_csrf=valid-token",
            },
        )

        with (
            mock.patch.object(web, "discover_audio", return_value=devices),
            mock.patch.object(web, "current_settings", return_value=(settings, None)),
            mock.patch.object(web, "verify_candidate_devices"),
            mock.patch.object(web, "audio_service_is_active", return_value=False),
            mock.patch.object(web, "require_transport_stopped"),
            mock.patch.object(web, "verify_runtime_configuration"),
            mock.patch.object(
                web,
                "cached_sample_rates",
                return_value={
                    "capture_rates": [48000],
                    "playback_rates": [48000],
                    "rates": [48000],
                },
            ),
            mock.patch.object(web, "save_settings", return_value="/tmp/audio.json"),
            mock.patch.object(web, "apply_capture_source"),
            mock.patch.object(web, "restart_audio_service") as restart,
            mock.patch.object(web, "detect_common_sample_rates") as probe,
        ):
            with urlopen(request, timeout=2) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.geturl(), f"{base_url}/?applied=1")
                self.assertIn(
                    "Réglages enregistrés et moteur JACK redémarré avec succès.",
                    response.read().decode(),
                )
            with urlopen(response.geturl(), timeout=2):
                pass

        restart.assert_called_once_with()
        probe.assert_not_called()

    def test_xrun_counter_counts_jack_log_entries_and_resets(self):
        counter = web.XrunCounter()
        counter.consume_line("ALSA XRun wait_status = 1")
        counter.consume_line("JackTimedDriver::Process XRun = 125 usec")
        counter.consume_line("JACK server started")

        self.assertEqual(counter.snapshot()["count"], 2)
        self.assertEqual(counter.reset()["count"], 0)

    def test_xrun_counter_follows_audio_service_journal(self):
        process = SimpleNamespace(
            stdout=iter(["ALSA XRun wait_status = 1\n", "JACK server started\n"]),
            wait=mock.Mock(return_value=0),
            poll=mock.Mock(return_value=0),
            terminate=mock.Mock(),
        )
        counter = web.XrunCounter()
        with mock.patch.object(web.subprocess, "Popen", return_value=process) as popen:
            counter.start()
            counter._thread.join(timeout=2)

        self.assertEqual(counter.snapshot()["count"], 1)
        self.assertEqual(
            popen.call_args.args[0],
            [
                "journalctl",
                "--user",
                "--unit=looper-pi-audio.service",
                "--follow",
                "--lines=0",
                "--output=cat",
                "--no-pager",
            ],
        )

    def test_xrun_endpoints_report_count_and_require_csrf_for_reset(self):
        journal_counter = web.XrunCounter()
        journal_counter.consume_line("ALSA XRun wait_status = 1")
        display_counter = web.XrunDisplayCounter()
        transport_status = {
            "xrun_count": 7,
            "last_xrun_delay_us": 125.5,
            "xrun_callback_available": True,
        }
        with (
            mock.patch.object(web, "XRUN_COUNTER", journal_counter),
            mock.patch.object(web, "XRUN_DISPLAY_COUNTER", display_counter),
            mock.patch.object(
                web, "request_transport", return_value=transport_status
            ) as request_transport,
        ):
            server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.AudioWebHandler)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            self.addCleanup(server.server_close)
            self.addCleanup(worker.join, 2)
            self.addCleanup(server.shutdown)

            base_url = f"http://127.0.0.1:{server.server_port}"
            with urlopen(f"{base_url}/xruns", timeout=2) as response:
                result = json.load(response)
                self.assertEqual(result["count"], 7)
                self.assertEqual(result["native_count"], 7)
                self.assertEqual(result["last_xrun_delay_us"], 125.5)
                self.assertTrue(result["xrun_callback_available"])
                self.assertEqual(result["journal_count"], 1)

            request = Request(
                f"{base_url}/xruns/reset",
                data=urlencode({"csrf_token": "test-token"}).encode(),
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Cookie": "looper_pi_csrf=test-token",
                },
            )
            with urlopen(request, timeout=2) as response:
                result = json.load(response)
                self.assertEqual(result["count"], 0)
                self.assertEqual(result["native_count"], 7)

            invalid_request = Request(
                f"{base_url}/xruns/reset",
                data=urlencode({"csrf_token": "wrong-token"}).encode(),
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Cookie": "looper_pi_csrf=test-token",
                },
            )
            with self.assertRaises(HTTPError) as raised:
                urlopen(invalid_request, timeout=2)
            self.assertEqual(raised.exception.code, 400)
            with urlopen(f"{base_url}/xruns", timeout=2) as response:
                result = json.load(response)
                self.assertEqual(result["count"], 0)
                self.assertEqual(result["native_count"], 7)
            self.assertEqual(
                [call.args[0] for call in request_transport.call_args_list],
                ["status", "status", "status"],
            )

    def test_xrun_endpoint_does_not_report_native_count_when_callback_unavailable(self):
        response = web.xrun_response(
            {
                "xrun_count": 12,
                "xrun_callback_available": False,
                "xrun_callback_error": "callback unavailable",
            }
        )

        self.assertEqual(response["status"], "unavailable")
        self.assertIsNone(response["count"])
        self.assertFalse(response["xrun_callback_available"])
        self.assertEqual(response["error"], "callback unavailable")

    def test_supported_buffer_sizes_are_selectable_and_low_values_are_rejected(self):
        devices = {
            "capture_devices": [
                {
                    "alsa_name": "hw:CARD=USB,DEV=0",
                    "label": "USB input",
                }
            ],
            "playback_devices": [
                {
                    "alsa_name": "hw:CARD=USB,DEV=0",
                    "label": "USB output",
                }
            ],
        }

        for buffer_size in (64, 128, 256, 512, 1024, 2048):
            with self.subTest(buffer_size=buffer_size):
                settings = valid_settings()
                settings["buffer_size"] = buffer_size
                page = web.render_page(devices, settings, "token")
                command = audio_settings.build_jack_command(settings)

                self.assertIn(
                    f'<option value="{buffer_size}" selected>{buffer_size}</option>',
                    page,
                )
                self.assertEqual(command[command.index("-p") + 1], str(buffer_size))
        for buffer_size in (16, 32):
            settings = valid_settings()
            settings["buffer_size"] = buffer_size
            with self.subTest(buffer_size=buffer_size):
                with self.assertRaises(audio_settings.AudioSettingsError):
                    audio_settings.build_jack_command(settings)

    def test_audio_restart_reports_jack_startup_failure_and_service_log(self):
        subprocess_results = [
            subprocess.CompletedProcess(["systemctl"], 0, stdout="", stderr=""),
            subprocess.CompletedProcess(["jack_lsp"], 1, stdout="", stderr="JACK is unavailable"),
            subprocess.CompletedProcess(
                ["journalctl"],
                0,
                stdout="ALSA: requested period size is not supported",
                stderr="",
            ),
        ]

        with (
            mock.patch.object(web, "run_command"),
            mock.patch.object(web, "JACK_READY_TIMEOUT", 0),
            mock.patch.object(web.subprocess, "run", side_effect=subprocess_results),
        ):
            with self.assertRaises(web.WebConfigurationError) as raised:
                web.restart_audio_service()

        self.assertIn("selected buffer size may not be supported", str(raised.exception))
        self.assertIn("requested period size is not supported", str(raised.exception))

    def test_audio_restart_retries_timed_out_jack_port_query(self):
        ports = "\n".join(sorted(audio_settings.REQUIRED_JACK_STEREO_PORTS))
        subprocess_results = [
            subprocess.CompletedProcess(["systemctl"], 0, stdout="", stderr=""),
            subprocess.TimeoutExpired(cmd=["jack_lsp"], timeout=2),
            subprocess.CompletedProcess(["systemctl"], 0, stdout="", stderr=""),
            subprocess.CompletedProcess(["jack_lsp"], 0, stdout=ports, stderr=""),
        ]
        with (
            mock.patch.object(web, "run_command"),
            mock.patch.object(web, "JACK_READY_TIMEOUT", 5),
            mock.patch.object(web.subprocess, "run", side_effect=subprocess_results) as run,
            mock.patch.object(web.time, "sleep"),
        ):
            web.restart_audio_service()

        self.assertEqual(run.call_count, 4)

    def test_audio_restart_rejects_jack_without_all_stereo_ports(self):
        subprocess_results = [
            subprocess.CompletedProcess(["systemctl"], 0, stdout="", stderr=""),
            subprocess.CompletedProcess(
                ["jack_lsp"],
                0,
                stdout="system:capture_1\nsystem:playback_1\n",
                stderr="",
            ),
            subprocess.CompletedProcess(["journalctl"], 0, stdout="missing stereo ports", stderr=""),
        ]
        with (
            mock.patch.object(web, "run_command"),
            mock.patch.object(web, "JACK_READY_TIMEOUT", 0),
            mock.patch.object(web.subprocess, "run", side_effect=subprocess_results),
        ):
            with self.assertRaises(web.WebConfigurationError) as raised:
                web.restart_audio_service()

        self.assertIn("stereo audio capture and playback ports", str(raised.exception))
        self.assertIn("missing stereo ports", str(raised.exception))

    def test_audio_restart_command_error_includes_service_log(self):
        journal = subprocess.CompletedProcess(
            ["journalctl"],
            0,
            stdout="ALSA could not configure the requested buffer size",
            stderr="",
        )
        command_results = [None, web.WebConfigurationError("systemctl restart failed")]

        with (
            mock.patch.object(web, "run_command", side_effect=command_results),
            mock.patch.object(web.subprocess, "run", return_value=journal),
        ):
            with self.assertRaises(web.WebConfigurationError) as raised:
                web.restart_audio_service()

        self.assertIn("systemctl restart failed", str(raised.exception))
        self.assertIn("could not configure the requested buffer size", str(raised.exception))

    def test_health_endpoint_returns_json_without_audio_hardware(self):
        server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.AudioWebHandler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)

        with urlopen(f"http://127.0.0.1:{server.server_port}/health", timeout=2) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(json.load(response), {"ok": True})

    def test_jack_restart_endpoint_requires_csrf_and_reports_success(self):
        server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.AudioWebHandler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        base_url = f"http://127.0.0.1:{server.server_port}"

        def post_restart(token):
            return Request(
                f"{base_url}/jack/restart",
                data=urlencode({"csrf_token": token}).encode(),
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Cookie": "looper_pi_csrf=valid-token",
                },
            )

        with mock.patch.object(web, "restart_audio_service") as restart:
            with urlopen(post_restart("valid-token"), timeout=2) as response:
                self.assertEqual(json.load(response), {"status": "active"})
            with self.assertRaises(HTTPError) as raised:
                urlopen(post_restart("wrong-token"), timeout=2)

        self.assertEqual(raised.exception.code, 400)
        restart.assert_called_once_with()

    def test_parse_form_maps_one_card_to_stereo_and_validates_input_source(self):
        devices = {
            "capture_devices": [
                {"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB"}
            ],
            "playback_devices": [
                {"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB"}
            ],
            "capture_sources": {
                "USB": [
                    {
                        "control": "PCM Capture Source",
                        "items": [
                            {"index": 0, "label": "Microphone"},
                            {"index": 1, "label": "Line"},
                            {"index": 2, "label": "Instrument"},
                            {"index": 3, "label": "Inst & Mic"},
                        ],
                        "current": 0,
                    }
                ]
            },
        }
        form = {
            "audio_card": ["USB"],
            "sample_rate": ["96000"],
            "buffer_size": ["512"],
            "periods": ["2"],
            "input_source": [
                json.dumps(["PCM Capture Source", "Instrument"])
            ],
            "software_monitor": ["on"],
        }

        settings = web.parse_form(form, devices)

        self.assertEqual(settings["capture_device"], "hw:CARD=USB,DEV=0")
        self.assertEqual(settings["playback_device"], "hw:CARD=USB,DEV=0")
        self.assertEqual(settings["input_channels"], 2)
        self.assertEqual(settings["output_channels"], 2)
        self.assertEqual(settings["sample_rate"], 96000)
        self.assertEqual(settings["input_source_control"], "PCM Capture Source")
        self.assertEqual(settings["input_source"], "Instrument")
        self.assertTrue(settings["software_monitor"])
        self.assertEqual(settings["hardware_monitor_volumes"], {})

        preserved_settings = web.parse_form(form, devices, {"USB": 255})
        self.assertEqual(
            preserved_settings["hardware_monitor_volumes"],
            {"USB": 255},
        )

        form["input_source"] = [
            json.dumps(["PCM Capture Source", "Unlisted source"])
        ]
        with self.assertRaises(web.WebConfigurationError):
            web.parse_form(form, devices)

    def test_shared_audio_cards_pair_matching_capture_and_playback_pcm(self):
        captures = [
            {"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB", "device_number": 0},
            {"alsa_name": "hw:CARD=USB,DEV=2", "card_id": "USB", "device_number": 2},
            {"alsa_name": "hw:CARD=INPUT,DEV=0", "card_id": "INPUT", "device_number": 0},
        ]
        playbacks = [
            {"alsa_name": "hw:CARD=USB,DEV=2", "card_id": "USB", "device_number": 2},
            {"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB", "device_number": 0},
            {"alsa_name": "hw:CARD=OUTPUT,DEV=0", "card_id": "OUTPUT", "device_number": 0},
        ]

        cards = web.shared_audio_cards(captures, playbacks)

        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["card_id"], "USB")
        self.assertEqual(cards[0]["capture_device"], "hw:CARD=USB,DEV=0")
        self.assertEqual(cards[0]["playback_device"], "hw:CARD=USB,DEV=0")

    def test_parse_form_rejects_cards_without_both_capture_and_playback(self):
        devices = {
            "capture_devices": [
                {"alsa_name": "hw:CARD=USB,DEV=0", "card_id": "USB"}
            ],
            "playback_devices": [
                {"alsa_name": "hw:CARD=ALT,DEV=0", "card_id": "ALT"}
            ],
        }
        form = {
            "audio_card": ["USB"],
            "input_source": [""],
            "sample_rate": ["44100"],
            "buffer_size": ["512"],
            "periods": ["2"],
        }

        with self.assertRaises(web.WebConfigurationError):
            web.parse_form(form, devices)

    def test_saved_settings_reject_mono_channel_counts(self):
        settings = valid_settings()
        settings["input_channels"] = 1

        with self.assertRaises(audio_settings.AudioSettingsError):
            audio_settings.validate_saved_settings(settings)


def valid_settings():
    return {
        "capture_device": "hw:CARD=USB,DEV=0",
        "playback_device": "hw:CARD=USB,DEV=0",
        "input_channels": 2,
        "output_channels": 2,
        "sample_rate": 48000,
        "buffer_size": 256,
        "periods": 3,
        "input_source_control": "",
        "input_source": "",
        "software_monitor": False,
        "hardware_monitor_volumes": {},
    }


if __name__ == "__main__":
    unittest.main()
