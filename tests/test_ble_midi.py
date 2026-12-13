import asyncio
import unittest

from midi.ble_gateway import (
    BLE_MIDI_SERVICE_UUID,
    BleMidiGateway,
    BleMidiParser,
    is_application_event,
    matches_ble_midi_device,
)


class BleMidiParserTests(unittest.TestCase):
    def test_decodes_control_change_and_program_change(self):
        parser = BleMidiParser()
        events = parser.feed(bytes((0x80, 0x85, 0xB1, 1, 127, 0x86, 0xC1, 3)))

        self.assertEqual(len(events), 2)
        self.assertEqual(
            (events[0].timestamp_ms, events[0].kind, events[0].channel,
             events[0].data1, events[0].data2),
            (5, "control_change", 2, 1, 127),
        )
        self.assertEqual(
            (events[1].timestamp_ms, events[1].kind, events[1].channel,
             events[1].data1, events[1].data2),
            (6, "program_change", 2, 3, None),
        )

    def test_decodes_captured_expression_packet(self):
        parser = BleMidiParser()
        events = parser.feed(bytes.fromhex("bb d6 b1 01 7c"))

        self.assertEqual(
            (events[0].timestamp_ms, events[0].kind, events[0].channel,
             events[0].data1, events[0].data2),
            (7638, "control_change", 2, 1, 124),
        )

    def test_supports_running_status_across_packets(self):
        parser = BleMidiParser()
        first = parser.feed(bytes((0x80, 0x80, 0xB1, 1, 127)))
        second = parser.feed(bytes((0x80, 0x81, 2, 0)))

        self.assertEqual(len(first), 1)
        self.assertEqual(
            (second[0].kind, second[0].channel, second[0].data1, second[0].data2),
            ("control_change", 2, 2, 0),
        )

    def test_completes_partial_message_from_next_packet(self):
        parser = BleMidiParser()
        first = parser.feed(bytes((0x80, 0x80, 0xB9, 10)))
        second = parser.feed(bytes((0x80, 0x81, 64)))

        self.assertEqual(first, [])
        self.assertEqual(
            (second[0].timestamp_ms, second[0].channel, second[0].data1, second[0].data2),
            (0, 10, 10, 64),
        )

    def test_channel_filter_keeps_looper_and_drummer_channels(self):
        parser = BleMidiParser()
        events = parser.feed(
            bytes((0x80, 0x80, 0xB0, 1, 127, 0x81, 0xB1, 2, 64,
                   0x82, 0xB9, 3, 0))
        )

        self.assertEqual(
            [(event.channel, event.data1) for event in events if is_application_event(event)],
            [(2, 2), (10, 3)],
        )

    def test_rejects_data_without_running_status(self):
        parser = BleMidiParser()
        with self.assertRaises(ValueError):
            parser.feed(bytes((0x80, 0x80, 1, 127)))

    def test_discovers_unnamed_device_by_ble_midi_service(self):
        self.assertTrue(
            matches_ble_midi_device(
                "E4-B0-63-B4-1C-79",
                "E4:B0:63:B4:1C:79",
                [BLE_MIDI_SERVICE_UUID],
            )
        )

    def test_does_not_match_an_unrelated_named_ble_midi_device(self):
        self.assertFalse(
            matches_ble_midi_device(
                "Different MIDI device",
                "E4:B0:63:B4:1C:79",
                [BLE_MIDI_SERVICE_UUID],
            )
        )


class BleMidiGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_receive_loop_detects_disconnect_without_bleak_callback(self):
        class FakeServices:
            @staticmethod
            def get_characteristic(_uuid):
                return object()

        class FakeClient:
            def __init__(self, _device):
                self.is_connected = True
                self.services = FakeServices()
                self.notification_callback = None

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                self.is_connected = False

            async def start_notify(self, _uuid, callback):
                self.notification_callback = callback
                asyncio.get_running_loop().call_later(
                    0.02, setattr, self, "is_connected", False
                )

            async def stop_notify(self, _uuid):
                raise AssertionError("Notifications are already disconnected")

        gateway = BleMidiGateway(asyncio.Queue())
        await asyncio.wait_for(
            gateway._receive_from_device(FakeClient, RuntimeError, object()),
            timeout=1.0,
        )

        self.assertEqual(gateway.state, "connected")


if __name__ == "__main__":
    unittest.main()
