import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class InstallAllTests(unittest.TestCase):
    def test_repair_refreshes_components_without_repeating_system_preparation(self):
        installer = (ROOT / "install-all.sh").read_text(encoding="utf-8")
        repair_branch = installer.split(
            'if [[ "$stage" == "complete" ]]; then',
            1,
        )[1].split('case "$stage" in', 1)[0]

        self.assertIn("--repair", installer)
        self.assertIn("REFRESH_INSTALLERS=true", repair_branch)
        self.assertIn('stage="ble-midi"', repair_branch)
        self.assertNotIn("run_audio_installer", repair_branch)
        self.assertIn(
            "install-sooperlooper.sh install-web.sh install-drummer.sh",
            installer,
        )
        self.assertIn('bash "$CACHE_DIR/install-drummer.sh" --yes', installer)
        self.assertIn(
            "systemctl --user restart looper-pi-audio.service",
            installer,
        )
