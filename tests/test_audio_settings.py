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
    def test_unverified_page_starts_with_detection_required(self):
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
        self.assertIn("sampleRate.disabled = true;\n        applyButton.disabled = true;", page)

    def test_validated_cache_enables_initial_frequency_selection_and_apply(self):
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
            "verifiedKey = currentKey();\n        sampleRate.disabled = false;\n        applyButton.disabled = false;",
            page,
        )

    def test_changing_audio_card_disables_apply_until_explicit_detection(self):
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
        self.assertIn("sampleRate.disabled = true;", change_handler)
        self.assertIn("applyButton.disabled = true;", change_handler)
        self.assertNotIn("detectSampleRates()", change_handler)

    def test_expired_cache_refuses_apply_without_automatic_probe(self):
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
            mock.patch.object(web, "detect_common_sample_rates") as probe,
            mock.patch.object(web, "save_settings") as save,
        ):
            with self.assertRaises(HTTPError) as raised:
                urlopen(request, timeout=2)

        self.assertEqual(raised.exception.code, 400)
        probe.assert_not_called()
        save.assert_not_called()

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
            mock.patch.object(web, "save_settings", side_effect=web.WebConfigurationError("disk full")),
        ):
            with self.assertRaises(HTTPError) as raised:
                urlopen(request, timeout=2)

        self.assertEqual(raised.exception.code, 400)
        acquired = False
        for _ in range(20):
            acquired = web.AUDIO_OPERATION_LOCK.acquire(blocking=False)
            if acquired:
                break
            threading.Event().wait(0.01)
        self.assertTrue(acquired)
        if acquired:
            web.AUDIO_OPERATION_LOCK.release()

    def test_transport_play_is_not_blocked_by_the_audio_lock(self):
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

        with (
            web.AUDIO_OPERATION_LOCK,
            mock.patch.object(web, "request_transport", return_value={"status": "playing"}),
        ):
            with urlopen(request, timeout=2) as response:
                self.assertEqual(json.load(response), {"status": "playing"})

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
