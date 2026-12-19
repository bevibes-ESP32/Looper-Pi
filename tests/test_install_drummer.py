import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class InstallDrummerTests(unittest.TestCase):
    def test_installer_fetches_runtime_and_service_files(self):
        installer = (ROOT / "install-drummer.sh").read_text(encoding="utf-8")
        downloads = re.findall(
            r'^fetch_file "([^"]+)" "([^"]+)"$',
            installer,
            re.MULTILINE,
        )

        self.assertEqual(
            {path for path, _ in downloads},
            {
                "audio/run_drummer.py",
                "drummer/__init__.py",
                "drummer/hydrogen.py",
                "drummer/options.py",
                "drummer/humanization.py",
                "systemd/looper-pi-drummer.service",
            },
        )
        for relative_path, marker in downloads:
            with self.subTest(path=relative_path):
                source = (ROOT / relative_path).read_text(encoding="utf-8")
                self.assertIn(marker, source)

        self.assertIn("command -v hydrogen", installer)
        self.assertNotIn("command -v h2cli", installer)
        self.assertIn(
            'sudo install -o root -g root -m 0644 "$DOWNLOAD_DIR/drummer/humanization.py"',
            installer,
        )
        self.assertIn(
            "systemctl --user enable --now looper-pi-drummer.service",
            installer,
        )
