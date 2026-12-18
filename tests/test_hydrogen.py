import struct
import unittest
from unittest.mock import patch

from drummer.hydrogen import HydrogenOscClient, hydrogen_capabilities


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
        client.set_loop_mode(True)
        client.set_humanization(swing=25, timing=64, velocity=127)
        client.open_song("/songs/demo.h2song")
        client.load_drumkit("/kits/GMRockKit")

        self.assertEqual(
            [message.split(b"\0", 1)[0].decode() for message, _ in transport.messages],
            [
                "/Hydrogen/PLAY",
                "/Hydrogen/STOP",
                "/Hydrogen/TAP_TEMPO",
                "/Hydrogen/BPM",
                "/Hydrogen/MASTER_VOLUME_ABSOLUTE",
                "/Hydrogen/LOOP_MODE_ACTIVATION",
                "/Hydrogen/HUMANIZATION_SWING_ABSOLUTE",
                "/Hydrogen/HUMANIZATION_TIMING_ABSOLUTE",
                "/Hydrogen/HUMANIZATION_VELOCITY_ABSOLUTE",
                "/Hydrogen/OPEN_SONG",
                "/Hydrogen/LOAD_DRUMKIT",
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
        self.assertEqual(
            struct.unpack(">f", transport.messages[5][0][-4:])[0],
            1.0,
        )
        self.assertEqual(struct.unpack(">f", transport.messages[6][0][-4:])[0], 25)
        self.assertEqual(struct.unpack(">f", transport.messages[7][0][-4:])[0], 64)
        self.assertEqual(struct.unpack(">f", transport.messages[8][0][-4:])[0], 127)
        self.assertIn(b",s\0\0/songs/demo.h2song", transport.messages[9][0])
        self.assertIn(b",s\0\0/kits/GMRockKit", transport.messages[10][0])
        self.assertTrue(all(address == ("127.0.0.1", 9952) for _, address in transport.messages))

    def test_rejects_out_of_range_controls(self):
        client = HydrogenOscClient(transport=FakeTransport())

        with self.assertRaises(ValueError):
            client.set_tempo(301)
        with self.assertRaises(ValueError):
            client.set_master_volume(1.1)
        with self.assertRaises(ValueError):
            client.set_loop_mode(1)
        with self.assertRaises(ValueError):
            client.set_humanization(swing=128, timing=0, velocity=0)

    @patch("drummer.hydrogen.subprocess.run")
    def test_detects_humanization_support_from_hydrogen_version(self, run):
        run.return_value.stdout = "Hydrogen 1.3.0"
        run.return_value.stderr = ""
        run.return_value.returncode = 0

        self.assertTrue(hydrogen_capabilities()["humanization_supported"])

        run.return_value.stdout = "Hydrogen 1.2.7"
        capabilities = hydrogen_capabilities()
        self.assertFalse(capabilities["humanization_supported"])
        self.assertIn("1.2.7", capabilities["humanization_message"])


if __name__ == "__main__":
    unittest.main()
