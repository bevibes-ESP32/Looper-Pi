#!/usr/bin/env python3
"""Verified local control helpers for Hydrogen 1.2.x."""

from __future__ import annotations

import argparse
import socket
import struct
from typing import Iterable


def encode_osc_string(value: str) -> bytes:
    encoded = value.encode("utf-8") + b"\0"
    return encoded + b"\0" * (-len(encoded) % 4)


def encode_osc_message(address: str, arguments: Iterable[tuple[str, object]] = ()) -> bytes:
    arguments = tuple(arguments)
    tags = "".join(tag for tag, _ in arguments)
    packet = bytearray(encode_osc_string(address))
    packet.extend(encode_osc_string("," + tags))
    for tag, value in arguments:
        if tag == "f":
            packet.extend(struct.pack("!f", float(value)))
        elif tag == "i":
            packet.extend(struct.pack("!i", int(value)))
        elif tag == "s":
            packet.extend(encode_osc_string(str(value)))
        else:
            raise ValueError(f"Unsupported OSC type tag: {tag}")
    return bytes(packet)


def send_hydrogen_command(
    command: str,
    host: str = "127.0.0.1",
    port: int = 9000,
    arguments: Iterable[tuple[str, object]] = (),
) -> None:
    commands = {
        "play",
        "pause",
        "stop",
        "play_pause_toggle",
        "play_stop_toggle",
        "bpm",
    }
    if command not in commands:
        raise ValueError(f"Unsupported Hydrogen OSC command: {command}")
    address = f"/Hydrogen/{command.upper()}/"
    packet = encode_osc_message(address, arguments)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
        client.sendto(packet, (host, port))


def discover_hydrogen_midi_ports() -> tuple[list[str], list[str]]:
    try:
        import mido
    except ImportError as exc:
        raise RuntimeError("mido is required to discover Hydrogen MIDI ports.") from exc
    inputs = [name for name in mido.get_input_names() if "Hydrogen" in name]
    outputs = [name for name in mido.get_output_names() if "Hydrogen" in name]
    return inputs, outputs


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=["play", "pause", "stop", "play_pause_toggle", "play_stop_toggle", "bpm"],
    )
    parser.add_argument("value", nargs="?", type=float)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--discover-midi", action="store_true")
    args = parser.parse_args()

    if args.discover_midi:
        try:
            inputs, outputs = discover_hydrogen_midi_ports()
        except RuntimeError as exc:
            parser.error(str(exc))
        print("Hydrogen MIDI inputs:", ", ".join(inputs) or "none")
        print("Hydrogen MIDI outputs:", ", ".join(outputs) or "none")

    arguments = ()
    if args.command == "bpm":
        if args.value is None:
            parser.error("bpm requires a tempo value")
        arguments = (("f", args.value),)
    send_hydrogen_command(args.command, args.host, args.port, arguments)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())