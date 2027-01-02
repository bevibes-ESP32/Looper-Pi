import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "audio"))

import sooperlooper_service_guard as guard
from sooperlooper_client import (
    LoopStatus,
    SooperLooperError,
    SooperLooperStatus,
)


def make_loop(index, *, channels=2):
    return LoopStatus(
        index=index,
        state=0,
        next_state=0,
        waiting=False,
        loop_len=0.0,
        loop_pos=0.0,
        sync=False,
        mute_quantized=False,
        quantize=0,
        rec_thresh=0.0,
        round_integer_tempo=False,
        overdub_quantized=False,
        channel_count=channels,
        playback_sync=False,
    )


def make_snapshot(*, version="1.7.8", loop_count=4, loops=None):
    if loops is None:
        loops = tuple(make_loop(index) for index in range(4))
    return SooperLooperStatus(
        version=version,
        loop_count=loop_count,
        sync_source=0.0,
        loops=loops,
        eighth_per_cycle=8,
    )


class FakeClient:
    def __init__(self, snapshot=None, error=None, **kwargs):
        self.snapshot = snapshot
        self.error = error
        self.kwargs = kwargs
        self.status_calls = 0
        self.writes = []

    def status(self):
        self.status_calls += 1
        if self.error is not None:
            raise self.error
        return self.snapshot

    def hit(self, *args, **kwargs):
        self.writes.append(("hit", args, kwargs))
        raise AssertionError("The readiness guard must not hit a loop.")

    def set_controls(self, *args, **kwargs):
        self.writes.append(("set_controls", args, kwargs))
        raise AssertionError("The readiness guard must not write loop controls.")

    def set_global_controls(self, *args, **kwargs):
        self.writes.append(("set_global_controls", args, kwargs))
        raise AssertionError("The readiness guard must not write global controls.")

    def apply_sync_configuration(self, *args, **kwargs):
        self.writes.append(("apply_sync_configuration", args, kwargs))
        raise AssertionError("The readiness guard must not change SYNC.")


class ServiceGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_directory.cleanup)
        self.proc_root = Path(self.temp_directory.name)
        self.runtime_state_path = self.proc_root / "looper-pi-session.json"
        (self.proc_root / "net").mkdir()
        (self.proc_root / "net" / "udp").write_text(
            "  sl  local_address rem_address st tx_queue rx_queue tr tm->when "
            "retrnsmt uid timeout inode\n",
            encoding="ascii",
        )
        (self.proc_root / "net" / "udp6").write_text(
            "  sl  local_address rem_address st tx_queue rx_queue tr tm->when "
            "retrnsmt uid timeout inode\n",
            encoding="ascii",
        )

    @staticmethod
    def _socket_line(port, inode):
        return (
            f"  0: 0100007F:{port:04X} 00000000:0000 07 "
            f"00000000:00000000 00:00000000 00000000 1000 0 {inode}\n"
        )

    @staticmethod
    def _stat_text(start_time, state="S", process_name="sooperlooper"):
        fields = [state]
        fields.extend("0" for _ in range(18))
        fields.append(str(start_time))
        return f"123 ({process_name}) " + " ".join(fields) + "\n"

    def _add_process(
        self,
        pid,
        *,
        command="sleep",
        start_time=100,
        state="S",
        process_name="sooperlooper",
    ):
        process_path = self.proc_root / str(pid)
        process_path.mkdir()
        (process_path / "comm").write_text(command + "\n", encoding="utf-8")
        (process_path / "stat").write_text(
            self._stat_text(
                start_time,
                state=state,
                process_name=process_name,
            ),
            encoding="ascii",
        )
        return process_path

    def _add_socket_fd(self, process_path, inode, descriptor=3):
        fd_path = process_path / "fd"
        fd_path.mkdir(exist_ok=True)
        target = fd_path / str(descriptor)
        target.write_text(f"socket:[{inode}]", encoding="ascii")

    def _run_ready(
        self,
        pid,
        client,
        *,
        monotonic=None,
        sleep=None,
        timeout=0.1,
        initializer=None,
    ):
        factory = mock.Mock(return_value=client)
        with mock.patch.object(
            guard.os,
            "readlink",
            side_effect=lambda descriptor: descriptor.read_text(
                encoding="ascii"
            ),
        ):
            guard.ready(
                pid,
                proc_root=self.proc_root,
                client_factory=factory,
                monotonic=monotonic or (lambda: 0.0),
                sleep=sleep or (lambda _duration: None),
                initializer=(
                    initializer
                    if initializer is not None
                    else lambda *_args, **_kwargs: None
                ),
                runtime_state_path=self.proc_root / "looper-pi-session.json",
                timeout=timeout,
            )
        return factory

    def test_preflight_accepts_no_process_and_free_port(self):
        guard.preflight(
            proc_root=self.proc_root,
            runtime_state_path=self.runtime_state_path,
        )

    def test_preflight_invalidates_stale_runtime_state(self):
        self.runtime_state_path.write_text(
            '{"mode":"single","sync_enabled":false}\n',
            encoding="utf-8",
        )

        guard.preflight(
            proc_root=self.proc_root,
            runtime_state_path=self.runtime_state_path,
        )

        self.assertFalse(self.runtime_state_path.exists())

    def test_preflight_rejects_missing_runtime_directory(self):
        with self.assertRaisesRegex(guard.GuardUnavailable, "XDG_RUNTIME_DIR"):
            guard.preflight(
                proc_root=self.proc_root,
                runtime_state_path=None,
            )

    def test_preflight_rejects_existing_sooperlooper(self):
        self._add_process(
            123,
            command="sooperlooper",
            process_name="sooper looper (active)",
        )

        with self.assertRaisesRegex(guard.GuardConflict, "instance.*existe"):
            guard.preflight(
                proc_root=self.proc_root,
                runtime_state_path=self.runtime_state_path,
            )

    def test_preflight_ignores_zombie_sooperlooper(self):
        self._add_process(
            123,
            command="sooperlooper",
            state="Z",
            process_name="sooper looper (zombie)",
        )

        self.assertEqual(
            guard._same_user_process_pids(proc_root=self.proc_root),
            [],
        )

    def test_preflight_ignores_process_disappearing_during_inspection(self):
        self._add_process(123, command="sooperlooper")

        with mock.patch.object(
            Path,
            "read_text",
            autospec=True,
            side_effect=FileNotFoundError("process disappeared"),
        ):
            self.assertEqual(
                guard._same_user_process_pids(proc_root=self.proc_root),
                [],
            )

    def test_preflight_ignores_process_lookup_error_during_inspection(self):
        self._add_process(123, command="sooperlooper")

        with mock.patch.object(
            Path,
            "read_text",
            autospec=True,
            side_effect=ProcessLookupError("process gone"),
        ):
            self.assertEqual(
                guard._same_user_process_pids(proc_root=self.proc_root),
                [],
            )

    def test_preflight_reports_process_permission_error(self):
        self._add_process(123, command="sooperlooper")

        with mock.patch.object(
            Path,
            "read_text",
            autospec=True,
            side_effect=PermissionError("denied"),
        ):
            with self.assertRaisesRegex(
                guard.GuardInternalError,
                "Permission refusée.*123",
            ):
                guard._same_user_process_pids(proc_root=self.proc_root)

    def test_preflight_reports_process_os_error(self):
        self._add_process(123, command="sooperlooper")

        with mock.patch.object(
            Path,
            "read_text",
            autospec=True,
            side_effect=OSError("read failed"),
        ):
            with self.assertRaisesRegex(
                guard.GuardInternalError,
                "Impossible.*123.*read failed",
            ):
                guard._same_user_process_pids(proc_root=self.proc_root)

    def test_preflight_ignores_other_users_processes(self):
        self._add_process(123, command="sooperlooper")

        self.assertEqual(
            guard._same_user_process_pids(
                proc_root=self.proc_root,
                uid=-1,
            ),
            [],
        )

    def test_preflight_rejects_ipv4_port_conflict(self):
        (self.proc_root / "net" / "udp").write_text(
            "header\n" + self._socket_line(9951, 700),
            encoding="ascii",
        )

        with self.assertRaisesRegex(guard.GuardConflict, "9951.*occup"):
            guard.preflight(
                proc_root=self.proc_root,
                runtime_state_path=self.runtime_state_path,
            )

    def test_preflight_rejects_ipv6_port_conflict(self):
        (self.proc_root / "net" / "udp6").write_text(
            "header\n" + self._socket_line(9951, 701),
            encoding="ascii",
        )

        with self.assertRaisesRegex(guard.GuardConflict, "9951.*occup"):
            guard.preflight(
                proc_root=self.proc_root,
                runtime_state_path=self.runtime_state_path,
            )

    def test_preflight_timeout_is_internal_not_conflict(self):
        times = iter((0.0, 0.0, 3.0))

        with self.assertRaisesRegex(guard.GuardInternalError, "dépass"):
            guard.preflight(
                proc_root=self.proc_root,
                runtime_state_path=self.runtime_state_path,
                monotonic=lambda: next(times),
                timeout=2.0,
            )

    def test_jack_ready_accepts_required_stereo_ports(self):
        run = mock.Mock(
            return_value=subprocess.CompletedProcess(
                ["jack_lsp"],
                0,
                "\n".join(sorted(guard.REQUIRED_JACK_STEREO_PORTS)) + "\n",
                "",
            )
        )

        guard.jack_ready(run=run)

        self.assertEqual(run.call_args.kwargs["timeout"], 5.0)
        self.assertEqual(run.call_args.args[0], ["jack_lsp"])

    def test_jack_ready_rejects_missing_ports(self):
        run = mock.Mock(
            return_value=subprocess.CompletedProcess(
                ["jack_lsp"], 0, "system:capture_1\n", ""
            )
        )

        with self.assertRaisesRegex(guard.GuardUnavailable, "ports stéréo"):
            guard.jack_ready(run=run)

    def test_jack_ready_reports_command_failure(self):
        run = mock.Mock(
            return_value=subprocess.CompletedProcess(
                ["jack_lsp"], 1, "", "no JACK server"
            )
        )

        with self.assertRaisesRegex(guard.GuardUnavailable, "no JACK server"):
            guard.jack_ready(run=run)

    def test_jack_ready_reports_timeout(self):
        run = mock.Mock(
            side_effect=subprocess.TimeoutExpired(["jack_lsp"], timeout=5.0)
        )

        with self.assertRaisesRegex(guard.GuardUnavailable, "5 secondes"):
            guard.jack_ready(run=run)

    def test_ready_accepts_pid_owned_9951_and_exact_snapshot(self):
        process_path = self._add_process(123)
        self._add_socket_fd(process_path, 800)
        (self.proc_root / "net" / "udp").write_text(
            "header\n" + self._socket_line(9951, 800),
            encoding="ascii",
        )
        client = FakeClient(make_snapshot())

        factory = self._run_ready(123, client)

        factory.assert_called_once_with(
            host=guard.SOOPERLOOPER_HOST,
            port=guard.SOOPERLOOPER_PORT,
            timeout=mock.ANY,
            enable_peak_meter_updates=False,
        )
        self.assertEqual(client.status_calls, 1)
        self.assertEqual(client.writes, [])

    def test_ready_runs_backend_initializer_before_success(self):
        process_path = self._add_process(123)
        self._add_socket_fd(process_path, 800)
        (self.proc_root / "net" / "udp").write_text(
            "header\n" + self._socket_line(9951, 800),
            encoding="ascii",
        )
        initializer = mock.Mock()

        self._run_ready(
            123,
            FakeClient(make_snapshot()),
            initializer=initializer,
        )

        initializer.assert_called_once()

    def test_ready_invalidates_stale_runtime_state_before_initialization(self):
        process_path = self._add_process(123)
        self._add_socket_fd(process_path, 800)
        (self.proc_root / "net" / "udp").write_text(
            "header\n" + self._socket_line(9951, 800),
            encoding="ascii",
        )
        state_path = self.proc_root / "looper-pi-session.json"
        state_path.write_text('{"mode":"single"}\n', encoding="utf-8")

        def initializer(*_args, **_kwargs):
            self.assertFalse(state_path.exists())

        self._run_ready(
            123,
            FakeClient(make_snapshot()),
            initializer=initializer,
        )

        self.assertFalse(state_path.exists())

    def test_ready_publishes_runtime_state_after_final_pid_check(self):
        process_path = self._add_process(123, start_time=100)
        self._add_socket_fd(process_path, 800)
        (self.proc_root / "net" / "udp").write_text(
            "header\n" + self._socket_line(9951, 800),
            encoding="ascii",
        )
        controller = mock.Mock()
        initializer = mock.Mock(return_value=controller)

        self._run_ready(
            123,
            FakeClient(make_snapshot()),
            initializer=initializer,
        )

        controller.persist_runtime_state.assert_called_once_with(
            sooperlooper_pid=123,
            sooperlooper_start_time=100,
        )

    def test_ready_does_not_publish_after_pid_recycle(self):
        process_path = self._add_process(123, start_time=100)
        self._add_socket_fd(process_path, 800)
        (self.proc_root / "net" / "udp").write_text(
            "header\n" + self._socket_line(9951, 800),
            encoding="ascii",
        )
        controller = mock.Mock()
        starts = iter((100, 100, 101))

        with mock.patch.object(
            guard,
            "_proc_start_time",
            side_effect=lambda *_args: next(starts),
        ):
            with self.assertRaisesRegex(guard.GuardUnavailable, "recyclé"):
                self._run_ready(
                    123,
                    FakeClient(make_snapshot()),
                    initializer=mock.Mock(return_value=controller),
                )

        controller.persist_runtime_state.assert_not_called()

    def test_ready_does_not_publish_after_deadline(self):
        process_path = self._add_process(123)
        self._add_socket_fd(process_path, 800)
        (self.proc_root / "net" / "udp").write_text(
            "header\n" + self._socket_line(9951, 800),
            encoding="ascii",
        )
        now = [0.0]
        controller = mock.Mock()

        def slow_initializer(*_args, **_kwargs):
            now[0] = 0.2
            return controller

        with self.assertRaisesRegex(guard.GuardUnavailable, "délai"):
            self._run_ready(
                123,
                FakeClient(make_snapshot()),
                monotonic=lambda: now[0],
                initializer=slow_initializer,
                timeout=0.1,
            )

        controller.persist_runtime_state.assert_not_called()

    def test_ready_requires_runtime_directory(self):
        with self.assertRaisesRegex(guard.GuardUnavailable, "XDG_RUNTIME_DIR"):
            guard.ready(
                123,
                proc_root=self.proc_root,
                runtime_state_path=None,
                initializer=lambda *_args, **_kwargs: None,
                timeout=0.1,
            )

    def test_initialize_backend_defaults_verifies_complete_snapshot(self):
        transport_status = {
            "state": "stopped",
            "running": False,
            "frame": 0,
            "tempo": 120.0,
            "meter": "4/4",
            "metronome": {
                "sound": "Ableton",
                "volume": 37,
                "enabled": False,
            },
        }
        transport_request = mock.Mock(
            side_effect=[
                {"ok": True},
                {"ok": True},
                transport_status,
                {"ok": True},
                transport_status,
            ]
        )
        reset_result = {
            "mode": "multi",
            "sync_enabled": True,
            "sync_state": "on",
            "tracks": [
                {
                    "state": 0,
                    "loop_len": 0.0,
                    "loop_pos": 0.0,
                    "volume_percent": 100.0,
                    "pan_position": 0.5,
                }
                for _ in range(4)
            ],
        }
        controller = mock.Mock()
        controller.reset_to_startup_defaults.return_value = reset_result
        client = FakeClient(make_snapshot())

        with mock.patch.object(
            guard,
            "LooperController",
            return_value=controller,
        ) as controller_class:
            guard.initialize_backend_defaults(
                client,
                transport_request=transport_request,
                monotonic=lambda: 0.0,
            )

        controller_class.assert_called_once_with(
            client=client,
            transport_request=transport_request,
            sleep=mock.ANY,
            monotonic=mock.ANY,
            runtime_state_path=None,
        )
        controller.persist_runtime_state.assert_not_called()
        self.assertEqual(
            transport_request.call_args_list,
            [
                mock.call("prepare_play"),
                mock.call("set_settings", tempo=120.0, meter="4/4"),
                mock.call("status"),
                mock.call(
                    "set_metronome",
                    enabled=False,
                    sound="Ableton",
                    volume=37,
                ),
                mock.call("status"),
            ],
        )

    def test_initialize_backend_defaults_refuses_unconfirmed_transport(self):
        invalid_transport = {
            "state": "rolling",
            "running": True,
            "frame": 128,
            "tempo": 120.0,
            "meter": "4/4",
            "metronome": {
                "sound": "Ableton",
                "volume": 37,
                "enabled": False,
            },
        }
        transport_request = mock.Mock(
            side_effect=[
                {"ok": True},
                {"ok": True},
                invalid_transport,
                {"ok": True},
                invalid_transport,
            ]
        )
        controller = mock.Mock()
        controller.reset_to_startup_defaults.return_value = {
            "mode": "multi",
            "sync_enabled": True,
            "sync_state": "on",
            "tracks": [
                {
                    "state": 0,
                    "loop_len": 0.0,
                    "loop_pos": 0.0,
                    "volume_percent": 100.0,
                    "pan_position": 0.5,
                }
                for _ in range(4)
            ],
        }

        with mock.patch.object(
            guard,
            "LooperController",
            return_value=controller,
        ):
            with self.assertRaisesRegex(
                guard.GuardUnavailable,
                "transport.*boot",
            ):
                guard.initialize_backend_defaults(
                    FakeClient(make_snapshot()),
                    transport_request=transport_request,
                )

        controller.persist_runtime_state.assert_not_called()

    def test_proc_start_time_reports_disappeared_process_as_unavailable(self):
        self._add_process(123)

        with mock.patch.object(
            Path,
            "read_text",
            autospec=True,
            side_effect=FileNotFoundError("process disappeared"),
        ):
            with self.assertRaisesRegex(
                guard.GuardUnavailable,
                "processus SooperLooper 123 a disparu",
            ):
                guard._proc_start_time(123, self.proc_root)

    def test_ready_rejects_socket_owned_by_another_process(self):
        process_path = self._add_process(123)
        self._add_socket_fd(process_path, 999)
        (self.proc_root / "net" / "udp").write_text(
            "header\n" + self._socket_line(9951, 800),
            encoding="ascii",
        )
        client = FakeClient(make_snapshot())
        now = [0.0]

        def monotonic():
            value = now[0]
            now[0] += 0.04
            return value

        with self.assertRaisesRegex(guard.GuardUnavailable, "autre processus"):
            self._run_ready(
                123,
                client,
                monotonic=monotonic,
                sleep=lambda _duration: None,
                timeout=0.1,
            )
        self.assertEqual(client.status_calls, 0)

    def test_ready_rejects_process_displaced_to_9952(self):
        process_path = self._add_process(123)
        self._add_socket_fd(process_path, 800)
        (self.proc_root / "net" / "udp").write_text(
            "header\n" + self._socket_line(9952, 800),
            encoding="ascii",
        )
        client = FakeClient(make_snapshot())
        now = [0.0]

        def monotonic():
            value = now[0]
            now[0] += 0.04
            return value

        with self.assertRaisesRegex(guard.GuardUnavailable, "port OSC attendu"):
            self._run_ready(
                123,
                client,
                monotonic=monotonic,
                sleep=lambda _duration: None,
                timeout=0.1,
            )
        self.assertEqual(client.status_calls, 0)

    def test_ready_rejects_pid_recycled_during_check(self):
        process_path = self._add_process(123, start_time=100)
        self._add_socket_fd(process_path, 800)
        (self.proc_root / "net" / "udp").write_text(
            "header\n" + self._socket_line(9951, 800),
            encoding="ascii",
        )
        original_start_time = guard._proc_start_time
        starts = iter((100, 101))

        with mock.patch.object(
            guard, "_proc_start_time", side_effect=lambda *_args: next(starts)
        ):
            with self.assertRaisesRegex(guard.GuardUnavailable, "recycl"):
                self._run_ready(123, FakeClient(make_snapshot()))

        self.assertTrue(callable(original_start_time))

    def test_ready_accepts_only_exactly_four_loops(self):
        for loops in (
            tuple(make_loop(index) for index in range(3)),
            tuple(make_loop(index) for index in range(5)),
        ):
            with self.subTest(loop_count=len(loops)):
                with self.assertRaisesRegex(guard.GuardUnavailable, "pistes"):
                    guard._validate_snapshot(
                        make_snapshot(loop_count=len(loops), loops=loops)
                    )

        with self.assertRaisesRegex(guard.GuardUnavailable, "5.*exactement 4"):
            guard._validate_snapshot(make_snapshot(loop_count=5))

    def test_ready_rejects_wrong_loop_order(self):
        loops = tuple(make_loop(index) for index in range(4))
        loops = loops[:2] + (make_loop(4),) + loops[3:]

        with self.assertRaisesRegex(guard.GuardUnavailable, "index 2"):
            guard._validate_snapshot(make_snapshot(loops=loops))

    def test_ready_rejects_non_stereo_loop(self):
        loops = tuple(make_loop(index) for index in range(4))
        loops = (
            loops[0],
            loops[1],
            replace(loops[2], channel_count=1),
            loops[3],
        )

        with self.assertRaisesRegex(guard.GuardUnavailable, "piste 3.*1 canaux"):
            guard._validate_snapshot(make_snapshot(loops=loops))

    def test_ready_rejects_wrong_version(self):
        with self.assertRaisesRegex(guard.GuardUnavailable, "version"):
            guard._validate_snapshot(make_snapshot(version="1.7.7"))

    def test_ready_retries_incomplete_osc_until_timeout(self):
        process_path = self._add_process(123)
        self._add_socket_fd(process_path, 800)
        (self.proc_root / "net" / "udp").write_text(
            "header\n" + self._socket_line(9951, 800),
            encoding="ascii",
        )
        client = FakeClient(error=SooperLooperError("snapshot incomplet"))
        values = iter((0.0, 0.0, 0.04, 0.08, 0.12))

        with self.assertRaisesRegex(guard.GuardUnavailable, "snapshot incomplet"):
            self._run_ready(
                123,
                client,
                monotonic=lambda: next(values),
                sleep=lambda _duration: None,
                timeout=0.1,
            )
        self.assertGreater(client.status_calls, 0)
        self.assertEqual(client.writes, [])

    def test_ready_timeout_does_not_call_client_without_owned_port(self):
        process_path = self._add_process(123)
        (process_path / "fd").mkdir()
        client = FakeClient(make_snapshot())
        now = [0.0]

        def monotonic():
            value = now[0]
            now[0] += 0.04
            return value

        with self.assertRaisesRegex(guard.GuardUnavailable, "15.*15|0.1"):
            self._run_ready(
                123,
                client,
                monotonic=monotonic,
                timeout=0.1,
            )
        self.assertEqual(client.status_calls, 0)

    def test_main_keeps_internal_errors_distinct_from_conflicts(self):
        with mock.patch.object(
            guard, "preflight", side_effect=guard.GuardInternalError("boom")
        ):
            self.assertEqual(guard.main(["preflight"]), 255)

    def test_main_returns_nonzero_skip_for_durable_conflict(self):
        with mock.patch.object(
            guard, "preflight", side_effect=guard.GuardConflict("port occupé")
        ):
            self.assertEqual(guard.main(["preflight"]), 1)

    def test_main_reports_unexpected_exception_as_internal_failure(self):
        with mock.patch.object(
            guard, "preflight", side_effect=ValueError("bug")
        ):
            with mock.patch.object(guard.traceback, "print_exc") as print_exc:
                self.assertEqual(guard.main(["preflight"]), 255)
        print_exc.assert_called_once()

    def test_unit_contains_validated_service_contract(self):
        unit = (ROOT / "systemd" / "looper-pi-sooperlooper.service").read_text(
            encoding="utf-8"
        )

        expected_directives = (
            "BindsTo=looper-pi-audio.service",
            "Wants=looper-pi-transport.service",
            "After=looper-pi-audio.service looper-pi-transport.service",
            "ExecCondition=/usr/bin/python3 %h/.local/share/looper-pi/audio/"
            "sooperlooper_service_guard.py preflight",
            "ExecStartPre=/usr/bin/python3 %h/.local/share/looper-pi/audio/"
            "sooperlooper_service_guard.py jack-ready",
            "ExecStart=/usr/bin/sooperlooper -l 4 -c 2 -t 40 -p 9951 "
            "-D yes -j sooperlooper",
            "ExecStartPost=/usr/bin/python3 %h/.local/share/looper-pi/audio/"
            "sooperlooper_service_guard.py ready $MAINPID",
            "TimeoutStartSec=35",
            "KillMode=control-group",
            "Restart=on-failure",
            "WantedBy=looper-pi-audio.service",
        )
        for directive in expected_directives:
            with self.subTest(directive=directive):
                self.assertIn(directive, unit)
        self.assertNotIn("RestartPreventExitStatus=", unit)
        self.assertNotIn("Requires=", unit)
        self.assertNotIn("PartOf=", unit)

    def test_installer_wires_backend_service_runtime(self):
        installer = (ROOT / "install-looper.sh").read_text(encoding="utf-8")

        self.assertIn("sooperlooper_service_guard.py", installer)
        self.assertIn("looper_controller.py", installer)
        self.assertIn("looper-pi-sooperlooper.service", installer)
        self.assertIn(
            "systemctl --user enable looper-pi-sooperlooper.service",
            installer,
        )

    def test_guard_deadlines_match_the_startup_budget(self):
        self.assertEqual(guard.PREFLIGHT_TIMEOUT, 2.0)
        self.assertEqual(guard.JACK_READY_TIMEOUT, 5.0)
        self.assertEqual(guard.READY_TIMEOUT, 15.0)
        self.assertLess(
            guard.PREFLIGHT_TIMEOUT
            + guard.JACK_READY_TIMEOUT
            + guard.READY_TIMEOUT,
            35.0,
        )


if __name__ == "__main__":
    unittest.main()
