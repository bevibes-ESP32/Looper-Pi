import sys
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "drummer"))

import hydrogen


class HydrogenControlTests(unittest.TestCase):
    def test_osc_stop_packet_has_documented_address_and_type_header(self):
        packet = hydrogen.encode_osc_message("/Hydrogen/STOP/")

        self.assertTrue(packet.startswith(b"/Hydrogen/STOP/\0"))
        self.assertIn(b",\0\0\0", packet)

    def test_osc_bpm_packet_contains_float_argument(self):
        packet = hydrogen.encode_osc_message("/Hydrogen/BPM/", (("f", 120.0),))

        self.assertIn(b",f\0\0", packet)
        self.assertEqual(len(packet), 24)

    def test_hydrogen_midi_ports_are_discovered_by_mido(self):
        fake_mido = mock.Mock()
        fake_mido.get_input_names.return_value = [
            "Midi Through",
            "Hydrogen:Hydrogen Midi-Out 129:1",
        ]
        fake_mido.get_output_names.return_value = [
            "sooperlooper",
            "Hydrogen:Hydrogen Midi-In 129:0",
        ]
        with mock.patch.dict(sys.modules, {"mido": fake_mido}):
            inputs, outputs = hydrogen.discover_hydrogen_midi_ports()

        self.assertEqual(inputs, ["Hydrogen:Hydrogen Midi-Out 129:1"])
        self.assertEqual(outputs, ["Hydrogen:Hydrogen Midi-In 129:0"])


if __name__ == "__main__":
    unittest.main()
