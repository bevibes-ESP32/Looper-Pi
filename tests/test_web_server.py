import json
import socket
import subprocess
import threading
import unittest
from unittest.mock import patch

from web.server import (
    LOOP_ACTIONS,
    LooperRequestHandler,
    _jack_state,
    _is_local_address,
    _looper_states,
    create_server,
)


class FakeLooperClient:
    def __init__(self):
        self.closed = False
        self.calls = []
        self.fail_on = None

    def get_parameter(self, loop_index, control, timeout):
        self.calls.append((loop_index, control, timeout))
        if self.fail_on == (loop_index, control):
            raise TimeoutError(f"{control} is unavailable")
        values = {
            "state": {0: 0.0, 1: 2.0, 2: 4.0, 3: 10.0},
            "loop_pos": {1: 1.25, 2: 2.5, 3: 0.5},
            "loop_len": {1: 4.0, 2: 5.0, 3: 2.0},
        }
        return values[control][loop_index]

    def close(self):
        self.closed = True


class WebServerTests(unittest.TestCase):
    def _post(self, path, payload, headers=()):
        server = create_server("127.0.0.1", 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            body = json.dumps(payload).encode("utf-8")
            request = (
                f"POST {path} HTTP/1.1\r\n"
                f"Host: localhost\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n"
            ).encode("ascii")
            request += b"".join(
                f"{name}: {value}\r\n".encode("ascii") for name, value in headers
            )
            request += b"\r\n" + body
            with socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=3) as client:
                client.sendall(request)
                response = b""
                while True:
                    chunk = client.recv(4096)
                    if not chunk:
                        break
                    response += chunk
            return response
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_loop_status_uses_documented_sooperlooper_states(self):
        client = FakeLooperClient()
        with patch("web.server.SooperLooperOscClient", return_value=client):
            loops = _looper_states(4)

        self.assertEqual(
            [loop["state"] for loop in loops],
            ["Off", "Recording", "Playing", "Muted"],
        )
        self.assertIsNone(loops[0]["position"])
        self.assertEqual(loops[1]["position"], 1.25)
        self.assertEqual(loops[1]["length"], 4.0)
        self.assertEqual(
            [control for _, control, _ in client.calls],
            [
                "state",
                "state", "loop_pos", "loop_len",
                "state", "loop_pos", "loop_len",
                "state", "loop_pos", "loop_len",
            ],
        )
        self.assertTrue(client.closed)

    def test_loop_status_skips_osc_queries_when_audio_is_stopped(self):
        with patch("web.server.SooperLooperOscClient") as client_factory:
            loops = _looper_states(2, audio_active=False)

        client_factory.assert_not_called()
        self.assertEqual([loop["state"] for loop in loops], ["Unavailable", "Unavailable"])
        self.assertTrue(all(loop["position"] is None for loop in loops))

    def test_loop_status_preserves_state_when_timeline_data_is_unavailable(self):
        client = FakeLooperClient()
        client.fail_on = (1, "loop_pos")
        with patch("web.server.SooperLooperOscClient", return_value=client):
            loops = _looper_states(2)

        self.assertEqual(loops[1]["state"], "Recording")
        self.assertIsNone(loops[1]["position"])
        self.assertIn("loop_pos is unavailable", loops[1]["timeline_error"])
        self.assertTrue(client.closed)

    def test_action_mapping_uses_documented_engine_commands(self):
        self.assertEqual(LOOP_ACTIONS["play"], "trigger")
        self.assertEqual(LOOP_ACTIONS["pause"], "pause")
        self.assertEqual(LOOP_ACTIONS["clear"], "undo_all")

    def test_jack_status_uses_the_user_dbus_session(self):
        result = subprocess.CompletedProcess(
            ["jack_control", "status"],
            0,
            stdout="started\n",
            stderr="",
        )
        with (
            patch("web.server.os.getuid", return_value=1000, create=True),
            patch("web.server.subprocess.run", return_value=result) as run,
        ):
            status = _jack_state()

        self.assertEqual(status, {"state": "started"})
        environment = run.call_args.kwargs["env"]
        self.assertEqual(environment["XDG_RUNTIME_DIR"], "/run/user/1000")
        self.assertEqual(
            environment["DBUS_SESSION_BUS_ADDRESS"],
            "unix:path=/run/user/1000/bus",
        )

    def test_network_filter_accepts_private_and_rejects_public_addresses(self):
        self.assertTrue(_is_local_address("192.168.1.2"))
        self.assertTrue(_is_local_address("127.0.0.1"))
        self.assertFalse(_is_local_address("8.8.8.8"))

    def test_mutation_requires_same_site_web_request_header(self):
        response = self._post(
            "/api/looper/command",
            {"loop": 0, "action": "not-supported"},
            (("X-Looper-Pi-Request", "web-ui"),),
        )
        self.assertIn(b"HTTP/1.0 400", response)
        self.assertIn(b"Unsupported SooperLooper action.", response)

        rejected = self._post("/api/looper/command", {"loop": 0, "action": "record"})
        self.assertIn(b"HTTP/1.0 403", rejected)
        self.assertIn(b"Missing web-interface request header.", rejected)

    def test_static_page_is_served_once_with_security_headers(self):
        server = create_server("127.0.0.1", 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        port = server.server_address[1]
        with socket.create_connection(("127.0.0.1", port), timeout=3) as client:
            client.sendall(
                b"GET / HTTP/1.1\r\n"
                b"Host: localhost\r\n"
                b"Connection: close\r\n\r\n"
            )
            response = b""
            while True:
                chunk = client.recv(4096)
                if not chunk:
                    break
                response += chunk

        self.assertEqual(response.count(b"HTTP/1.0 200"), 1)
        self.assertIn(b"Content-Security-Policy", response)
        self.assertIn(b"<h1>Looper Pi</h1>", response)
        self.assertIn(b'<html lang="en">', response)
        self.assertIn(b'role="tablist"', response)
        self.assertIn(b'aria-controls="panel-looper"', response)
        self.assertIn(b'aria-controls="panel-drummer"', response)
        self.assertIn(b'aria-controls="panel-audio"', response)
        self.assertNotIn(b"Acc\xc3\xa8s r\xc3\xa9seau local", response)
        body = response.split(b"\r\n\r\n", 1)[1]
        looper_panel = body.split(b'id="panel-looper"', 1)[1].split(b"</section>", 1)[0]
        audio_panel = body.split(b'id="panel-audio"', 1)[1].split(b"</section>", 1)[0]
        self.assertIn(b'id="loop-settings-form"', looper_panel)
        self.assertIn(b'id="loop-count"', looper_panel)
        self.assertNotIn(b'id="loop-count"', audio_panel)


if __name__ == "__main__":
    unittest.main()
