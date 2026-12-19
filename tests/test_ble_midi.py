#!/usr/bin/env python3

import argparse
import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from midi.ble_gateway import (
    BLE_MIDI_CHARACTERISTIC_UUID,
    BLE_MIDI_SERVICE_UUID,
    DEFAULT_DEVICE_NAME,
    BleMidiGateway,
    BleMidiParser,
    MidiEvent,
    _control_drummer,
    _drummer_command_for_event,
    append_midi_event,
    is_application_event,
    matches_ble_midi_device,
)


def _encode_ble_midi_event(event: MidiEvent, timestamp_ms: int) -> bytes:
    if not 1 <= event.channel <= 16:
        raise ValueError("MIDI channel must be between 1 and 16")
    if not 0 <= event.data1 <= 127:
        raise ValueError("MIDI data1 must be between 0 and 127")

    channel = event.channel - 1
    if event.kind == "control_change":
        if event.data2 is None or not 0 <= event.data2 <= 127:
            raise ValueError("Control Change value must be between 0 and 127")
        status = 0xB0 | channel
        message = bytes((status, event.data1, event.data2))
    elif event.kind == "program_change":
        status = 0xC0 | channel
        message = bytes((status, event.data1))
    else:
        raise ValueError(f"Unsupported MIDI event kind: {event.kind}")

    timestamp = timestamp_ms & 0x1FFF
    header = 0x80 | ((timestamp >> 7) & 0x3F)
    timestamp_byte = 0x80 | (timestamp & 0x7F)
    return bytes((header, timestamp_byte)) + message


def _format_midi_event(event: MidiEvent) -> str:
    if event.kind == "control_change":
        message = f"CC {event.data1}={event.data2}"
    else:
        message = f"PC {event.data1}"
    return f"CH {event.channel} {message} (BLE timestamp {event.timestamp_ms} ms)"


def _write_response_mode(characteristic) -> bool:
    properties = {property_name.lower() for property_name in characteristic.properties}
    if "write" in properties:
        return True
    if "write-without-response" in properties:
        return False
    raise RuntimeError("BLE MIDI characteristic does not support writes")


async def _run_ble_monitor(args: argparse.Namespace) -> None:
    from bleak import BleakClient, BleakScanner

    device = await BleakScanner.find_device_by_filter(
        lambda candidate, advertisement: matches_ble_midi_device(
            advertisement.local_name or candidate.name,
            candidate.address,
            advertisement.service_uuids,
            args.device_name,
        ),
        timeout=10.0,
    )
    if device is None:
        raise RuntimeError(f"BLE MIDI device {args.device_name!r} was not found")

    parser = BleMidiParser()
    print(f"Connecting to {device.name or device.address} ({device.address})")
    async with BleakClient(device) as client:
        characteristic = client.services.get_characteristic(
            BLE_MIDI_CHARACTERISTIC_UUID
        )
        if characteristic is None:
            raise RuntimeError("BLE MIDI characteristic is unavailable")

        def on_notification(_sender, data: bytearray) -> None:
            packet = bytes(data)
            print(f"RX BLE  {packet.hex(' ')}", flush=True)
            try:
                events = parser.feed(packet)
            except ValueError as exc:
                parser.reset()
                print(f"RX parse error: {exc}", flush=True)
                return

            for event in events:
                print(f"RX MIDI {_format_midi_event(event)}", flush=True)

        await client.start_notify(characteristic, on_notification)
        print("Connected; listening for BLE MIDI notifications.")

        if args.send_cc:
            channel, controller, value = args.send_cc
            event = MidiEvent(None, "control_change", channel, controller, value)
        elif args.send_pc:
            channel, program = args.send_pc
            event = MidiEvent(None, "program_change", channel, program)
        else:
            event = None

        if event is not None:
            timestamp_ms = int(time.monotonic() * 1000) & 0x1FFF
            event = MidiEvent(
                timestamp_ms,
                event.kind,
                event.channel,
                event.data1,
                event.data2,
            )
            packet = _encode_ble_midi_event(event, timestamp_ms)
            response = _write_response_mode(characteristic)
            await client.write_gatt_char(
                characteristic,
                packet,
                response=response,
            )
            append_midi_event(event, direction="TX")
            print(f"TX MIDI {_format_midi_event(event)}", flush=True)
            print(f"TX BLE  {packet.hex(' ')}", flush=True)
        else:
            print("TX idle; no --send-cc or --send-pc option was supplied.")

        try:
            if args.duration > 0:
                await asyncio.sleep(args.duration)
            else:
                while True:
                    await asyncio.sleep(3600)
        finally:
            if client.is_connected:
                await client.stop_notify(characteristic)


