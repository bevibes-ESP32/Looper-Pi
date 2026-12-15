import subprocess
import unittest
from unittest.mock import patch

from audio import run_audio
from looper.audio import AudioSettingsError


class FakeProcess:
    def __init__(self):
        self.returncode = 0

    def poll(self):
        return self.returncode


class AudioRunnerTests(unittest.TestCase):
    def test_starts_jack_before_four_loop_sooperlooper_and_stops_jack(self):
        settings = {
            "alsa_card_id": "PODStudioUX1",
            "alsa_device": 0,
            "sample_rate": 44100,
            "period_frames": 1024,
            "periods": 2,
            "channels": 2,
            "loop_count": 4,
            "mixer_control": "",
            "mixer_value": "",
        }
        process = FakeProcess()
        with (
            patch.object(run_audio, "load_settings", return_value=settings),
            patch.object(run_audio, "configure_jack") as configure_jack,
            patch.object(run_audio, "connect_audio_routes") as connect_audio_routes,
            patch.object(run_audio, "apply_mixer_setting") as apply_mixer,
            patch.object(run_audio.signal, "signal"),
            patch.object(run_audio.subprocess, "Popen", return_value=process) as popen,
            patch.object(
                run_audio.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, stdout="started"),
            ) as run,
        ):
            result = run_audio.main()

        self.assertEqual(result, 0)
        configure_jack.assert_called_once_with(settings)
        connect_audio_routes.assert_called_once_with(settings)
        apply_mixer.assert_not_called()
        popen.assert_called_once_with(
            [
                "/usr/local/bin/sooperlooper",
                "--loopcount=4",
                "--channels=2",
                "--osc-port=9951",
            ]
        )
        self.assertEqual(
            [call.args[0] for call in run.call_args_list],
            [
                ["jack_control", "start"],
                ["jack_control", "status"],
                ["jack_control", "stop"],
            ],
        )

    def test_audio_configuration_failure_is_reported_without_starting_sooperlooper(self):
        with (
            patch.object(run_audio, "load_settings", return_value={}),
            patch.object(
                run_audio,
                "configure_jack",
                side_effect=AudioSettingsError("No audio device selected."),
            ),
            patch.object(run_audio.signal, "signal"),
            patch.object(run_audio.subprocess, "Popen") as popen,
            patch.object(run_audio.subprocess, "run") as run,
        ):
            result = run_audio.main()

        self.assertEqual(result, 1)
        popen.assert_not_called()
        run.assert_called_once_with(["jack_control", "stop"], check=True, timeout=10)

    def test_connects_each_loop_input_and_output_to_jack_system_ports(self):
        settings = {"loop_count": 4, "channels": 2}
        ports = ["system:capture_1", "system:capture_2", "system:playback_1", "system:playback_2"]
        for loop_index in range(4):
            for channel in (1, 2):
                ports.extend(
                    [
                        f"sooperlooper:loop{loop_index}_in_{channel}",
                        f"sooperlooper:loop{loop_index}_out_{channel}",
                    ]
                )
        command = run_audio.subprocess.CompletedProcess
        with patch.object(
            run_audio,
            "_jack_command",
            side_effect=[
                command(["jack_lsp"], 0, stdout="\n".join(ports)),
                command(["jack_lsp", "-c"], 0, stdout=""),
                *[
                    command(["jack_connect", "source", "destination"], 0, stdout="")
                    for _ in range(16)
                ],
            ],
        ) as jack_command:
            run_audio.connect_audio_routes(settings)

        route_calls = [call.args[0] for call in jack_command.call_args_list[2:]]
        self.assertEqual(len(route_calls), 16)
        self.assertIn(
            ["jack_connect", "system:capture_1", "sooperlooper:loop0_in_1"],
            route_calls,
        )
        self.assertIn(
            ["jack_connect", "sooperlooper:loop3_out_2", "system:playback_2"],
            route_calls,
        )


if __name__ == "__main__":
    unittest.main()
