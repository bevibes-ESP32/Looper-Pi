import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
INSTALL_ALL = ROOT / "install-all.sh"
INSTALL_WEB = ROOT / "install-web.sh"
HAS_UNPRIVILEGED_BASH = (
    os.name == "posix"
    and shutil.which("bash") is not None
    and os.geteuid() != 0
)


class WebInstallerRuntimeTests(unittest.TestCase):
    def test_web_installer_deploys_renderer_and_stylesheet(self):
        installer = INSTALL_WEB.read_text(encoding="utf-8")

        for icon_name in ("arrow-back-up", "arrow-forward-up", "eraser"):
            with self.subTest(icon=icon_name):
                self.assertIn(f"    {icon_name}\n", installer)

        assets = (
            (
                'download "web/ui.py" "$TEMP_DIR/ui.py"',
                'install -m 0644 "$TEMP_DIR/ui.py" "$app_dir/web/ui.py"',
            ),
            (
                'download "web/static/app.css" "$TEMP_DIR/app.css"',
                'install -m 0644 "$TEMP_DIR/app.css" "$app_dir/web/static/app.css"',
            ),
            (
                'download "web/static/logo-waveform.svg" "$TEMP_DIR/logo-waveform.svg"',
                'install -m 0644 "$TEMP_DIR/logo-waveform.svg" "$app_dir/web/static/logo-waveform.svg"',
            ),
            (
                'download "audio/looper_controller.py" "$TEMP_DIR/looper_controller.py"',
                'install -m 0644 "$TEMP_DIR/looper_controller.py" "$app_dir/audio/looper_controller.py"',
            ),
            (
                'download "audio/sooperlooper_client.py" "$TEMP_DIR/sooperlooper_client.py"',
                'install -m 0644 "$TEMP_DIR/sooperlooper_client.py" "$app_dir/audio/sooperlooper_client.py"',
            ),
        )
        for download_command, install_command in assets:
            with self.subTest(asset=download_command):
                self.assertIn(download_command, installer)
                self.assertIn(install_command, installer)
        self.assertIn(
            '"$TEMP_DIR/web.py" "$TEMP_DIR/ui.py" "$TEMP_DIR/looper_controller.py"',
            installer,
        )
        self.assertIn(
            '"$TEMP_DIR/sooperlooper_client.py" "$TEMP_DIR/metronome.py"',
            installer,
        )
        self.assertIn('"$TEMP_DIR/looper_controller.py"', installer)
        self.assertIn('"$TEMP_DIR/sooperlooper_client.py"', installer)