def _run_debug_cli() -> None:
    argument_parser = argparse.ArgumentParser(
        description="Manually monitor BLE MIDI RX and optionally send one MIDI event."
    )
    argument_parser.add_argument("--monitor", action="store_true", required=True)
    argument_parser.add_argument("--device-name", default=DEFAULT_DEVICE_NAME)
    argument_parser.add_argument(
        "--duration",
        type=float,
        default=0,
        help="Stop after this many seconds; default is to run until Ctrl+C.",
    )
    tx_group = argument_parser.add_mutually_exclusive_group()
    tx_group.add_argument(
        "--send-cc",
        type=int,
        nargs=3,
        metavar=("CHANNEL", "CONTROLLER", "VALUE"),
    )
    tx_group.add_argument(
        "--send-pc",
        type=int,
        nargs=2,
        metavar=("CHANNEL", "PROGRAM"),
    )
    args = argument_parser.parse_args()

    if args.duration < 0:
        argument_parser.error("--duration cannot be negative")
    if args.send_cc:
        channel, controller, value = args.send_cc
        if not 1 <= channel <= 16 or not 0 <= controller <= 127 or not 0 <= value <= 127:
            argument_parser.error("CC requires channel 1..16 and controller/value 0..127")
    if args.send_pc:
        channel, program = args.send_pc
        if not 1 <= channel <= 16 or not 0 <= program <= 127:
            argument_parser.error("PC requires channel 1..16 and program 0..127")

    try:
        asyncio.run(_run_ble_monitor(args))
    except KeyboardInterrupt:
        print("\nBLE MIDI debug monitor stopped.")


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

    def test_encodes_control_change_for_ble_midi(self):
        event = MidiEvent(None, "control_change", 2, 1, 127)

        packet = _encode_ble_midi_event(event, timestamp_ms=0x1234)

        self.assertEqual(packet, bytes.fromhex("a4 b4 b1 01 7f"))
        self.assertEqual(
            BleMidiParser().feed(packet),
            [MidiEvent(0x1234, "control_change", 2, 1, 127)],
        )

    def test_encodes_program_change_for_ble_midi(self):
        event = MidiEvent(None, "program_change", 10, 3)

        packet = _encode_ble_midi_event(event, timestamp_ms=0)

        self.assertEqual(packet, bytes.fromhex("80 80 c9 03"))

    def test_rejects_out_of_range_transmit_values(self):
        with self.assertRaises(ValueError):
            _encode_ble_midi_event(
                MidiEvent(None, "control_change", 2, 1, 128),
                timestamp_ms=0,
            )

    def test_selects_characteristic_write_mode(self):
        class FakeCharacteristic:
            def __init__(self, properties):
                self.properties = properties

        self.assertTrue(_write_response_mode(FakeCharacteristic(["write"])))
        self.assertFalse(
            _write_response_mode(FakeCharacteristic(["write-without-response"]))
        )
        with self.assertRaises(RuntimeError):
            _write_response_mode(FakeCharacteristic(["notify"]))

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

    def test_drummer_controls_map_only_press_edges_on_channel_ten(self):
        mapped = [
            _drummer_command_for_event(MidiEvent(0, "control_change", 10, 3, 127)),
            _drummer_command_for_event(MidiEvent(1, "control_change", 10, 4, 127)),
            _drummer_command_for_event(MidiEvent(2, "control_change", 10, 14, 127)),
            _drummer_command_for_event(MidiEvent(3, "control_change", 10, 15, 64)),
        ]

        self.assertEqual(mapped, [
            ("play", None),
            ("stop", None),
            ("tap_tempo", None),
            ("master_volume", 64 / 127),
        ])
        self.assertIsNone(
            _drummer_command_for_event(MidiEvent(4, "control_change", 10, 3, 0))
        )
        self.assertIsNone(
            _drummer_command_for_event(MidiEvent(5, "control_change", 2, 3, 127))
        )

    def test_all_cc_and_pc_values_pass_on_application_channels(self):
        parser = BleMidiParser()
        events = parser.feed(
            bytes((0x80, 0x80, 0xB1, 0, 0,
                   0x81, 0xC1, 127,
                   0x82, 0xB9, 127, 127,
                   0x83, 0xC9, 0,
                   0x84, 0xB0, 64, 100,
                   0x85, 0xC0, 42,
                   0x86, 0xBF, 1, 1,
                   0x87, 0xCF, 42))
        )

        self.assertEqual(
            [
                (event.kind, event.channel, event.data1, event.data2)
                for event in events
                if is_application_event(event)
            ],
            [
                ("control_change", 2, 0, 0),
                ("program_change", 2, 127, None),
                ("control_change", 10, 127, 127),
                ("program_change", 10, 0, None),
            ],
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
    def test_appends_midi_event_to_json_lines(self):
        event = MidiEvent(123, "control_change", 10, 3, 127)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "midi-events.jsonl"
            with patch("midi.ble_gateway.MIDI_LOG_PATH", path):
                append_midi_event(event)
            record = json.loads(path.read_text(encoding="utf-8"))

        self.assertEqual(record["direction"], "RX")
        self.assertEqual(record["channel"], 10)
        self.assertEqual(record["data2"], 127)
    async def test_drummer_controls_load_the_osc_client_on_demand(self):
        played = asyncio.Event()

        class FakeHydrogenClient:
            def __init__(self):
                self.closed = False

            def play(self):
                played.set()

            def close(self):
                self.closed = True

        client = FakeHydrogenClient()
        queue = asyncio.Queue()
        task = asyncio.create_task(_control_drummer(queue))
        with patch("drummer.hydrogen.HydrogenOscClient", return_value=client):
            queue.put_nowait(MidiEvent(0, "control_change", 10, 3, 127))
            await asyncio.wait_for(played.wait(), timeout=1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertTrue(client.closed)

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
    if "--monitor" in sys.argv[1:]:
        _run_debug_cli()
    else:
        unittest.main()
