import socket
import struct
import threading
import unittest
from urllib.parse import urlparse

from looper.sooperlooper import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    SooperLooperOscClient,
    SooperLooperMonitor,
    decode_osc_message,
    encode_osc_message,
)


class FakeDatagramTransport:
    def __init__(self):
        self.datagrams = []
        self.closed = False

    def sendto(self, data, address):
        self.datagrams.append((data, address))
        return len(data)

    def close(self):
        self.closed = True


class FakeReplyingTransport(FakeDatagramTransport):
    def sendto(self, data, address):
        result = super().sendto(data, address)
        request_path, arguments = decode_osc_message(data)
        if request_path.endswith("/get"):
            control, return_url, return_path = arguments
            destination = urlparse(return_url)
            instance = -2 if request_path == "/get" else int(request_path.split("/")[2])
            response = encode_osc_message(
                return_path,
                instance,
                control,
                4.0,
            )
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                sender.sendto(response, (destination.hostname, destination.port))
        return result


class SooperLooperOscClientTests(unittest.TestCase):
    def test_hit_sends_documented_osc_command_to_default_endpoint(self):
        transport = FakeDatagramTransport()
        client = SooperLooperOscClient(transport=transport)

        client.hit(0, "record")

        self.assertEqual(
            transport.datagrams,
            [(encode_osc_message("/sl/0/hit", "record"), (DEFAULT_HOST, DEFAULT_PORT))],
        )

    def test_down_and_up_send_press_and_release_paths(self):
        transport = FakeDatagramTransport()
        client = SooperLooperOscClient(transport=transport)

        client.down(2, "overdub")
        client.up(2, "overdub")

        self.assertEqual(
            [packet for packet, _address in transport.datagrams],
            [
                encode_osc_message("/sl/2/down", "overdub"),
                encode_osc_message("/sl/2/up", "overdub"),
            ],
        )

    def test_set_parameter_encodes_an_osc_float(self):
        transport = FakeDatagramTransport()
        client = SooperLooperOscClient(transport=transport)

        client.set_parameter(1, "wet", 0.5)

        packet, _address = transport.datagrams[0]
        self.assertEqual(packet[:12], b"/sl/1/set\0\0\0")
        self.assertEqual(packet[12:16], b",sf\0")
        self.assertEqual(packet[16:20], b"wet\0")
        self.assertEqual(struct.unpack(">f", packet[-4:])[0], 0.5)

    def test_set_global_parameter_uses_documented_global_path(self):
        transport = FakeDatagramTransport()
        client = SooperLooperOscClient(transport=transport)

        client.set_global_parameter("tempo", 120.0)

        packet, _address = transport.datagrams[0]
        self.assertEqual(decode_osc_message(packet), ("/set", ("tempo", 120.0)))

    def test_get_parameter_sends_query_and_decodes_response(self):
        transport = FakeReplyingTransport()
        client = SooperLooperOscClient(transport=transport)

        state = client.get_parameter(0, "state")

        self.assertEqual(state, 4.0)
        request_path, request_arguments = decode_osc_message(
            transport.datagrams[0][0]
        )
        self.assertEqual(request_path, "/sl/0/get")
        self.assertEqual(request_arguments[0], "state")
        self.assertTrue(request_arguments[1].startswith("osc.udp://127.0.0.1:"))
        self.assertTrue(request_arguments[2].startswith("/looper/reply/"))

    def test_get_global_parameter_sends_query_and_decodes_response(self):
        transport = FakeReplyingTransport()
        client = SooperLooperOscClient(transport=transport)

        tempo = client.get_global_parameter("tempo")

        self.assertEqual(tempo, 4.0)
        request_path, request_arguments = decode_osc_message(
            transport.datagrams[0][0]
        )
        self.assertEqual(request_path, "/get")
        self.assertEqual(request_arguments[0], "tempo")
        self.assertTrue(request_arguments[1].startswith("osc.udp://127.0.0.1:"))
        self.assertTrue(request_arguments[2].startswith("/looper/reply/"))

    def test_global_parameter_timeout_reports_global_settings(self):
        client = SooperLooperOscClient(transport=FakeDatagramTransport())

        with self.assertRaisesRegex(TimeoutError, "global settings"):
            client.get_global_parameter("tempo", timeout=0.001)

    def test_decode_osc_message_rejects_truncated_numeric_arguments(self):
        with self.assertRaises(ValueError):
            decode_osc_message(b"/reply\0\0\0,i\0\0\x00")

    def test_rejects_unsupported_commands_and_invalid_loop_indexes(self):
        client = SooperLooperOscClient(transport=FakeDatagramTransport())

        with self.assertRaises(ValueError):
            client.hit(0, "stop")
        with self.assertRaises(ValueError):
            client.hit(-2, "record")

    def test_rejects_non_finite_parameter_values(self):
        client = SooperLooperOscClient(transport=FakeDatagramTransport())

        with self.assertRaises(ValueError):
            client.set_parameter(0, "wet", float("nan"))

    def test_close_releases_the_udp_transport(self):
        transport = FakeDatagramTransport()
        client = SooperLooperOscClient(transport=transport)

        client.close()

        self.assertTrue(transport.closed)

    def test_register_auto_update_sends_documented_osc_message(self):
        transport = FakeDatagramTransport()
        client = SooperLooperOscClient(transport=transport)

        client.register_auto_update(
            1,
            "state",
            100,
            "osc.udp://127.0.0.1:12345",
            "/looper/update",
        )

        packet, _address = transport.datagrams[0]
        self.assertEqual(
            decode_osc_message(packet),
            (
                "/sl/1/register_auto_update",
                ("state", 100, "osc.udp://127.0.0.1:12345", "/looper/update"),
            ),
        )


class SooperLooperMonitorTests(unittest.TestCase):
    def test_registers_all_loop_controls(self):
        class FakeMonitorClient:
            def __init__(self):
                self.calls = []

            def register_auto_update(
                self,
                loop_index,
                control,
                interval_ms,
                return_url,
                return_path,
            ):
                self.calls.append(
                    (loop_index, control, interval_ms, return_url, return_path)
                )

        monitor = object.__new__(SooperLooperMonitor)
        monitor._loop_count = 2
        monitor._interval_ms = 100
        monitor._return_url = "osc.udp://127.0.0.1:12345"
        monitor._return_path = "/looper/update"
        monitor._client = FakeMonitorClient()
        monitor._registration_lock = threading.Lock()

        monitor._register()

        self.assertEqual(
            [
                (loop_index, control)
                for loop_index, control, *_rest in monitor._client.calls
            ],
            [
                (0, "state"),
                (0, "loop_pos"),
                (0, "loop_len"),
                (0, "out_peak_meter"),
                (1, "state"),
                (1, "loop_pos"),
                (1, "loop_len"),
                (1, "out_peak_meter"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
