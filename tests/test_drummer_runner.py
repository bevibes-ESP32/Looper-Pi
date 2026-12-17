import unittest
from unittest.mock import Mock, patch

from audio import run_drummer


class DrummerRunnerTests(unittest.TestCase):
    def test_hydrogen_verbose_level_is_passed_as_an_optional_argument(self):
        process = Mock()
        process.poll.return_value = 0
        process.returncode = 0

        with (
            patch.object(run_drummer, "_stop_requested", False),
            patch.object(run_drummer, "HYDROGEN_SONG") as song,
            patch.object(run_drummer.shutil, "which", return_value="/usr/bin/h2cli"),
            patch.object(run_drummer.signal, "signal"),
            patch.object(run_drummer, "connect_hydrogen_outputs"),
            patch.object(run_drummer.subprocess, "Popen", return_value=process) as popen,
        ):
            song.is_file.return_value = True
            self.assertEqual(run_drummer.main(), 0)

        command = popen.call_args.args[0]
        self.assertEqual(command[-1], "--verbose=Warning")


if __name__ == "__main__":
    unittest.main()
