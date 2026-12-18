import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from audio import run_drummer


class DrummerRunnerTests(unittest.TestCase):
    def test_runtime_uses_hydrogen_offscreen_with_jack(self):
        process = Mock()
        process.poll.return_value = 0
        process.returncode = 0

        with TemporaryDirectory() as directory:
            song_path = Path(directory) / "demo.h2song"
            song_path.touch()
            options = {
                "songs": [{"id": "demo.h2song", "name": "Demo", "path": str(song_path)}],
                "kits": [{"id": "Kit", "name": "Kit", "path": str(Path(directory) / "Kit")}],
            }
            osc_client = Mock()
            with (
                patch.object(run_drummer, "_stop_requested", False),
                patch.object(run_drummer.shutil, "which", return_value="/usr/bin/hydrogen") as which,
                patch.object(run_drummer, "configure_hydrogen_osc"),
                patch.object(
                    run_drummer,
                    "load_sooperlooper_settings",
                    return_value={"global": {"tempo": 125.0}},
                ),
                patch.object(run_drummer, "discover_drummer_options", return_value=options),
                patch.object(
                    run_drummer,
                    "load_drummer_selection",
                    return_value={
                        "song": "demo.h2song",
                        "kit": "Kit",
                        "loop": True,
                        "humanization": {"swing": 20, "timing": 40, "velocity": 60},
                    },
                ),
                patch.object(
                    run_drummer,
                    "prepare_hydrogen_song",
                    return_value=Path(directory) / "prepared.h2song",
                ),
                patch.object(run_drummer, "HydrogenOscClient", return_value=osc_client),
                patch.object(run_drummer.signal, "signal"),
                patch.object(run_drummer, "connect_hydrogen_outputs"),
                patch.object(run_drummer.subprocess, "Popen", return_value=process) as popen,
            ):
                self.assertEqual(run_drummer.main(), 0)

        which.assert_called_once_with("hydrogen")
        command = popen.call_args.args[0]
        self.assertIn("--driver=jack", command)
        self.assertIn(f"--song={Path(directory) / 'prepared.h2song'}", command)
        self.assertIn("--nosplash", command)
        self.assertNotIn("--osc-port", command)
        self.assertEqual(command[-1], "--verbose=Warning")
        self.assertEqual(popen.call_args.kwargs["env"]["QT_QPA_PLATFORM"], "offscreen")
        osc_client.load_drumkit.assert_called_once_with(options["kits"][0]["path"])
        osc_client.set_loop_mode.assert_called_once_with(True)
        osc_client.set_tempo.assert_called_once_with(125.0)
        osc_client.close.assert_called_once_with()

    def test_osc_preferences_are_enabled_without_changing_other_settings(self):
        with TemporaryDirectory() as directory:
            config = Path(directory) / "hydrogen.conf"
            default_config = Path(directory) / "hydrogen.default.conf"
            config.write_text(
                "<hydrogen_preferences><audio_engine>"
                "<audio_driver>ALSA</audio_driver><jack_driver>"
                "<jack_transport_mode>NO_JACK_TRANSPORT</jack_transport_mode>"
                "<jack_timebase_enabled>false</jack_timebase_enabled>"
                "<jack_transport_mode_master>NO_JACK_TIME_MASTER</jack_transport_mode_master>"
                "</jack_driver><osc_configuration>"
                "<oscEnabled>false</oscEnabled><oscServerPort>9000</oscServerPort>"
                "</osc_configuration></audio_engine></hydrogen_preferences>",
                encoding="utf-8",
            )

            run_drummer.configure_hydrogen_osc(config, default_config)

            updated = config.read_text(encoding="utf-8")
            self.assertIn("<audio_driver>ALSA</audio_driver>", updated)
            self.assertIn("<oscEnabled>true</oscEnabled>", updated)
            self.assertIn(
                f"<oscServerPort>{run_drummer.HYDROGEN_OSC_PORT}</oscServerPort>",
                updated,
            )
            self.assertIn(
                "<jack_transport_mode>USE_JACK_TRANSPORT</jack_transport_mode>",
                updated,
            )
            self.assertIn("<jack_timebase_enabled>true</jack_timebase_enabled>", updated)
            self.assertIn(
                "<jack_transport_mode_master>USE_JACK_TIMEBASE_CONTROL</jack_transport_mode_master>",
                updated,
            )

    def test_osc_preferences_start_from_hydrogen_default_when_missing(self):
        with TemporaryDirectory() as directory:
            config = Path(directory) / ".hydrogen" / "hydrogen.conf"
            default_config = Path(directory) / "hydrogen.default.conf"
            default_config.write_text(
                "<hydrogen_preferences><audio_engine><jack_driver>"
                "<jack_transport_mode>NO_JACK_TRANSPORT</jack_transport_mode>"
                "<jack_timebase_enabled>false</jack_timebase_enabled>"
                "<jack_transport_mode_master>NO_JACK_TIME_MASTER</jack_transport_mode_master>"
                "</jack_driver><osc_configuration>"
                "<oscEnabled>false</oscEnabled><oscServerPort>9000</oscServerPort>"
                "</osc_configuration></audio_engine></hydrogen_preferences>",
                encoding="utf-8",
            )

            run_drummer.configure_hydrogen_osc(config, default_config)

            self.assertTrue(config.is_file())
            self.assertIn(
                "<oscEnabled>true</oscEnabled>",
                config.read_text(encoding="utf-8"),
            )


if __name__ == "__main__":
    unittest.main()
