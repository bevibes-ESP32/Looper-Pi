import json
import socket
import threading
import unittest
from unittest.mock import patch

from looper.transport import next_bar_frame, request_transport
from audio.transport_coordinator import TransportCoordinator


class FakeUnixSocket:
    def __init__(self):
        self.sent = []
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.closed = True

    def settimeout(self, _timeout):
        pass

    def connect(self, path):
        self.path = path

    def sendall(self, data):
        self.sent.append(data)

    def recv(self, _size):
        return b'{"ok":true,"result":7}\n'


class TransportTests(unittest.TestCase):
    def test_next_bar_frame_uses_current_meter_and_tempo(self):
        self.assertEqual(next_bar_frame(0, 48000, 120, "4/4"), 96000)
        self.assertEqual(next_bar_frame(96000, 48000, 120, "4/4"), 192000)
        self.assertEqual(next_bar_frame(0, 48000, 120, "3/4"), 72000)

    def test_request_transport_sends_json_and_returns_result(self):
        client = FakeUnixSocket()
        with (
            patch.object(socket, "AF_UNIX", 1, create=True),
            patch("looper.transport.socket.socket", return_value=client),
        ):
            result = request_transport("status")

        self.assertEqual(result["result"], 7)
        self.assertEqual(
            json.loads(client.sent[0]),
            {"command": "status"},
        )

    def test_drummer_start_is_queued_when_looper_is_active(self):
        coordinator = object.__new__(TransportCoordinator)
        coordinator._lock = threading.Lock()
        coordinator._drummer_active = False
        coordinator._active_loops = {0}
        coordinator._pending = []
        coordinator._drummer_pending = False
        coordinator._transport_running = True
        coordinator._query = type(
            "Query",
            (),
            {
                "query": lambda self: {
                    "state": 1,
                    "frame": 48000,
                    "frame_rate": 48000,
                }
            },
        )()
        coordinator._transport = type(
            "Transport",
            (),
            {
                "play": lambda self: None,
            },
        )()
        coordinator._next_bar_target = lambda: 96000

        result = coordinator._start_drummer()

        self.assertTrue(result["pending"])
        self.assertEqual(
            coordinator._pending,
            [{"engine": "drummer", "action": "play", "target": 96000}],
        )

    def test_transport_coordinator_status_is_non_rolling_when_query_is_missing(self):
        coordinator = object.__new__(TransportCoordinator)
        coordinator._lock = threading.Lock()
        coordinator._query = None
        coordinator._drummer_active = False
        coordinator._active_loops = set()
        coordinator._pending = []
        coordinator._tempo = 120
        coordinator._meter = "4/4"

        status = coordinator._status()

        self.assertFalse(status["ok"])
        self.assertIn("JACK transport is not ready", status["error"])

    def test_transport_status_is_reconciled_from_jack_state(self):
        coordinator = object.__new__(TransportCoordinator)
        coordinator._lock = threading.Lock()
        coordinator._drummer_active = False
        coordinator._active_loops = set()
        coordinator._pending = []
        coordinator._tempo = 120
        coordinator._meter = "4/4"
        coordinator._transport_running = True

        class Query:
            def query(self):
                return {
                    "state": 0,
                    "frame": 0,
                    "frame_rate": 48000,
                }

        coordinator._query = Query()
        coordinator._transport = type(
            "Transport",
            (),
            {
                "diagnostics": lambda self: "jack_transport is running.",
                "process": lambda self: None,
            },
        )()

        status = coordinator._status()

        self.assertFalse(status["transport_running"])
        self.assertFalse(coordinator._transport_running)


if __name__ == "__main__":
    unittest.main()
