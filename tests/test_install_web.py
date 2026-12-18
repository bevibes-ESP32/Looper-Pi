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

    def test_hydrogen_install_is_separate_from_web_installer(self):
        installer = (ROOT / "install-web.sh").read_text(encoding="utf-8")

        self.assertNotIn("hydrogen", installer.lower())
        self.assertNotIn("run_drummer.py", installer)
        self.assertNotIn("looper-pi-drummer.service", installer)
