import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class InstallWebTests(unittest.TestCase):
    def test_download_validation_markers_exist_in_source_files(self):
        installer = (ROOT / "install-web.sh").read_text(encoding="utf-8")
        downloads = re.findall(
            r'^fetch_file "([^"]+)" "([^"]+)"$',
            installer,
            re.MULTILINE,
        )

        self.assertTrue(downloads)
        for relative_path, marker in downloads:
            with self.subTest(path=relative_path):
                source = (ROOT / relative_path).read_text(encoding="utf-8")
                self.assertIn(marker, source)
        self.assertIn(
            ("drummer/options.py", "def discover_drummer_options"),
            downloads,
        )
        self.assertIn(
            ("drummer/humanization.py", "def prepare_hydrogen_song"),
            downloads,
        )
        self.assertIn(
            ("drummer/catalog.py", "def build_catalog"),
            downloads,
        )
        self.assertIn(
            ("drummer/midi_library.py", "def get_midi_library"),
            downloads,
        )
        self.assertIn(
            ("web/jack_xrun.c", "looper_xrun_create"),
            downloads,
        )
        self.assertIn(
            "static int xrun_callback(void *argument)",
            (ROOT / "web" / "jack_xrun.c").read_text(encoding="utf-8"),
        )
        self.assertIn(
            ("looper/shared_tempo.py", "def tap_shared_tempo"),
            downloads,
        )
        self.assertIn(
            ("looper/transport.py", "def request_transport"),
            downloads,
        )
        self.assertIn(
            (
                "audio/transport_coordinator.py",
                "class TransportCoordinator",
            ),
            downloads,
        )
        self.assertIn(
            (
                "systemd/looper-pi-transport.service",
                "ExecStart=/usr/bin/python3 /opt/looper-pi/audio/transport_coordinator.py",
            ),
            downloads,
        )
        self.assertIn(
            'sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/drummer/humanization.py"',
            installer,
        )
        self.assertIn(
            'sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/drummer/midi_library.py"',
            installer,
        )
        self.assertIn(
            "command -v jack_transport",
            installer,
        )
        self.assertNotIn(
            "BindsTo=looper-pi-audio.service",
            (ROOT / "systemd" / "looper-pi-transport.service").read_text(
                encoding="utf-8"
            ),
        )
        transport_unit = (
            ROOT / "systemd" / "looper-pi-transport.service"
        ).read_text(encoding="utf-8")
        self.assertNotIn("BindsTo=", transport_unit)
        self.assertNotIn("PartOf=", transport_unit)
        self.assertNotIn(
            "After=default.target",
            (ROOT / "systemd" / "looper-pi-audio.service").read_text(
                encoding="utf-8"
            ),
        )
        self.assertIn(
            "LOOPER_PI_TRANSPORT_SOCKET=/run/user/%s/looper-pi/transport.sock",
            installer,
        )

    def test_hydrogen_install_is_separate_from_web_installer(self):
        installer = (ROOT / "install-web.sh").read_text(encoding="utf-8")

        self.assertNotIn("apt-get install -y hydrogen hydrogen-data", installer)
        self.assertNotIn("run_drummer.py", installer)
        self.assertNotIn("looper-pi-drummer.service", installer)

    def test_ble_installer_deploys_shared_tempo_dependencies(self):
        installer = (ROOT / "install-ble-midi.sh").read_text(encoding="utf-8")

        downloads = {
            "looper/__init__.py": '"""Looper engine integrations."""',
            "looper/sooperlooper.py": '"""UDP OSC control client for SooperLooper."""',
            "looper/sooperlooper_settings.py": (
                '"""Persist validated SooperLooper parameters across audio-engine restarts."""'
            ),
            "looper/shared_tempo.py": (
                '"""Synchronize SooperLooper and Hydrogen to one persisted tempo."""'
            ),
        }
        for path, marker in downloads.items():
            with self.subTest(path=path):
                self.assertIn(
                    f'download_file "{path}" "$CACHE_DIR/{path}" \\\n    \'{marker}\'',
                    installer,
                )
                self.assertEqual(
                    (ROOT / path).read_text(encoding="utf-8").splitlines()[0],
                    marker,
                )
        self.assertIn(
            '/opt/looper-pi/looper/shared_tempo.py',
            installer,
        )
