#!/usr/bin/env python3
"""Receive channel 2 and 10 MIDI events from the FBVtoMIDI BLE peripheral."""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

BLE_MIDI_SERVICE_UUID = "03B80E5A-EDE8-4B33-A751-6CE34EC4C700"
BLE_MIDI_CHARACTERISTIC_UUID = "7772E5DB-3868-4112-A1A9-F2669D106BF3"
DEFAULT_DEVICE_NAME = "FBVtoMIDI"
APPLICATION_CHANNELS = frozenset((2, 10))
DRUMMER_CHANNEL = 10
LOGGER = logging.getLogger("looperpi.midi.ble")
MIDI_LOG_PATH = Path(
    os.environ.get(
        "LOOPER_PI_MIDI_LOG",
        str(Path.home() / ".local" / "state" / "looper-pi" / "midi-events.jsonl"),
    )
).expanduser()


@dataclass(frozen=True)
class MidiEvent:
    timestamp_ms: int | None
    kind: Literal["control_change", "program_change"]
    channel: int
    data1: int
    data2: int | None = None


def append_midi_event(event: MidiEvent, direction: str = "RX") -> None:
    record = {
        "timestamp": event.timestamp_ms,
        "direction": direction,
        "kind": event.kind,
        "channel": event.channel,
        "data1": event.data1,
        "data2": event.data2,
    }
    MIDI_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with MIDI_LOG_PATH.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, separators=(",", ":")) + "\n")


class BleMidiParser:
    """Decode BLE MIDI timestamp framing and channel voice CC/PC messages."""

    def __init__(self) -> None:
        self._running_status: int | None = None
        self._pending_status: int | None = None
        self._pending_data: list[int] = []
        self._pending_timestamp: int | None = None
        self._in_sysex = False
        self._last_timestamp: int | None = None

    def reset(self) -> None:
        self._running_status = None
        self._pending_status = None
        self._pending_data.clear()
        self._pending_timestamp = None
        self._in_sysex = False
        self._last_timestamp = None

    def feed(self, packet: bytes) -> list[MidiEvent]:
        if not packet:
            return []
        if packet[0] & 0x80 == 0:
            raise ValueError("BLE MIDI packet is missing its timestamp header")

        header_timestamp = packet[0] & 0x3F
        offset = 1
        events: list[MidiEvent] = []

        while offset < len(packet):
            timestamp: int | None = self._last_timestamp
            if packet[offset] & 0x80:
                timestamp = (header_timestamp << 7) | (packet[offset] & 0x7F)
                self._last_timestamp = timestamp
                offset += 1

            if self._in_sysex:
                while offset < len(packet):
                    value = packet[offset]
                    offset += 1
                    if value == 0xF7:
                        self._in_sysex = False
                        self._running_status = None
                        break
                    if value & 0x80 and offset < len(packet) and packet[offset] == 0xF7:
                        offset += 1
                        self._in_sysex = False
                        self._running_status = None
                        break
                continue

            if self._pending_status is not None:
                status = self._pending_status
                required = self._data_length(status)
                while offset < len(packet) and len(self._pending_data) < required:
                    value = packet[offset]
                    if value & 0x80:
                        break
                    self._pending_data.append(value)
                    offset += 1

                if len(self._pending_data) < required:
                    if offset < len(packet):
                        raise ValueError("BLE MIDI event was interrupted before completion")
                    break

                self._append_event(
                    events,
                    status,
                    self._pending_data,
                    self._pending_timestamp,
                )
                self._pending_status = None
                self._pending_data.clear()
                self._pending_timestamp = None
                continue

            if offset >= len(packet):
                break

            value = packet[offset]
            if value & 0x80:
                status = value
                offset += 1
                if status >= 0xF8:
                    continue
                if status == 0xF0:
                    self._in_sysex = True
                    self._running_status = None
                    continue
                if status == 0xF7:
                    self._running_status = None
                    continue
                if status < 0xF0:
                    self._running_status = status
                else:
                    self._running_status = None
            else:
                if self._running_status is None:
                    raise ValueError("MIDI data byte received without running status")
                status = self._running_status

            if status < 0xF0:
                required = self._data_length(status)
                data: list[int] = []
                while offset < len(packet) and len(data) < required:
                    data_byte = packet[offset]
                    if data_byte & 0x80:
                        break
                    data.append(data_byte)
                    offset += 1
                if len(data) < required:
                    if offset < len(packet):
                        raise ValueError("BLE MIDI event was interrupted before completion")
                    self._pending_status = status
                    self._pending_data = data
                    self._pending_timestamp = timestamp
                    break
                self._append_event(events, status, data, timestamp)
            else:
                required = self._system_data_length(status)
                consumed = 0
                while offset < len(packet) and consumed < required:
                    if packet[offset] & 0x80:
                        break
                    offset += 1
                    consumed += 1
                if consumed < required and offset == len(packet):
                    break
                if consumed < required:
                    raise ValueError("BLE MIDI system message was interrupted")

        return events

    @staticmethod
    def _data_length(status: int) -> int:
        return 1 if status & 0xF0 in (0xC0, 0xD0) else 2

    @staticmethod
    def _system_data_length(status: int) -> int:
        return {0xF1: 1, 0xF2: 2, 0xF3: 1}.get(status, 0)

    @staticmethod
    def _append_event(
        events: list[MidiEvent],
        status: int,
        data: list[int],
        timestamp: int | None,
    ) -> None:
        family = status & 0xF0
        channel = (status & 0x0F) + 1
        if family == 0xB0:
            events.append(MidiEvent(timestamp, "control_change", channel, data[0], data[1]))
        elif family == 0xC0:
            events.append(MidiEvent(timestamp, "program_change", channel, data[0]))


