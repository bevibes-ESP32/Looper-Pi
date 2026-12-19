import unittest
import ctypes
from unittest.mock import patch

from web.jack_monitor import JackLevelMonitor, JackXrunMonitor


class FakeCFunction:
    def __init__(self, callback):
        self.callback = callback
        self.argtypes = None
        self.restype = None

    def __call__(self, *arguments):
        return self.callback(*arguments)


class FakeJackLibrary:
    def __init__(self):
        self.xrun_callback = None
        self.shutdown_callback = None
        self.closed_clients = []
        self.open_calls = 0
        self.jack_client_open = FakeCFunction(self._open)
        self.jack_set_xrun_callback = FakeCFunction(self._set_xrun_callback)
        self.jack_on_shutdown = FakeCFunction(self._set_shutdown_callback)
        self.jack_activate = FakeCFunction(lambda _client: 0)
        self.jack_client_close = FakeCFunction(self.closed_clients.append)

    def _open(self, _name, _options, _status):
        self.open_calls += 1
        return 123

    def _set_xrun_callback(self, _client, callback, _argument):
        self.xrun_callback = callback
        return 0

    def _set_shutdown_callback(self, _client, callback, _argument):
        self.shutdown_callback = callback


class JackXrunMonitorTests(unittest.TestCase):
    def test_counts_xrun_callbacks_and_reconnects_without_resetting_count(self):
        library = FakeJackLibrary()
        with patch("web.jack_monitor.ctypes.CDLL", return_value=library):
            monitor = JackXrunMonitor()

        self.assertEqual(monitor.status(jack_running=False)["count"], None)
        self.assertEqual(library.open_calls, 0)

        first_status = monitor.status(jack_running=True)
        library.xrun_callback(None)
        library.xrun_callback(None)
        self.assertEqual(first_status["count"], 0)
        self.assertEqual(monitor.status(jack_running=True)["count"], 2)

        library.shutdown_callback(None)
        self.assertEqual(monitor.status(jack_running=True)["count"], 2)
        self.assertEqual(library.open_calls, 2)

    def test_reset_clears_xrun_count(self):
        library = FakeJackLibrary()
        with patch("web.jack_monitor.ctypes.CDLL", return_value=library):
            monitor = JackXrunMonitor()
        monitor.status(jack_running=True)
        library.xrun_callback(None)
        library.xrun_callback(None)

        self.assertEqual(monitor.reset(), 0)
        self.assertEqual(monitor.status(jack_running=True)["count"], 0)

    def test_closes_client_when_xrun_callback_cannot_be_registered(self):
        library = FakeJackLibrary()
        library.jack_set_xrun_callback = FakeCFunction(lambda *_arguments: 1)
        with patch("web.jack_monitor.ctypes.CDLL", return_value=library):
            monitor = JackXrunMonitor()

        status = monitor.status(jack_running=True)

        self.assertIsNone(status["count"])
        self.assertIn("register the JACK xrun callback", status["error"])
        self.assertEqual(library.closed_clients, [123])


class JackLevelMonitorTests(unittest.TestCase):
    def test_reads_input_and_output_peak_levels(self):
        class Library:
            def __init__(self):
                self.process_callback = None
                self.connect_calls = []
                self.input_buffer = (ctypes.c_float * 2)(0.25, -0.5)
                self.output_buffer = (ctypes.c_float * 2)(0.75, -0.25)
                self.jack_client_open = FakeCFunction(lambda *_args: 123)
                self.jack_set_process_callback = FakeCFunction(
                    self._set_process_callback
                )
                self.jack_port_register = FakeCFunction(self._register)
                self.jack_port_get_buffer = FakeCFunction(self._get_buffer)
                self.jack_get_buffer_size = FakeCFunction(lambda _client: 2)
                self.jack_activate = FakeCFunction(lambda _client: 0)
                self.jack_connect = FakeCFunction(self._connect)
                self.jack_client_close = FakeCFunction(lambda _client: 0)

            def _set_process_callback(self, _client, callback, _argument):
                self.process_callback = callback
                return 0

            def _register(self, _client, name, *_args):
                return 10 if name == b"input" else 11

            def _get_buffer(self, port, _size):
                buffer = self.input_buffer if port == 10 else self.output_buffer
                return ctypes.addressof(buffer)

            def _connect(self, _client, source, destination):
                self.connect_calls.append((source, destination))
                return 0

        library = Library()
        with patch("web.jack_monitor.ctypes.CDLL", return_value=library):
            monitor = JackLevelMonitor()
            result = monitor.status(
                jack_running=True,
                output_sources=["sooperlooper:loop0_out_1"],
            )
            library.process_callback(None)
            result = monitor.status(
                jack_running=True,
                output_sources=["sooperlooper:loop0_out_1"],
            )

        self.assertEqual(result["input"], 0.5)
        self.assertEqual(result["output"], 0.75)
        self.assertIn(
            (b"sooperlooper:loop0_out_1", b"LooperPiLevelMonitor:output"),
            library.connect_calls,
        )


if __name__ == "__main__":
    unittest.main()
