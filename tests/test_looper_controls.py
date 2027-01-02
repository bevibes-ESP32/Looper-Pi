import json
import os
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import deque
from dataclasses import replace
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "audio"))

import sooperlooper_client
import sooperlooper_service_guard
from looper_controller import (
    LooperActionConflict,
    LooperController,
    LooperControlError,
    jack_bar_eighths,
    pan_controls_to_position,
    pan_position_to_controls,
    runtime_session_state_lock,
)
from sooperlooper_client import (
    GLOBAL_CONTROLS,
    LOOP_CONTROLS,
    LoopStatus,
    SooperLooperClient,
    SooperLooperError,
    SooperLooperStatus,
    PEAK_METER_RETURN_PATH,
    PEAK_METER_UPDATE_INTERVAL_MS,
    amplitude_to_db,
    decode_osc_message,
    encode_osc_message,
)


class FakeSooperLooper:
    def __init__(self, *, version="1.7.8", loop_count=4):
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.socket.bind(("127.0.0.1", 0))
        self.socket.settimeout(0.05)
        self.address = self.socket.getsockname()
        self.version = version
        self.loop_count = loop_count
        self.sync_source = -1.0
        self.sync_source_reply = None
        self.omit_sync_source = False
        self.eighth_per_cycle = 8.0
        self.omit_eighth_per_cycle = False
        self.last_sync_source_reply = None
        self.auto_update_subscriptions = {}
        self.registered_auto_updates = []
        self.auto_update_lock = threading.Lock()
        self.controls = [
            {
                "state": 0.0,
                "next_state": 0.0,
                "waiting": 0.0,
                "loop_len": 0.0,
                "loop_pos": 0.0,
                "out_peak_meter": 0.0,
                "sync": 1.0,
                "playback_sync": 1.0,
                "relative_sync": 0.0,
                "round": 0.0,
                "mute_quantized": 1.0,
                "quantize": 1.0,
                "rec_thresh": 0.0,
                "round_integer_tempo": 0.0,
                "overdub_quantized": 0.0,
                "autoset_latency": 1.0,
                "wet": 1.0,
                "pan_1": 0.0,
                "pan_2": 1.0,
                "channel_count": 2.0,
            }
            for _ in range(4)
        ]
        self.commands = queue.Queue()
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def close(self):
        self.stopped.set()
        self.thread.join(timeout=1)
        self.socket.close()

    def _serve(self):
        while not self.stopped.is_set():
            try:
                packet, _address = self.socket.recvfrom(8192)
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                path, arguments = decode_osc_message(packet)
                self._handle(path, arguments)
            except (OSError, ValueError):
                continue

    def _reply(self, return_url, return_path, arguments):
        port = urlsplit(return_url).port
        if port is not None:
            self.socket.sendto(
                encode_osc_message(return_path, arguments),
                ("127.0.0.1", port),
            )

    def _handle(self, path, arguments):
        if path == "/ping":
            return_url, return_path = arguments
            self._reply(
                return_url,
                return_path,
                (return_url, self.version, self.loop_count),
            )
            return
        if path.startswith("/sl/") and path.endswith("/register_auto_update"):
            loop_index = int(path.split("/")[2])
            control, interval, return_url, return_path = arguments
            key = (loop_index, control, return_url, return_path)
            with self.auto_update_lock:
                self.auto_update_subscriptions[key] = interval
                self.registered_auto_updates.append(key)
            return
        if path.startswith("/sl/") and path.endswith("/unregister_auto_update"):
            loop_index = int(path.split("/")[2])
            control, return_url, return_path = arguments
            key = (loop_index, control, return_url, return_path)
            with self.auto_update_lock:
                self.auto_update_subscriptions.pop(key, None)
            return
        if path == "/get":
            control, return_url, return_path = arguments
            if control == "sync_source" and not self.omit_sync_source:
                reply = (
                    self.sync_source_reply
                    if self.sync_source_reply is not None
                    else (-2, control, self.sync_source)
                )
                self.last_sync_source_reply = reply
                self._reply(return_url, return_path, reply)
            elif control == "eighth_per_cycle" and not self.omit_eighth_per_cycle:
                self._reply(
                    return_url,
                    return_path,
                    (-2, control, self.eighth_per_cycle),
                )
            return
        if path == "/set":
            control, value = arguments
            if control == "sync_source":
                self.sync_source = value
            elif control == "eighth_per_cycle":
                self.eighth_per_cycle = value
            self.commands.put((path, arguments))
            return
        if path.startswith("/sl/") and path.endswith("/get"):
            loop_index = int(path.split("/")[2])
            control, return_url, return_path = arguments
            self._reply(
                return_url,
                return_path,
                (loop_index, control, self.controls[loop_index][control]),
            )
            return
        if path.startswith("/sl/") and path.endswith("/set"):
            loop_index = int(path.split("/")[2])
            control, value = arguments
            self.controls[loop_index][control] = value
            self.commands.put((path, arguments))
            return
        self.commands.put((path, arguments))

    def send_peak_meter(self, loop_index, amplitude):
        with self.auto_update_lock:
            subscriptions = [
                key
                for key in self.auto_update_subscriptions
                if key[0] == loop_index and key[1] == "out_peak_meter"
            ]
        if not subscriptions:
            return False
        _index, _control, return_url, return_path = subscriptions[0]
        self._reply(
            return_url,
            return_path,
            (loop_index, "out_peak_meter", amplitude),
        )
        return True


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, duration):
        self.now += duration

    def advance(self, duration=0.2):
        self.now += duration


class ScriptedStatusSocket:
    def __init__(
        self,
        clock,
        *,
        send_delay=0.0,
        receive_delay=0.0,
        reply_to_ping=True,
    ):
        self.clock = clock
        self.send_delay = send_delay
        self.receive_delay = receive_delay
        self.reply_to_ping = reply_to_ping
        self.responses = deque()
        self.timeout_values = []
        self.sent_paths = []
        self.receive_calls = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def bind(self, _address):
        return None

    def getsockname(self):
        return ("127.0.0.1", 24680)

    def settimeout(self, timeout):
        self.timeout_values.append(timeout)

    @staticmethod
    def _delay(value, *args):
        return value(*args) if callable(value) else value

    @staticmethod
    def _control_value(control):
        if control == "channel_count":
            return 2.0
        if control == "eighth_per_cycle":
            return 8.0
        return 0.0

    def sendto(self, packet, _address):
        path, arguments = decode_osc_message(packet)
        self.sent_paths.append(path)
        self.clock.advance(self._delay(self.send_delay, path, arguments))
        if path == "/ping":
            if self.reply_to_ping:
                return_url, reply_path = arguments
                self.responses.append(
                    encode_osc_message(
                        reply_path,
                        (return_url, "1.7.8", 4),
                    )
                )
        else:
            if path == "/get":
                control, _return_url, reply_path = arguments
                response = (
                    -2,
                    control,
                    self._control_value(control),
                )
            else:
                loop_index = int(path.split("/")[2])
                control, _return_url, reply_path = arguments
                response = (
                    loop_index,
                    control,
                    self._control_value(control),
                )
            self.responses.append(encode_osc_message(reply_path, response))
        return len(packet)

    def recvfrom(self, _buffer_size):
        self.receive_calls += 1
        packet = self.responses[0] if self.responses else None
        self.clock.advance(
            self._delay(self.receive_delay, self.receive_calls, packet)
        )
        if packet is None:
            raise socket.timeout
        self.responses.popleft()
        return packet, ("127.0.0.1", 9951)


def make_loop(index, state=0, *, next_state=None, waiting=False, loop_len=0.0,
              loop_pos=0.0, sync=True, mute_quantized=False, quantize=1,
              rec_thresh=0.0, round_integer_tempo=False, overdub_quantized=False,
              out_peak_meter=None, wet=1.0, pan_1=0.0, pan_2=1.0,
              channel_count=2, playback_sync=True, relative_sync=False,
              round_mode=False, autoset_latency=True):
    return LoopStatus(
        index=index,
        state=state,
        next_state=state if next_state is None else next_state,
        waiting=waiting,
        loop_len=loop_len,
        loop_pos=loop_pos,
        sync=sync,
        mute_quantized=mute_quantized,
        quantize=quantize,
        rec_thresh=rec_thresh,
        round_integer_tempo=round_integer_tempo,
        overdub_quantized=overdub_quantized,
        out_peak_meter=out_peak_meter,
        wet=wet,
        pan_1=pan_1,
        pan_2=pan_2,
        channel_count=channel_count,
        playback_sync=playback_sync,
        relative_sync=relative_sync,
        round_mode=round_mode,
        autoset_latency=autoset_latency,
    )


def make_snapshot(*loops, sync_source=-1.0, peak_meter_error=None,
                  eighth_per_cycle=8):
    return SooperLooperStatus(
        "1.7.8",
        4,
        sync_source,
        tuple(loops),
        peak_meter_error,
        eighth_per_cycle,
    )