def is_application_event(event: MidiEvent) -> bool:
    return event.channel in APPLICATION_CHANNELS


def matches_ble_midi_device(
    advertised_name: str | None,
    device_address: str,
    advertised_services: list[str],
    expected_name: str = DEFAULT_DEVICE_NAME,
) -> bool:
    if advertised_name == expected_name:
        return True
    if advertised_name:
        normalized_name = advertised_name.lower().replace(":", "").replace("-", "")
        normalized_address = device_address.lower().replace(":", "").replace("-", "")
        if normalized_name != normalized_address:
            return False
    return BLE_MIDI_SERVICE_UUID.lower() in {
        service.lower() for service in advertised_services
    }


class BleMidiGateway:
    def __init__(
        self,
        event_queue: asyncio.Queue[MidiEvent],
        device_name: str = DEFAULT_DEVICE_NAME,
        scan_timeout: float = 10.0,
        reconnect_min: float = 1.0,
        reconnect_max: float = 30.0,
    ) -> None:
        self.event_queue = event_queue
        self.device_name = device_name
        self.scan_timeout = scan_timeout
        self.reconnect_min = reconnect_min
        self.reconnect_max = reconnect_max
        self.state = "disconnected"
        self._stop = asyncio.Event()
        self._parser = BleMidiParser()

    def stop(self) -> None:
        self._stop.set()

    async def run_forever(self) -> None:
        try:
            from bleak import BleakClient, BleakScanner
            from bleak.exc import BleakError
        except ImportError as exc:
            raise RuntimeError(
                "Bleak is required; install python3-bleak or midi/requirements.txt."
            ) from exc

        retry_delay = self.reconnect_min
        while not self._stop.is_set():
            self._set_state("scanning")
            try:
                device = await BleakScanner.find_device_by_filter(
                    lambda candidate, advertisement: matches_ble_midi_device(
                        advertisement.local_name or candidate.name,
                        candidate.address,
                        advertisement.service_uuids,
                        self.device_name,
                    ),
                    timeout=self.scan_timeout,
                )
                if device is None:
                    LOGGER.warning("BLE MIDI device %r not found.", self.device_name)
                else:
                    self._set_state("connecting")
                    await self._receive_from_device(BleakClient, BleakError, device)
                    retry_delay = self.reconnect_min
            except (BleakError, OSError) as exc:
                LOGGER.error("BLE MIDI connection failed: %s", exc)
            finally:
                self._parser.reset()
                self._set_state("disconnected")

            if not self._stop.is_set():
                await self._wait_before_retry(retry_delay)
                retry_delay = min(retry_delay * 2, self.reconnect_max)

    async def _receive_from_device(self, client_type, error_type, device) -> None:
        client = client_type(device)
        async with client:
            if not client.is_connected:
                raise error_type("BLE MIDI peripheral disconnected during setup")
            if client.services.get_characteristic(BLE_MIDI_CHARACTERISTIC_UUID) is None:
                raise error_type(
                    "FBVtoMIDI does not expose the standard BLE MIDI characteristic"
                )
            self._parser.reset()
            await client.start_notify(
                BLE_MIDI_CHARACTERISTIC_UUID,
                self._on_notification,
            )
            self._set_state("connected")
            LOGGER.info("Connected to %s; waiting for channel 2/10 messages.", self.device_name)

            stop_task = asyncio.create_task(self._stop.wait())
            disconnect_task = asyncio.create_task(
                self._wait_until_disconnected(client)
            )
            try:
                done, _pending = await asyncio.wait(
                    (stop_task, disconnect_task),
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for task in (stop_task, disconnect_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(
                    stop_task,
                    disconnect_task,
                    return_exceptions=True,
                )
            if disconnect_task in done and stop_task not in done:
                LOGGER.warning("BLE MIDI peripheral disconnected.")
            if client.is_connected:
                await client.stop_notify(BLE_MIDI_CHARACTERISTIC_UUID)

    @staticmethod
    async def _wait_until_disconnected(client) -> None:
        while client.is_connected:
            await asyncio.sleep(0.1)

    def _on_notification(self, _sender, data: bytearray) -> None:
        try:
            events = self._parser.feed(bytes(data))
        except ValueError as exc:
            self._parser.reset()
            LOGGER.error("Discarding malformed BLE MIDI packet: %s", exc)
            return

        for event in events:
            if not is_application_event(event):
                continue
            try:
                self.event_queue.put_nowait(event)
            except asyncio.QueueFull:
                LOGGER.error("MIDI event queue is full; event dropped: %s", event)
            try:
                append_midi_event(event)
            except OSError as exc:
                LOGGER.error("Could not append MIDI event to log: %s", exc)

    async def _wait_before_retry(self, delay: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass

    def _set_state(self, state: str) -> None:
        if self.state != state:
            self.state = state
            LOGGER.info("BLE MIDI state: %s", state)


def _drummer_command_for_event(event: MidiEvent) -> tuple[str, float | None] | None:
    if event.channel != DRUMMER_CHANNEL or event.kind != "control_change":
        return None
    if event.data2 is None:
        return None
    if event.data1 == 3 and event.data2 > 0:
        return ("play", None)
    if event.data1 == 4 and event.data2 > 0:
        return ("stop", None)
    if event.data1 == 14 and event.data2 > 0:
        return ("tap_tempo", None)
    if event.data1 == 15:
        return ("master_volume", event.data2 / 127)
    return None


async def _control_drummer(event_queue: asyncio.Queue[MidiEvent]) -> None:
    client = None
    last_volume: float | None = None
    missing_module_logged = False
    try:
        while True:
            event = await event_queue.get()
            message = f"CC {event.data1}={event.data2}" if event.kind == "control_change" else f"PC {event.data1}"
            LOGGER.info(
                "CH %d %s (BLE timestamp %s ms)",
                event.channel,
                message,
                event.timestamp_ms,
            )
            command = _drummer_command_for_event(event)
            if command is None:
                continue
            name, value = command
            try:
                if name == "tap_tempo":
                    tap_tempo = importlib.import_module(
                        "looper.shared_tempo"
                    ).tap_shared_tempo
                    tempo = tap_tempo()
                    LOGGER.info(
                        "Shared tempo from channel %d: %.1f BPM",
                        event.channel,
                        tempo,
                    )
                    continue
                if client is None:
                    try:
                        client_type = importlib.import_module(
                            "drummer.hydrogen"
                        ).HydrogenOscClient
                    except ModuleNotFoundError as exc:
                        if exc.name not in ("drummer", "drummer.hydrogen"):
                            raise
                        if not missing_module_logged:
                            LOGGER.warning(
                                "Hydrogen control module is not installed; run install-drummer.sh."
                            )
                            missing_module_logged = True
                        continue
                    client = client_type()
                if name == "master_volume":
                    if value == last_volume:
                        continue
                    if value is None:
                        raise ValueError("Hydrogen volume mapping has no value.")
                    client.set_master_volume(value)
                    last_volume = value
                elif name == "play":
                    client.play()
                elif name == "stop":
                    client.stop()
            except (OSError, ValueError, ImportError, RuntimeError) as exc:
                LOGGER.error("Could not send shared %s command: %s", name, exc)
                continue
            LOGGER.info("Hydrogen command from channel %d: %s", event.channel, name)
    finally:
        if client is not None:
            client.close()


async def _run_cli(device_name: str) -> None:
    event_queue: asyncio.Queue[MidiEvent] = asyncio.Queue(maxsize=1024)
    gateway = BleMidiGateway(event_queue, device_name=device_name)
    drummer = asyncio.create_task(_control_drummer(event_queue))
    try:
        await gateway.run_forever()
    finally:
        drummer.cancel()
        await asyncio.gather(drummer, return_exceptions=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device-name", default=DEFAULT_DEVICE_NAME)
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        asyncio.run(_run_cli(args.device_name))
    except KeyboardInterrupt:
        LOGGER.info("BLE MIDI monitor stopped.")
    except RuntimeError as exc:
        LOGGER.error("%s", exc)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
