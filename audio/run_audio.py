#!/usr/bin/env python3
"""Run JACK2 from the audio configuration saved by the local web app."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time

from audio_settings import (
    AudioSettingsError,
    REQUIRED_JACK_STEREO_PORTS,
    alsa_card_id,
    build_jack_command,
    load_settings,
    set_capture_source,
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
                timeout=2,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"Could not query JACK ports: {exc}") from exc
        if result.returncode == 0:
            ports = set(result.stdout.splitlines())
            if REQUIRED_JACK_STEREO_PORTS.issubset(ports):
                return ports
        time.sleep(0.25)
    raise RuntimeError(
        "JACK did not expose stereo audio capture and playback ports within 15 seconds."
    )


def connect_software_monitor(
    process: subprocess.Popen[bytes],
    input_channels: int,
    output_channels: int,
) -> None:
    ports = wait_for_jack_ports(process)
    for channel in range(1, min(input_channels, output_channels) + 1):
        source = f"system:capture_{channel}"
        destination = f"system:playback_{channel}"
        if source not in ports or destination not in ports:
            raise RuntimeError(
                f"Software monitoring requested but JACK port {source} or {destination} is missing."
            )
        try:
            result = subprocess.run(
                ["jack_connect", source, destination],
                check=False,
                capture_output=True,
                text=True,
                timeout=3,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"Could not connect JACK direct-monitor ports: {exc}") from exc
        if result.returncode != 0 and "already connected" not in result.stderr.lower():
            raise RuntimeError(
                f"Could not connect {source} to {destination}: "
                f"{result.stderr.strip() or result.stdout.strip() or result.returncode}"
            )
        print(f"Software monitoring connected: {source} -> {destination}", flush=True)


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
        command = build_jack_command(settings, jackd)
        print("Starting JACK: " + " ".join(command), flush=True)
        process = subprocess.Popen(command)
    except (AudioSettingsError, OSError, RuntimeError) as exc:
        print(f"Audio engine startup failed: {exc}", file=sys.stderr, flush=True)
        return 1

    try:
        if settings["software_monitor"]:
            connect_software_monitor(
                process,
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