def wait_until(predicate, timeout=1.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        threading.Event().wait(0.01)
    return predicate()


def client_meter_values(client):
    with client._peak_meter_lock:
        return tuple(client._peak_meter_values)


def transport_status(state):
    running = state != "stopped"
    return {
        "state": state,
        "running": running,
        "bar": 1,
        "beat": 1,
        "tick": 0,
        "ticks_per_beat": 1920.0,
        "beats_per_bar": 4.0,
        "beat_type": 4.0,
        "beats_per_minute": 120.0,
    }


class SooperLooperOSCClientTests(unittest.TestCase):
    def setUp(self):
        self.engine = FakeSooperLooper()
        self.addCleanup(self.engine.close)

    def test_peak_meter_auto_updates_are_received_per_track_and_cleaned_up(self):
        client = SooperLooperClient(
            host=self.engine.address[0],
            port=self.engine.address[1],
            timeout=0.8,
            enable_peak_meter_updates=True,
        )
        self.addCleanup(client.close)

        initial = client.status()

        self.assertTrue(
            all(
                loop.out_peak_meter in (None, 0.0)
                for loop in initial.loops
            )
        )
        self.assertTrue(
            wait_until(lambda: len(self.engine.registered_auto_updates) == 4)
        )
        self.assertTrue(
            wait_until(lambda: client_meter_values(client) == (0.0,) * 4)
        )
        with self.engine.auto_update_lock:
            self.assertEqual(
                {
                    key[0]: self.engine.auto_update_subscriptions[key]
                    for key in self.engine.auto_update_subscriptions
                },
                {index: PEAK_METER_UPDATE_INTERVAL_MS for index in range(4)},
            )

        amplitudes = (0.1, 0.25, 0.5, 1.25)
        for loop_index, amplitude in enumerate(amplitudes):
            self.assertTrue(self.engine.send_peak_meter(loop_index, amplitude))

        def received_all_values():
            values = client_meter_values(client)
            return all(
                value is not None and abs(value - expected) < 1e-5
                for value, expected in zip(values, amplitudes)
            )

        self.assertTrue(wait_until(received_all_values))
        result = client.status()
        for loop, amplitude in zip(result.loops, amplitudes):
            with self.subTest(loop=loop.index):
                self.assertAlmostEqual(loop.out_peak_meter, amplitude, places=5)
        self.assertIsNone(result.peak_meter_error)

        client.status()
        self.assertEqual(len(self.engine.registered_auto_updates), 4)
        receiver = client._peak_meter_thread
        client.close()
        self.assertTrue(wait_until(lambda: not self.engine.auto_update_subscriptions))
        self.assertIsNotNone(receiver)
        self.assertFalse(receiver.is_alive())

    def test_peak_meter_subscription_recovers_after_temporary_status_loss(self):
        client = SooperLooperClient(
            host=self.engine.address[0],
            port=self.engine.address[1],
            timeout=0.2,
            enable_peak_meter_updates=True,
        )
        self.addCleanup(client.close)
        client.status()
        self.assertTrue(
            wait_until(lambda: len(self.engine.registered_auto_updates) == 4)
        )
        self.assertTrue(self.engine.send_peak_meter(0, 0.75))
        self.assertTrue(
            wait_until(
                lambda: client_meter_values(client)[0] is not None
            )
        )

        self.engine.omit_sync_source = True
        with self.assertRaises(SooperLooperError):
            client.status()
        with client._peak_meter_lock:
            self.assertEqual(client._peak_meter_values, [None] * 4)

        self.engine.omit_sync_source = False
        recovered = client.status()

        self.assertIsNone(recovered.peak_meter_error)
        self.assertTrue(
            wait_until(lambda: len(self.engine.registered_auto_updates) == 8)
        )
        self.assertTrue(
            wait_until(lambda: client_meter_values(client) == (0.0,) * 4)
        )
        self.assertEqual(len(self.engine.auto_update_subscriptions), 4)

    def test_peak_meter_initial_query_reports_silence_without_auto_change(self):
        client = SooperLooperClient(
            host=self.engine.address[0],
            port=self.engine.address[1],
            timeout=0.8,
            enable_peak_meter_updates=True,
        )
        self.addCleanup(client.close)
        client.status()

        self.assertTrue(
            wait_until(
                lambda: client_meter_values(client) == (0.0,) * 4
            )
        )
        result = client.status()

        self.assertEqual(
            [loop.out_peak_meter for loop in result.loops],
            [0.0] * 4,
        )

    def test_invalid_peak_meter_packets_are_ignored(self):
        client = SooperLooperClient()
        for loop_index, control, amplitude in (
            (-1, "out_peak_meter", 0.5),
            (4, "out_peak_meter", 0.5),
            (0, "loop_len", 0.5),
            (0, "out_peak_meter", -0.5),
        ):
            with self.subTest(loop_index=loop_index, control=control):
                packet = encode_osc_message(
                    PEAK_METER_RETURN_PATH,
                    (loop_index, control, amplitude),
                )
                client._process_peak_meter_packet(packet)
        with client._peak_meter_lock:
            self.assertEqual(client._peak_meter_values, [None] * 4)

    def test_peak_meter_amplitude_to_db_handles_zero_and_invalid_values(self):
        self.assertEqual(amplitude_to_db(0.0), -60.0)
        self.assertAlmostEqual(amplitude_to_db(0.5), -6.0206, places=3)
        self.assertEqual(amplitude_to_db(1.0), 0.0)
        for value in (
            -0.5,
            True,
            float("nan"),
            float("inf"),
            10**1000,
            "invalid",
        ):
            with self.subTest(value=value):
                self.assertIsNone(amplitude_to_db(value))

    def test_status_parses_native_global_sync_source_reply(self):
        self.engine.controls[0].update(
            state=4.0,
            next_state=4.0,
            loop_len=3.5,
            loop_pos=1.25,
            quantize=2.0,
            rec_thresh=0.25,
            round_integer_tempo=1.0,
            overdub_quantized=1.0,
        )
        self.engine.sync_source = 1.0
        client = SooperLooperClient(
            host=self.engine.address[0],
            port=self.engine.address[1],
            timeout=0.8,
        )

        result = client.status()

        self.assertEqual(result.version, "1.7.8")
        self.assertEqual(result.loop_count, 4)
        self.assertEqual(
            self.engine.last_sync_source_reply,
            (-2, "sync_source", 1.0),
        )
        self.assertEqual(result.sync_source, 1.0)
        self.assertEqual(len(result.loops), 4)
        self.assertEqual(result.loops[0].state, 4)
        self.assertEqual(result.loops[0].loop_len, 3.5)
        self.assertEqual(result.loops[0].loop_pos, 1.25)
        self.assertTrue(result.loops[0].sync)
        self.assertTrue(result.loops[0].mute_quantized)
        self.assertEqual(result.loops[0].quantize, 2)
        self.assertEqual(result.loops[0].rec_thresh, 0.25)
        self.assertTrue(result.loops[0].round_integer_tempo)
        self.assertTrue(result.loops[0].overdub_quantized)

    def _run_scripted_status(
        self,
        connection,
        clock,
        *,
        deadline=mock.DEFAULT,
        timeout=0.35,
    ):
        client = SooperLooperClient(timeout=timeout)
        with (
            mock.patch.object(
                sooperlooper_client.socket,
                "socket",
                return_value=connection,
            ),
            mock.patch.object(
                sooperlooper_client.time,
                "monotonic",
                side_effect=clock.monotonic,
            ),
        ):
            if deadline is mock.DEFAULT:
                return client.status()
            return client.status(deadline=deadline)

    def test_status_deadline_expires_during_ping_wait(self):
        clock = FakeClock()
        connection = ScriptedStatusSocket(
            clock,
            receive_delay=0.6,
        )

        with self.assertRaisesRegex(
            SooperLooperError,
            "Délai OSC global dépassé",
        ):
            self._run_scripted_status(connection, clock, deadline=0.5)

        self.assertEqual(connection.sent_paths, ["/ping"])
        self.assertEqual(connection.receive_calls, 1)

    def test_status_deadline_expires_during_status_sends(self):
        clock = FakeClock()
        connection = ScriptedStatusSocket(
            clock,
            send_delay=lambda path, _arguments: (
                0.0 if path == "/ping" else 0.02
            ),
        )

        with self.assertRaisesRegex(
            SooperLooperError,
            "Délai OSC global dépassé",
        ):
            self._run_scripted_status(connection, clock, deadline=1.0)

        status_sends = connection.sent_paths[1:]
        self.assertLess(len(status_sends), 4 * len(LOOP_CONTROLS) + len(GLOBAL_CONTROLS))
        self.assertEqual(connection.receive_calls, 1)

    def test_status_deadline_expires_during_status_responses(self):
        clock = FakeClock()
        connection = ScriptedStatusSocket(
            clock,
            receive_delay=lambda count, _packet: (
                0.0 if count == 1 else 0.02
            ),
        )

        with self.assertRaisesRegex(
            SooperLooperError,
            "Délai OSC global dépassé",
        ):
            self._run_scripted_status(connection, clock, deadline=1.0)

        self.assertEqual(
            len(connection.sent_paths) - 1,
            4 * len(LOOP_CONTROLS) + len(GLOBAL_CONTROLS),
        )
        self.assertLess(
            connection.receive_calls - 1,
            4 * len(LOOP_CONTROLS) + len(GLOBAL_CONTROLS),
        )

    def test_status_deadline_is_not_extended_after_slow_sends(self):
        clock = FakeClock()
        connection = ScriptedStatusSocket(
            clock,
            send_delay=lambda path, _arguments: (
                0.0 if path == "/ping" else 0.01
            ),
            receive_delay=lambda count, _packet: (
                0.0 if count == 1 else 0.01
            ),
        )

        with self.assertRaisesRegex(
            SooperLooperError,
            "Délai OSC global dépassé",
        ):
            self._run_scripted_status(connection, clock, deadline=1.0)

        self.assertGreaterEqual(clock.monotonic(), 1.0)
        self.assertTrue(all(timeout <= 1.0 for timeout in connection.timeout_values))

    def test_status_deadline_accepts_complete_exchange_before_expiration(self):
        clock = FakeClock()
        connection = ScriptedStatusSocket(
            clock,
            send_delay=0.002,
            receive_delay=0.002,
        )

        result = self._run_scripted_status(
            connection,
            clock,
            deadline=1.0,
        )

        self.assertEqual(result.loop_count, 4)
        self.assertEqual(len(result.loops), 4)
        self.assertLess(clock.monotonic(), 1.0)
        self.assertTrue(
            all(timeout <= 1.0 for timeout in connection.timeout_values)
        )

    def test_status_without_deadline_preserves_two_phase_timeouts(self):
        clock = FakeClock()
        connection = ScriptedStatusSocket(
            clock,
            send_delay=lambda path, _arguments: (
                0.1 if path == "/ping" else 0.001
            ),
            receive_delay=lambda count, _packet: (
                0.3 if count == 1 else 0.004
            ),
        )

        result = self._run_scripted_status(
            connection,
            clock,
            timeout=0.35,
        )

        self.assertEqual(result.loop_count, 4)
        self.assertGreater(clock.monotonic(), 0.7)
        self.assertEqual(connection.timeout_values[0], 0.35)

    def test_status_errors_when_no_valid_global_sync_source_reply_arrives(self):
        self.engine.omit_sync_source = True
        client = SooperLooperClient(
            host=self.engine.address[0],
            port=self.engine.address[1],
            timeout=0.2,
        )

        with self.assertRaisesRegex(
            SooperLooperError, "État OSC SooperLooper incomplet : sync_source"
        ):
            client.status()

    def test_status_rejects_incoherent_two_argument_global_reply(self):
        self.engine.sync_source_reply = ("sync_source", 1.0)
        client = SooperLooperClient(
            host=self.engine.address[0],
            port=self.engine.address[1],
            timeout=0.8,
        )

        with self.assertRaisesRegex(
            SooperLooperError, "format SooperLooper à trois arguments"
        ):
            client.status()

    def test_status_rejects_an_unverified_engine_version(self):
        client = SooperLooperClient(
            host=self.engine.address[0],
            port=self.engine.address[1],
            timeout=0.8,
        )

        for version in ("1.8.0", "1.7.80"):
            with self.subTest(version=version):
                self.engine.version = version
                with self.assertRaisesRegex(SooperLooperError, "version 1.7.8"):
                    client.status()

    def test_hit_sends_allowed_native_osc_commands_without_down_or_up(self):
        client = SooperLooperClient(
            host=self.engine.address[0],
            port=self.engine.address[1],
        )

        for command in ("record_exclusive", "undo_all"):
            with self.subTest(command=command):
                client.hit(2, command)
                path, arguments = self.engine.commands.get(timeout=1)

                self.assertEqual(path, "/sl/2/hit")
                self.assertEqual(arguments, (command,))

    def test_hit_rejects_unapproved_command_names(self):
        client = SooperLooperClient()

        with self.assertRaises(ValueError):
            client.hit(0, "quit")

    def test_set_controls_writes_native_volume_and_pan_values(self):
        client = SooperLooperClient(
            host=self.engine.address[0],
            port=self.engine.address[1],
        )

        client.set_controls(2, {"wet": 0.4, "pan_1": 0.0, "pan_2": 0.5})

        writes = {
            arguments[0]: arguments[1]
            for _ in range(3)
            for path, arguments in [self.engine.commands.get(timeout=1)]
            if path == "/sl/2/set"
        }
        self.assertAlmostEqual(writes.pop("wet"), 0.4, places=6)
        self.assertEqual(writes, {"pan_1": 0.0, "pan_2": 0.5})
        self.assertAlmostEqual(self.engine.controls[2]["wet"], 0.4)

    def test_status_reads_native_volume_pan_and_channel_controls(self):
        self.engine.controls[1].update(
            {
                "wet": 0.65,
                "pan_1": 0.5,
                "pan_2": 1.0,
                "channel_count": 2.0,
            }
        )
        client = SooperLooperClient(
            host=self.engine.address[0],
            port=self.engine.address[1],
            timeout=0.8,
        )

        track = client.status().loops[1]

        self.assertAlmostEqual(track.wet, 0.65)
        self.assertEqual(track.pan_1, 0.5)
        self.assertEqual(track.pan_2, 1.0)
        self.assertEqual(track.channel_count, 2)

    def test_status_distinguishes_round_from_round_integer_tempo(self):
        self.engine.controls[0]["round"] = 0.0
        self.engine.controls[0]["round_integer_tempo"] = 1.0
        client = SooperLooperClient(
            host=self.engine.address[0],
            port=self.engine.address[1],
            timeout=0.8,
        )

        track = client.status().loops[0]

        self.assertFalse(track.round_mode)
        self.assertTrue(track.round_integer_tempo)

    def test_status_requires_eighth_per_cycle_global_reply(self):
        self.engine.omit_eighth_per_cycle = True
        client = SooperLooperClient(
            host=self.engine.address[0],
            port=self.engine.address[1],
            timeout=0.2,
        )

        with self.assertRaisesRegex(
            SooperLooperError,
            "eighth_per_cycle",
        ):
            client.status()

    def test_status_rejects_non_integer_eighth_per_cycle(self):
        self.engine.eighth_per_cycle = 4.5
        client = SooperLooperClient(
            host=self.engine.address[0],
            port=self.engine.address[1],
            timeout=0.8,
        )

        with self.assertRaisesRegex(
            SooperLooperError,
            "eighth_per_cycle.*entier",
        ):
            client.status()

    def test_status_rejects_invalid_sync_boolean_control(self):
        self.engine.controls[0]["playback_sync"] = 2.0
        client = SooperLooperClient(
            host=self.engine.address[0],
            port=self.engine.address[1],
            timeout=0.8,
        )

        with self.assertRaisesRegex(
            SooperLooperError,
            "playback_sync.*booléenne",
        ):
            client.status()

    def test_set_controls_rejects_invalid_ranges_and_controls(self):
        client = SooperLooperClient()
        for controls in (
            {},
            {"wet": 1.01},
            {"wet": -0.01},
            {"wet": float("nan")},
            {"pan_1": True},
            {"unsupported": 0.5},
        ):
            with self.subTest(controls=controls):
                with self.assertRaises(ValueError):
                    client.set_controls(0, controls)

    def test_set_controls_reports_socket_errors(self):
        connection = mock.MagicMock()
        connection.__enter__.return_value = connection
        connection.sendto.side_effect = OSError("fake send failure")
        with mock.patch(
            "sooperlooper_client.socket.socket",
            return_value=connection,
        ):
            with self.assertRaisesRegex(
                SooperLooperError,
                "fake send failure",
            ):
                SooperLooperClient().set_controls(0, {"wet": 0.5})

    def test_apply_sync_configuration_writes_only_read_mismatches(self):
        self.engine.sync_source = -3.0
        self.engine.eighth_per_cycle = 4.0
        self.engine.controls[0].update(
            {
                "sync": 0.0,
                "playback_sync": 0.0,
                "quantize": 0.0,
                "relative_sync": 1.0,
                "round": 1.0,
            }
        )
        client = SooperLooperClient(
            host=self.engine.address[0],
            port=self.engine.address[1],
            timeout=0.8,
        )
        snapshot = client.status()

        self.assertTrue(client.apply_sync_configuration(snapshot, 8))
        commands = [self.engine.commands.get(timeout=1) for _ in range(7)]

        global_writes = {
            arguments[0]: arguments[1]
            for path, arguments in commands
            if path == "/set"
        }
        loop_writes = {
            arguments[0]: arguments[1]
            for path, arguments in commands
            if path == "/sl/0/set"
        }
        self.assertEqual(global_writes, {
            "sync_source": -1.0,
            "eighth_per_cycle": 8.0,
        })
        self.assertEqual(loop_writes, {
            "sync": 1.0,
            "playback_sync": 1.0,
            "quantize": 1.0,
            "relative_sync": 0.0,
            "round": 0.0,
        })
        confirmed = client.status()
        self.assertEqual(confirmed.sync_source, -1.0)
        self.assertEqual(confirmed.eighth_per_cycle, 8)
        self.assertTrue(confirmed.loops[0].sync)
        self.assertTrue(confirmed.loops[0].playback_sync)
        self.assertFalse(confirmed.loops[0].relative_sync)
        self.assertFalse(confirmed.loops[0].round_mode)

    def test_apply_sync_off_configuration_uses_no_sync_source(self):
        for controls in self.engine.controls:
            controls["relative_sync"] = 1.0
            controls["round"] = 1.0
        client = SooperLooperClient(
            host=self.engine.address[0],
            port=self.engine.address[1],
            timeout=0.8,
        )
        snapshot = client.status()

        self.assertTrue(
            client.apply_sync_configuration(snapshot, 8, enabled=False)
        )
        writes = [
            self.engine.commands.get(timeout=1)
            for _ in range(21)
        ]

        global_write = next(
            arguments for path, arguments in writes if path == "/set"
        )
        self.assertEqual(global_write, ("sync_source", 0.0))
        for loop_index in range(4):
            per_loop = {
                arguments[0]: arguments[1]
                for path, arguments in writes
                if path == f"/sl/{loop_index}/set"
            }
            self.assertEqual(per_loop, {
                "sync": 0.0,
                "playback_sync": 0.0,
                "quantize": 0.0,
                "relative_sync": 0.0,
                "round": 0.0,
            })

    def test_set_global_controls_rejects_invalid_sync_values(self):
        client = SooperLooperClient()
        for controls in (
            {},
            {"sync_source": -2.0},
            {"eighth_per_cycle": 0.0},
            {"eighth_per_cycle": 4.5},
            {"other": 1.0},
        ):
            with self.subTest(controls=controls):
                with self.assertRaises(ValueError):
                    client.set_global_controls(controls)

    def test_set_global_controls_reports_socket_errors(self):
        connection = mock.MagicMock()
        connection.__enter__.return_value = connection
        connection.sendto.side_effect = OSError("fake global failure")
        with mock.patch(
            "sooperlooper_client.socket.socket",
            return_value=connection,
        ):
            with self.assertRaisesRegex(
                SooperLooperError,
                "fake global failure",
            ):
                SooperLooperClient().set_global_controls({
                    "sync_source": -1.0
                })

    def test_pan_position_conversion_preserves_stereo_width(self):
        cases = (
            (0.0, (0.0, 0.0)),
            (0.25, (0.0, 0.5)),
            (0.5, (0.0, 1.0)),
            (0.75, (0.5, 1.0)),
            (1.0, (1.0, 1.0)),
        )
        for position, expected in cases:
            with self.subTest(position=position):
                controls = pan_position_to_controls(position)
                self.assertEqual(controls, expected)
                self.assertAlmostEqual(
                    pan_controls_to_position(*controls),
                    position,
                )
        for position in (-0.01, 1.01, float("inf"), True):
            with self.subTest(invalid=position):
                with self.assertRaises(ValueError):
                    pan_position_to_controls(position)


class LooperControllerTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.loops = [make_loop(index) for index in range(4)]
        self.snapshot = make_snapshot(*self.loops)
        self.hits = []
        self.transport_calls = []
        self.events = []
        self.failed_commands = set()
        self.failed_transport_commands = set()
        self.failed_control_writes = set()
        self.prearm_records = False
        self.prearmed_track = None
        self.prearmed_transfer_source = None
        self.transport_start_observations = []
        self.undo_all_result_state = 0
        self.undo_all_disables_sync = False
        self.mute_delay_reads = {}
        self.deferred_mutes = {}
        self.status_failures = 0
        self.status_reads = 0
        self.transfer_status_failures = 0
        self.transfer_delay_reads = 0
        self.transfer_never_completes = False
        self.transfer_overlaps = False
        self.pending_transfer = None
        self.exclusive_snapshots = []
        self.mix_writes = []
        self.global_writes = []
        self.client = self.FakeClient(self)

    class FakeClient:
        def __init__(self, parent):
            self.parent = parent

        def status(self):
            self.parent.status_reads += 1
            if self.parent.status_failures:
                self.parent.status_failures -= 1
                raise SooperLooperError("fake SooperLooper indisponible")
            if (
                self.parent.transfer_status_failures
                and any(command == "record_exclusive" for _, command in self.parent.hits)
            ):
                self.parent.transfer_status_failures -= 1
                raise SooperLooperError("fake état OSC incomplet après transfert")

            pending_transfer = self.parent.pending_transfer
            if pending_transfer is not None:
                source_index, target_index, remaining = pending_transfer
                if remaining is None:
                    pass
                elif remaining <= 0:
                    loops = list(self.parent.snapshot.loops)
                    loops[source_index] = replace(
                        loops[source_index],
                        state=3 if self.parent.transfer_overlaps else 4,
                        next_state=4 if self.parent.transfer_overlaps else 4,
                        waiting=self.parent.transfer_overlaps,
                    )
                    loops[target_index] = replace(
                        loops[target_index],
                        state=2,
                        next_state=2,
                        waiting=False,
                    )
                    self.parent.snapshot = make_snapshot(
                        *loops,
                        sync_source=self.parent.snapshot.sync_source,
                        eighth_per_cycle=self.parent.snapshot.eighth_per_cycle,
                    )
                    self.parent.pending_transfer = None
                else:
                    self.parent.pending_transfer = (
                        source_index,
                        target_index,
                        remaining - 1,
                    )

            loops = list(self.parent.snapshot.loops)
            for index, (remaining, target_state) in list(
                self.parent.deferred_mutes.items()
            ):
                if remaining <= 0:
                    loops[index] = replace(
                        loops[index],
                        state=target_state,
                        next_state=target_state,
                        waiting=False,
                    )
                    del self.parent.deferred_mutes[index]
                else:
                    self.parent.deferred_mutes[index] = (
                        remaining - 1,
                        target_state,
                    )
            for index, loop in enumerate(loops):
                if loop.state == 10 and loop.loop_len > 0.0:
                    loops[index] = replace(
                        loop,
                        loop_pos=(loop.loop_pos + 0.01) % loop.loop_len,
                    )
            self.parent.snapshot = make_snapshot(
                *loops,
                sync_source=self.parent.snapshot.sync_source,
                eighth_per_cycle=self.parent.snapshot.eighth_per_cycle,
            )
            return self.parent.snapshot

        def hit(self, loop_index, command):
            self.parent.hits.append((loop_index, command))
            self.parent.events.append(f"osc:{command}")
            if (loop_index, command) in self.parent.failed_commands:
                raise SooperLooperError("fake échec d’envoi OSC")

            loops = list(self.parent.snapshot.loops)
            loop = loops[loop_index]
            if command == "mute_on":
                if loop_index in self.parent.mute_delay_reads:
                    loops[loop_index] = replace(
                        loop,
                        next_state=10,
                        waiting=True,
                    )
                    self.parent.deferred_mutes[loop_index] = (
                        self.parent.mute_delay_reads.pop(loop_index),
                        10,
                    )
                elif loop.state in {0, 20}:
                    loops[loop_index] = replace(
                        loop,
                        state=20,
                        next_state=20,
                        waiting=False,
                    )
                else:
                    loops[loop_index] = replace(
                        loop,
                        state=10,
                        next_state=10,
                        waiting=False,
                    )
            elif command == "mute_off":
                if loop.state == 10:
                    target_state = 4
                elif loop.state == 20:
                    target_state = 0
                else:
                    target_state = loop.state
                loops[loop_index] = replace(
                    loop,
                    state=target_state,
                    next_state=target_state,
                    waiting=False,
                )
            elif command == "record":
                if (
                    self.parent.prearm_records
                    and loop.state in {0, 20}
                    and loop.loop_len == 0.0
                ):
                    loops[loop_index] = replace(
                        loop,
                        state=1,
                        next_state=2,
                        waiting=True,
                    )
                    self.parent.prearmed_track = loop_index
                else:
                    target_state = 4 if loop.state == 2 else 2
                    loops[loop_index] = replace(
                        loop,
                        state=target_state,
                        next_state=target_state,
                        waiting=False,
                    )
            elif command == "overdub":
                target_state = 4 if loop.state == 5 else 5
                loops[loop_index] = replace(
                    loop,
                    state=target_state,
                    next_state=target_state,
                    waiting=False,
                )
            elif command == "record_exclusive":
                sources = [
                    candidate
                    for candidate in loops
                    if candidate.index != loop_index
                    and candidate.state in {2, 5}
                ]
                if len(sources) != 1:
                    raise AssertionError("record_exclusive requires one source")
                source = sources[0]
                if self.parent.prearm_records and loop.loop_len == 0.0:
                    loops[loop_index] = replace(
                        loop,
                        state=1,
                        next_state=2,
                        waiting=True,
                    )
                    self.parent.prearmed_track = loop_index
                    self.parent.prearmed_transfer_source = source.index
                elif self.parent.transfer_never_completes:
                    loops[source.index] = replace(
                        source,
                        state=3,
                        next_state=4,
                        waiting=True,
                    )
                    loops[loop_index] = replace(
                        loop,
                        state=1,
                        next_state=2,
                        waiting=True,
                    )
                    self.parent.pending_transfer = (
                        source.index,
                        loop_index,
                        None,
                    )
                elif self.parent.transfer_delay_reads:
                    loops[source.index] = replace(
                        source,
                        state=3,
                        next_state=4,
                        waiting=True,
                    )
                    loops[loop_index] = replace(
                        loop,
                        state=1,
                        next_state=2,
                        waiting=True,
                    )
                    self.parent.pending_transfer = (
                        source.index,
                        loop_index,
                        self.parent.transfer_delay_reads,
                    )
                else:
                    loops[source.index] = replace(
                        source,
                        state=4,
                        next_state=4,
                        waiting=False,
                    )
                    loops[loop_index] = replace(
                        loop,
                        state=2,
                        next_state=2,
                        waiting=False,
                    )
            elif command == "undo_all":
                loops[loop_index] = replace(
                    loop,
                    state=self.parent.undo_all_result_state,
                    next_state=self.parent.undo_all_result_state,
                    waiting=False,
                    loop_len=0.0,
                    loop_pos=0.0,
                    sync=(
                        False
                        if self.parent.undo_all_disables_sync
                        else loop.sync
                    ),
                )
            self.parent.snapshot = make_snapshot(
                *loops,
                sync_source=self.parent.snapshot.sync_source,
                eighth_per_cycle=self.parent.snapshot.eighth_per_cycle,
            )
            if command == "record_exclusive":
                self.parent.exclusive_snapshots.append(self.parent.snapshot)

        def set_controls(self, loop_index, controls):
            for control, value in controls.items():
                if (
                    loop_index,
                    control,
                    float(value),
                ) in self.parent.failed_control_writes:
                    raise SooperLooperError("fake échec d’écriture OSC")
            loops = list(self.parent.snapshot.loops)
            updates = dict(controls)
            if "round" in updates:
                updates["round_mode"] = bool(updates.pop("round"))
            for name in (
                "sync",
                "playback_sync",
                "relative_sync",
                "mute_quantized",
                "overdub_quantized",
                "autoset_latency",
            ):
                if name in updates:
                    updates[name] = bool(updates[name])
            if "quantize" in updates:
                updates["quantize"] = int(updates["quantize"])
            loops[loop_index] = replace(loops[loop_index], **updates)
            self.parent.snapshot = make_snapshot(
                *loops,
                sync_source=self.parent.snapshot.sync_source,
                eighth_per_cycle=self.parent.snapshot.eighth_per_cycle,
            )
            self.parent.mix_writes.append((loop_index, dict(controls)))

        def set_global_controls(self, controls):
            self.parent.global_writes.append(dict(controls))
            sync_source = controls.get(
                "sync_source",
                self.parent.snapshot.sync_source,
            )
            eighth_per_cycle = controls.get(
                "eighth_per_cycle",
                self.parent.snapshot.eighth_per_cycle,
            )
            self.parent.snapshot = make_snapshot(
                *self.parent.snapshot.loops,
                sync_source=sync_source,
                eighth_per_cycle=int(eighth_per_cycle),
            )

        def apply_sync_configuration(
            self,
            snapshot,
            eighth_per_cycle,
            enabled=True,
        ):
            changed = False
            global_changes = {}
            sync_source = -1.0 if enabled else 0.0
            if snapshot.sync_source != sync_source:
                global_changes["sync_source"] = sync_source
            if enabled and snapshot.eighth_per_cycle != eighth_per_cycle:
                global_changes["eighth_per_cycle"] = float(eighth_per_cycle)
            if global_changes:
                self.set_global_controls(global_changes)
                changed = True
            target = {
                "sync": float(enabled),
                "playback_sync": float(enabled),
                "quantize": float(enabled),
                "relative_sync": 0.0,
                "round": 0.0,
            }
            for loop in snapshot.loops:
                actual = {
                    "sync": float(loop.sync),
                    "playback_sync": float(loop.playback_sync),
                    "quantize": float(loop.quantize),
                    "relative_sync": float(loop.relative_sync),
                    "round": float(loop.round_mode),
                }
                changes = {
                    control: value
                    for control, value in target.items()
                    if actual[control] != value
                }
                if changes:
                    self.set_controls(loop.index, changes)
                    changed = True
            return changed

    def make_controller(
        self,
        transport_states=(),
        sync_preferences_path=None,
    ):
        states = list(transport_states)

        def request(command):
            from transport_client import TransportClientError

            self.transport_calls.append(command)
            self.events.append(f"transport:{command}")
            if command in self.failed_transport_commands:
                raise TransportClientError(f"fake échec {command}")
            if command == "start":
                track = self.prearmed_track
                if track is not None:
                    loop = self.snapshot.loops[track]
                    self.transport_start_observations.append(
                        (loop.state, loop.waiting, loop.loop_len)
                    )
                    loops = list(self.snapshot.loops)
                    loops[track] = replace(
                        loop,
                        state=2,
                        next_state=2,
                        waiting=False,
                    )
                    self.snapshot = make_snapshot(
                        *loops,
                        sync_source=self.snapshot.sync_source,
                        eighth_per_cycle=self.snapshot.eighth_per_cycle,
                    )
                    source = self.prearmed_transfer_source
                    if source is not None:
                        loops = list(self.snapshot.loops)
                        source_loop = loops[source]
                        loops[source] = replace(
                            source_loop,
                            state=4,
                            next_state=4,
                            waiting=False,
                        )
                        self.snapshot = make_snapshot(
                            *loops,
                            sync_source=self.snapshot.sync_source,
                            eighth_per_cycle=self.snapshot.eighth_per_cycle,
                        )
                return {"ok": True}
            if command in {"play", "prepare_play", "stop"}:
                return {"ok": True}
            if states:
                return states.pop(0)
            return transport_status("rolling")

        controller = LooperController(
            client=self.client,
            transport_request=request,
            sleep=self.clock.sleep,
            monotonic=self.clock.monotonic,
            sync_preferences_path=sync_preferences_path,
        )
        controller._mode = "single"
        if sync_preferences_path is None:
            controller._desired_sync_enabled = True
            controller._sync_reconciliation_pending = True
        return controller

    def test_controller_boot_defaults_are_multi_and_sync_on(self):
        controller = LooperController(
            client=self.client,
            transport_request=lambda _command: transport_status("rolling"),
        )

        self.assertEqual(controller._mode, "multi")
        self.assertTrue(controller._desired_sync_enabled)
        self.assertTrue(controller._sync_reconciliation_pending)

    def test_runtime_session_state_restores_mode_and_sync_after_web_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "session.json"
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":123,'
                '"sooperlooper_start_time":100}\n',
                encoding="utf-8",
            )
            controller = LooperController(
                client=self.client,
                transport_request=lambda _command: transport_status("rolling"),
                runtime_state_path=state_path,
            )
            with mock.patch(
                "looper_controller.runtime_sooperlooper_matches",
                return_value=True,
            ):
                controller.set_mode("single")
                controller.set_sync_enabled(False)

            restored = LooperController(
                client=self.client,
                transport_request=lambda _command: transport_status("rolling"),
                runtime_state_path=state_path,
            )

            self.assertEqual(restored._mode, "single")
            self.assertFalse(restored._desired_sync_enabled)
            self.assertEqual(
                json.loads(state_path.read_text(encoding="utf-8")),
                {
                    "mode": "single",
                    "sync_enabled": False,
                    "sooperlooper_pid": 123,
                    "sooperlooper_start_time": 100,
                },
            )

    def test_runtime_session_state_hydrates_controller_started_before_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "session.json"
            controller = LooperController(
                client=self.client,
                transport_request=lambda _command: transport_status("rolling"),
                runtime_state_path=state_path,
            )
            proc_root = Path(directory) / "proc"
            (proc_root / "123").mkdir(parents=True)
            fields = ["S"] + ["0"] * 18 + ["100"]
            (proc_root / "123" / "stat").write_text(
                "123 (sooperlooper) " + " ".join(fields) + "\n",
                encoding="ascii",
            )
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":123,'
                '"sooperlooper_start_time":100}\n',
                encoding="utf-8",
            )

            controller.hydrate_runtime_session_state(
                state_path,
                proc_root=proc_root,
            )

            self.assertEqual(controller._runtime_sooperlooper_pid, 123)
            self.assertEqual(controller._runtime_sooperlooper_start_time, 100)
            with mock.patch(
                "looper_controller.runtime_sooperlooper_matches",
                return_value=True,
            ):
                controller.set_mode("single")
                controller.set_sync_enabled(False)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["mode"], "single")
            self.assertFalse(state["sync_enabled"])

    def test_runtime_session_hydration_rechecks_process_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "session.json"
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":123,'
                '"sooperlooper_start_time":100}\n',
                encoding="utf-8",
            )
            controller = LooperController(
                client=self.client,
                runtime_state_path=state_path,
            )

            with mock.patch(
                "looper_controller.runtime_sooperlooper_matches",
                side_effect=[True, False],
            ):
                with self.assertRaisesRegex(
                    LooperControlError,
                    "a changé pendant",
                ):
                    controller.hydrate_runtime_session_state(state_path)

            self.assertEqual(controller._runtime_sooperlooper_pid, 123)

    def test_runtime_session_state_rejects_stale_controller_write(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "session.json"
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":123,'
                '"sooperlooper_start_time":100}\n',
                encoding="utf-8",
            )
            controller = LooperController(
                client=self.client,
                transport_request=lambda _command: transport_status("rolling"),
                runtime_state_path=state_path,
            )
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":456,'
                '"sooperlooper_start_time":200}\n',
                encoding="utf-8",
            )

            with mock.patch(
                "looper_controller.runtime_sooperlooper_matches",
                return_value=True,
            ):
                with self.assertRaisesRegex(
                    LooperControlError,
                    "génération SooperLooper plus récente",
                ):
                    controller.persist_runtime_state()

            self.assertEqual(
                json.loads(state_path.read_text(encoding="utf-8"))[
                    "sooperlooper_pid"
                ],
                456,
            )

    def test_runtime_session_state_rejects_stale_mode_change(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "session.json"
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":123,'
                '"sooperlooper_start_time":100}\n',
                encoding="utf-8",
            )
            controller = LooperController(
                client=self.client,
                transport_request=lambda _command: transport_status("rolling"),
                runtime_state_path=state_path,
            )
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":456,'
                '"sooperlooper_start_time":200}\n',
                encoding="utf-8",
            )

            with mock.patch(
                "looper_controller.runtime_sooperlooper_matches",
                return_value=False,
            ):
                with self.assertRaisesRegex(
                    LooperControlError,
                    "génération SooperLooper plus récente",
                ):
                    controller.set_mode("single")

            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["mode"], "multi")
            self.assertEqual(state["sooperlooper_pid"], 456)
            self.assertEqual(controller._mode, "multi")

    def test_runtime_session_state_rejects_stale_sync_change(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "session.json"
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":123,'
                '"sooperlooper_start_time":100}\n',
                encoding="utf-8",
            )
            controller = LooperController(
                client=self.client,
                transport_request=lambda _command: transport_status("rolling"),
                runtime_state_path=state_path,
            )
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":456,'
                '"sooperlooper_start_time":200}\n',
                encoding="utf-8",
            )

            with mock.patch(
                "looper_controller.runtime_sooperlooper_matches",
                return_value=False,
            ):
                with self.assertRaisesRegex(
                    LooperControlError,
                    "génération SooperLooper plus récente",
                ):
                    controller.set_sync_enabled(False)

            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertTrue(state["sync_enabled"])
            self.assertEqual(state["sooperlooper_pid"], 456)
            self.assertTrue(controller._desired_sync_enabled)

    def test_stale_generation_rejects_all_mutating_osc_paths(self):
        scenarios = (
            ("REC", 0, lambda controller: controller.dispatch(0, "primary", "short")),
            ("PLAY", 2, lambda controller: controller.dispatch(0, "primary", "short")),
            ("OVERDUB", 4, lambda controller: controller.dispatch(0, "primary", "short")),
            ("MUTE", 4, lambda controller: controller.dispatch(0, "secondary", "short")),
            ("CLEAR", 4, lambda controller: controller.dispatch(0, "secondary", "long")),
            ("UNDO", 4, lambda controller: controller.dispatch(0, "primary", "long")),
            (
                "REDO",
                4,
                lambda controller: controller.dispatch(0, "primary", "long"),
            ),
            ("VOLUME", 4, lambda controller: controller.set_volume(0, 40)),
            ("PAN", 4, lambda controller: controller.set_pan(0, 0.75)),
        )
        for name, loop_state, operation in scenarios:
            with self.subTest(name=name):
                with tempfile.TemporaryDirectory() as directory:
                    state_path = Path(directory) / "session.json"
                    state_path.write_text(
                        '{"mode":"multi","sync_enabled":true,'
                        '"sooperlooper_pid":123,'
                        '"sooperlooper_start_time":100}\n',
                        encoding="utf-8",
                    )
                    controller = LooperController(
                        client=self.client,
                        transport_request=lambda _command: transport_status(
                            "rolling"
                        ),
                        runtime_state_path=state_path,
                    )
                    state_path.write_text(
                        '{"mode":"multi","sync_enabled":true,'
                        '"sooperlooper_pid":456,'
                        '"sooperlooper_start_time":200}\n',
                        encoding="utf-8",
                    )
                    self.snapshot = make_snapshot(
                        make_loop(0, loop_state, loop_len=4.0 if loop_state else 0.0),
                        *self.loops[1:],
                    )
                    self.hits.clear()
                    self.mix_writes.clear()
                    self.global_writes.clear()
                    self.transport_calls.clear()
                    if name == "REDO":
                        controller._next_history[0] = "redo"

                    with (
                        mock.patch(
                            "looper_controller.runtime_sooperlooper_matches",
                            return_value=True,
                        ),
                        mock.patch.object(
                            self.client,
                            "hit",
                            wraps=self.client.hit,
                        ) as hit,
                        mock.patch.object(
                            self.client,
                            "set_controls",
                            wraps=self.client.set_controls,
                        ) as set_controls,
                        mock.patch.object(
                            self.client,
                            "set_global_controls",
                            wraps=self.client.set_global_controls,
                        ) as set_global_controls,
                    ):
                        with self.assertRaisesRegex(
                            LooperControlError,
                            "génération SooperLooper plus récente",
                        ):
                            operation(controller)

                    hit.assert_not_called()
                    set_controls.assert_not_called()
                    set_global_controls.assert_not_called()
                    self.assertEqual(self.transport_calls, [])

    def test_stale_generation_rejects_sync_reconciliation_during_status(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "session.json"
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":123,'
                '"sooperlooper_start_time":100}\n',
                encoding="utf-8",
            )
            controller = LooperController(
                client=self.client,
                transport_request=lambda _command: transport_status("rolling"),
                runtime_state_path=state_path,
            )
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":456,'
                '"sooperlooper_start_time":200}\n',
                encoding="utf-8",
            )
            self.snapshot = make_snapshot(
                *[
                    make_loop(index, sync=False, quantize=0)
                    for index in range(4)
                ],
                sync_source=0.0,
            )

            with (
                mock.patch(
                    "looper_controller.runtime_sooperlooper_matches",
                    return_value=True,
                ),
                mock.patch.object(
                    self.client,
                    "apply_sync_configuration",
                    wraps=self.client.apply_sync_configuration,
                ) as apply_sync,
            ):
                with self.assertRaisesRegex(
                    LooperControlError,
                    "génération SooperLooper plus récente",
                ):
                    controller.status()

            apply_sync.assert_not_called()

    def test_runtime_session_state_allows_valid_mode_and_sync_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "session.json"
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":123,'
                '"sooperlooper_start_time":100}\n',
                encoding="utf-8",
            )
            controller = LooperController(
                client=self.client,
                transport_request=lambda _command: transport_status("rolling"),
                runtime_state_path=state_path,
            )
            with mock.patch(
                "looper_controller.runtime_sooperlooper_matches",
                return_value=True,
            ):
                controller.set_mode("single")
                controller.set_sync_enabled(False)

            self.assertEqual(
                json.loads(state_path.read_text(encoding="utf-8")),
                {
                    "mode": "single",
                    "sync_enabled": False,
                    "sooperlooper_pid": 123,
                    "sooperlooper_start_time": 100,
                },
            )

    def test_runtime_session_state_guard_can_publish_new_generation(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "session.json"
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":123,'
                '"sooperlooper_start_time":100}\n',
                encoding="utf-8",
            )
            controller = LooperController(
                client=self.client,
                transport_request=lambda _command: transport_status("rolling"),
                runtime_state_path=state_path,
            )
            state_path.unlink()

            with mock.patch(
                "looper_controller.runtime_sooperlooper_matches",
                return_value=True,
            ):
                controller.persist_runtime_state(
                    sooperlooper_pid=456,
                    sooperlooper_start_time=200,
                )

            self.assertEqual(
                json.loads(state_path.read_text(encoding="utf-8"))[
                    "sooperlooper_pid"
                ],
                456,
            )

    def test_runtime_session_state_guard_rejects_newer_published_generation(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "session.json"
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":456,'
                '"sooperlooper_start_time":200}\n',
                encoding="utf-8",
            )
            old_guard_controller = LooperController(
                client=self.client,
                runtime_state_path=state_path,
            )

            with mock.patch(
                "looper_controller.runtime_sooperlooper_matches",
                return_value=True,
            ):
                with self.assertRaisesRegex(
                    LooperControlError,
                    "génération SooperLooper plus récente",
                ):
                    old_guard_controller.persist_runtime_state(
                        sooperlooper_pid=123,
                        sooperlooper_start_time=100,
                    )

            self.assertEqual(
                json.loads(state_path.read_text(encoding="utf-8"))[
                    "sooperlooper_pid"
                ],
                456,
            )

    def test_generation_change_waits_until_sync_command_and_write_finish(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "session.json"
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":123,'
                '"sooperlooper_start_time":100}\n',
                encoding="utf-8",
            )
            old_controller = LooperController(
                client=self.client,
                transport_request=lambda _command: transport_status("rolling"),
                runtime_state_path=state_path,
            )
            new_controller = LooperController(
                client=self.client,
                transport_request=lambda _command: transport_status("rolling"),
                runtime_state_path=state_path,
            )
            command_entered = threading.Event()
            release_command = threading.Event()
            guard_done = threading.Event()
            generation = ["old"]
            command_generations = []
            errors = []
            original_apply = self.client.apply_sync_configuration

            def apply_sync(*args, **kwargs):
                command_generations.append(generation[0])
                command_entered.set()
                if not release_command.wait(2):
                    raise AssertionError("sync command release timed out")
                return original_apply(*args, **kwargs)

            def apply_old_sync():
                try:
                    old_controller.set_sync_enabled(False)
                except Exception as exc:
                    errors.append(exc)

            def publish_new_generation():
                try:
                    sooperlooper_service_guard._invalidate_runtime_state(state_path)
                    generation[0] = "new"
                    new_controller.persist_runtime_state(
                        sooperlooper_pid=456,
                        sooperlooper_start_time=200,
                    )
                except Exception as exc:
                    errors.append(exc)
                finally:
                    guard_done.set()

            with (
                mock.patch(
                    "looper_controller.runtime_sooperlooper_matches",
                    return_value=True,
                ),
                mock.patch.object(
                    self.client,
                    "apply_sync_configuration",
                    side_effect=apply_sync,
                ),
            ):
                old_thread = threading.Thread(target=apply_old_sync)
                new_thread = threading.Thread(target=publish_new_generation)
                old_thread.start()
                self.assertTrue(command_entered.wait(1))
                new_thread.start()
                self.assertFalse(guard_done.wait(0.05))
                self.assertEqual(generation, ["old"])
                release_command.set()
                old_thread.join(2)
                new_thread.join(2)

            self.assertFalse(old_thread.is_alive())
            self.assertFalse(new_thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(command_generations, ["old"])
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["sooperlooper_pid"], 456)

    def test_generation_change_cannot_interleave_validation_and_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "session.json"
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":123,'
                '"sooperlooper_start_time":100}\n',
                encoding="utf-8",
            )
            old_controller = LooperController(
                client=self.client,
                transport_request=lambda _command: transport_status("rolling"),
                runtime_state_path=state_path,
            )
            guard_controller = LooperController(
                client=self.client,
                runtime_state_path=state_path,
            )
            self.snapshot = make_snapshot(
                make_loop(0, 4, loop_len=4.0),
                *self.loops[1:],
            )
            validation_entered = threading.Event()
            release_validation = threading.Event()
            guard_done = threading.Event()
            generation = ["old"]
            hit_generations = []
            errors = []
            original_validate = old_controller._validate_runtime_state_generation
            original_hit = self.client.hit

            def validate_and_hold(*args, **kwargs):
                result = original_validate(*args, **kwargs)
                validation_entered.set()
                if not release_validation.wait(2):
                    raise AssertionError("generation validation release timed out")
                return result

            def hit_and_record(*args, **kwargs):
                hit_generations.append(generation[0])
                return original_hit(*args, **kwargs)

            def dispatch_old_generation():
                try:
                    old_controller.dispatch(0, "secondary", "short")
                except Exception as exc:
                    errors.append(exc)

            def publish_new_generation():
                try:
                    sooperlooper_service_guard._invalidate_runtime_state(state_path)
                    generation[0] = "new"
                    guard_controller.persist_runtime_state(
                        sooperlooper_pid=456,
                        sooperlooper_start_time=200,
                    )
                except Exception as exc:
                    errors.append(exc)
                finally:
                    guard_done.set()

            with (
                mock.patch(
                    "looper_controller.runtime_sooperlooper_matches",
                    return_value=True,
                ),
                mock.patch.object(
                    old_controller,
                    "_validate_runtime_state_generation",
                    side_effect=validate_and_hold,
                ),
                mock.patch.object(
                    self.client,
                    "hit",
                    side_effect=hit_and_record,
                ),
            ):
                dispatch_thread = threading.Thread(target=dispatch_old_generation)
                guard_thread = threading.Thread(target=publish_new_generation)
                dispatch_thread.start()
                self.assertTrue(validation_entered.wait(1))
                guard_thread.start()
                self.assertFalse(guard_done.wait(0.05))
                release_validation.set()
                dispatch_thread.join(2)
                guard_thread.join(2)

            self.assertFalse(dispatch_thread.is_alive())
            self.assertFalse(guard_thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(hit_generations, ["old"])
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["sooperlooper_pid"], 456)

    def test_two_controllers_serialize_musical_dispatches(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "session.json"
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":123,'
                '"sooperlooper_start_time":100}\n',
                encoding="utf-8",
            )
            first_controller = LooperController(
                client=self.client,
                transport_request=lambda _command: transport_status("rolling"),
                runtime_state_path=state_path,
            )
            second_controller = LooperController(
                client=self.client,
                transport_request=lambda _command: transport_status("rolling"),
                runtime_state_path=state_path,
            )
            self.snapshot = make_snapshot(
                make_loop(0, 4, loop_len=4.0),
                make_loop(1, 4, loop_len=4.0),
                *self.loops[2:],
            )
            first_validated = threading.Event()
            second_validated = threading.Event()
            first_hit = threading.Event()
            second_hit = threading.Event()
            release_first_hit = threading.Event()
            first_done = threading.Event()
            second_done = threading.Event()
            events = []
            errors = []
            original_first_validate = (
                first_controller._validate_runtime_state_generation
            )
            original_second_validate = (
                second_controller._validate_runtime_state_generation
            )
            original_hit = self.client.hit

            def first_validate(*args, **kwargs):
                result = original_first_validate(*args, **kwargs)
                events.append("first:validated")
                first_validated.set()
                return result

            def second_validate(*args, **kwargs):
                result = original_second_validate(*args, **kwargs)
                events.append("second:validated")
                second_validated.set()
                return result

            def hit(loop_index, command):
                event = first_hit if loop_index == 0 else second_hit
                events.append(f"{loop_index}:hit")
                event.set()
                if loop_index == 0 and not release_first_hit.wait(2):
                    raise AssertionError("first dispatch release timed out")
                return original_hit(loop_index, command)

            def first_dispatch():
                try:
                    first_controller.dispatch(0, "secondary", "short")
                    events.append("first:confirmed")
                except Exception as exc:
                    errors.append(exc)
                finally:
                    first_done.set()

            def second_dispatch():
                try:
                    second_controller.dispatch(1, "secondary", "short")
                    events.append("second:confirmed")
                except Exception as exc:
                    errors.append(exc)
                finally:
                    second_done.set()

            with (
                mock.patch(
                    "looper_controller.runtime_sooperlooper_matches",
                    return_value=True,
                ),
                mock.patch.object(
                    first_controller,
                    "_validate_runtime_state_generation",
                    side_effect=first_validate,
                ),
                mock.patch.object(
                    second_controller,
                    "_validate_runtime_state_generation",
                    side_effect=second_validate,
                ),
                mock.patch.object(self.client, "hit", side_effect=hit),
            ):
                first_thread = threading.Thread(target=first_dispatch)
                second_thread = threading.Thread(target=second_dispatch)
                first_thread.start()
                self.assertTrue(first_validated.wait(1))
                self.assertTrue(first_hit.wait(1), errors)
                second_thread.start()
                self.assertFalse(second_validated.wait(0.05))
                self.assertFalse(second_hit.is_set())
                release_first_hit.set()
                first_thread.join(2)
                second_thread.join(2)

            self.assertFalse(first_thread.is_alive())
            self.assertFalse(second_thread.is_alive())
            self.assertTrue(first_done.is_set())
            self.assertTrue(second_done.is_set())
            self.assertEqual(errors, [])
            self.assertLess(
                events.index("first:validated"),
                events.index("0:hit"),
            )
            self.assertLess(events.index("0:hit"), events.index("first:confirmed"))
            self.assertLess(
                events.index("second:validated"),
                events.index("1:hit"),
            )
            self.assertLess(
                events.index("1:hit"),
                events.index("second:confirmed"),
            )

    def test_osc_failure_releases_lock_for_second_controller(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "session.json"
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":123,'
                '"sooperlooper_start_time":100}\n',
                encoding="utf-8",
            )
            failing_controller = LooperController(
                client=self.client,
                transport_request=lambda _command: transport_status("rolling"),
                runtime_state_path=state_path,
            )
            waiting_controller = LooperController(
                client=self.client,
                transport_request=lambda _command: transport_status("rolling"),
                runtime_state_path=state_path,
            )
            self.snapshot = make_snapshot(
                make_loop(0, 4, loop_len=4.0),
                *self.loops[1:],
            )
            first_validated = threading.Event()
            first_hit = threading.Event()
            release_failure = threading.Event()
            first_failed = threading.Event()
            second_validated = threading.Event()
            second_controls = threading.Event()
            second_done = threading.Event()
            events = []
            errors = []
            original_validate = (
                failing_controller._validate_runtime_state_generation
            )
            original_second_validate = (
                waiting_controller._validate_runtime_state_generation
            )
            original_set_controls = self.client.set_controls

            def first_validate(*args, **kwargs):
                result = original_validate(*args, **kwargs)
                events.append("first:validated")
                first_validated.set()
                return result

            def second_validate(*args, **kwargs):
                result = original_second_validate(*args, **kwargs)
                events.append("second:validated")
                second_validated.set()
                return result

            def fail_hit(_loop_index, _command):
                events.append("first:hit")
                first_hit.set()
                if not release_failure.wait(2):
                    raise AssertionError("OSC failure release timed out")
                raise SooperLooperError("fake OSC failure")

            def set_controls(loop_index, controls):
                events.append("second:controls")
                second_controls.set()
                return original_set_controls(loop_index, controls)

            def fail_dispatch():
                try:
                    failing_controller.dispatch(0, "secondary", "short")
                except Exception as exc:
                    errors.append(exc)
                finally:
                    events.append("first:failed")
                    first_failed.set()

            def change_volume():
                try:
                    waiting_controller.set_volume(1, 35)
                    events.append("second:confirmed")
                except Exception as exc:
                    errors.append(exc)
                finally:
                    second_done.set()

            with (
                mock.patch(
                    "looper_controller.runtime_sooperlooper_matches",
                    return_value=True,
                ),
                mock.patch.object(
                    failing_controller,
                    "_validate_runtime_state_generation",
                    side_effect=first_validate,
                ),
                mock.patch.object(
                    waiting_controller,
                    "_validate_runtime_state_generation",
                    side_effect=second_validate,
                ),
                mock.patch.object(self.client, "hit", side_effect=fail_hit),
                mock.patch.object(
                    self.client,
                    "set_controls",
                    side_effect=set_controls,
                ),
            ):
                first_thread = threading.Thread(target=fail_dispatch)
                second_thread = threading.Thread(target=change_volume)
                first_thread.start()
                self.assertTrue(first_validated.wait(1))
                self.assertTrue(first_hit.wait(1), errors)
                second_thread.start()
                self.assertFalse(second_validated.wait(0.05))
                self.assertFalse(second_controls.is_set())
                release_failure.set()
                first_thread.join(2)
                second_thread.join(2)

            self.assertFalse(first_thread.is_alive())
            self.assertFalse(second_thread.is_alive())
            self.assertTrue(first_failed.is_set())
            self.assertTrue(second_done.is_set())
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], SooperLooperError)
            self.assertLess(
                events.index("first:hit"),
                events.index("second:controls"),
            )
            self.assertIn("second:confirmed", events)

    def test_confirmation_timeout_releases_lock_for_second_controller(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "session.json"
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":123,'
                '"sooperlooper_start_time":100}\n',
                encoding="utf-8",
            )
            timing_out_controller = LooperController(
                client=self.client,
                transport_request=lambda _command: transport_status("rolling"),
                runtime_state_path=state_path,
            )
            waiting_controller = LooperController(
                client=self.client,
                transport_request=lambda _command: transport_status("rolling"),
                runtime_state_path=state_path,
            )
            self.snapshot = make_snapshot(
                make_loop(0, 4, loop_len=4.0),
                make_loop(1, 4, loop_len=4.0),
                *self.loops[2:],
            )
            first_controls = threading.Event()
            second_validated = threading.Event()
            second_controls = threading.Event()
            first_done = threading.Event()
            second_done = threading.Event()
            errors = []
            original_second_validate = (
                waiting_controller._validate_runtime_state_generation
            )
            original_set_controls = self.client.set_controls

            def set_controls(loop_index, controls):
                if "wet" in controls:
                    first_controls.set()
                    return
                second_controls.set()
                return original_set_controls(loop_index, controls)

            def second_validate(*args, **kwargs):
                result = original_second_validate(*args, **kwargs)
                second_validated.set()
                return result

            def change_volume_without_confirmation():
                try:
                    timing_out_controller.set_volume(0, 35)
                except Exception as exc:
                    errors.append(exc)
                finally:
                    first_done.set()

            def change_pan():
                try:
                    waiting_controller.set_pan(1, 0.75)
                except Exception as exc:
                    errors.append(exc)
                finally:
                    second_done.set()

            with (
                mock.patch(
                    "looper_controller.runtime_sooperlooper_matches",
                    return_value=True,
                ),
                mock.patch.object(
                    waiting_controller,
                    "_validate_runtime_state_generation",
                    side_effect=second_validate,
                ),
                mock.patch.object(
                    self.client,
                    "set_controls",
                    side_effect=set_controls,
                ),
            ):
                first_thread = threading.Thread(
                    target=change_volume_without_confirmation
                )
                second_thread = threading.Thread(target=change_pan)
                first_thread.start()
                self.assertTrue(first_controls.wait(1))
                second_thread.start()
                self.assertFalse(second_validated.wait(0.1))
                self.assertFalse(second_controls.is_set())
                first_thread.join(3)
                second_thread.join(3)

            self.assertFalse(first_thread.is_alive())
            self.assertFalse(second_thread.is_alive())
            self.assertTrue(first_done.is_set())
            self.assertTrue(second_done.is_set())
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], LooperControlError)
            self.assertEqual(self.snapshot.loops[0].wet, 1.0)
            self.assertAlmostEqual(self.snapshot.loops[1].pan_1, 0.5)
            self.assertAlmostEqual(self.snapshot.loops[1].pan_2, 1.0)

    def test_generation_change_cannot_interleave_with_runtime_replace(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "session.json"
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":123,'
                '"sooperlooper_start_time":100}\n',
                encoding="utf-8",
            )
            web_controller = LooperController(
                client=self.client,
                runtime_state_path=state_path,
            )
            guard_controller = LooperController(
                client=self.client,
                runtime_state_path=state_path,
            )
            replace_entered = threading.Event()
            release_replace = threading.Event()
            guard_done = threading.Event()
            errors = []
            real_replace = os.replace
            blocked = [False]

            def blocking_replace(source, destination):
                if not blocked[0]:
                    blocked[0] = True
                    replace_entered.set()
                    if not release_replace.wait(2):
                        raise AssertionError("runtime replace release timed out")
                return real_replace(source, destination)

            def web_write():
                try:
                    web_controller.persist_runtime_state()
                except Exception as exc:
                    errors.append(exc)

            def guard_publish():
                try:
                    sooperlooper_service_guard._invalidate_runtime_state(state_path)
                    guard_controller.persist_runtime_state(
                        sooperlooper_pid=456,
                        sooperlooper_start_time=200,
                    )
                except Exception as exc:
                    errors.append(exc)
                finally:
                    guard_done.set()

            with (
                mock.patch(
                    "looper_controller.runtime_sooperlooper_matches",
                    return_value=True,
                ),
                mock.patch(
                    "looper_controller.os.replace",
                    side_effect=blocking_replace,
                ),
            ):
                web_thread = threading.Thread(target=web_write)
                guard_thread = threading.Thread(target=guard_publish)
                web_thread.start()
                self.assertTrue(replace_entered.wait(1))
                guard_thread.start()
                self.assertFalse(guard_done.wait(0.05))
                release_replace.set()
                web_thread.join(2)
                guard_thread.join(2)

            self.assertFalse(web_thread.is_alive())
            self.assertFalse(guard_thread.is_alive())
            self.assertEqual(errors, [])
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["sooperlooper_pid"], 456)
            self.assertEqual(state["sooperlooper_start_time"], 200)

    def test_mode_and_sync_writes_are_serialized(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "session.json"
            state_path.write_text(
                '{"mode":"multi","sync_enabled":true,'
                '"sooperlooper_pid":123,'
                '"sooperlooper_start_time":100}\n',
                encoding="utf-8",
            )
            controller = LooperController(
                client=self.client,
                transport_request=lambda _command: transport_status("rolling"),
                runtime_state_path=state_path,
            )
            replace_entered = threading.Event()
            release_replace = threading.Event()
            errors = []
            real_replace = os.replace
            blocked = [False]

            def blocking_replace(source, destination):
                if not blocked[0]:
                    blocked[0] = True
                    replace_entered.set()
                    if not release_replace.wait(2):
                        raise AssertionError("runtime replace release timed out")
                return real_replace(source, destination)

            def change_mode():
                try:
                    controller.set_mode("single")
                except Exception as exc:
                    errors.append(exc)

            def change_sync():
                try:
                    controller.set_sync_enabled(False)
                except Exception as exc:
                    errors.append(exc)

            with (
                mock.patch(
                    "looper_controller.runtime_sooperlooper_matches",
                    return_value=True,
                ),
                mock.patch(
                    "looper_controller.os.replace",
                    side_effect=blocking_replace,
                ),
                mock.patch.object(
                    self.client,
                    "apply_sync_configuration",
                    wraps=self.client.apply_sync_configuration,
                ) as apply_sync,
            ):
                mode_thread = threading.Thread(target=change_mode)
                sync_thread = threading.Thread(target=change_sync)
                mode_thread.start()
                self.assertTrue(replace_entered.wait(1))
                sync_thread.start()
                self.assertFalse(apply_sync.called)
                release_replace.set()
                mode_thread.join(2)
                sync_thread.join(2)

            self.assertFalse(mode_thread.is_alive())
            self.assertFalse(sync_thread.is_alive())
            self.assertEqual(errors, [])
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["mode"], "single")
            self.assertFalse(state["sync_enabled"])

    def test_runtime_lock_is_released_when_process_exits(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "session.json"
            script = "\n".join(
                (
                    "import os",
                    "import sys",
                    "from pathlib import Path",
                    f"sys.path.insert(0, {str(ROOT / 'audio')!r})",
                    "from looper_controller import runtime_session_state_lock",
                    "with runtime_session_state_lock(Path(sys.argv[1])):",
                    "    print('locked', flush=True)",
                    "    os._exit(7)",
                )
            )
            child = subprocess.Popen(
                [sys.executable, "-c", script, str(state_path)],
                stdout=subprocess.PIPE,
                text=True,
            )
            self.assertEqual(child.stdout.readline().strip(), "locked")
            child.stdout.close()
            child.wait(timeout=3)
            acquired = threading.Event()

            def acquire_after_child_exit():
                with runtime_session_state_lock(state_path):
                    acquired.set()

            acquire_thread = threading.Thread(target=acquire_after_child_exit)
            acquire_thread.start()
            self.assertTrue(acquired.wait(2))
            acquire_thread.join(2)
            self.assertFalse(acquire_thread.is_alive())

    def test_reset_to_startup_defaults_clears_and_reconciles_all_loops(self):
        controller = self.make_controller([transport_status("rolling")])
        self.snapshot = make_snapshot(
            make_loop(0, 4, loop_len=12.0, loop_pos=3.0),
            make_loop(1, 2, loop_len=4.0, wet=0.5),
            make_loop(2, 10, loop_len=6.0),
            make_loop(3, 0, autoset_latency=False),
            sync_source=0.0,
            eighth_per_cycle=16,
        )
        result = controller.reset_to_startup_defaults()

        self.assertEqual(
        self.hits,
        [(0, "undo_all"), (1, "undo_all"), (2, "undo_all"), (3, "undo_all")],
        )
        self.assertEqual(controller._mode, "multi")
        self.assertTrue(result["sync_enabled"])
        self.assertEqual(result["eighth_per_cycle"], 8)
        self.assertTrue(
        all(
            track["state"] in {0, 20}
            and track["loop_len"] == 0.0
            and track["loop_pos"] == 0.0
            and track["volume_percent"] == 100.0
            and track["pan_position"] == 0.5
            for track in result["tracks"]
        )
        )
        self.assertTrue(
        all(loop.autoset_latency for loop in self.snapshot.loops)
        )
        self.assertEqual(controller._next_history, ["undo"] * 4)

    def test_empty_record_starts_stopped_transport_once_then_sends_record(self):
        self.prearm_records = True
        controller = self.make_controller(
            [
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("rolling"),
            ]
        )

        result = controller.dispatch(0, "primary", "short")

        self.assertEqual(
            self.transport_calls,
            ["status", "status", "prepare_play", "status", "start", "status"],
        )
        self.assertEqual(self.hits, [(0, "record")])
        self.assertLess(
            self.events.index("transport:prepare_play"),
            self.events.index("osc:record"),
        )
        self.assertLess(
            self.events.index("osc:record"),
            self.events.index("transport:start"),
        )
        self.assertEqual(self.transport_start_observations, [(1, True, 0.0)])
        self.assertEqual(self.snapshot.loops[0].state, 2)
        self.assertIn("attente de confirmation", result["message"])

    def test_quantized_first_record_prearms_all_supported_meters(self):
        for meter, tempo, beats_per_bar, beat_type, expected_eighths in (
            ("4/4", 60.0, 4.0, 4.0, 8),
            ("3/4", 90.0, 3.0, 4.0, 6),
            ("6/8", 90.0, 6.0, 8.0, 12),
            ("12/8", 120.0, 12.0, 8.0, 24),
        ):
            with self.subTest(meter=meter, tempo=tempo):
                self.snapshot = make_snapshot(
                    *[make_loop(index) for index in range(4)],
                    eighth_per_cycle=expected_eighths,
                )
                self.hits = []
                self.transport_calls = []
                self.events = []
                self.transport_start_observations = []
                self.prearm_records = True
                self.prearmed_track = None
                stopped = transport_status("stopped")
                stopped.update(
                    {
                        "beats_per_bar": beats_per_bar,
                        "beat_type": beat_type,
                        "beats_per_minute": tempo,
                    }
                )
                controller = self.make_controller(
                    [
                        stopped,
                        stopped,
                        stopped,
                        transport_status("rolling"),
                    ]
                )

                controller.dispatch(0, "primary", "short")

                self.assertEqual(
                    self.transport_calls,
                    [
                        "status",
                        "status",
                        "prepare_play",
                        "status",
                        "start",
                        "status",
                    ],
                )
                self.assertEqual(
                    self.events.index("osc:record"),
                    self.events.index("transport:prepare_play") + 1,
                )
                self.assertLess(
                    self.events.index("osc:record"),
                    self.events.index("transport:start"),
                )
                self.assertEqual(
                    self.transport_start_observations,
                    [(1, True, 0.0)],
                )
                self.assertEqual(self.snapshot.loops[0].state, 2)
                self.assertEqual(
                    self.snapshot.eighth_per_cycle,
                    expected_eighths,
                )

    def test_sync_off_preserves_start_then_record_order(self):
        self.snapshot = make_snapshot(
            *[
                make_loop(
                    index,
                    sync=False,
                    playback_sync=False,
                    quantize=0,
                )
                for index in range(4)
            ],
            sync_source=0.0,
        )
        controller = self.make_controller(
            [
                transport_status("stopped"),
                transport_status("rolling"),
            ]
        )
        controller._desired_sync_enabled = False
        controller._sync_reconciliation_pending = True

        controller.dispatch(0, "primary", "short")

        self.assertEqual(
            self.transport_calls,
            ["status", "play", "status"],
        )
        self.assertLess(
            self.events.index("transport:play"),
            self.events.index("osc:record"),
        )
        self.assertEqual(self.transport_start_observations, [])

    def test_single_transfer_sync_off_preserves_start_then_record_order(self):
        self.snapshot = make_snapshot(
            make_loop(
                0,
                2,
                loop_len=4.0,
                sync=False,
                playback_sync=False,
                quantize=0,
            ),
            *[
                make_loop(
                    index,
                    sync=False,
                    playback_sync=False,
                    quantize=0,
                )
                for index in range(1, 4)
            ],
            sync_source=0.0,
        )
        controller = self.make_controller(
            [
                transport_status("stopped"),
                transport_status("rolling"),
            ]
        )
        controller._desired_sync_enabled = False
        controller._sync_reconciliation_pending = True

        controller.dispatch(1, "primary", "short")

        self.assertEqual(
            self.transport_calls,
            ["status", "play", "status"],
        )
        self.assertLess(
            self.events.index("transport:play"),
            self.events.index("osc:record_exclusive"),
        )
        self.assertEqual(
            self.hits,
            [(1, "record_exclusive"), (0, "mute_on")],
        )
        self.assertEqual(self.transport_start_observations, [])

    def test_quantized_record_on_rolling_transport_keeps_existing_order(self):
        controller = self.make_controller(
            [
                transport_status("rolling"),
                transport_status("rolling"),
            ]
        )

        controller.dispatch(0, "primary", "short")

        self.assertEqual(self.transport_calls, ["status", "status"])
        self.assertNotIn("transport:prepare_play", self.events)
        self.assertNotIn("transport:start", self.events)
        self.assertNotIn("transport:play", self.events)
        self.assertEqual(self.hits, [(0, "record")])

    def test_failed_start_cancels_only_new_empty_prearmed_record(self):
        self.prearm_records = True
        self.failed_transport_commands.add("start")
        self.snapshot = make_snapshot(
            make_loop(0, state=4, loop_len=4.0, loop_pos=1.0),
            self.loops[1],
            make_loop(2, state=10, loop_len=6.0, loop_pos=2.0),
            make_loop(3, state=4, loop_len=8.0, loop_pos=3.0),
        )
        controller = self.make_controller(
            [
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("stopped"),
            ]
        )
        controller._mode = "multi"

        with self.assertRaisesRegex(
            LooperControlError,
            "armement REC a été annulé",
        ):
            controller.dispatch(1, "primary", "short")

        self.assertEqual(
            self.transport_calls,
            [
                "status",
                "status",
                "prepare_play",
                "status",
                "start",
                "stop",
                "status",
                "status",
            ],
        )
        self.assertEqual(
            self.hits,
            [(1, "record"), (1, "undo_all")],
        )
        self.assertEqual(self.snapshot.loops[0].state, 4)
        self.assertEqual(self.snapshot.loops[0].loop_len, 4.0)
        self.assertEqual(self.snapshot.loops[2].state, 10)
        self.assertEqual(self.snapshot.loops[2].loop_len, 6.0)
        self.assertEqual(self.snapshot.loops[3].state, 4)
        self.assertEqual(self.snapshot.loops[3].loop_len, 8.0)
        self.assertEqual(self.snapshot.loops[1].state, 0)
        self.assertEqual(self.snapshot.loops[1].loop_len, 0.0)
        self.assertEqual(self.mix_writes, [])

    def _failed_start_controller(self, transport_states=None):
        self.prearm_records = True
        self.failed_transport_commands.add("start")
        self.snapshot = make_snapshot(
            make_loop(0, state=4, loop_len=4.0, loop_pos=1.0),
            self.loops[1],
            make_loop(2, state=10, loop_len=6.0, loop_pos=2.0),
            make_loop(3, state=4, loop_len=8.0, loop_pos=3.0),
        )
        controller = self.make_controller(
            transport_states
            or [
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("stopped"),
            ]
        )
        controller._mode = "multi"
        return controller

    def test_prearm_rechecks_target_emptiness_before_record(self):
        self.prearm_records = True
        controller = self.make_controller(
            [
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("stopped"),
            ]
        )
        original_request = controller.transport_request

        def mutate_after_prepare(command):
            result = original_request(command)
            if command == "prepare_play":
                loops = list(self.snapshot.loops)
                loops[0] = replace(
                    loops[0],
                    state=4,
                    next_state=4,
                    loop_len=4.0,
                )
                self.snapshot = make_snapshot(*loops)
            return result

        controller.transport_request = mutate_after_prepare

        with self.assertRaisesRegex(
            LooperActionConflict,
            "plus vide et synchronisée",
        ):
            controller.dispatch(0, "primary", "short")

        self.assertEqual(self.hits, [])
        self.assertEqual(self.snapshot.loops[0].state, 4)
        self.assertEqual(self.snapshot.loops[0].loop_len, 4.0)

    def test_rollback_rechecks_target_before_undo_all(self):
        controller = self._failed_start_controller()
        original_request = controller.transport_request

        def mutate_during_stop(command):
            result = original_request(command)
            if command == "stop":
                loops = list(self.snapshot.loops)
                loops[1] = replace(
                    loops[1],
                    state=4,
                    next_state=4,
                    loop_len=8.0,
                )
                self.snapshot = make_snapshot(*loops)
            return result

        controller.transport_request = mutate_during_stop

        with self.assertRaisesRegex(
            LooperControlError,
            "propriété de l’armement",
        ):
            controller.dispatch(1, "primary", "short")

        self.assertEqual(self.hits, [(1, "record")])
        self.assertEqual(self.snapshot.loops[1].state, 4)
        self.assertEqual(self.snapshot.loops[1].loop_len, 8.0)
        self.assertTrue(self.snapshot.loops[1].sync)
        self.assertEqual(self.snapshot.loops[0].state, 4)
        self.assertEqual(self.snapshot.loops[0].loop_len, 4.0)

    def test_rollback_reports_undo_all_failure_and_restores_sync(self):
        controller = self._failed_start_controller()
        self.failed_commands.add((1, "undo_all"))

        with self.assertRaisesRegex(
            LooperControlError,
            "Impossible d’annuler le WaitStart",
        ):
            controller.dispatch(1, "primary", "short")

        self.assertEqual(self.hits, [(1, "record"), (1, "undo_all")])
        self.assertEqual(self.snapshot.loops[1].state, 1)
        self.assertTrue(self.snapshot.loops[1].waiting)
        self.assertTrue(self.snapshot.loops[1].sync)
        self.assertEqual(self.snapshot.loops[0].loop_len, 4.0)
        self.assertEqual(self.mix_writes, [])

    def test_rollback_reports_sync_restore_failure(self):
        controller = self._failed_start_controller()
        self.undo_all_disables_sync = True
        self.failed_control_writes.add((1, "sync", 1.0))

        with self.assertRaisesRegex(
            LooperControlError,
            "restauration SYNC",
        ):
            controller.dispatch(1, "primary", "short")

        self.assertEqual(self.hits, [(1, "record"), (1, "undo_all")])
        self.assertEqual(self.snapshot.loops[1].state, 0)
        self.assertEqual(self.snapshot.loops[1].loop_len, 0.0)
        self.assertFalse(self.snapshot.loops[1].sync)
        self.assertEqual(self.snapshot.loops[0].loop_len, 4.0)

    def test_rollback_does_not_act_destructively_when_jack_stop_fails(self):
        controller = self._failed_start_controller()
        self.failed_transport_commands.add("stop")

        with self.assertRaisesRegex(
            LooperControlError,
            "aucun nettoyage destructif",
        ):
            controller.dispatch(1, "primary", "short")

        self.assertEqual(self.hits, [(1, "record")])
        self.assertEqual(self.snapshot.loops[1].state, 1)
        self.assertTrue(self.snapshot.loops[1].sync)
        self.assertEqual(self.snapshot.loops[0].loop_len, 4.0)
        self.assertEqual(self.mix_writes, [])

    def test_rollback_requires_confirmed_stopped_transport(self):
        controller = self._failed_start_controller(
            [
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("rolling"),
            ]
        )

        with self.assertRaisesRegex(
            LooperControlError,
            "JACK n’est pas confirmé arrêté",
        ):
            controller.dispatch(1, "primary", "short")

        self.assertEqual(self.hits, [(1, "record")])
        self.assertEqual(self.snapshot.loops[1].state, 1)
        self.assertEqual(self.snapshot.loops[0].loop_len, 4.0)
        self.assertEqual(self.mix_writes, [])

    def test_rollback_rechecks_transport_immediately_before_undo_all(self):
        controller = self._failed_start_controller(
            [
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("rolling"),
            ]
        )

        with self.assertRaisesRegex(
            LooperControlError,
            "changé d’état avant l’annulation",
        ):
            controller.dispatch(1, "primary", "short")

        self.assertEqual(self.hits, [(1, "record")])
        self.assertEqual(self.snapshot.loops[1].state, 1)
        self.assertTrue(self.snapshot.loops[1].sync)
        self.assertEqual(self.snapshot.loops[0].loop_len, 4.0)
        self.assertEqual(self.mix_writes, [])

    def test_rollback_rechecks_target_immediately_before_undo_all(self):
        controller = self._failed_start_controller()
        original_request = controller.transport_request

        def mutate_after_final_transport_check(command):
            result = original_request(command)
            if command == "status" and self.transport_calls.count("status") == 5:
                loops = list(self.snapshot.loops)
                loops[1] = replace(
                    loops[1],
                    state=4,
                    next_state=4,
                    loop_len=9.0,
                )
                self.snapshot = make_snapshot(*loops)
            return result

        controller.transport_request = mutate_after_final_transport_check

        with self.assertRaisesRegex(
            LooperControlError,
            "changé juste avant l’annulation",
        ):
            controller.dispatch(1, "primary", "short")

        self.assertEqual(self.hits, [(1, "record")])
        self.assertEqual(self.snapshot.loops[1].state, 4)
        self.assertEqual(self.snapshot.loops[1].loop_len, 9.0)
        self.assertEqual(self.snapshot.loops[0].loop_len, 4.0)

    def test_rollback_reports_osc_failure_before_destructive_action(self):
        controller = self._failed_start_controller()
        original_request = controller.transport_request

        def fail_status_after_stop(command):
            result = original_request(command)
            if command == "stop":
                self.status_failures = 2
            return result

        controller.transport_request = fail_status_after_stop

        with self.assertRaisesRegex(
            LooperControlError,
            "Rollback REC incomplet",
        ):
            controller.dispatch(1, "primary", "short")

        self.assertEqual(self.hits, [(1, "record")])
        self.assertEqual(self.snapshot.loops[1].state, 1)
        self.assertEqual(self.snapshot.loops[0].loop_len, 4.0)

    def test_rollback_reports_undo_confirmation_failure(self):
        controller = self._failed_start_controller()
        original_hit = self.client.hit

        def fail_status_after_undo(loop_index, command):
            original_hit(loop_index, command)
            if command == "undo_all":
                self.status_failures = 2

        self.client.hit = fail_status_after_undo

        with self.assertRaisesRegex(
            LooperControlError,
            "Rollback REC incomplet",
        ):
            controller.dispatch(1, "primary", "short")

        self.assertEqual(self.hits, [(1, "record"), (1, "undo_all")])
        self.assertEqual(self.snapshot.loops[1].state, 0)
        self.assertEqual(self.snapshot.loops[1].loop_len, 0.0)
        self.assertTrue(self.snapshot.loops[1].sync)
        self.assertEqual(self.snapshot.loops[0].loop_len, 4.0)

    def test_rollback_cancels_confirmed_waitstart_after_status_failure(self):
        controller = self._failed_start_controller()
        self.failed_transport_commands.discard("start")
        original_hit = self.client.hit

        def fail_first_wait_read(loop_index, command):
            original_hit(loop_index, command)
            if command == "record":
                self.status_failures = 1

        self.client.hit = fail_first_wait_read
        self.failed_transport_commands.clear()

        with self.assertRaisesRegex(
            LooperControlError,
            "fake SooperLooper indisponible",
        ):
            controller.dispatch(1, "primary", "short")

        self.assertEqual(self.hits, [(1, "record"), (1, "undo_all")])
        self.assertEqual(self.snapshot.loops[1].state, 0)
        self.assertEqual(self.snapshot.loops[1].loop_len, 0.0)
        self.assertTrue(self.snapshot.loops[1].sync)

    def test_rollback_preserves_recording_when_start_may_have_executed(self):
        controller = self._failed_start_controller()
        self.failed_transport_commands.discard("start")
        original_request = controller.transport_request

        def lost_start_response(command):
            if command == "start":
                loops = list(self.snapshot.loops)
                loops[1] = replace(
                    loops[1],
                    state=2,
                    next_state=2,
                    waiting=False,
                )
                self.snapshot = make_snapshot(*loops)
                from transport_client import TransportClientError

                raise TransportClientError("response lost after start")
            return original_request(command)

        controller.transport_request = lost_start_response

        with self.assertRaisesRegex(
            LooperControlError,
            "propriété de l’armement",
        ):
            controller.dispatch(1, "primary", "short")

        self.assertEqual(self.hits, [(1, "record")])
        self.assertEqual(self.snapshot.loops[1].state, 2)
        self.assertEqual(self.snapshot.loops[1].loop_len, 0.0)
        self.assertTrue(self.snapshot.loops[1].sync)
        self.assertEqual(self.snapshot.loops[0].loop_len, 4.0)

    def test_rollback_rejects_non_off_empty_result(self):
        controller = self._failed_start_controller()
        self.undo_all_result_state = 10

        with self.assertRaisesRegex(
            LooperControlError,
            "n’a pas confirmé une piste vide",
        ):
            controller.dispatch(1, "primary", "short")

        self.assertEqual(self.hits, [(1, "record"), (1, "undo_all")])
        self.assertEqual(self.snapshot.loops[1].state, 10)
        self.assertEqual(self.snapshot.loops[1].loop_len, 0.0)
        self.assertTrue(self.snapshot.loops[1].sync)
        self.assertEqual(self.snapshot.loops[0].loop_len, 4.0)

    def test_rollback_restores_sync_on_already_empty_track(self):
        controller = self._failed_start_controller()
        original_request = controller.transport_request

        def clear_during_stop(command):
            result = original_request(command)
            if command == "stop":
                loops = list(self.snapshot.loops)
                loops[1] = replace(
                    loops[1],
                    state=20,
                    next_state=20,
                    waiting=False,
                    loop_len=0.0,
                    sync=False,
                )
                self.snapshot = make_snapshot(*loops)
            return result

        controller.transport_request = clear_during_stop

        with self.assertRaisesRegex(
            LooperControlError,
            "armement REC a été annulé",
        ):
            controller.dispatch(1, "primary", "short")

        self.assertEqual(self.hits, [(1, "record")])
        self.assertEqual(self.snapshot.loops[1].state, 20)
        self.assertEqual(self.snapshot.loops[1].loop_len, 0.0)
        self.assertTrue(self.snapshot.loops[1].sync)
        self.assertEqual(
            self.mix_writes,
            [(1, {"sync": 1.0})],
        )

    def test_sooperlooper_cycle_units_preserve_jack_bar_duration(self):
        for beats_per_bar, beat_type, expected in (
            (4, 4, 8),
            (3, 4, 6),
            (5, 4, 10),
            (6, 8, 12),
            (7, 8, 14),
            (9, 8, 18),
            (12, 8, 24),
        ):
            with self.subTest(beats_per_bar=beats_per_bar, beat_type=beat_type):
                self.assertEqual(
                    jack_bar_eighths(beats_per_bar, beat_type),
                    expected,
                )
                for tempo in (40.0, 60.0, 90.0, 123.5):
                    with self.subTest(tempo=tempo):
                        jack_bar_seconds = beats_per_bar * 60.0 / tempo
                        sooperlooper_cycle_seconds = expected * 30.0 / tempo
                        self.assertAlmostEqual(
                            sooperlooper_cycle_seconds,
                            jack_bar_seconds,
                            places=10,
                        )
        for beats_per_bar, beat_type in (
            (0, 4),
            (4, 0),
            (3, 16),
            (float("nan"), 4),
        ):
            with self.subTest(invalid=(beats_per_bar, beat_type)):
                with self.assertRaises(ValueError):
                    jack_bar_eighths(beats_per_bar, beat_type)

    def test_status_centralizes_nominal_sync_configuration_in_four_four(self):
        self.snapshot = make_snapshot(
            *[
                make_loop(
                    index,
                    sync=False,
                    playback_sync=False,
                    quantize=0,
                )
                for index in range(4)
            ],
            sync_source=0.0,
            eighth_per_cycle=4,
        )
        controller = self.make_controller([transport_status("rolling")])

        result = controller.status()

        self.assertEqual(result["sync_source"], -1.0)
        self.assertEqual(result["eighth_per_cycle"], 8)
        self.assertTrue(all(track["sync"] for track in result["tracks"]))
        self.assertTrue(
            all(track["playback_sync"] for track in result["tracks"])
        )
        self.assertTrue(
            all(not track["relative_sync"] for track in result["tracks"])
        )
        self.assertTrue(
            all(not track["round_mode"] for track in result["tracks"])
        )
        self.assertEqual(
            self.global_writes,
            [{"sync_source": -1.0, "eighth_per_cycle": 8.0}],
        )
        self.assertEqual(len(self.mix_writes), 4)

    def test_status_updates_eighth_per_cycle_when_jack_meter_changes(self):
        position = transport_status("rolling")
        position["beats_per_bar"] = 6.0
        position["beat_type"] = 8.0
        controller = self.make_controller([position])

        result = controller.status()

        self.assertEqual(result["eighth_per_cycle"], 12)
        self.assertEqual(
            self.global_writes,
            [{"eighth_per_cycle": 12.0}],
        )
        self.assertEqual(self.mix_writes, [])

    def test_sync_configuration_is_identical_in_single_and_multi(self):
        loop_sets = []
        for mode in ("single", "multi"):
            self.snapshot = make_snapshot(
                *[
                    make_loop(
                        index,
                        sync=False,
                        playback_sync=False,
                        quantize=0,
                    )
                    for index in range(4)
                ],
                sync_source=0.0,
                eighth_per_cycle=8,
            )
            self.mix_writes = []
            self.global_writes = []
            controller = self.make_controller([transport_status("rolling")])
            controller._mode = mode

            result = controller.status()

            self.assertEqual(result["mode"], mode)
            loop_sets.append((self.global_writes, self.mix_writes))
        self.assertEqual(loop_sets[0], loop_sets[1])

    def test_sync_off_configuration_is_identical_in_single_and_multi(self):
        for mode in ("single", "multi"):
            self.snapshot = make_snapshot(*self.loops)
            controller = self.make_controller()
            controller._mode = mode

            result = controller.set_sync_enabled(False)

            self.assertEqual(result["mode"], mode)
            self.assertFalse(result["sync_enabled"])
            self.assertEqual(result["sync_state"], "off")

    def test_sync_configuration_write_or_confirmation_failure_blocks_action(self):
        controller = self.make_controller([transport_status("rolling")])
        self.snapshot = make_snapshot(
            *[
                make_loop(
                    index,
                    sync=False,
                    playback_sync=False,
                    quantize=0,
                )
                for index in range(4)
            ],
            sync_source=0.0,
        )
        self.client.apply_sync_configuration = mock.Mock(
            side_effect=SooperLooperError("fake sync write failure")
        )

        with self.assertRaisesRegex(SooperLooperError, "sync write"):
            controller.dispatch(0, "primary", "short")
        self.assertEqual(self.hits, [])

        self.client.apply_sync_configuration = mock.Mock(return_value=True)
        with self.assertRaisesRegex(LooperControlError, "n’a pas confirmé"):
            controller.set_sync_enabled(True)
        self.assertEqual(self.hits, [])

    def test_sync_off_applies_globally_without_transport_or_track_commands(self):
        controller = self.make_controller()

        result = controller.set_sync_enabled(False)

        self.assertFalse(result["sync_enabled"])
        self.assertEqual(result["sync_state"], "off")
        self.assertEqual(result["sync_source"], 0.0)
        self.assertTrue(all(not track["sync"] for track in result["tracks"]))
        self.assertTrue(
            all(not track["playback_sync"] for track in result["tracks"])
        )
        self.assertEqual(self.transport_calls, [])
        self.assertEqual(self.hits, [])

    def test_sync_choice_is_session_only_and_next_controller_defaults_on(self):
        with tempfile.TemporaryDirectory() as directory:
            preference = Path(directory) / "sync.json"
            controller = self.make_controller(
                sync_preferences_path=preference
            )

            controller.set_sync_enabled(False)
            self.assertFalse(preference.exists())
            restored = self.make_controller(sync_preferences_path=preference)

            self.assertTrue(restored._desired_sync_enabled)
            result = restored.status()
            self.assertTrue(result["sync_enabled"])
            self.assertEqual(result["sync_state"], "on")

    def test_recovery_ignores_legacy_preference_and_applies_on(self):
        with tempfile.TemporaryDirectory() as directory:
            preference = Path(directory) / "sync.json"
            preference.write_text('{"enabled":false}', encoding="utf-8")
            controller = self.make_controller(
                sync_preferences_path=preference
            )
            self.snapshot = make_snapshot(
                *[
                    make_loop(
                        index,
                        sync=False,
                        playback_sync=False,
                        quantize=0,
                    )
                    for index in range(4)
                ],
                sync_source=0.0,
            )

            first = controller.status()
            second = controller.status()

            self.assertEqual(first["sync_state"], "on")
            self.assertEqual(second["sync_state"], "on")
            self.assertEqual(len(self.global_writes), 1)
            self.assertEqual(len(self.mix_writes), 4)

    def test_invalid_legacy_sync_preference_does_not_override_boot_default(self):
        with tempfile.TemporaryDirectory() as directory:
            preference = Path(directory) / "sync.json"
            preference.write_text('{"enabled":"false"}', encoding="utf-8")
            controller = self.make_controller(
                sync_preferences_path=preference
            )

            result = controller.status()

            self.assertTrue(result["sync_enabled"])
            self.assertTrue(result["desired_sync_enabled"])
            self.assertIsNone(result["sync_persistence_error"])

    def test_unreadable_legacy_sync_preference_does_not_block_boot_default(self):
        with tempfile.TemporaryDirectory() as directory:
            preference = Path(directory) / "sync.json"
            preference.write_text('{"enabled":false}', encoding="utf-8")
            with mock.patch.object(
                Path,
                "read_text",
                side_effect=PermissionError("fake read failure"),
            ):
                controller = self.make_controller(
                    sync_preferences_path=preference
                )
            self.assertTrue(controller._desired_sync_enabled)
            self.assertIsNone(controller._sync_persistence_error)

    def test_absent_sync_preference_forces_boot_default_on(self):
        with tempfile.TemporaryDirectory() as directory:
            self.snapshot = make_snapshot(
                *[
                    make_loop(
                        index,
                        sync=False,
                        playback_sync=False,
                        quantize=0,
                    )
                    for index in range(4)
                ],
                sync_source=0.0,
            )
            controller = self.make_controller(
                sync_preferences_path=Path(directory) / "sync.json"
            )

            result = controller.status()

            self.assertTrue(result["desired_sync_enabled"])
            self.assertTrue(result["sync_enabled"])
            self.assertEqual(result["sync_state"], "on")
            self.assertEqual(len(self.mix_writes), 4)

    def test_mixed_sync_snapshot_requires_explicit_startup_reset(self):
        self.snapshot = make_snapshot(
            make_loop(0, sync=True, playback_sync=True, quantize=1),
            make_loop(1, sync=False, playback_sync=False, quantize=0),
            *self.loops[2:],
            sync_source=-1.0,
        )
        with tempfile.TemporaryDirectory() as directory:
            controller = self.make_controller(
                sync_preferences_path=Path(directory) / "sync.json"
            )

            result = controller.status()

            self.assertIsNone(result["sync_enabled"])
            self.assertEqual(result["sync_state"], "mixed")
            self.assertEqual(self.mix_writes, [])
            self.assertEqual(self.global_writes, [])

    def test_sync_toggle_is_blocked_during_transition_or_concurrent_change(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0, 1, next_state=2, waiting=True),
            *self.loops[1:],
        )
        with self.assertRaises(LooperActionConflict):
            controller.set_sync_enabled(False)

        for state in (2, 5):
            with self.subTest(state=state):
                self.snapshot = make_snapshot(
                    make_loop(0, state, loop_len=4.0),
                    *self.loops[1:],
                )
                with self.assertRaises(LooperActionConflict):
                    controller.set_sync_enabled(False)

        self.snapshot = make_snapshot(*self.loops)
        entered = threading.Event()
        release = threading.Event()
        original_apply = self.client.apply_sync_configuration

        def delayed_apply(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(1))
            return original_apply(*args, **kwargs)

        self.client.apply_sync_configuration = delayed_apply
        errors = []

        def toggle():
            try:
                controller.set_sync_enabled(False)
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=toggle)
        worker.start()
        self.assertTrue(entered.wait(1))
        with self.assertRaises(LooperActionConflict):
            controller.set_sync_enabled(False)
        release.set()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])

    def test_sync_toggle_is_not_persisted(self):
        controller = self.make_controller()
        result = controller.set_sync_enabled(False)

        self.assertFalse(controller._desired_sync_enabled)
        self.assertFalse(result["sync_enabled"])
        self.assertIsNone(controller._sync_persistence_error)

    def test_partial_sync_write_exposes_mixed_state_on_following_status(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(*self.loops, sync_source=-1.0)

        def partial_write(snapshot, eighth_per_cycle, enabled=True):
            self.client.set_global_controls({"sync_source": 0.0})
            self.client.set_controls(0, {
                "sync": 0.0,
                "playback_sync": 0.0,
                "quantize": 0.0,
            })
            raise SooperLooperError("fake partial write")

        self.client.apply_sync_configuration = partial_write
        with self.assertRaisesRegex(SooperLooperError, "partial write"):
            controller.set_sync_enabled(False)

        result = controller.status()
        self.assertIsNone(result["sync_enabled"])
        self.assertEqual(result["sync_state"], "mixed")
        self.assertIn("partial write", result["sync_error"])

    def test_complete_sync_write_timeout_does_not_reapply_old_preference(self):
        controller = self.make_controller([transport_status("rolling")])
        self.snapshot = make_snapshot(
            *[
                make_loop(
                    index,
                    sync=False,
                    playback_sync=False,
                    quantize=0,
                )
                for index in range(4)
            ],
            sync_source=0.0,
        )
        original_apply = self.client.apply_sync_configuration
        applied = False

        def timeout_after_complete(snapshot, eighth_per_cycle, enabled=True):
            nonlocal applied
            original_apply(snapshot, eighth_per_cycle, enabled=enabled)
            applied = True
            raise LooperControlError("fake confirmation timeout")

        self.client.apply_sync_configuration = timeout_after_complete
        with self.assertRaisesRegex(LooperControlError, "confirmation timeout"):
            controller.set_sync_enabled(True)
        self.assertTrue(applied)

        self.client.apply_sync_configuration = mock.Mock(
            wraps=original_apply
        )
        result = controller.status()
        self.assertTrue(result["sync_enabled"])
        self.assertEqual(result["sync_state"], "on")
        self.assertTrue(result["sync_ambiguous"])
        self.client.apply_sync_configuration.assert_not_called()

        self.client.apply_sync_configuration.reset_mock()
        result = controller.set_sync_enabled(False)
        self.assertFalse(result["sync_enabled"])
        self.assertEqual(result["sync_state"], "off")
        self.assertFalse(result["sync_ambiguous"])
        self.client.apply_sync_configuration.assert_called_once()

    def test_complete_sync_off_write_timeout_does_not_reapply_old_preference(self):
        controller = self.make_controller()
        original_apply = self.client.apply_sync_configuration

        def timeout_after_complete(snapshot, eighth_per_cycle, enabled=True):
            original_apply(snapshot, eighth_per_cycle, enabled=enabled)
            raise LooperControlError("fake confirmation timeout")

        self.client.apply_sync_configuration = timeout_after_complete
        with self.assertRaisesRegex(LooperControlError, "confirmation timeout"):
            controller.set_sync_enabled(False)

        self.client.apply_sync_configuration = mock.Mock(
            wraps=original_apply
        )
        result = controller.status()
        self.assertFalse(result["sync_enabled"])
        self.assertEqual(result["sync_state"], "off")
        self.assertTrue(result["sync_ambiguous"])
        self.client.apply_sync_configuration.assert_not_called()

    def test_unavailable_jack_exposes_unknown_confirmed_sync_state(self):
        from transport_client import TransportClientError

        controller = self.make_controller()
        controller.transport_request = mock.Mock(
            side_effect=TransportClientError("fake transport unavailable")
        )

        result = controller.status()

        self.assertIsNone(result["sync_enabled"])
        self.assertEqual(result["sync_state"], "unknown")
        self.assertIn("fake transport unavailable", result["sync_error"])

    def test_single_dispatch_refuses_mixed_sync_before_transfer(self):
        controller = self.make_controller([transport_status("rolling")])
        self.snapshot = make_snapshot(
            make_loop(0, 2, loop_len=4.0, sync=False, quantize=0),
            make_loop(1, sync=True, quantize=1),
            *self.loops[2:],
        )

        with self.assertRaisesRegex(LooperControlError, "mixte"):
            controller.dispatch(1, "primary", "short")

        self.assertEqual(self.hits, [])

    def test_empty_record_does_not_reposition_rolling_transport(self):
        controller = self.make_controller([transport_status("rolling")])

        controller.dispatch(0, "primary", "short")

        self.assertEqual(self.transport_calls, ["status", "status"])
        self.assertEqual(self.hits, [(0, "record")])

    def test_starting_transport_is_waited_for_without_a_second_play(self):
        controller = self.make_controller(
            [transport_status("starting"), transport_status("rolling")]
        )

        controller.dispatch(0, "primary", "short")

        self.assertEqual(self.transport_calls, ["status", "status"])
        self.assertEqual(self.hits, [(0, "record")])

    def test_missing_bbt_blocks_rec_without_starting_transport(self):
        invalid = transport_status("stopped")
        del invalid["tick"]
        controller = self.make_controller([invalid])

        with self.assertRaisesRegex(LooperControlError, "BBT valide"):
            controller.dispatch(0, "primary", "short")

        self.assertEqual(self.transport_calls, ["status"])
        self.assertEqual(self.hits, [])

    def test_recording_and_overdub_transitions_use_native_toggle_commands(self):
        controller = self.make_controller([transport_status("rolling")])
        self.snapshot = make_snapshot(make_loop(0, 2), *self.loops[1:])

        controller.dispatch(0, "primary", "short")
        self.clock.advance()
        self.snapshot = make_snapshot(make_loop(0, 4, loop_len=2.0), *self.loops[1:])
        controller.dispatch(0, "primary", "short")
        self.clock.advance()
        self.snapshot = make_snapshot(make_loop(0, 5, loop_len=2.0), *self.loops[1:])
        controller.dispatch(0, "primary", "short")

        self.assertEqual(
            self.hits,
            [(0, "record"), (0, "overdub"), (0, "overdub")],
        )

    def test_status_exposes_primary_action_from_controller_short_action(self):
        controller = self.make_controller()
        snapshot = make_snapshot(
            make_loop(0),
            make_loop(1, 2, loop_len=2.0),
            make_loop(2, 4, loop_len=2.0),
            make_loop(3, 5, loop_len=2.0),
        )

        tracks = controller._serialize_status(snapshot)["tracks"]

        self.assertEqual(
            [track["primary_action"] for track in tracks],
            ["record", "play", "overdub", "play"],
        )

    def test_status_transmits_peak_meter_amplitudes_and_db_per_track(self):
        controller = self.make_controller()
        snapshot = make_snapshot(
            make_loop(0, out_peak_meter=0.5),
            make_loop(1, out_peak_meter=0.0),
            make_loop(2, out_peak_meter=1.25),
            make_loop(3),
        )

        result = controller._serialize_status(snapshot)
        tracks = result["tracks"]

        self.assertIsNone(result["peak_meter_error"])
        self.assertEqual(
            [track["out_peak_meter"] for track in tracks],
            [0.5, 0.0, 1.25, None],
        )
        self.assertAlmostEqual(tracks[0]["out_peak_meter_db"], -6.0206, places=3)
        self.assertEqual(tracks[1]["out_peak_meter_db"], -60.0)
        self.assertGreater(tracks[2]["out_peak_meter_db"], 0.0)
        self.assertIsNone(tracks[3]["out_peak_meter_db"])

        failed_meter = controller._serialize_status(
            make_snapshot(
                make_loop(0, out_peak_meter=0.75),
                *self.loops[1:],
                peak_meter_error="récepteur indisponible",
            )
        )
        self.assertEqual(failed_meter["peak_meter_error"], "récepteur indisponible")
        self.assertIsNone(failed_meter["tracks"][0]["out_peak_meter"])
        self.assertIsNone(failed_meter["tracks"][0]["out_peak_meter_db"])

    def test_status_transmits_volume_and_pan_from_osc_controls(self):
        controller = self.make_controller()
        snapshot = make_snapshot(
            make_loop(0, wet=0.25, pan_1=0.0, pan_2=0.5),
            *self.loops[1:],
        )

        track = controller._serialize_status(snapshot)["tracks"][0]

        self.assertEqual(track["wet"], 0.25)
        self.assertEqual(track["volume_percent"], 25.0)
        self.assertEqual(track["pan_1"], 0.0)
        self.assertEqual(track["pan_2"], 0.5)
        self.assertEqual(track["pan_position"], 0.25)

    def test_set_volume_and_pan_confirm_native_osc_values(self):
        controller = self.make_controller()

        volume_result = controller.set_volume(2, 40)
        pan_result = controller.set_pan(2, 0.75)

        self.assertEqual(
            self.mix_writes,
            [
                (2, {"wet": 0.4}),
                (2, {"pan_1": 0.5, "pan_2": 1.0}),
            ],
        )
        self.assertEqual(volume_result["tracks"][2]["volume_percent"], 40.0)
        self.assertEqual(pan_result["tracks"][2]["pan_position"], 0.75)

    def test_set_volume_and_pan_reject_invalid_values(self):
        controller = self.make_controller()
        for volume in (-1, 101, True, float("nan")):
            with self.subTest(volume=volume):
                with self.assertRaises(ValueError):
                    controller.set_volume(0, volume)
        for position in (-0.01, 1.01, True, float("inf")):
            with self.subTest(position=position):
                with self.assertRaises(ValueError):
                    controller.set_pan(0, position)
        self.assertEqual(self.mix_writes, [])

    def test_mix_write_requires_osc_confirmation(self):
        controller = self.make_controller()
        self.client.set_controls = mock.Mock()

        with self.assertRaisesRegex(LooperControlError, "n’a pas confirmé"):
            controller.set_volume(0, 40)

        self.client.set_controls.assert_called_once_with(0, {"wet": 0.4})

    def test_non_stereo_track_is_rejected_for_mix_controls(self):
        self.snapshot = make_snapshot(
            make_loop(0, channel_count=1),
            *self.loops[1:],
        )

        with self.assertRaisesRegex(LooperControlError, "incohérent"):
            self.make_controller().status()

    def test_empty_state_20_status_exposes_record_action(self):
        controller = self.make_controller()
        snapshot = make_snapshot(
            make_loop(0, 20, loop_len=0.0), *self.loops[1:]
        )

        track = controller._serialize_status(snapshot)["tracks"][0]

        self.assertEqual(track["state"], 20)
        self.assertEqual(track["loop_len"], 0.0)
        self.assertEqual(track["primary_action"], "record")

    def test_state_20_with_loop_status_exposes_unmute_action(self):
        controller = self.make_controller()
        snapshot = make_snapshot(
            make_loop(0, 20, loop_len=4.0), *self.loops[1:]
        )

        track = controller._serialize_status(snapshot)["tracks"][0]

        self.assertEqual(track["state"], 20)
        self.assertEqual(track["loop_len"], 4.0)
        self.assertEqual(track["primary_action"], "unmute")

    def test_muted_loop_primary_action_is_unmute_not_internal_playback_state(self):
        controller = self.make_controller()
        muted_loop = make_loop(0, 10, loop_len=4.0)
        snapshot = make_snapshot(muted_loop, *self.loops[1:])

        track = controller._serialize_status(snapshot)["tracks"][0]

        self.assertFalse(controller._is_audible(muted_loop))
        self.assertEqual(track["state"], 10)
        self.assertEqual(track["primary_action"], "unmute")

    def test_status_exposes_controller_owned_next_history_action(self):
        controller = self.make_controller()
        controller._next_history[0] = "redo"

        tracks = controller._serialize_status(make_snapshot(*self.loops))["tracks"]

        self.assertEqual(tracks[0]["next_history"], "redo")

    def test_pending_transition_rejects_conflicting_short_action(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0, 1, next_state=2, waiting=True), *self.loops[1:]
        )

        with self.assertRaises(LooperActionConflict):
            controller.dispatch(0, "primary", "short")

        self.assertEqual(self.hits, [])

    def test_single_blocks_second_track_while_first_record_is_quantized(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0, 1, next_state=2, waiting=True),
            make_loop(1),
            *self.loops[2:],
        )

        with self.assertRaises(LooperActionConflict):
            controller.dispatch(1, "primary", "short")

        self.assertEqual(self.hits, [])

    def test_pending_transition_rejects_clear_without_sending_mute_or_undo_all(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0, 1, next_state=2, waiting=True), *self.loops[1:]
        )

        with self.assertRaises(LooperActionConflict):
            controller.dispatch(0, "secondary", "long")

        self.assertEqual(self.hits, [])

    def test_stop_clear_and_unmute_use_only_the_requested_native_commands(self):
        controller = self.make_controller()

        controller.dispatch(0, "secondary", "short")
        self.clock.advance()
        self.snapshot = make_snapshot(
            make_loop(0, 10, loop_len=4.0), *self.loops[1:]
        )
        controller.dispatch(0, "primary", "short")
        self.clock.advance()
        self.snapshot = make_snapshot(
            make_loop(0, 4, loop_len=4.0), *self.loops[1:]
        )
        controller.dispatch(0, "secondary", "long")
        self.clock.advance()
        controller.dispatch(0, "primary", "long")

        self.assertEqual(
            self.hits,
            [(0, "mute_on"), (0, "mute_off"), (0, "undo_all"), (0, "redo")],
        )

    def test_long_primary_alternates_undo_redo_and_new_overdub_resets_to_undo(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(make_loop(0, 4, loop_len=4.0), *self.loops[1:])

        controller.dispatch(0, "primary", "long")
        self.clock.advance()
        controller.dispatch(0, "primary", "long")
        self.clock.advance()
        controller.dispatch(0, "primary", "short")
        self.clock.advance()
        self.snapshot = make_snapshot(
            make_loop(0, 5, loop_len=4.0), *self.loops[1:]
        )
        controller.dispatch(0, "primary", "long")

        self.assertEqual(
            self.hits,
            [(0, "undo"), (0, "redo"), (0, "overdub"), (0, "undo")],
        )

    def test_single_transfers_recording_but_multi_keeps_direct_record(self):
        controller = self.make_controller([transport_status("rolling")])
        self.snapshot = make_snapshot(
            make_loop(0, 2), *self.loops[1:]
        )

        controller.dispatch(1, "primary", "short")

        self.assertEqual(self.hits[0], (1, "record_exclusive"))

        self.hits.clear()
        self.snapshot = make_snapshot(
            make_loop(0, 2), *self.loops[1:]
        )
        multi_controller = self.make_controller([transport_status("rolling")])
        multi_controller.set_mode("multi")
        multi_controller.dispatch(1, "primary", "short")
        self.assertEqual(self.hits, [(1, "record")])

    def test_single_rec_on_empty_transfers_from_recording_with_one_native_hit(self):
        controller = self.make_controller([transport_status("rolling")])
        self.snapshot = make_snapshot(
            make_loop(0, 2, loop_len=1.5, loop_pos=0.4),
            make_loop(1),
            *self.loops[2:],
        )

        result = controller.dispatch(1, "primary", "short")

        self.assertEqual(
            self.hits,
            [(1, "record_exclusive"), (0, "mute_on")],
        )
        self.assertEqual(
            self.exclusive_snapshots[0].loops[0].state,
            4,
        )
        self.assertEqual(
            self.exclusive_snapshots[0].loops[1].state,
            2,
        )
        self.assertEqual(self.snapshot.loops[0].state, 10)
        self.assertEqual(self.snapshot.loops[1].state, 2)
        self.assertEqual(self.snapshot.loops[0].loop_len, 1.5)
        self.assertGreater(self.snapshot.loops[0].loop_pos, 0.4)
        self.assertNotIn((0, "record"), self.hits)
        self.assertNotIn((0, "overdub"), self.hits)
        self.assertEqual(self.transport_calls, ["status", "status"])
        self.assertIn("confirmé", result["message"])

    def test_single_rec_on_empty_transfers_from_overdub_without_clearing_loop(self):
        controller = self.make_controller([transport_status("rolling")])
        self.snapshot = make_snapshot(
            make_loop(
                0,
                5,
                loop_len=4.0,
                loop_pos=1.0,
                overdub_quantized=True,
            ),
            make_loop(1),
            *self.loops[2:],
        )

        controller.dispatch(1, "primary", "short")

        self.assertEqual(
            self.hits,
            [(1, "record_exclusive"), (0, "mute_on")],
        )
        self.assertEqual(self.snapshot.loops[0].state, 10)
        self.assertEqual(self.snapshot.loops[0].loop_len, 4.0)
        self.assertEqual(self.snapshot.loops[1].state, 2)
        self.assertNotIn((0, "overdub"), self.hits)

    def test_single_transfer_waits_for_matching_quantized_states(self):
        controller = self.make_controller([transport_status("rolling")])
        self.transfer_delay_reads = 2
        self.snapshot = make_snapshot(
            make_loop(0, 2, loop_len=2.0, sync=True, quantize=1),
            make_loop(1, sync=True, quantize=1),
            *self.loops[2:],
        )

        controller.dispatch(1, "primary", "short")

        self.assertEqual(self.exclusive_snapshots[0].loops[0].state, 3)
        self.assertTrue(self.exclusive_snapshots[0].loops[0].waiting)
        self.assertEqual(self.exclusive_snapshots[0].loops[1].state, 1)
        self.assertTrue(self.exclusive_snapshots[0].loops[1].waiting)
        self.assertEqual(self.snapshot.loops[0].state, 10)
        self.assertEqual(self.snapshot.loops[1].state, 2)
        self.assertEqual(
            [command for _, command in self.hits].count("record_exclusive"),
            1,
        )

    def test_single_transfer_supports_quantize_cycle(self):
        controller = self.make_controller([transport_status("rolling")])
        self.snapshot = make_snapshot(
            make_loop(
                0,
                5,
                loop_len=2.0,
                sync=True,
                quantize=1,
                overdub_quantized=True,
            ),
            make_loop(1, sync=True, quantize=1),
            *self.loops[2:],
        )

        controller.dispatch(1, "primary", "short")

        self.assertEqual(self.exclusive_snapshots[0].loops[0].state, 4)
        self.assertEqual(self.snapshot.loops[0].state, 10)
        self.assertEqual(self.snapshot.loops[1].state, 2)
        self.assertEqual(
            [command for _, command in self.hits].count("record_exclusive"),
            1,
        )

    def test_single_transfer_refuses_incompatible_sync_or_record_settings(self):
        cases = (
            (
                "different sync",
                make_loop(0, 2, loop_len=2.0, sync=False),
                make_loop(1, sync=True, quantize=2),
            ),
            (
                "different quantize",
                make_loop(0, 2, loop_len=2.0, sync=True, quantize=2),
                make_loop(1, sync=True, quantize=3),
            ),
            (
                "quantize off",
                make_loop(0, 2, loop_len=2.0, sync=True, quantize=0),
                make_loop(1, sync=True, quantize=0),
            ),
            (
                "target threshold",
                make_loop(0, 2, loop_len=2.0, sync=False),
                make_loop(1, sync=False, rec_thresh=0.1),
            ),
            (
                "integer tempo rounding",
                make_loop(
                    0,
                    2,
                    loop_len=2.0,
                    sync=False,
                    round_integer_tempo=True,
                ),
                make_loop(1, sync=False),
            ),
            (
                "quantized overdub",
                make_loop(
                    0,
                    5,
                    loop_len=2.0,
                    quantize=2,
                    overdub_quantized=True,
                ),
                make_loop(1),
            ),
            (
                "unquantized synced overdub",
                make_loop(
                    0,
                    5,
                    loop_len=2.0,
                    sync=True,
                    quantize=2,
                    overdub_quantized=False,
                ),
                make_loop(1, sync=True, quantize=2),
            ),
        )
        for name, source, target in cases:
            with self.subTest(name=name):
                controller = self.make_controller()
                snapshot = make_snapshot(
                    source,
                    target,
                    *self.loops[2:],
                )

                with self.assertRaises(LooperActionConflict):
                    controller._single_transfer_source(snapshot, 1)

                self.assertEqual(self.hits, [])

    def test_snapshot_rejects_unknown_quantize_value(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0, quantize=4),
            *self.loops[1:],
        )

        with self.assertRaisesRegex(LooperControlError, "incohérent"):
            controller.dispatch(0, "primary", "short")

        self.assertEqual(self.hits, [])

    def test_single_transfer_refuses_source_or_target_as_sync_source(self):
        for sync_source in (1.0, 2.0):
            with self.subTest(sync_source=sync_source):
                controller = self.make_controller()
                snapshot = make_snapshot(
                    make_loop(0, 2, loop_len=2.0, sync=True, quantize=1),
                    make_loop(1, sync=True, quantize=1),
                    *self.loops[2:],
                    sync_source=sync_source,
                )

                with self.assertRaisesRegex(
                    LooperActionConflict,
                    "source de synchronisation",
                ):
                    controller._single_transfer_source(snapshot, 1)

                self.assertEqual(self.hits, [])

    def test_single_transfer_refuses_multiple_sources_and_other_finishable_ops(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0, 2, loop_len=2.0),
            make_loop(1),
            make_loop(2, 5, loop_len=2.0),
            self.loops[3],
        )

        with self.assertRaisesRegex(LooperActionConflict, "plusieurs pistes"):
            controller.dispatch(1, "primary", "short")

        self.assertEqual(self.hits, [])

        for state in (6, 7, 8, 13):
            with self.subTest(state=state):
                controller = self.make_controller()
                self.snapshot = make_snapshot(
                    make_loop(0, 2, loop_len=2.0),
                    make_loop(1),
                    make_loop(2, state, loop_len=2.0),
                    self.loops[3],
                )

                with self.assertRaisesRegex(LooperActionConflict, "interromprait"):
                    controller.dispatch(1, "primary", "short")

                self.assertEqual(self.hits, [])

    def test_single_transfer_refuses_pending_source_transitions_without_hit(self):
        for state, next_state in ((1, 2), (3, 4)):
            with self.subTest(state=state):
                controller = self.make_controller()
                self.snapshot = make_snapshot(
                    make_loop(
                        0,
                        state,
                        next_state=next_state,
                        waiting=True,
                        loop_len=2.0,
                    ),
                    make_loop(1),
                    *self.loops[2:],
                )

                with self.assertRaisesRegex(LooperActionConflict, "transition"):
                    controller.dispatch(1, "primary", "short")

                self.assertEqual(self.hits, [])

    def test_single_transfer_timeout_does_not_resend_exclusive_hit(self):
        controller = self.make_controller([transport_status("rolling")])
        self.transfer_never_completes = True
        self.snapshot = make_snapshot(
            make_loop(0, 2, loop_len=2.0),
            make_loop(1),
            *self.loops[2:],
        )

        with self.assertRaisesRegex(LooperControlError, "Délai dépassé"):
            controller.dispatch(1, "primary", "short")

        self.assertEqual(
            self.hits,
            [(1, "record_exclusive")],
        )

    def test_single_transfer_incomplete_status_does_not_resend_exclusive_hit(self):
        controller = self.make_controller([transport_status("rolling")])
        self.transfer_status_failures = 1
        self.snapshot = make_snapshot(
            make_loop(0, 2, loop_len=2.0),
            make_loop(1),
            *self.loops[2:],
        )

        with self.assertRaisesRegex(LooperControlError, "relecture OSC"):
            controller.dispatch(1, "primary", "short")

        self.assertEqual(self.hits, [(1, "record_exclusive")])

    def test_single_transfer_refuses_observed_overlap_without_second_hit(self):
        controller = self.make_controller([transport_status("rolling")])
        self.transfer_delay_reads = 0
        self.transfer_overlaps = True
        self.snapshot = make_snapshot(
            make_loop(0, 2, loop_len=2.0),
            make_loop(1),
            *self.loops[2:],
        )
        self.transfer_delay_reads = 1

        with self.assertRaisesRegex(LooperControlError, "deux pistes"):
            controller.dispatch(1, "primary", "short")

        self.assertEqual(self.hits, [(1, "record_exclusive")])

    def test_single_transfer_prearms_stopped_jack_before_exclusive_hit(self):
        self.prearm_records = True
        controller = self.make_controller(
            [
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("rolling"),
            ]
        )
        self.snapshot = make_snapshot(
            make_loop(0, 2, loop_len=2.0),
            make_loop(1),
            *self.loops[2:],
        )

        controller.dispatch(1, "primary", "short")

        self.assertEqual(
            self.transport_calls,
            ["status", "status", "prepare_play", "status", "start", "status"],
        )
        self.assertEqual(
            self.hits,
            [(1, "record_exclusive"), (0, "mute_on")],
        )
        self.assertLess(
            self.events.index("transport:prepare_play"),
            self.events.index("osc:record_exclusive"),
        )
        self.assertLess(
            self.events.index("osc:record_exclusive"),
            self.events.index("transport:start"),
        )
        self.assertEqual(
            self.transport_start_observations,
            [(1, True, 0.0)],
        )
        self.assertEqual(self.snapshot.loops[0].state, 10)
        self.assertEqual(self.snapshot.loops[1].state, 2)

    def test_single_transfer_prearms_all_supported_meters(self):
        for meter, tempo, beats_per_bar, beat_type, expected_eighths in (
            ("4/4", 60.0, 4.0, 4.0, 8),
            ("3/4", 90.0, 3.0, 4.0, 6),
            ("6/8", 90.0, 6.0, 8.0, 12),
            ("12/8", 90.0, 12.0, 8.0, 24),
        ):
            with self.subTest(meter=meter, tempo=tempo):
                self.snapshot = make_snapshot(
                    make_loop(0, 2, loop_len=2.0),
                    make_loop(1),
                    *[make_loop(index) for index in range(2, 4)],
                    eighth_per_cycle=expected_eighths,
                )
                self.hits = []
                self.transport_calls = []
                self.events = []
                self.transport_start_observations = []
                self.prearm_records = True
                self.prearmed_track = None
                self.prearmed_transfer_source = None
                stopped = transport_status("stopped")
                stopped.update(
                    {
                        "beats_per_bar": beats_per_bar,
                        "beat_type": beat_type,
                        "beats_per_minute": tempo,
                    }
                )
                controller = self.make_controller(
                    [
                        stopped,
                        stopped,
                        stopped,
                        transport_status("rolling"),
                    ]
                )

                controller.dispatch(1, "primary", "short")

                self.assertEqual(
                    self.transport_calls,
                    [
                        "status",
                        "status",
                        "prepare_play",
                        "status",
                        "start",
                        "status",
                    ],
                )
                self.assertLess(
                    self.events.index("transport:prepare_play"),
                    self.events.index("osc:record_exclusive"),
                )
                self.assertLess(
                    self.events.index("osc:record_exclusive"),
                    self.events.index("transport:start"),
                )
                self.assertEqual(
                    self.transport_start_observations,
                    [(1, True, 0.0)],
                )
                self.assertEqual(self.snapshot.loops[0].state, 10)
                self.assertEqual(
                    self.snapshot.loops[0].loop_len,
                    2.0,
                )
                self.assertEqual(self.snapshot.loops[1].state, 2)
                self.assertEqual(
                    self.snapshot.eighth_per_cycle,
                    expected_eighths,
                )

    def test_single_transfer_start_failure_preserves_existing_loops(self):
        self.prearm_records = True
        self.failed_transport_commands.add("start")
        self.snapshot = make_snapshot(
            make_loop(0, 2, loop_len=4.0, loop_pos=1.0),
            make_loop(1),
            make_loop(2, 10, loop_len=6.0, loop_pos=2.0),
            make_loop(3, 10, loop_len=8.0, loop_pos=3.0),
        )
        controller = self.make_controller(
            [
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("stopped"),
            ]
        )

        with self.assertRaisesRegex(
            LooperControlError,
            "armement REC a été annulé",
        ):
            controller.dispatch(1, "primary", "short")

        self.assertEqual(
            self.hits,
            [(1, "record_exclusive"), (1, "undo_all")],
        )
        self.assertEqual(self.snapshot.loops[0].state, 2)
        self.assertEqual(self.snapshot.loops[0].loop_len, 4.0)
        self.assertEqual(self.snapshot.loops[1].state, 0)
        self.assertEqual(self.snapshot.loops[1].loop_len, 0.0)
        self.assertEqual(self.snapshot.loops[2].state, 10)
        self.assertEqual(self.snapshot.loops[2].loop_len, 6.0)
        self.assertEqual(self.snapshot.loops[3].state, 10)
        self.assertEqual(self.snapshot.loops[3].loop_len, 8.0)

    def test_single_transfer_recovers_when_start_response_is_lost(self):
        self.prearm_records = True
        self.snapshot = make_snapshot(
            make_loop(0, 2, loop_len=4.0, loop_pos=1.0),
            make_loop(1),
            make_loop(2, 10, loop_len=6.0, loop_pos=2.0),
            make_loop(3, 10, loop_len=8.0, loop_pos=3.0),
        )
        controller = self.make_controller(
            [
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("rolling"),
            ]
        )
        original_request = controller.transport_request

        def lose_executed_start_response(command):
            result = original_request(command)
            if command == "start":
                from transport_client import TransportClientError

                raise TransportClientError("response lost after start")
            return result

        controller.transport_request = lose_executed_start_response

        result = controller.dispatch(1, "primary", "short")

        self.assertEqual(
            self.transport_calls,
            ["status", "status", "prepare_play", "status", "start", "status"],
        )
        self.assertEqual(
            self.hits,
            [(1, "record_exclusive"), (0, "mute_on")],
        )
        self.assertNotIn("stop", self.transport_calls)
        self.assertNotIn((1, "undo_all"), self.hits)
        self.assertEqual(self.snapshot.loops[0].state, 10)
        self.assertEqual(self.snapshot.loops[0].loop_len, 4.0)
        self.assertEqual(self.snapshot.loops[1].state, 2)
        self.assertIn("confirmé", result["message"])
        self.assertEqual(self.snapshot.loops[2].loop_len, 6.0)
        self.assertEqual(self.snapshot.loops[3].loop_len, 8.0)

    def test_single_transfer_does_not_rollback_when_recovery_is_uncertain(self):
        self.prearm_records = True
        self.snapshot = make_snapshot(
            make_loop(0, 2, loop_len=4.0, loop_pos=1.0),
            make_loop(1),
            make_loop(2, 10, loop_len=6.0, loop_pos=2.0),
            make_loop(3, 10, loop_len=8.0, loop_pos=3.0),
        )
        controller = self.make_controller(
            [
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("stopped"),
                transport_status("rolling"),
            ]
        )
        original_request = controller.transport_request

        def lose_start_and_status(command):
            result = original_request(command)
            if command == "start":
                self.status_failures = 1
                from transport_client import TransportClientError

                raise TransportClientError("response lost after start")
            return result

        controller.transport_request = lose_start_and_status

        with self.assertRaisesRegex(
            LooperControlError,
            "REC de la piste cible n’a pas été confirmé",
        ):
            controller.dispatch(1, "primary", "short")

        self.assertEqual(self.hits, [(1, "record_exclusive")])
        self.assertNotIn("stop", self.transport_calls)
        self.assertNotIn((1, "undo_all"), self.hits)
        self.assertEqual(self.snapshot.loops[0].state, 4)
        self.assertEqual(self.snapshot.loops[0].loop_len, 4.0)
        self.assertEqual(self.snapshot.loops[1].state, 2)
        self.assertEqual(self.snapshot.loops[1].loop_len, 0.0)

    def test_status_does_not_expose_transfer_only_controls_to_interface(self):
        controller = self.make_controller()

        result = controller.status()

        for control in (
            "quantize",
            "rec_thresh",
            "round_integer_tempo",
            "overdub_quantized",
        ):
            self.assertNotIn(control, result["tracks"][0])

    def test_switch_to_single_is_rejected_when_multiple_tracks_are_active(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0, 2),
            make_loop(1, 5),
            *self.loops[2:],
        )
        controller.set_mode("multi")

        with self.assertRaises(LooperActionConflict):
            controller.set_mode("single")

    def test_quantized_unmute_waits_for_jack_without_restarting_when_rolling(self):
        controller = self.make_controller([transport_status("rolling")])
        self.snapshot = make_snapshot(
            make_loop(
                0,
                10,
                loop_len=4.0,
                sync=True,
                mute_quantized=True,
            ),
            *self.loops[1:],
        )

        controller.dispatch(0, "primary", "short")

        self.assertEqual(self.transport_calls, ["status", "status"])
        self.assertEqual(self.hits, [(0, "mute_off")])

    def test_single_record_mutes_other_audible_track_before_recording(self):
        controller = self.make_controller([transport_status("rolling")])
        self.snapshot = make_snapshot(
            make_loop(0),
            make_loop(1, 4, loop_len=4.0, loop_pos=1.5),
            *self.loops[2:],
        )

        controller.dispatch(0, "primary", "short")

        self.assertEqual(self.hits, [(1, "mute_on"), (0, "record")])
        self.assertEqual(self.snapshot.loops[0].state, 2)
        self.assertEqual(self.snapshot.loops[1].state, 10)
        self.assertEqual(self.snapshot.loops[1].loop_pos, 1.51)

    def test_single_unmute_mutes_other_track_before_unmuting_target(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0, 10, loop_len=4.0),
            make_loop(1, 4, loop_len=4.0),
            *self.loops[2:],
        )

        controller.dispatch(0, "primary", "short")

        self.assertEqual(self.hits, [(1, "mute_on"), (0, "mute_off")])
        self.assertEqual(self.snapshot.loops[0].state, 4)
        self.assertEqual(self.snapshot.loops[1].state, 10)

    def test_single_overdub_mutes_other_audible_track_and_keeps_internal_playback(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0, 4, loop_len=4.0),
            make_loop(1, 4, loop_len=4.0, loop_pos=2.0),
            *self.loops[2:],
        )

        controller.dispatch(0, "primary", "short")

        self.assertEqual(self.hits, [(1, "mute_on"), (0, "overdub")])
        self.assertEqual(self.snapshot.loops[0].state, 5)
        self.assertEqual(self.snapshot.loops[1].state, 10)
        self.assertEqual(self.snapshot.loops[1].loop_pos, 2.01)

    def test_multi_record_and_unmute_never_mute_other_tracks(self):
        controller = self.make_controller([transport_status("rolling")])
        self.snapshot = make_snapshot(
            make_loop(0),
            make_loop(1, 4, loop_len=4.0),
            make_loop(2, 10, loop_len=4.0),
            self.loops[3],
        )
        controller.set_mode("multi")

        controller.dispatch(0, "primary", "short")
        self.clock.advance()
        controller.dispatch(2, "primary", "short")

        self.assertEqual(self.hits, [(0, "record"), (2, "mute_off")])
        self.assertEqual(self.snapshot.loops[1].state, 4)
        self.assertEqual(self.snapshot.loops[2].state, 4)

    def test_multi_to_single_keeps_the_unique_recording_track(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0, 4, loop_len=4.0),
            make_loop(1, 4, loop_len=4.0),
            make_loop(2, 2, loop_len=1.0),
            self.loops[3],
        )
        controller.set_mode("multi")

        result = controller.set_mode("single")

        self.assertEqual(result["mode"], "single")
        self.assertEqual(self.hits, [(0, "mute_on"), (1, "mute_on")])
        self.assertEqual(self.snapshot.loops[2].state, 2)

    def test_multi_to_single_keeps_lowest_audible_index_when_no_operation_is_active(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0),
            make_loop(1, 4, loop_len=4.0),
            make_loop(2, 4, loop_len=4.0),
            self.loops[3],
        )
        controller.set_mode("multi")

        result = controller.set_mode("single")

        self.assertEqual(result["mode"], "single")
        self.assertEqual(self.hits, [(2, "mute_on")])
        self.assertEqual(self.snapshot.loops[1].state, 4)
        self.assertEqual(self.snapshot.loops[2].state, 10)

    def test_multi_to_single_with_no_audible_track_sends_no_unmute(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0),
            make_loop(1, 10, loop_len=4.0),
            make_loop(2, 14, loop_len=2.0),
            self.loops[3],
        )
        controller.set_mode("multi")

        result = controller.set_mode("single")

        self.assertEqual(result["mode"], "single")
        self.assertEqual(self.hits, [])

    def test_single_to_multi_sends_no_unnecessary_osc_commands(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0, 4, loop_len=4.0),
            *self.loops[1:],
        )
        controller.status()

        result = controller.set_mode("multi")

        self.assertEqual(result["mode"], "multi")
        self.assertEqual(self.hits, [])

    def test_failed_mute_does_not_commit_single_and_rereads_status(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0, 4, loop_len=4.0),
            make_loop(1, 4, loop_len=4.0),
            make_loop(2, 4, loop_len=4.0),
            self.loops[3],
        )
        controller.set_mode("multi")
        self.status_reads = 0
        self.failed_commands.add((2, "mute_on"))

        with self.assertRaisesRegex(LooperControlError, "états OSC ont été relus"):
            controller.set_mode("single")

        self.assertGreater(self.status_reads, 0)
        self.assertEqual(self.snapshot.loops[0].state, 4)
        self.assertEqual(self.snapshot.loops[1].state, 10)
        self.assertEqual(self.snapshot.loops[2].state, 4)
        self.assertEqual(controller.set_mode("multi")["mode"], "multi")
        self.assertEqual(self.hits, [(1, "mute_on"), (2, "mute_on")])

    def test_quantized_mute_timeout_does_not_unmute_or_commit_single(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0, 4, loop_len=4.0),
            make_loop(1, 4, loop_len=4.0),
            *self.loops[2:],
        )
        controller.set_mode("multi")
        self.mute_delay_reads[1] = 1000

        with self.assertRaisesRegex(LooperControlError, "transitions|confirmé"):
            controller.set_mode("single")

        self.assertEqual(self.hits, [(1, "mute_on")])
        self.assertEqual(controller._mode, "multi")

    def test_quantized_mute_is_confirmed_before_single_mode_is_committed(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0, 4, loop_len=4.0),
            make_loop(1, 4, loop_len=4.0),
            *self.loops[2:],
        )
        controller.set_mode("multi")
        self.mute_delay_reads[1] = 2

        result = controller.set_mode("single")

        self.assertEqual(result["mode"], "single")
        self.assertEqual(self.hits, [(1, "mute_on")])
        self.assertEqual(self.snapshot.loops[1].state, 10)

    def test_unmute_is_not_sent_before_quantized_other_track_mute_confirms(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0, 10, loop_len=4.0),
            make_loop(1, 4, loop_len=4.0),
            *self.loops[2:],
        )
        self.mute_delay_reads[1] = 1000

        with self.assertRaisesRegex(LooperControlError, "transitions|confirmé"):
            controller.dispatch(0, "primary", "short")

        self.assertEqual(self.hits, [(1, "mute_on")])
        self.assertEqual(self.snapshot.loops[0].state, 10)
        self.assertNotIn((0, "mute_off"), self.hits)

    def test_incomplete_state_does_not_make_an_arbitrary_audibility_decision(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0, 4, loop_len=4.0),
            make_loop(1, -1, loop_len=4.0),
            *self.loops[2:],
        )

        with self.assertRaisesRegex(LooperControlError, "incomplet|incohérent"):
            controller.status()

        self.assertEqual(self.hits, [])

    def test_native_no_next_state_sentinel_is_accepted_for_stable_playback(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0, 4, next_state=-1, loop_len=4.0),
            *self.loops[1:],
        )

        result = controller.status()

        self.assertEqual(result["tracks"][0]["state"], 4)
        self.assertEqual(result["tracks"][0]["next_state"], -1)
        self.assertFalse(result["tracks"][0]["waiting"])
        self.assertFalse(result["tracks"][0]["transition_pending"])

    def test_state_minus_one_remains_invalid(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0, -1, next_state=-1),
            *self.loops[1:],
        )

        with self.assertRaisesRegex(LooperControlError, "incohérent"):
            controller.status()

        self.assertEqual(self.hits, [])

    def test_unknown_next_state_other_than_minus_one_remains_invalid(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0, 4, next_state=21, loop_len=4.0),
            *self.loops[1:],
        )

        with self.assertRaisesRegex(LooperControlError, "incohérent"):
            controller.status()

        self.assertEqual(self.hits, [])

    def test_minus_one_next_state_does_not_create_a_pending_transition(self):
        loop = make_loop(0, 4, next_state=-1, loop_len=4.0)

        self.assertFalse(LooperController._engine_transition_pending(loop))

    def test_muted_track_with_stale_play_next_state_is_stable(self):
        loop = make_loop(0, 10, next_state=4, loop_len=4.0)

        self.assertFalse(LooperController._engine_transition_pending(loop))

    def test_matching_play_state_is_stable(self):
        loop = make_loop(0, 4, next_state=4, loop_len=4.0)

        self.assertFalse(LooperController._engine_transition_pending(loop))

    def test_waiting_marks_a_transition_even_with_stale_next_state(self):
        loop = make_loop(0, 10, next_state=4, waiting=True, loop_len=4.0)

        self.assertTrue(LooperController._engine_transition_pending(loop))

    def test_transitional_state_with_no_next_state_is_pending(self):
        loop = make_loop(0, 1, next_state=-1, loop_len=4.0)

        self.assertTrue(LooperController._engine_transition_pending(loop))

    def test_stable_muted_snapshot_does_not_wait_for_reconciliation(self):
        controller = self.make_controller()
        snapshot = make_snapshot(
            make_loop(0, 10, next_state=4, loop_len=4.0),
            *self.loops[1:],
        )

        result = controller._wait_for_stable_snapshot(snapshot)

        self.assertIs(result, snapshot)
        self.assertEqual(self.clock.now, 0.0)
        self.assertEqual(self.status_reads, 0)

    def test_initialization_reconciles_multiple_audible_tracks(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0, 4, loop_len=4.0),
            make_loop(1, 4, loop_len=4.0),
            *self.loops[2:],
        )

        result = controller.status()

        self.assertEqual(result["mode"], "single")
        self.assertEqual(self.hits, [(1, "mute_on")])
        self.assertEqual(self.snapshot.loops[0].state, 4)
        self.assertEqual(self.snapshot.loops[1].state, 10)

    def test_initialization_with_unavailable_engine_is_bounded_and_explicit(self):
        controller = self.make_controller()
        self.status_failures = 1

        self.assertEqual(self.status_reads, 0)
        with self.assertRaisesRegex(SooperLooperError, "indisponible"):
            controller.status()

        self.assertEqual(self.status_reads, 1)
        self.assertEqual(self.hits, [])


if __name__ == "__main__":
    unittest.main()
