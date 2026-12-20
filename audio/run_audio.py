#!/usr/bin/env python3
"""Run JACK2 from the audio configuration saved by the local web app."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from typing import Any

from audio_settings import (
    AudioSettingsError,
    REQUIRED_JACK_STEREO_PORTS,
    alsa_card_id,
    build_jack_command,
    get_monitor_playback_volume,
    load_settings,
    save_settings,
    set_capture_source,
    set_monitor_playback_volume,
)


def wait_for_jack_ports(process: subprocess.Popen[bytes], timeout: float = 15.0) -> set[str]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"JACK exited during startup with status {process.returncode}.")
        try:
            result = subprocess.run(
                ["jack_lsp"],
                check=False,
                capture_output=True,
                text=True,
                timeout=max(0.1, min(2.0, deadline - time.monotonic())),
            )
        except subprocess.TimeoutExpired:
            time.sleep(0.25)
            continue
        except OSError as exc:
            raise RuntimeError(f"Could not query JACK ports: {exc}") from exc
        if result.returncode == 0:
            ports = set(result.stdout.splitlines())
            if REQUIRED_JACK_STEREO_PORTS.issubset(ports):
                return ports
        time.sleep(0.25)
    raise RuntimeError(
        f"JACK did not expose stereo audio capture and playback ports within {timeout:g} seconds."
    )


def jack_connections() -> set[tuple[str, str]]:
    try:
        result = subprocess.run(
            ["jack_lsp", "-c"],
            check=False,
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"Could not inspect JACK connections: {exc}") from exc
    if result.returncode != 0:
        raise RuntimeError(
            "Could not inspect JACK connections: "
            f"{result.stderr.strip() or result.stdout.strip() or result.returncode}"
        )

    connections = set()
    current_port = ""
    for line in result.stdout.splitlines():
        if line and not line[0].isspace():
            current_port = line.strip()
        elif current_port and line.strip():
            connections.add((current_port, line.strip()))
    return connections


def configure_hardware_monitor(settings: dict[str, Any]) -> None:
    card_id = alsa_card_id(str(settings["capture_device"]))
    control = get_monitor_playback_volume(card_id)
    if control is None:
        print(
            f"ALSA hardware monitor control is unavailable on {card_id}; "
            "only JACK software monitoring can be controlled.",
            flush=True,
        )
        return

    saved_volumes = settings["hardware_monitor_volumes"]
    current_volume = control["value"]
    minimum = control["min"]

    if minimum != 0:
        raise AudioSettingsError(
            f"ALSA hardware monitor on {card_id} cannot be safely muted because "
            f"its volume range starts at {minimum}, not zero."
        )
    if card_id not in saved_volumes and current_volume > minimum:
        saved_volumes[card_id] = current_volume
        save_settings(settings)
    if current_volume != minimum:
        set_monitor_playback_volume(card_id, control["numid"], minimum)
        print(
            f"ALSA hardware monitoring muted on {card_id} for JACK-only monitoring.",
            flush=True,
        )
    else:
        print(
            f"ALSA hardware monitoring already muted on {card_id} for JACK-only monitoring.",
            flush=True,
        )


def configure_software_monitor(
    process: subprocess.Popen[bytes],
    enabled: bool,
    input_channels: int,
    output_channels: int,
) -> None:
    ports = wait_for_jack_ports(process)
    existing_connections = set() if enabled else jack_connections()
    for channel in range(1, min(input_channels, output_channels) + 1):
        source = f"system:capture_{channel}"
        destination = f"system:playback_{channel}"
        if source not in ports or destination not in ports:
            raise RuntimeError(
                f"Software monitoring requested but JACK port {source} or {destination} is missing."
            )
        if not enabled:
            if (source, destination) not in existing_connections:
                continue
            command = "jack_disconnect"
        else:
            command = "jack_connect"
        try:
            result = subprocess.run(
                [command, source, destination],
                check=False,
                capture_output=True,
                text=True,
                timeout=3,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"Could not connect JACK direct-monitor ports: {exc}") from exc
        if result.returncode != 0 and "already connected" not in result.stderr.lower():
            raise RuntimeError(
                f"Could not {('connect' if enabled else 'disconnect')} "
                f"{source} to {destination}: "
                f"{result.stderr.strip() or result.stdout.strip() or result.returncode}"
            )
        action = "connected" if enabled else "disconnected"
        print(f"Software monitoring {action}: {source} -> {destination}", flush=True)


def main() -> int:
    try:
        settings = load_settings()
        jackd = shutil.which("jackd")
        if not jackd:
            raise RuntimeError("jackd is not installed; run the JACK audio installer first.")
        if settings["input_source_control"]:
            set_capture_source(
                alsa_card_id(settings["capture_device"]),
                settings["input_source_control"],
                settings["input_source"],
            )
        configure_hardware_monitor(settings)
        command = build_jack_command(settings, jackd)
        print("Starting JACK: " + " ".join(command), flush=True)
        process = subprocess.Popen(command)
    except (AudioSettingsError, OSError, RuntimeError) as exc:
        print(f"Audio engine startup failed: {exc}", file=sys.stderr, flush=True)
        return 1

    try:
        configure_software_monitor(
            process,
            settings["software_monitor"],
            settings["input_channels"],
            settings["output_channels"],
        )
        return_code = process.wait()
        if return_code != 0:
            print(f"JACK exited with status {return_code}.", file=sys.stderr, flush=True)
        return return_code
    except (RuntimeError, OSError) as exc:
        print(f"Audio engine setup failed: {exc}", file=sys.stderr, flush=True)
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())