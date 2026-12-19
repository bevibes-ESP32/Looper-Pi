import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from looper.audio import (
    AudioSettingsError,
    apply_mixer_setting,
    configure_jack,
    discover_alsa_devices,
    save_settings,
    validate_mixer_setting,
    validate_settings,
)


class AudioSettingsTests(unittest.TestCase):
    def test_configures_separate_capture_and_playback_devices(self):
        cards = [
            {
                "id": "PODStudioUX1",
                "devices": [0],
                "playback_devices": [{"number": 0}, {"number": 1}],
            }
        ]
        settings = {
            "alsa_card_id": "PODStudioUX1",
            "alsa_device": 0,
            "alsa_output_device": 1,
            "sample_rate": 44100,
            "period_frames": 1024,
            "periods": 2,
            "channels": 2,
            "loop_count": 4,
            "mixer_control": "",
            "mixer_value": "",
            "direct_monitor": False,
        }
        with (
            patch("looper.audio.discover_alsa_devices", return_value=cards),
            patch("looper.audio._run") as run,
        ):
            configure_jack(settings)

        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn(
            ["jack_control", "dps", "capture", "hw:PODStudioUX1,0"],
            commands,
        )
        self.assertIn(
            ["jack_control", "dps", "playback", "hw:PODStudioUX1,1"],
            commands,
        )
    def test_discovers_only_full_duplex_devices(self):
        cards_file = Path(tempfile.mktemp())
        self.addCleanup(lambda: cards_file.unlink(missing_ok=True))
        cards_file.write_text(
            " 0 [USB            ]: USB-Audio - USB sound card\n"
            " 1 [PODStudioUX1   ]: USB-Audio - Line 6 UX1\n",
            encoding="utf-8",
        )

        def fake_run(arguments, timeout=5.0):
            if arguments[0] == "aplay":
                return (
                    "card 0: USB [USB sound card], device 0: USB Audio [USB Audio]\n"
                    "card 1: UX1 [Line 6 UX1], device 0: UX1 [UX1]\n"
                    "card 1: UX1 [Line 6 UX1], device 1: Extra [Extra]\n"
                )
            return "card 1: UX1 [Line 6 UX1], device 0: UX1 [UX1]\n"

        with patch("looper.audio._run", side_effect=fake_run):
            cards = discover_alsa_devices(cards_file)

        self.assertEqual([card["id"] for card in cards], ["USB", "PODStudioUX1"])
        self.assertEqual(cards[0]["devices"], [])
        self.assertEqual(cards[1]["devices"], [0])

    def test_rejects_unknown_settings_and_boolean_numbers(self):
        with self.assertRaises(AudioSettingsError):
            validate_settings({"unknown": "value"}, require_device=False)
        with self.assertRaises(AudioSettingsError):
            validate_settings({"sample_rate": True}, require_device=False)

    def test_saves_only_validated_settings_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            result = save_settings(
                path,
                {
                    "alsa_card_id": "PODStudioUX1",
                    "alsa_device": 0,
                    "alsa_output_device": 1,
                    "sample_rate": 44100,
                    "period_frames": 1024,
                    "periods": 2,
                    "channels": 2,
                    "loop_count": 4,
                    "mixer_control": "",
                    "mixer_value": "",
                    "direct_monitor": True,
                },
            )
            self.assertEqual(result["loop_count"], 4)
            self.assertEqual(result["alsa_output_device"], 1)
            self.assertTrue(result["direct_monitor"])
            self.assertTrue(path.is_file())
            self.assertIn('"loop_count": 4', path.read_text(encoding="utf-8"))
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_mixer_values_are_validated_against_discovered_control(self):
        controls = [
            {"name": "Input Source", "kind": "enum", "options": ["Line", "Mic"]},
            {"name": "Capture", "kind": "volume", "minimum": 0, "maximum": 100},
        ]
        with patch("looper.audio.list_mixer_controls", return_value=controls):
            validate_mixer_setting("PODStudioUX1", "Input Source", "Line")
            validate_mixer_setting("PODStudioUX1", "Capture", "75%")
            with self.assertRaises(AudioSettingsError):
                validate_mixer_setting("PODStudioUX1", "Input Source", "Unknown")
            with self.assertRaises(AudioSettingsError):
                validate_mixer_setting("PODStudioUX1", "Capture", "101%")

    def test_mixer_setting_passes_validated_arguments_without_a_shell(self):
        controls = [{"name": "Input Source", "kind": "enum", "options": ["Line"]}]
        with (
            patch("looper.audio.list_mixer_controls", return_value=controls),
            patch("looper.audio._run") as run,
        ):
            apply_mixer_setting("PODStudioUX1", "Input Source", "Line")

        run.assert_called_once_with(
            ["amixer", "-c", "PODStudioUX1", "sset", "Input Source", "Line"]
        )


if __name__ == "__main__":
    unittest.main()