@unittest.skipUnless(
    HAS_UNPRIVILEGED_BASH,
    "installer integration tests require Bash and a non-root POSIX user",
)
class InstallAllTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.root = Path(self.temporary_directory.name)
        self.bin_directory = self.root / "bin"
        self.bin_directory.mkdir()
        self.run_log = self.root / "ran-installers.log"
        self.download_log = self.root / "downloaded-installers.log"
        self.url_log = self.root / "downloaded-urls.log"
        self.branch_log = self.root / "installer-branches.log"
        self.fake_curl = self.bin_directory / "curl"
        self.fake_curl.write_text(
            """#!/usr/bin/env bash
set -Eeuo pipefail
output=""
url=""
while (($#)); do
    if [[ "$1" == "--output" ]]; then
        output="$2"
        shift 2
    else
        if [[ "$1" == https://* ]]; then url="$1"; fi
        shift
    fi
done
[[ -n "$output" ]]
printf '%s\\n' "$url" >> "$TEST_URL_LOG"
name="${output##*/}"
if [[ "${FAIL_DOWNLOAD:-}" == "$name" ]]; then exit 22; fi
printf '%s\\n' "$name" >> "$TEST_DOWNLOAD_LOG"
{
    printf '%s\\n' '#!/usr/bin/env bash' 'set -Eeuo pipefail'
    printf 'printf "%%s\\\\n" "${LOOPER_PI_SOURCE_BRANCH:-transport-baseline}" >> "$TEST_BRANCH_LOG"\\n'
    printf 'if [[ "${FAIL_INSTALLER:-}" == "%s" ]]; then exit 9; fi\\n' "$name"
    printf 'printf "%%s\\\\n" "%s" >> "$TEST_RUN_LOG"\\n' "$name"
    printf 'if [[ "${REBOOT_INSTALLER:-}" == "%s" ]]; then exit 75; fi\\n' "$name"
} > "$output"
""",
            encoding="utf-8",
        )
        self.fake_curl.chmod(0o755)
        self.fake_sudo = self.bin_directory / "sudo"
        self.fake_sudo.write_text(
            """#!/usr/bin/env bash
if [[ "${FAIL_SUDO:-}" == true ]]; then
    exit 1
fi
exit 0
""",
            encoding="utf-8",
        )
        self.fake_sudo.chmod(0o755)
        self.environment = os.environ.copy()
        self.environment.update(
            {
                "HOME": str(self.root / "home"),
                "XDG_CACHE_HOME": str(self.root / "cache"),
                "XDG_STATE_HOME": str(self.root / "state"),
                "TEST_RUN_LOG": str(self.run_log),
                "TEST_DOWNLOAD_LOG": str(self.download_log),
                "TEST_URL_LOG": str(self.url_log),
                "TEST_BRANCH_LOG": str(self.branch_log),
                "LOOPER_PI_SOURCE_DIR": "",
                "PATH": os.pathsep.join(
                    (str(self.bin_directory), self.environment["PATH"])
                ),
            }
        )
        Path(self.environment["HOME"]).mkdir()

    def run_installer(self, *arguments, **environment):
        child_environment = self.environment.copy()
        child_environment.update(environment)
        return subprocess.run(
            ["bash", str(INSTALL_ALL), *arguments],
            cwd=ROOT,
            env=child_environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_only_runs_selected_module_without_marking_full_progress(self):
        result = self.run_installer("--only", "install-audio.sh")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.run_log.read_text(encoding="utf-8").splitlines(),
            ["install-audio.sh"],
        )
        self.assertFalse(
            (
                Path(self.environment["XDG_STATE_HOME"])
                / "looper-pi-install-all"
                / "completed-stage"
            ).exists()
        )

    def test_source_branch_selects_downloads_and_is_inherited_by_installers(self):
        result = self.run_installer(
            "--only",
            "install-audio.sh",
            LOOPER_PI_SOURCE_BRANCH="Looper",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.url_log.read_text(encoding="utf-8").splitlines(),
            [
                "https://raw.githubusercontent.com/bevibes-ESP32/Looper-Pi/Looper/install-audio.sh"
            ],
        )
        self.assertEqual(
            self.branch_log.read_text(encoding="utf-8").splitlines(),
            ["Looper"],
        )

    def test_matching_local_checkout_supplies_installer_without_network(self):
        source_directory = self.root / "local-source"
        source_directory.mkdir()
        local_installer = source_directory / "install-audio.sh"
        local_installer.write_text(
            """#!/usr/bin/env bash
set -Eeuo pipefail
printf '%s\\n' "$LOOPER_PI_SOURCE_BRANCH" >> "$TEST_BRANCH_LOG"
printf '%s\\n' 'local-install-audio.sh' >> "$TEST_RUN_LOG"
""",
            encoding="utf-8",
        )
        local_installer.chmod(0o755)
        subprocess.run(
            ["git", "init", "--quiet", "-b", "transport-baseline", str(source_directory)],
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(source_directory),
                "config",
                "user.email",
                "test@example.invalid",
            ],
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(source_directory),
                "config",
                "user.name",
                "Installer Test",
            ],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(source_directory), "add", "install-audio.sh"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(source_directory), "commit", "--quiet", "-m", "fixture"],
            check=True,
        )

        result = self.run_installer(
            "--only",
            "install-audio.sh",
            LOOPER_PI_SOURCE_DIR=str(source_directory),
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Using local installer sources", result.stdout)
        self.assertEqual(
            self.run_log.read_text(encoding="utf-8").splitlines(),
            ["local-install-audio.sh"],
        )
        self.assertEqual(
            self.branch_log.read_text(encoding="utf-8").splitlines(),
            ["transport-baseline"],
        )
        self.assertFalse(self.url_log.exists())

    def test_cache_is_not_reused_for_a_different_source_branch(self):
        first_run = self.run_installer(
            "--only",
            "install-audio.sh",
            LOOPER_PI_SOURCE_BRANCH="Looper",
        )
        self.assertEqual(first_run.returncode, 0, first_run.stderr)

        second_run = self.run_installer("--only", "install-audio.sh")

        self.assertEqual(second_run.returncode, 0, second_run.stderr)
        self.assertEqual(
            self.url_log.read_text(encoding="utf-8").splitlines(),
            [
                "https://raw.githubusercontent.com/bevibes-ESP32/Looper-Pi/Looper/install-audio.sh",
                "https://raw.githubusercontent.com/"
                "bevibes-ESP32/Looper-Pi/transport-baseline/install-audio.sh",
            ],
        )

    def test_sudo_authentication_failure_stops_before_running_installer(self):
        result = self.run_installer(
            "--only",
            "install-audio.sh",
            FAIL_SUDO="true",
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Could not authenticate sudo", result.stderr)
        self.assertFalse(self.run_log.exists())

    def test_completed_installation_does_not_prompt_for_sudo(self):
        initial_run = self.run_installer()
        self.assertEqual(initial_run.returncode, 0, initial_run.stderr)

        completed_run = self.run_installer(FAIL_SUDO="true")

        self.assertEqual(completed_run.returncode, 0, completed_run.stderr)

    def test_transport_baseline_is_the_default_source_branch(self):
        result = self.run_installer(
            "--only",
            "install-audio.sh",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.url_log.read_text(encoding="utf-8").splitlines(),
            [
                "https://raw.githubusercontent.com/"
                "bevibes-ESP32/Looper-Pi/transport-baseline/install-audio.sh"
            ],
        )
        self.assertEqual(
            self.branch_log.read_text(encoding="utf-8").splitlines(),
            ["transport-baseline"],
        )

    def test_invalid_source_branch_fails_before_network_download(self):
        result = self.run_installer(
            "--only",
            "install-audio.sh",
            LOOPER_PI_SOURCE_BRANCH="../main",
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Invalid Looper Pi source branch", result.stderr)
        self.assertFalse(self.url_log.exists())

    def test_failed_stage_resumes_after_last_successful_stage(self):
        failed_run = self.run_installer(FAIL_INSTALLER="install-transport.sh")

        self.assertNotEqual(failed_run.returncode, 0)
        progress_file = (
            Path(self.environment["XDG_STATE_HOME"])
            / "looper-pi-install-all"
            / "completed-stage"
        )
        self.assertEqual(
            progress_file.read_text(encoding="utf-8").strip(),
            "install-audio.sh",
        )

        resumed_run = self.run_installer()

        self.assertEqual(resumed_run.returncode, 0, resumed_run.stderr)
        self.assertEqual(
            self.run_log.read_text(encoding="utf-8").splitlines(),
            [
                "install-server.sh",
                "install-audio.sh",
                "install-transport.sh",
                "install-looper.sh",
                "install-drummer.sh",
                "install-web.sh",
            ],
        )

    def test_repair_refreshes_and_reruns_every_stage(self):
        initial_run = self.run_installer()
        self.assertEqual(initial_run.returncode, 0, initial_run.stderr)
        self.run_log.write_text("", encoding="utf-8")
        self.download_log.write_text("", encoding="utf-8")

        repair_run = self.run_installer("--repair")

        expected_installers = [
            "install-server.sh",
            "install-audio.sh",
            "install-transport.sh",
            "install-looper.sh",
            "install-drummer.sh",
            "install-web.sh",
        ]
        self.assertEqual(repair_run.returncode, 0, repair_run.stderr)
        self.assertEqual(
            self.download_log.read_text(encoding="utf-8").splitlines(),
            expected_installers,
        )
        self.assertEqual(
            self.run_log.read_text(encoding="utf-8").splitlines(),
            expected_installers,
        )

    def test_failed_repair_download_preserves_existing_progress(self):
        initial_run = self.run_installer()
        self.assertEqual(initial_run.returncode, 0, initial_run.stderr)
        progress_file = (
            Path(self.environment["XDG_STATE_HOME"])
            / "looper-pi-install-all"
            / "completed-stage"
        )

        repair_run = self.run_installer(
            "--repair",
            FAIL_DOWNLOAD="install-server.sh",
        )

        self.assertNotEqual(repair_run.returncode, 0)
        self.assertEqual(
            progress_file.read_text(encoding="utf-8").strip(),
            "install-web.sh",
        )

    def test_manual_reboot_request_saves_checkpoint_and_pauses(self):
        paused_run = self.run_installer(REBOOT_INSTALLER="install-audio.sh")

        self.assertEqual(paused_run.returncode, 75, paused_run.stderr)
        progress_file = (
            Path(self.environment["XDG_STATE_HOME"])
            / "looper-pi-install-all"
            / "completed-stage"
        )
        self.assertEqual(
            progress_file.read_text(encoding="utf-8").strip(),
            "install-audio.sh",
        )
        self.assertEqual(
            self.run_log.read_text(encoding="utf-8").splitlines(),
            ["install-server.sh", "install-audio.sh"],
        )

        resumed_run = self.run_installer()

        self.assertEqual(resumed_run.returncode, 0, resumed_run.stderr)
        self.assertEqual(
            self.run_log.read_text(encoding="utf-8").splitlines(),
            [
                "install-server.sh",
                "install-audio.sh",
                "install-transport.sh",
                "install-looper.sh",
                "install-drummer.sh",
                "install-web.sh",
            ],
        )


if __name__ == "__main__":
    unittest.main()
