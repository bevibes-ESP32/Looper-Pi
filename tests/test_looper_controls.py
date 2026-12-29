import queue
import socket
import sys
import threading
import unittest
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "audio"))

from looper_controller import (
    LooperActionConflict,
    LooperController,
    LooperControlError,
)
from sooperlooper_client import (
    LoopStatus,
    SooperLooperClient,
    SooperLooperError,
    SooperLooperStatus,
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
        self.last_sync_source_reply = None
        self.controls = [
            {
                "state": 0.0,
                "next_state": 0.0,
                "waiting": 0.0,
                "loop_len": 0.0,
                "loop_pos": 0.0,
                "sync": 1.0,
                "mute_quantized": 1.0,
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
        self.commands.put((path, arguments))


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, duration):
        self.now += duration

    def advance(self, duration=0.2):
        self.now += duration


def make_loop(index, state=0, *, next_state=None, waiting=False, loop_len=0.0,
              loop_pos=0.0, sync=False, mute_quantized=False):
    return LoopStatus(
        index=index,
        state=state,
        next_state=state if next_state is None else next_state,
        waiting=waiting,
        loop_len=loop_len,
        loop_pos=loop_pos,
        sync=sync,
        mute_quantized=mute_quantized,
    )


def make_snapshot(*loops, sync_source=-1.0):
    return SooperLooperStatus("1.7.8", 4, sync_source, tuple(loops))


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

    def test_status_parses_native_global_sync_source_reply(self):
        self.engine.controls[0].update(
            state=4.0,
            next_state=4.0,
            loop_len=3.5,
            loop_pos=1.25,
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

    def test_hit_sends_exact_native_osc_command_without_down_or_up(self):
        client = SooperLooperClient(
            host=self.engine.address[0],
            port=self.engine.address[1],
        )

        client.hit(2, "undo_all")
        path, arguments = self.engine.commands.get(timeout=1)

        self.assertEqual(path, "/sl/2/hit")
        self.assertEqual(arguments, ("undo_all",))

    def test_hit_rejects_unapproved_command_names(self):
        client = SooperLooperClient()

        with self.assertRaises(ValueError):
            client.hit(0, "quit")


class LooperControllerTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.loops = [make_loop(index) for index in range(4)]
        self.snapshot = make_snapshot(*self.loops)
        self.hits = []
        self.transport_calls = []
        self.client = self.FakeClient(self)

    class FakeClient:
        def __init__(self, parent):
            self.parent = parent

        def status(self):
            return self.parent.snapshot

        def hit(self, loop_index, command):
            self.parent.hits.append((loop_index, command))

    def make_controller(self, transport_states=()):
        states = list(transport_states)

        def request(command):
            self.transport_calls.append(command)
            if command == "play":
                return {"ok": True}
            if states:
                return states.pop(0)
            return transport_status("rolling")

        return LooperController(
            client=self.client,
            transport_request=request,
            sleep=self.clock.sleep,
            monotonic=self.clock.monotonic,
        )

    def test_empty_record_starts_stopped_transport_once_then_sends_record(self):
        controller = self.make_controller(
            [transport_status("stopped"), transport_status("rolling")]
        )

        result = controller.dispatch(0, "primary", "short")

        self.assertEqual(self.transport_calls, ["status", "play", "status"])
        self.assertEqual(self.hits, [(0, "record")])
        self.assertIn("attente de confirmation", result["message"])

    def test_empty_record_does_not_reposition_rolling_transport(self):
        controller = self.make_controller([transport_status("rolling")])

        controller.dispatch(0, "primary", "short")

        self.assertEqual(self.transport_calls, ["status"])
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

    def test_pending_transition_rejects_conflicting_short_action(self):
        controller = self.make_controller()
        self.snapshot = make_snapshot(
            make_loop(0, 1, next_state=2, waiting=True), *self.loops[1:]
        )

        with self.assertRaises(LooperActionConflict):
            controller.dispatch(0, "primary", "short")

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

    def test_single_blocks_concurrent_recording_but_multi_allows_it(self):
        controller = self.make_controller([transport_status("rolling")])
        self.snapshot = make_snapshot(
            make_loop(0, 2), *self.loops[1:]
        )

        with self.assertRaises(LooperActionConflict):
            controller.dispatch(1, "primary", "short")

        controller.set_mode("multi")
        controller.dispatch(1, "primary", "short")
        self.assertEqual(self.hits, [(1, "record")])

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

        self.assertEqual(self.transport_calls, ["status"])
        self.assertEqual(self.hits, [(0, "mute_off")])


if __name__ == "__main__":
    unittest.main()
