#!/usr/bin/env python3

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from drummer.hydrogen import HydrogenOscClient
from drummer.humanization import prepare_hydrogen_song
from drummer.options import discover_drummer_options, load_drummer_selection, option_by_id
from looper.sooperlooper_settings import load_sooperlooper_settings

HYDROGEN_CONFIG = Path.home() / ".hydrogen" / "hydrogen.conf"
SOOPERLOOPER_SETTINGS_PATH = Path.home() / ".config" / "looper-pi" / "sooperlooper.json"
HYDROGEN_DEFAULT_CONFIG = Path("/usr/share/hydrogen/data/hydrogen.default.conf")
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


def configure_hydrogen_osc(
    config_path: Path = HYDROGEN_CONFIG,
    default_config_path: Path = HYDROGEN_DEFAULT_CONFIG,
) -> None:
    if not config_path.exists():
        if not default_config_path.is_file():
            raise RuntimeError(
                f"Hydrogen default preferences are missing: {default_config_path}"
            )
        config_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(default_config_path, config_path)

    try:
        contents = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"Could not read Hydrogen preferences: {exc}") from exc

    updated = _set_hydrogen_preferences(
        contents,
        "osc_configuration",
        {
            "oscEnabled": "true",
            "oscServerPort": str(HYDROGEN_OSC_PORT),
        },
    )
    updated = _set_hydrogen_preferences(
        updated,
        "jack_driver",
        {
            "jack_transport_mode": "USE_JACK_TRANSPORT",
            "jack_timebase_enabled": "false",
            "jack_transport_mode_master": "NO_JACK_TIME_MASTER",
        },
    )
    if updated != contents:
        try:
            config_path.write_text(updated, encoding="utf-8")
        except OSError as exc:
            raise RuntimeError(f"Could not update Hydrogen preferences: {exc}") from exc


def _set_hydrogen_preferences(
    contents: str,
    section_name: str,
    values: dict[str, str],
) -> str:
    section = re.search(
        rf"(<{section_name}\b[^>]*>)(.*?)(</{section_name}>)",
        contents,
        re.DOTALL,
    )
    if section is None:
        raise RuntimeError(f"Hydrogen preferences have no {section_name} section.")

    section_contents = section.group(2)
    for tag, value in values.items():
        pattern = re.compile(rf"(<{tag}\b[^>]*>).*?(</{tag}>)", re.DOTALL)
        section_contents, replacements = pattern.subn(
            lambda match: f"{match.group(1)}{value}{match.group(2)}",
            section_contents,
            count=1,
        )
        if replacements != 1:
            raise RuntimeError(f"Hydrogen preference is missing: {tag}")

    return (
        contents[: section.start(2)]
        + section_contents
        + contents[section.end(2) :]
    )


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

    executable = shutil.which("hydrogen")
    if executable is None:
        print("Hydrogen is not installed.", file=sys.stderr, flush=True)
        return 1
    try:
        options = discover_drummer_options()
        selection = load_drummer_selection(options)
    except RuntimeError as exc:
        print(f"Could not load Drummer selections: {exc}", file=sys.stderr, flush=True)
        return 1

    song = option_by_id(options, "songs", selection["song"])
    if song is None or not Path(song["path"]).is_file():
        print("The selected Hydrogen demo song is missing.", file=sys.stderr, flush=True)
        return 1
    kit = option_by_id(options, "kits", selection["kit"]) if selection["kit"] else None
    if selection["kit"] and kit is None:
        print("The selected Hydrogen drumkit is missing.", file=sys.stderr, flush=True)
        return 1
    try:
        song_to_load = prepare_hydrogen_song(
            Path(song["path"]),
            selection["humanization"],
        )
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Could not prepare Hydrogen song: {exc}", file=sys.stderr, flush=True)
        return 1

    try:
        configure_hydrogen_osc()
    except (OSError, RuntimeError) as exc:
        print(f"Could not configure Hydrogen preferences: {exc}", file=sys.stderr, flush=True)
        return 1

    command = [
        executable,
        f"--driver=jack",
        f"--song={song_to_load}",
        "--nosplash",
        "--verbose=Warning",
    ]
    environment = os.environ.copy()
    environment["QT_QPA_PLATFORM"] = "offscreen"
    process: subprocess.Popen[bytes] | None = None
    try:
        process = subprocess.Popen(command, env=environment)
        connect_hydrogen_outputs()
        client = HydrogenOscClient()
        try:
            if kit is not None:
                client.load_drumkit(kit["path"])
            # In shared-transport slave mode, Hydrogen must not use a finite
            # song length as the authority for JACK transport. Loop playback
            # keeps the drum engine available when the selected song is finite.
            client.set_loop_mode(True)
            tempo = load_sooperlooper_settings(
                SOOPERLOOPER_SETTINGS_PATH
            )["global"]["tempo"]
            client.set_tempo(tempo)
        finally:
            client.close()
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
