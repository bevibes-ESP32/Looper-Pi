#!/usr/bin/env python3
"""Coordinate JACK transport, Hydrogen, and SooperLooper at bar boundaries."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any

from drummer.hydrogen import HydrogenOscClient
from looper.sooperlooper import SooperLooperOscClient
from looper.sooperlooper_settings import load_sooperlooper_settings
from looper.transport import (
    JACK_TRANSPORT_ROLLING,
    JACK_TRANSPORT_STARTING,
    JackTransportQuery,
    JackTransportError,
    TRANSPORT_SOCKET_PATH,
    next_bar_frame,
    bar_position,
)

SOOPERLOOPER_SETTINGS_PATH = (
    Path.home() / ".config" / "looper-pi" / "sooperlooper.json"
)
PENDING_CONTROLS = (
    "quantize",
    "round",
    "sync",
    "playback_sync",
    "overdub_quantized",
    "relative_sync",
)


class JackTransportProcess:
    def __init__(self) -> None:
        self._process: subprocess.Popen[str] | None = None

    def start(self, tempo: float) -> None:
        self._process = subprocess.Popen(
            ["jack_transport"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        self._send("master")
        self._send(f"tempo {tempo}")


    def process(self) -> subprocess.Popen[str] | None:
        return self._process

    def diagnostics(self) -> str:
        if self._process is None:
            return "jack_transport process is not started."
        if self._process.poll() is not None:
            return f"jack_transport exited with code {self._process.returncode}"
        return "jack_transport is running."

    def play(self) -> None:
        self._send("play")

    def tempo(self, tempo: float) -> None:
        self._send(f"tempo {tempo}")

    def stop(self) -> None:
        self._send("stop")

    def close(self) -> None:
        if self._process is None:
            return
        try:
            self._send("exit")
            self._process.wait(timeout=1.0)
        except (OSError, subprocess.TimeoutExpired):
            self._process.terminate()
            self._process.wait(timeout=3.0)
        finally:
            self._process = None

    def ensure_running(self) -> None:
        if self._process is None or self._process.poll() is not None:
            raise RuntimeError(self.diagnostics())

    def _send(self, command: str) -> None:
        if self._process is None or self._process.poll() is not None:
            raise RuntimeError("jack_transport process is not running.")
        if self._process.stdin is None:
            raise RuntimeError("jack_transport stdin is unavailable.")
        self._process.stdin.write(command + "\n")
        self._process.stdin.flush()


class TransportCoordinator:
    def __init__(
        self,
        tempo: float,
        meter: str,
        socket_path: Path = TRANSPORT_SOCKET_PATH,
    ) -> None:
        self._tempo = float(tempo)
        self._meter = meter
        self._socket_path = socket_path
        self._transport = JackTransportProcess()
        self._query: JackTransportQuery | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._transport_running = False
        self._drummer_active = False
        self._active_loops: set[int] = set()
        self._pending: list[dict[str, Any]] = []
        self._drummer_pending = False
        self._monitor_thread = threading.Thread(
            target=self._monitor_pending,
            daemon=True,
            name="transport-pending-monitor",
        )
        self._control_thread = threading.Thread(
            target=self._serve_control,
            daemon=True,
            name="transport-control",
        )

    def start(self) -> None:
        self._control_thread.start()
        initial_thread = threading.Thread(
            target=self._start_when_ready,
            daemon=True,
            name="transport-startup",
        )
        initial_thread.start()

    def _start_when_ready(self) -> None:
        while not self._stop.is_set():
            try:
                query = JackTransportQuery()
                self._query = query
                self._transport.start(self._tempo)
                self._monitor_thread.start()
                return
            except (JackTransportError, OSError, RuntimeError) as exc:
                if self._query is not None:
                    self._query.close()
                    self._query = None
                try:
                    self._transport.close()
                except (OSError, RuntimeError):
                    pass
                print(
                    f"Transport coordinator waiting for JACK: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(1.0)

    def close(self) -> None:
        self._stop.set()
        try:
            self._transport.stop()
        except RuntimeError:
            pass
        self._transport.close()
        if self._query is not None:
            self._query.close()
        if self._control_thread.is_alive():
            self._control_thread.join(timeout=1.0)
        if self._monitor_thread.is_alive():
            self._monitor_thread.join(timeout=1.0)
        try:
            self._socket_path.unlink(missing_ok=True)
        except OSError:
            pass

    def handle(self, request: dict[str, Any]) -> dict[str, Any]:
        command = request.get("command")
        if command == "set_global":
            return self._set_global(request)
        if command == "start_drummer":
            return self._start_drummer()
        if command == "stop_drummer":
            return self._stop_drummer()
        if command == "start_looper":
            return self._start_looper(request)
        if command == "stop_looper":
            return self._stop_looper(request)
        if command == "start_transport":
            return self._start_transport()
        if command == "stop_transport":
            return self._stop_transport()
        if command == "status":
            return self._status()
        raise RuntimeError(f"Unsupported transport command: {command!r}")

    def _set_global(self, request: dict[str, Any]) -> dict[str, Any]:
        tempo = request.get("tempo")
        meter = request.get("meter")
        if (
            isinstance(tempo, bool)
            or not isinstance(tempo, (int, float))
            or not math.isfinite(float(tempo))
            or tempo <= 0
        ):
            raise RuntimeError("Transport tempo is invalid.")
        if not isinstance(meter, str) or "/" not in meter:
            raise RuntimeError("Transport meter is invalid.")
        with self._lock:
            self._tempo = float(tempo)
            self._meter = meter
        self._transport.tempo(self._tempo)
        return {"ok": True}

    def _start_transport(self) -> dict[str, Any]:
        if self._query is None:
            raise RuntimeError("JACK transport is not ready.")
        try:
            self._transport.ensure_running()
            query = self._query.query()
        except RuntimeError as exc:
            raise RuntimeError(str(exc)) from exc
        rolling = query["state"] in (
            JACK_TRANSPORT_ROLLING,
            JACK_TRANSPORT_STARTING,
        )
        with self._lock:
            running = rolling or self._transport_running
            self._transport_running = rolling
        if not running:
            self._transport.play()
            with self._lock:
                self._transport_running = True
        return {"ok": True}

    def _stop_transport(self) -> dict[str, Any]:
        if self._query is None:
            raise RuntimeError("JACK transport is not ready.")
        try:
            self._transport.ensure_running()
        except RuntimeError as exc:
            raise RuntimeError(str(exc)) from exc
        self._transport.stop()
        with self._lock:
            self._transport_running = False
        return {"ok": True}

    def _start_drummer(self) -> dict[str, Any]:
        with self._lock:
            if self._drummer_active:
                return {"ok": True, "pending": False}
            if any(
                item["engine"] == "drummer"
                for item in self._pending
            ):
                return {"ok": True, "pending": True}
        try:
            query = self._query.query()
        except (JackTransportError, OSError, RuntimeError, ValueError) as exc:
            raise RuntimeError(str(exc)) from exc
        with self._lock:
            transport_running = query["state"] in (
                JACK_TRANSPORT_ROLLING,
                JACK_TRANSPORT_STARTING,
            )
            self._transport_running = transport_running
        if not transport_running:
            self._transport.play()
            with self._lock:
                self._transport_running = True
        target = self._next_bar_target()
        with self._lock:
            self._drummer_pending = True
            self._pending.append(
                {
                    "engine": "drummer",
                    "action": "play",
                    "target": target,
                }
            )
        return {"ok": True, "pending": True}

    def _stop_drummer(self) -> dict[str, Any]:
        with self._lock:
            self._drummer_pending = False
            self._pending = [
                item
                for item in self._pending
                if item["engine"] != "drummer"
            ]
            active = self._drummer_active
            self._drummer_active = False
        if active:
            client = HydrogenOscClient()
            try:
                client.stop()
            finally:
                client.close()
        self._stop_transport_if_idle()
        return {"ok": True}

    def _start_looper(self, request: dict[str, Any]) -> dict[str, Any]:
        loop_index = request.get("loop")
        action = request.get("action")
        if (
            isinstance(loop_index, bool)
            or not isinstance(loop_index, int)
            or loop_index < 0
        ):
            raise RuntimeError("Looper index is invalid.")
        command = {
            "record": "record",
            "play": "trigger",
            "overdub": "overdub",
        }.get(action)
        if command is None:
            raise RuntimeError(f"Unsupported looper start action: {action!r}")

        with self._lock:
            if self._drummer_active:
                if any(
                    item["engine"] == "looper"
                    and item.get("loop") == loop_index
                    and item.get("action") == command
                    for item in self._pending
                ):
                    return {"ok": True, "pending": True}
                target = self._next_bar_target()
                self._pending.append(
                    {
                        "engine": "looper",
                        "loop": loop_index,
                        "action": command,
                        "target": target,
                    }
                )
                return {"ok": True, "pending": True}
            start_transport = not self._transport_running
        if start_transport:
            self._transport.play()
            with self._lock:
                self._transport_running = True
        self._hit_looper(loop_index, command, quantize=False)
        with self._lock:
            self._active_loops.add(loop_index)
        return {"ok": True, "pending": False}

    def _stop_looper(self, request: dict[str, Any]) -> dict[str, Any]:
        loop_index = request.get("loop")
        if (
            isinstance(loop_index, bool)
            or not isinstance(loop_index, int)
            or loop_index < 0
        ):
            raise RuntimeError("Looper index is invalid.")
        with self._lock:
            self._pending = [
                item
                for item in self._pending
                if not (
                    item["engine"] == "looper"
                    and item.get("loop") == loop_index
                )
            ]
            active = loop_index in self._active_loops
            self._active_loops.discard(loop_index)
        if active:
            self._hit_looper(loop_index, "pause", quantize=False)
        self._stop_transport_if_idle()
        return {"ok": True}

    def _status(self) -> dict[str, Any]:
        with self._lock:
            tempo = self._tempo
            meter = self._meter
            drummer_active = self._drummer_active
            active_loops = sorted(self._active_loops)
            pending = list(self._pending)
        if self._query is None:
            return {
                "ok": False,
                "error": "JACK transport is not ready.",
                "transport_running": False,
                "drummer_active": drummer_active,
                "active_loops": active_loops,
                "pending": pending,
                "tempo": tempo,
                "meter": meter,
                "bar": None,
                "progress": 0.0,
            }
        try:
            query = self._query.query()
            position = bar_position(
                int(query["frame"]),
                int(query["frame_rate"]),
                tempo,
                meter,
            )
            with self._lock:
                self._transport_running = query["state"] in (
                    JACK_TRANSPORT_ROLLING,
                    JACK_TRANSPORT_STARTING,
                )
        except (JackTransportError, OSError, RuntimeError, ValueError) as exc:
            return {
                "ok": False,
                "error": str(exc),
                "transport_running": False,
                "drummer_active": drummer_active,
                "active_loops": active_loops,
                "pending": pending,
                "tempo": tempo,
                "meter": meter,
                "bar": None,
                "progress": 0.0,
            }
        transport_diagnostics = self._transport.diagnostics()
        if self._transport.process() is not None and self._transport.process().poll() is not None:
            return {
                "ok": False,
                "error": transport_diagnostics,
                "transport_running": False,
                "drummer_active": drummer_active,
                "active_loops": active_loops,
                "pending": pending,
                "tempo": tempo,
                "meter": meter,
                "bar": None,
                "progress": 0.0,
            }
        return {
            "ok": True,
            "transport_running": query["state"] in (
                JACK_TRANSPORT_ROLLING,
                JACK_TRANSPORT_STARTING,
            ),
            "drummer_active": drummer_active,
            "active_loops": active_loops,
            "pending": pending,
            "tempo": tempo,
            "meter": meter,
            "frame": int(query["frame"]),
            "frame_rate": int(query["frame_rate"]),
            "bar": position["bar"],
            "progress": position["progress"],
            "diagnostics": transport_diagnostics,
        }

    def _stop_transport_if_idle(self) -> None:
        with self._lock:
            should_stop = (
                self._transport_running
                and not self._drummer_active
                and not self._active_loops
                and not self._pending
            )
        if should_stop:
            self._transport.stop()
            with self._lock:
                self._transport_running = False

    def _next_bar_target(self) -> int:
        if self._query is None:
            raise RuntimeError("JACK transport is not ready.")
        query = self._query.query()
        if query["state"] not in (JACK_TRANSPORT_ROLLING, JACK_TRANSPORT_STARTING):
            raise RuntimeError("JACK transport is not rolling.")
        return next_bar_frame(
            int(query["frame"]),
            int(query["frame_rate"]),
            self._tempo,
            self._meter,
        )

    def _monitor_pending(self) -> None:
        while not self._stop.is_set():
            try:
                with self._lock:
                    pending = list(self._pending)
                if pending:
                    if self._query is None:
                        time.sleep(0.1)
                        continue
                    query = self._query.query()
                    if query["state"] in (
                        JACK_TRANSPORT_ROLLING,
                        JACK_TRANSPORT_STARTING,
                    ):
                        current_frame = int(query["frame"])
                        for item in pending:
                            if current_frame < item["target"]:
                                continue
                            self._execute_pending(item)
                time.sleep(0.01)
            except (OSError, RuntimeError, ValueError) as exc:
                print(
                    f"Transport coordinator monitor error: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(0.1)

    def _execute_pending(self, item: dict[str, Any]) -> None:
        with self._lock:
            if item not in self._pending:
                return
            self._pending.remove(item)
        if item["engine"] == "drummer":
            self._drummer_pending = False
            client = HydrogenOscClient()
            try:
                client.play()
            finally:
                client.close()
            with self._lock:
                self._drummer_active = True
            return
        loop_index = item["loop"]
        self._hit_looper(loop_index, item["action"], quantize=True)
        with self._lock:
            self._active_loops.add(loop_index)

    def _hit_looper(
        self,
        loop_index: int,
        command: str,
        quantize: bool,
    ) -> None:
        client = SooperLooperOscClient()
        previous: dict[str, float] = {}
        try:
            if quantize:
                for control in PENDING_CONTROLS:
                    previous[control] = client.get_parameter(
                        loop_index,
                        control,
                        timeout=1.0,
                    )
                values = {
                    "quantize": 1,
                    "round": True,
                    "sync": True,
                    "playback_sync": True,
                    "overdub_quantized": True,
                    "relative_sync": True,
                }
                for control, value in values.items():
                    client.set_parameter(
                        loop_index,
                        control,
                        float(value) if isinstance(value, bool) else value,
                    )
            client.hit(loop_index, command)
        finally:
            if quantize:
                for control, value in previous.items():
                    client.set_parameter(loop_index, control, value)
            client.close()

    def _serve_control(self) -> None:
        try:
            self._socket_path.parent.mkdir(
                mode=0o700,
                parents=True,
                exist_ok=True,
            )
        except OSError as exc:
            print(
                f"Could not create transport socket directory: {exc}",
                file=sys.stderr,
                flush=True,
            )
            return
        try:
            self._socket_path.unlink(missing_ok=True)
        except OSError:
            pass
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(self._socket_path))
        os.chmod(self._socket_path, 0o600)
        server.listen(4)
        server.settimeout(0.2)
        try:
            while not self._stop.is_set():
                try:
                    connection, _address = server.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with connection:
                    connection.settimeout(2.0)
                    request_data = bytearray()
                    while b"\n" not in request_data:
                        chunk = connection.recv(65535)
                        if not chunk:
                            break
                        request_data.extend(chunk)
                    try:
                        request = json.loads(request_data.split(b"\n", 1)[0])
                        response = self.handle(request)
                    except (json.JSONDecodeError, UnicodeDecodeError, RuntimeError) as exc:
                        response = {"ok": False, "error": str(exc)}
                    connection.sendall(
                        (json.dumps(response, separators=(",", ":")) + "\n").encode(
                            "utf-8"
                        )
                    )
        finally:
            server.close()


def main() -> int:
    settings = load_sooperlooper_settings(SOOPERLOOPER_SETTINGS_PATH)
    coordinator = TransportCoordinator(
        settings["global"]["tempo"],
        settings["global"]["time_signature"],
    )
    stop = threading.Event()

    def handle_signal(_signum: int, _frame: object) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    coordinator.start()
    stop.wait()
    coordinator.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
