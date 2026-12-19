import json
import subprocess
import sys
import threading
import tempfile
import unittest
from pathlib import Path
from urllib.request import urlopen
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "audio"))
sys.path.insert(0, str(ROOT / "web"))

import audio_settings
import web


class AudioSettingsTests(unittest.TestCase):
    def test_parse_alsa_devices_extracts_card_and_device_ids(self):
        devices = audio_settings.parse_alsa_devices(
            "card 2: USB [USB Audio], device 0: USB Audio [USB Audio #0]\n"
        )

        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0]["alsa_name"], "hw:CARD=USB,DEV=0")
        self.assertEqual(devices[0]["card_number"], 2)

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
    def test_64_frame_buffer_is_selectable_in_the_configuration_page(self):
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
            "capture_controls": {"USB": []},
            "playback_controls": {"USB": []},
            "hardware_monitor_controls": [],
        }

        settings = valid_settings()
        settings["buffer_size"] = 64
        page = web.render_page(devices, settings, "token")
        command = audio_settings.build_jack_command(settings)

        self.assertIn('<option value="64" selected>64</option>', page)
        self.assertIn("64 frames est proposé", page)
        self.assertEqual(command[command.index("-p") + 1], "64")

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

    def test_mixer_controls_are_separated_by_capture_and_playback_capability(self):
        mixer_details = {
            "Capture": "Capabilities: cvolume cswitch\nCapture: 70% [70%]\n",
            "Master": "Capabilities: pvolume pswitch\nPlayback: 80% [80%]\n",
        }

        def fake_run_command(arguments):
            if arguments[-1] == "scontrols":
                return subprocess.CompletedProcess(
                    arguments,
                    0,
                    stdout="Simple mixer control 'Capture',0\n"
                    "Simple mixer control 'Master',0\n",
                    stderr="",
                )
            return subprocess.CompletedProcess(
                arguments, 0, stdout=mixer_details[arguments[-1]], stderr=""
            )

        with mock.patch.object(web, "run_command", side_effect=fake_run_command):
            capture_controls, _ = web.mixer_features("USB", "capture")
            playback_controls, _ = web.mixer_features("USB", "playback")

        self.assertEqual(capture_controls, ["Capture"])
        self.assertEqual(playback_controls, ["Master"])

    def test_parse_form_accepts_only_discovered_hardware_monitor(self):
        devices = {
            "capture_devices": [{"alsa_name": "hw:CARD=USB,DEV=0"}],
            "playback_devices": [{"alsa_name": "hw:CARD=USB,DEV=0"}],
            "capture_controls": {"USB": ["Capture"]},
            "playback_controls": {"USB": ["Master"]},
            "hardware_monitor_controls": [
                {"control": "Input Monitor", "side": "capture", "card_id": "USB"}
            ],
        }
        form = {
            "capture_device": ["hw:CARD=USB,DEV=0"],
            "playback_device": ["hw:CARD=USB,DEV=0"],
            "input_channels": ["1"],
            "output_channels": ["2"],
            "sample_rate": ["44100"],
            "buffer_size": ["512"],
            "periods": ["2"],
            "input_mixer_control": ["Capture"],
            "input_level": ["70"],
            "output_mixer_control": ["Master"],
            "output_level": ["80"],
            "software_monitor": ["on"],
            "hardware_monitor_target": ["capture|Input Monitor"],
            "hardware_monitor_enabled": ["on"],
        }

        settings = web.parse_form(form, devices)

        self.assertEqual(settings["hardware_monitor_control"], "Input Monitor")
        self.assertTrue(settings["hardware_monitor_enabled"])
        self.assertTrue(settings["software_monitor"])

    def test_parse_form_rejects_hardware_monitor_not_discovered(self):
        devices = {
            "capture_devices": [{"alsa_name": "hw:CARD=USB,DEV=0"}],
            "playback_devices": [{"alsa_name": "hw:CARD=USB,DEV=0"}],
            "capture_controls": {"USB": []},
            "playback_controls": {"USB": []},
            "hardware_monitor_controls": [],
        }
        form = {
            "capture_device": ["hw:CARD=USB,DEV=0"],
            "playback_device": ["hw:CARD=USB,DEV=0"],
            "input_channels": ["1"],
            "output_channels": ["2"],
            "sample_rate": ["44100"],
            "buffer_size": ["512"],
            "periods": ["2"],
            "input_mixer_control": [""],
            "input_level": ["100"],
            "output_mixer_control": [""],
            "output_level": ["100"],
            "hardware_monitor_target": ["capture|Not Detected"],
            "hardware_monitor_enabled": ["on"],
        }

        with self.assertRaises(web.WebConfigurationError):
            web.parse_form(form, devices)


def valid_settings():
    return {
        "capture_device": "hw:CARD=USB,DEV=0",
        "playback_device": "hw:CARD=USB,DEV=0",
        "input_channels": 2,
        "output_channels": 2,
        "sample_rate": 48000,
        "buffer_size": 256,
        "periods": 3,
        "input_mixer_control": "Capture",
        "input_level": 75,
        "output_mixer_control": "Master",
        "output_level": 80,
        "software_monitor": False,
        "hardware_monitor_control": "",
        "hardware_monitor_side": "capture",
        "hardware_monitor_enabled": False,
    }


if __name__ == "__main__":
    unittest.main()
