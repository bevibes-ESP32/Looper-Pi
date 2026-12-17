import struct
import unittest

from drummer.hydrogen import HydrogenOscClient


class FakeTransport:
    def __init__(self):
        self.messages = []
        self.closed = False

    def sendto(self, message, address):
        self.messages.append((message, address))

    def close(self):
        self.closed = True


class HydrogenOscTests(unittest.TestCase):
    def test_commands_encode_hydrogen_osc_paths_and_arguments(self):
        transport = FakeTransport()
        client = HydrogenOscClient(transport=transport)

        client.play()
        client.stop()
        client.tap_tempo()
        client.set_tempo(120)
        client.set_master_volume(0.5)

        self.assertEqual(
            [message.split(b"\0", 1)[0].decode() for message, _ in transport.messages],
            [
                "/Hydrogen/PLAY",
                "/Hydrogen/STOP",
                "/Hydrogen/TAP_TEMPO",
                "/Hydrogen/BPM",
                "/Hydrogen/MASTER_VOLUME_ABSOLUTE",
            ],
        )
        self.assertEqual(
            struct.unpack(">f", transport.messages[3][0][-4:])[0],
            120,
        )
        self.assertEqual(
            struct.unpack(">f", transport.messages[4][0][-4:])[0],
            0.5,
        )
        self.assertTrue(all(address == ("127.0.0.1", 9952) for _, address in transport.messages))

    def test_rejects_out_of_range_controls(self):
        client = HydrogenOscClient(transport=FakeTransport())

        with self.assertRaises(ValueError):
            client.set_tempo(301)
        with self.assertRaises(ValueError):
            client.set_master_volume(1.1)


if __name__ == "__main__":
    unittest.main()
