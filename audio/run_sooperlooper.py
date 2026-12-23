#!/usr/bin/env python3
"""Run four stereo SooperLooper loops and connect them to JACK audio ports."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time

from sooperlooper_control import (
    SooperLooperClient,
    load_sooperlooper_settings,
)


JACK_CLIENT_NAME = "sooperlooper"
JACK_STEREO_PORTS = {
    "system:capture_1",
    "system:capture_2",
    "system:playback_1",
    "system:playback_2",
}
SOOPERLOOPER_PORTS = {
    f"{JACK_CLIENT_NAME}:common_{direction}_{channel}"
    for direction in ("in", "out")
    for channel in (1, 2)
}


def build_command(executable: str) -> list[str]:
    return [
        executable,
        "--loopcount=4",
        "--channels=2",
        "--jack-name=sooperlooper",
        "--osc-port=9951",
        "--discrete-io=no",
        "--quiet",
    ]


def _wait_for_ports(
    required_ports: set[str],
    timeout: float,
    process: subprocess.Popen[bytes] | None = None,
) -> set[str]:
    deadline = time.monotonic() + timeout
    last_error = ""
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise RuntimeError(
                f"SooperLooper exited during startup with status {process.returncode}."
            )
        try:
            result = subprocess.run(
                ["jack_lsp"],
                check=False,
                capture_output=True,
                text=True,
                timeout=max(0.1, min(2.0, deadline - time.monotonic())),
            )
        except subprocess.TimeoutExpired:
            last_error = "jack_lsp timed out."
        except OSError as exc:
            raise RuntimeError(f"Could not query JACK ports: {exc}") from exc
        else:
            if result.returncode == 0:
                ports = set(result.stdout.splitlines())
                if required_ports.issubset(ports):
                    return ports
                last_error = "Required JACK audio or SooperLooper ports are missing."
            else:
                last_error = result.stderr.strip() or "jack_lsp failed."
        time.sleep(0.25)
    raise RuntimeError(
        f"JACK ports did not become ready within {timeout:g} seconds: {last_error}"
    )


def wait_for_jack_ports(timeout: float = 30.0) -> set[str]:
    return _wait_for_ports(JACK_STEREO_PORTS, timeout)


def wait_for_ports(process: subprocess.Popen[bytes], timeout: float = 20.0) -> set[str]:
    return _wait_for_ports(JACK_STEREO_PORTS | SOOPERLOOPER_PORTS, timeout, process)


def connect_audio_ports() -> None:
    connections = []
    for channel in (1, 2):
        connections.extend(
            (
                (
                    f"system:capture_{channel}",
                    f"{JACK_CLIENT_NAME}:common_in_{channel}",
                ),
                (
                    f"{JACK_CLIENT_NAME}:common_out_{channel}",
                    f"system:playback_{channel}",
                ),
            )
        )

    for source, destination in connections:
        try:
            result = subprocess.run(
                ["jack_connect", source, destination],
                check=False,
                capture_output=True,
                text=True,
                timeout=3,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(
                f"Could not connect JACK ports {source} to {destination}: {exc}"
            ) from exc
        if result.returncode != 0 and "already connected" not in result.stderr.lower():
            detail = result.stderr.strip() or result.stdout.strip() or result.returncode
            raise RuntimeError(
                f"Could not connect JACK ports {source} to {destination}: {detail}"
            )
        print(f"SooperLooper JACK connection: {source} -> {destination}", flush=True)


def verify_osc_service() -> None:
    client = SooperLooperClient()
    status = client.status()
    if status["loop_count"] != 4:
        raise RuntimeError(
            f"SooperLooper OSC reports {status['loop_count']} loop(s); expected four."
        )
    settings = load_sooperlooper_settings()
    client.set_global("sync_source", float(settings["sync_source"]))
    client.set_eighth_per_cycle(int(settings["eighth_per_cycle"]))
    loop_sync_before = settings.get("loop_sync_before")
    if bool(settings["loop_sync"]):
        for loop_index in range(4):
            client.set_sync(loop_index, True)
    elif isinstance(loop_sync_before, list) and len(loop_sync_before) == 4:
        for loop_index, sync in enumerate(loop_sync_before):
            client.set_sync(loop_index, bool(sync))
    for loop_index, loop_settings in enumerate(settings["loops"]):
        if not bool(settings["loop_sync"]):
            if not isinstance(loop_sync_before, list):
                client.set_sync(loop_index, bool(loop_settings["sync"]))
        client.set_playback_sync(
            loop_index,
            bool(loop_settings["playback_sync"]),
        )
        client.set_quantize(loop_index, int(loop_settings["quantize"]))
        client.set_round(loop_index, bool(loop_settings["round"]))
        client.set_relative_sync(
            loop_index,
            bool(loop_settings["relative_sync"]),
        )
        client.set_mute_quantized(
            loop_index,
            bool(loop_settings["mute_quantized"]),
        )
        client.set_overdub_quantized(
            loop_index,
            bool(loop_settings["overdub_quantized"]),
        )
    print(
        f"SooperLooper OSC is responding ({status['version']}, four loops, saved sync settings applied).",
        flush=True,
    )


def stop_process(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def main() -> int:
    executable = shutil.which("sooperlooper")
    if not executable:
        print("SooperLooper is not installed.", file=sys.stderr, flush=True)
        return 1
    if not shutil.which("jack_lsp") or not shutil.which("jack_connect"):
        print("jack_lsp and jack_connect are required to route SooperLooper.", file=sys.stderr, flush=True)
        return 1

    try:
        wait_for_jack_ports()
    except RuntimeError as exc:
        print(f"SooperLooper service startup failed: {exc}", file=sys.stderr, flush=True)
        return 1

    try:
        process = subprocess.Popen(build_command(executable))
    except OSError as exc:
        print(f"Could not start SooperLooper: {exc}", file=sys.stderr, flush=True)
        return 1

    try:
        wait_for_ports(process)
        connect_audio_ports()
        verify_osc_service()
        return_code = process.wait()
        if return_code != 0:
            print(f"SooperLooper exited with status {return_code}.", file=sys.stderr, flush=True)
        return return_code
    except (OSError, RuntimeError) as exc:
        print(f"SooperLooper service startup failed: {exc}", file=sys.stderr, flush=True)
        stop_process(process)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
