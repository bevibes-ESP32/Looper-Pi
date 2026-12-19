#!/usr/bin/env python3

from __future__ import annotations

import signal
import subprocess
import sys
import time
from pathlib import Path

from looper.audio import (
    AudioSettingsError,
    apply_mixer_setting,
    configure_jack,
    load_settings,
)
from looper.sooperlooper import SooperLooperOscClient
from looper.sooperlooper_settings import (
    JACK_SYNC_SOURCE,
    SooperLooperSettingsError,
    eighths_per_cycle,
    load_sooperlooper_settings,
)

SETTINGS_PATH = Path.home() / ".config" / "looper-pi" / "settings.json"
SOOPERLOOPER_SETTINGS_PATH = Path.home() / ".config" / "looper-pi" / "sooperlooper.json"
_stop_requested = False


def _handle_stop(_signum: int, _frame: object) -> None:
    global _stop_requested
    _stop_requested = True


def _stop_jack() -> None:
    try:
        subprocess.run(["jack_control", "stop"], check=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Could not stop JACK cleanly: {exc}", file=sys.stderr, flush=True)


def connect_audio_routes(settings: dict[str, object], timeout: float = 10.0) -> None:
    loop_count = int(settings["loop_count"])
    channels = int(settings["channels"])
    required_ports = {"system:capture_1", "system:playback_1"}
    if channels == 2:
        required_ports.update({"system:capture_2", "system:playback_2"})
    for loop_index in range(loop_count):
        for channel in range(1, channels + 1):
            required_ports.add(f"sooperlooper:loop{loop_index}_in_{channel}")
            required_ports.add(f"sooperlooper:loop{loop_index}_out_{channel}")

    deadline = time.monotonic() + timeout
    while True:
        result = _jack_command(["jack_lsp"])
        available_ports = set(result.stdout.splitlines())
        missing_ports = required_ports - available_ports
        if not missing_ports:
            break
        if time.monotonic() >= deadline:
            raise AudioSettingsError(
                "JACK ports did not appear: " + ", ".join(sorted(missing_ports))
            )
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

    routes: list[tuple[str, str]] = []
    direct_monitor = bool(settings.get("direct_monitor"))
    for loop_index in range(loop_count):
        for channel in range(1, channels + 1):
            routes.append(
                (
                    f"system:capture_{channel}",
                    f"sooperlooper:loop{loop_index}_in_{channel}",
                )
            )
            routes.append(
                (
                    f"sooperlooper:loop{loop_index}_out_{channel}",
                    f"system:playback_{channel}",
                )
            )
        if channels == 1 and "system:playback_2" in available_ports:
            routes.append(
                (f"sooperlooper:loop{loop_index}_out_1", "system:playback_2")
            )

    if direct_monitor:
        for channel in range(1, channels + 1):
            routes.append(
                (
                    f"system:capture_{channel}",
                    f"system:playback_{channel}",
                )
            )
        if channels == 1 and "system:playback_2" in available_ports:
            routes.append(("system:capture_1", "system:playback_2"))

    for source, destination in routes:
        if (
            destination in connections.get(source, set())
            or source in connections.get(destination, set())
        ):
            continue
        _jack_command(["jack_connect", source, destination])


def apply_saved_sooperlooper_settings(loop_count: int) -> None:
    settings = load_sooperlooper_settings(SOOPERLOOPER_SETTINGS_PATH)
    global_settings = dict(settings["global"])
    global_settings.pop("tempo", None)
    global_settings["sync_source"] = JACK_SYNC_SOURCE
    global_settings["eighth_per_cycle"] = eighths_per_cycle(
        global_settings.pop("time_signature")
    )

    loops = {
        int(index): values
        for index, values in settings["loops"].items()
        if int(index) < loop_count
    }
    if not global_settings and not loops:
        return

    client = SooperLooperOscClient()
    try:
        for control, value in global_settings.items():
            client.set_global_parameter(control, value)
        for loop_index, values in loops.items():
            for control, value in values.items():
                client.set_parameter(
                    loop_index,
                    control,
                    float(value) if isinstance(value, bool) else value,
                )
    finally:
        client.close()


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
        raise AudioSettingsError(f"Required JACK command not found: {arguments[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise AudioSettingsError(f"JACK command timed out: {' '.join(arguments)}") from exc
    except subprocess.CalledProcessError as exc:
        details = (exc.stderr or exc.stdout or "").strip()
        message = f"JACK command failed: {' '.join(arguments)}"
        if details:
            message = f"{message}: {details}"
        raise AudioSettingsError(message) from exc
    except OSError as exc:
        raise AudioSettingsError(f"Could not run JACK command {arguments[0]}: {exc}") from exc


def main() -> int:
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    try:
        settings = load_settings(SETTINGS_PATH)
        configure_jack(settings)
        if settings["mixer_control"]:
            apply_mixer_setting(
                settings["alsa_card_id"],
                settings["mixer_control"],
                settings["mixer_value"],
            )
        subprocess.run(["jack_control", "start"], check=True, timeout=30)
        jack_status = subprocess.run(
            ["jack_control", "status"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if "started" not in jack_status.stdout.lower():
            raise AudioSettingsError(
                f"JACK did not report a started state: {jack_status.stdout.strip()}"
            )
        command = [
            "/usr/local/bin/sooperlooper",
            f"--loopcount={settings['loop_count']}",
            f"--channels={settings['channels']}",
            "--osc-port=9951",
        ]
    except (AudioSettingsError, OSError, subprocess.SubprocessError) as exc:
        print(f"Audio startup failed: {exc}", file=sys.stderr, flush=True)
        _stop_jack()
        return 1

    process: subprocess.Popen[bytes] | None = None
    try:
        process = subprocess.Popen(command)
        print(
            "SooperLooper started; waiting for JACK routing and saved settings.",
            flush=True,
        )
        connect_audio_routes(settings)
        apply_saved_sooperlooper_settings(int(settings["loop_count"]))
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
        return_code = process.returncode or 0
        if return_code != 0:
            print(
                f"SooperLooper exited with code {return_code}.",
                file=sys.stderr,
                flush=True,
            )
        else:
            print("SooperLooper exited normally.", flush=True)
        return return_code
    except (
        AudioSettingsError,
        OSError,
        SooperLooperSettingsError,
        subprocess.SubprocessError,
    ) as exc:
        print(
            f"SooperLooper runtime failed: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return 1
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        _stop_jack()


if __name__ == "__main__":
    raise SystemExit(main())
