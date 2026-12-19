import unittest
from unittest.mock import patch

from web.jack_monitor import JackXrunMonitor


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


if __name__ == "__main__":
    unittest.main()
