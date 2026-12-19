import ctypes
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
        self.count = 0
        self.destroyed = False
        self.looper_xrun_create = FakeCFunction(self._create)
        self.looper_xrun_status = FakeCFunction(self._status)
        self.looper_xrun_reset = FakeCFunction(self._reset)
        self.looper_xrun_destroy = FakeCFunction(self._destroy)

    def _create(self, error, size):
        ctypes.memmove(error, b"native monitor ready\0", 21)
        return 123

    def _status(self, _monitor, count, error, size):
        count._obj.value = self.count
        ctypes.memmove(error, b"\0", 1)
        return 0

    def _reset(self, _monitor):
        self.count = 0
        return 0

    def _destroy(self, _monitor):
        self.destroyed = True


class JackXrunMonitorTests(unittest.TestCase):
    def test_reads_and_resets_native_xrun_count(self):
        library = FakeJackLibrary()
        with patch("web.jack_monitor.ctypes.CDLL", return_value=library):
            monitor = JackXrunMonitor()

        self.assertEqual(monitor.status(jack_running=False)["count"], None)
        library.count = 2
        self.assertEqual(monitor.status(jack_running=True)["count"], 2)
        self.assertEqual(monitor.reset(), 0)
        self.assertEqual(monitor.status(jack_running=True)["count"], 0)
        monitor.close()
        self.assertTrue(library.destroyed)


if __name__ == "__main__":
    unittest.main()
