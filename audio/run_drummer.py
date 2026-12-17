#!/usr/bin/env python3

from __future__ import annotations

import signal
import shutil
import subprocess
import sys
import time
from pathlib import Path

HYDROGEN_SONG = Path("/usr/share/hydrogen/data/demo_songs/GM_kit_demo1.h2song")
HYDROGEN_OSC_PORT = 9952
_stop_requested = False


def _handle_stop(_signum: int, _frame: object) -> None:
    global _stop_requested
    _stop_requested = True


def _jack_command(arguments: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            arguments,
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"Required JACK command not found: {arguments[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"JACK command timed out: {' '.join(arguments)}") from exc
    except subprocess.CalledProcessError as exc:
        details = (exc.stderr or exc.stdout or "").strip()
        message = f"JACK command failed: {' '.join(arguments)}"
        if details:
            message = f"{message}: {details}"
        raise RuntimeError(message) from exc


def connect_hydrogen_outputs(timeout: float = 10.0) -> None:
    expected_ports = {
        "Hydrogen:out_L": "system:playback_1",
        "Hydrogen:out_R": "system:playback_2",
    }
    deadline = time.monotonic() + timeout
    while True:
        ports = set(_jack_command(["jack_lsp"]).stdout.splitlines())
        missing = set(expected_ports) - ports
        if not missing:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError("Hydrogen JACK output ports did not appear: " + ", ".join(sorted(missing)))
        time.sleep(0.25)

    graph = _jack_command(["jack_lsp", "-c"]).stdout
    connections: dict[str, set[str]] = {}
    source_port = ""
    for line in graph.splitlines():
        if line and not line[0].isspace():
            source_port = line.strip()
            connections.setdefault(source_port, set())
        elif source_port and line.strip():
            connections[source_port].add(line.strip())

    available_ports = set(ports)
    if "system:playback_2" not in available_ports:
        expected_ports["Hydrogen:out_R"] = "system:playback_1"

    for source, destination in expected_ports.items():
        for existing in connections.get(source, set()) - {destination}:
            _jack_command(["jack_disconnect", source, existing])
        if destination not in connections.get(source, set()):
            _jack_command(["jack_connect", source, destination])


def main() -> int:
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    executable = shutil.which("h2cli")
    if executable is None:
        print("Hydrogen CLI (h2cli) is not installed.", file=sys.stderr, flush=True)
        return 1
    if not HYDROGEN_SONG.is_file():
        print(
            f"Hydrogen starter song is missing: {HYDROGEN_SONG}",
            file=sys.stderr,
            flush=True,
        )
        return 1

    command = [
        executable,
        "--driver",
        "JACK",
        "--song",
        str(HYDROGEN_SONG),
        "--kit",
        "GMRockKit",
        "--osc-port",
        str(HYDROGEN_OSC_PORT),
        "--verbose",
        "Warning",
    ]
    process: subprocess.Popen[bytes] | None = None
    try:
        process = subprocess.Popen(command)
        connect_hydrogen_outputs()
        while process.poll() is None and not _stop_requested:
            try:
                process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                continue
        if _stop_requested and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        return process.returncode or 0
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Could not start Hydrogen drummer: {exc}", file=sys.stderr, flush=True)
        return 1
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


if __name__ == "__main__":
    raise SystemExit(main())
