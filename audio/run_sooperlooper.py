#!/usr/bin/env python3
"""Run four stereo SooperLooper loops and connect them to JACK audio ports."""

from __future__ import annotations

import math
import shutil
import subprocess
import sys
import time

from sooperlooper_control import (
    GLOBAL_SYNC_SOURCE_JACK,
    MAX_WEB_LOOPS,
    SooperLooperClient,
    SooperLooperError,
    load_sooperlooper_settings,
    sooperlooper_mutation_lock,
    update_sooperlooper_settings,
)
from transport_client import TransportClientError, request_transport
from transport_protocol import eighths_per_bar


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
STARTUP_QUANTIZE_CYCLE = 1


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


def _verify_startup_readback(
    status: dict[str, object],
    expected_eighth_per_cycle: int,
) -> list[str]:
    problems = []
    if status.get("loop_count") != MAX_WEB_LOOPS:
        raise RuntimeError(
            f"SooperLooper OSC reports {status.get('loop_count')} loop(s); expected four."
        )
    try:
        sync_source = float(status["sync_source"])
    except (KeyError, TypeError, ValueError):
        sync_source = math.nan
    if not math.isclose(sync_source, GLOBAL_SYNC_SOURCE_JACK, abs_tol=0.001):
        problems.append(
            "sync_source expected JACK "
            f"({GLOBAL_SYNC_SOURCE_JACK}), got {status.get('sync_source')}"
        )
    try:
        actual_eighth_per_cycle = int(status["eighth_per_cycle"])
    except (KeyError, TypeError, ValueError):
        actual_eighth_per_cycle = -1
    if actual_eighth_per_cycle != expected_eighth_per_cycle:
        problems.append(
            "eighth_per_cycle expected "
            f"{expected_eighth_per_cycle}, got {status.get('eighth_per_cycle')}"
        )

    loops = status.get("loops")
    if not isinstance(loops, list) or len(loops) != MAX_WEB_LOOPS:
        return problems + ["SooperLooper did not return all four loop states."]
    expected = {
        "sync": True,
        "playback_sync": True,
        "quantize": STARTUP_QUANTIZE_CYCLE,
        "round": False,
        "relative_sync": False,
        "mute_quantized": False,
        "overdub_quantized": True,
    }
    for index, loop in enumerate(loops):
        if not isinstance(loop, dict):
            problems.append(f"loop {index + 1} state is invalid.")
            continue
        for control, value in expected.items():
            if loop.get(control) != value:
                problems.append(
                    f"loop {index + 1} {control} expected {value}, got {loop.get(control)}"
                )
        for control, value in (("volume", 1.0), ("pan", 0.0)):
            try:
                actual = float(loop[control])
            except (KeyError, TypeError, ValueError):
                actual = math.nan
            if not math.isclose(actual, value, abs_tol=0.001):
                problems.append(
                    f"loop {index + 1} {control} expected {value:g}, got {loop.get(control)}"
                )
    return problems


def _persist_startup_defaults(
    settings: dict[str, object],
    eighth_per_cycle: int,
) -> dict[str, object]:
    settings["sync_source"] = GLOBAL_SYNC_SOURCE_JACK
    settings["play_mode"] = "multi"
    settings["loop_sync"] = True
    settings["cycle_mode"] = "measure"
    settings["eighth_per_cycle"] = eighth_per_cycle
    settings["eighth_per_cycle_pending"] = False
    for loop in settings["loops"]:
        loop["sync"] = True
        loop["playback_sync"] = True
        loop["quantize"] = STARTUP_QUANTIZE_CYCLE
        loop["round"] = False
        loop["relative_sync"] = False
        loop["mute_quantized"] = False
        loop["overdub_quantized"] = True
    return settings


def _startup_cycle_length(timeout: float = 10.0) -> int:
    deadline = time.monotonic() + timeout
    last_error = "JACK transport did not report its active meter."
    while time.monotonic() < deadline:
        try:
            transport = request_transport("status")
            meter = transport.get("meter")
            if isinstance(meter, str):
                return eighths_per_bar(meter)
            last_error = "JACK transport did not report its active meter."
        except (TransportClientError, OSError, RuntimeError) as exc:
            last_error = str(exc)
        time.sleep(0.1)
    raise RuntimeError(f"JACK transport was not ready for startup sync: {last_error}")


def verify_osc_service() -> None:
    with sooperlooper_mutation_lock():
        _verify_osc_service_locked()


def _verify_osc_service_locked() -> None:
    eighth_per_cycle = _startup_cycle_length()

    client = SooperLooperClient()
    status = client.status()
    if status["loop_count"] != MAX_WEB_LOOPS:
        raise RuntimeError(
            f"SooperLooper OSC reports {status['loop_count']} loop(s); expected four."
        )
    settings = load_sooperlooper_settings()
    client.set_global("sync_source", GLOBAL_SYNC_SOURCE_JACK)
    client.set_eighth_per_cycle(eighth_per_cycle)
    for loop_index, _loop_settings in enumerate(settings["loops"]):
        client.set_sync(loop_index, True)
        client.set_playback_sync(
            loop_index,
            True,
        )
        client.set_quantize(loop_index, STARTUP_QUANTIZE_CYCLE)
        client.set_round(loop_index, False)
        client.set_relative_sync(loop_index, False)
        client.set_volume(loop_index, 1.0)
        client.set_pan(loop_index, 0.0)
        client.set_mute_quantized(
            loop_index,
            False,
        )
        client.set_overdub_quantized(
            loop_index,
            True,
        )
    readback = client.status()
    problems = _verify_startup_readback(readback, eighth_per_cycle)
    if problems:
        raise SooperLooperError(
            "Startup defaults were not confirmed by SooperLooper: "
            + "; ".join(problems)
        )
    persisted = update_sooperlooper_settings(
        lambda current: _persist_startup_defaults(current, eighth_per_cycle)
    )
    if (
        persisted["play_mode"] != "multi"
        or persisted["loop_sync"] is not True
        or persisted["sync_source"] != GLOBAL_SYNC_SOURCE_JACK
        or persisted["cycle_mode"] != "measure"
        or persisted["eighth_per_cycle"] != eighth_per_cycle
        or any(loop["mute_quantized"] for loop in persisted["loops"])
        or any(not loop["overdub_quantized"] for loop in persisted["loops"])
    ):
        raise SooperLooperError(
            "Startup play mode, Loop Sync, or JACK source could not be persisted."
        )
    confirmed = client.status()
    problems = _verify_startup_readback(confirmed, eighth_per_cycle)
    if confirmed.get("play_mode") != "multi":
        problems.append(f"play_mode expected multi, got {confirmed.get('play_mode')}")
    if confirmed.get("loop_sync_requested") is not True:
        problems.append(
            f"Loop Sync expected enabled, got {confirmed.get('loop_sync_requested')}"
        )
    if confirmed.get("loop_sync_confirmed") is not True:
        problems.append(
            "Loop Sync was not confirmed against all four effective track states."
        )
    if problems:
        raise SooperLooperError(
            "Startup defaults were not confirmed after persistence: "
            + "; ".join(problems)
        )
    print(
        f"SooperLooper OSC is responding ({confirmed['version']}, four loops, startup defaults confirmed).",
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
