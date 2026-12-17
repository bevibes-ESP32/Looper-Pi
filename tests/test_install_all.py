import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class InstallAllTests(unittest.TestCase):
    def test_repair_refreshes_components_without_repeating_system_preparation(self):
        installer = (ROOT / "install-all.sh").read_text(encoding="utf-8")

        self.assertIn("--repair", installer)
        self.assertIn('REFRESH_INSTALLERS=true', installer)
        self.assertIn('stage="ble-midi"', installer)
        self.assertIn("ble-midi|sooperlooper|web-interface|drummer)", installer)
        self.assertIn("Refresh installer files and resume from '$stage'", installer)
        self.assertIn("--repair cannot run during system audio preparation", installer)
        refresh_branch = installer.split(
            'if [[ "$REFRESH_INSTALLERS" != true ]]; then',
            1,
        )[1].split('mkdir -p "$CACHE_DIR"', 1)[0]
        self.assertIn("local_sources=false", refresh_branch)
        self.assertIn('download_installer "$name"', installer)
        self.assertIn(
            "install-sooperlooper.sh install-web.sh install-drummer.sh",
            installer,
        )
        self.assertIn('bash "$CACHE_DIR/install-drummer.sh" --yes', installer)
        self.assertIn(
            "systemctl --user restart looper-pi-audio.service",
            installer,
        )
