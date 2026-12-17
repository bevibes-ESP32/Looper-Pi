import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class InstallSooperLooperTests(unittest.TestCase):
    def test_liblo_compatibility_patch_includes_slconsole_callbacks(self):
        installer = (ROOT / "install-sooperlooper.sh").read_text(encoding="utf-8")

        self.assertIn('"$BUILD_DIR/source/src/slconsole.cpp"', installer)
        self.assertIn('old = b"void *data, void *user_data"', installer)
        self.assertIn('new = b"lo_message data, void *user_data"', installer)

    def test_package_plan_blocks_jack2_replacement_before_install(self):
        installer = (ROOT / "install-sooperlooper.sh").read_text(encoding="utf-8")
        simulation = installer.index("apt-get --simulate install")
        guard = installer.index("APT would replace JACK2 with JACK1")
        package_install = installer.index("apt-get install -y", guard)

        self.assertLess(simulation, guard)
        self.assertLess(guard, package_install)
        self.assertIn("Remv (jackd2|libjack-jackd2-0|libjack-jackd2-dev)", installer)
        self.assertIn("Inst (jackd1|libjack0|libjack-dev)", installer)


if __name__ == "__main__":
    unittest.main()
