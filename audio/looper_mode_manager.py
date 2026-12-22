#!/usr/bin/env python3
"""Central serialized playback mode management for SooperLooper loops."""

from __future__ import annotations

import threading
import time
from typing import Callable


PLAYING_STATES = frozenset({4, 5, 6, 7, 8, 12})
RECORDING_STATES = frozenset({1, 2, 3, 5})


class LooperModeManager:
    def __init__(
        self,
        load_settings: Callable[[], dict[str, object]],
        save_settings: Callable[[dict[str, object]], object],
        factory,
    ) -> None:
        self._load_settings = load_settings
        self._save_settings = save_settings
        self._factory = factory
        self._lock = threading.RLock()
        self._selected_loop: int | None = None
        self._pending_phrase: dict[str, object] | None = None
        self._last_phrase_result: dict[str, object] | None = None

    def _client_status(self, client):
        status = client.status()
        loops = status.get("loops", [])
        if not isinstance(loops, list):
            raise RuntimeError("SooperLooper returned an invalid loop status.")
        return status

    def _wait_for_loop(self, client, loop_index: int, predicate: Callable[[dict[str, object]], bool],
                        attempts: int = 6, delay: float = 0.05) -> dict[str, object]:
        last = None
        for attempt in range(attempts):
            try:
                status = self._client_status(client)
                last = next(
                    (loop for loop in status["loops"] if loop.get("index") == loop_index),
                    None,
                )
                if last is not None and predicate(last):
                    return {"status": "runtime_applied", "observed": True, "loop": last}
            except (RuntimeError, OSError):
                pass
            if attempt + 1 < attempts:
                time.sleep(delay)
        return {"status": "failed", "observed": False, "loop": last}

    def _confirm_loop_playback(self, client, loop_index: int, states: frozenset[int]):
        return self._wait_for_loop(
            client,
            loop_index,
            lambda loop: int(loop.get("state", -1)) in states
            or int(loop.get("next_state", -1)) in states,
        )

    def _validate_loop(self, status: dict[str, object], loop_index: int) -> dict[str, object]:
        loop = next(
            (item for item in status["loops"] if item.get("index") == loop_index),
            None,
        )
        if loop is None:
            raise ValueError("Loop index is unavailable.")
        return loop

    def status(self) -> dict[str, object]:
        with self._lock:
            settings = self._load_settings()
            loops = self._factory().status()["loops"]
            return {"settings": settings, "loops": loops}

    def set_play_mode(self, mode: str) -> dict[str, object]:
        if mode not in {"single", "multi"}:
            raise ValueError("Play mode must be single or multi.")
        with self._lock:
            client = self._factory()
            status = self._client_status(client)
            if any(
                loop["state"] in RECORDING_STATES
                for loop in status["loops"]
            ):
                raise RuntimeError(
                    "The mode cannot be changed during recording or overdub."
                )
            settings = self._load_settings()
            if mode == "single":
                playing = [
                    loop
                    for loop in status["loops"]
                    if loop["state"] in PLAYING_STATES
                ]
                keep = self._selected_loop if self._selected_loop is not None and any(
                    loop["index"] == self._selected_loop for loop in playing
                ) else min(
                    (loop["index"] for loop in playing),
                    default=None,
                )
                for loop in status["loops"]:
                    if keep is not None and loop["index"] != keep:
                        client.hit(loop["index"], "mute_on")
                        confirmation = self._wait_for_loop(
                            client,
                            loop["index"],
                            lambda item: int(item.get("state", -1)) in {10, 20}
                            or int(item.get("next_state", -1)) in {10, 20},
                        )
                        if not confirmation["observed"]:
                            return {
                                "play_mode": mode,
                                "confirmed": False,
                                "status": "failed",
                                "error": f"Loop {loop['index'] + 1} could not be muted.",
                            }
            settings["play_mode"] = mode
            persisted = True
            persistence_error = ""
            try:
                self._save_settings(settings)
            except (OSError, ValueError) as exc:
                persisted = False
                persistence_error = str(exc)
            if mode == "single" and keep is not None:
                self._selected_loop = keep
            return {
                "play_mode": mode,
                "confirmed": True,
                "status": "runtime_applied",
                "observed": True,
                "persisted": persisted,
                "error": persistence_error or None,
            }

    def select(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            status = self._client_status(client)
            self._validate_loop(status, loop_index)
            settings = self._load_settings()
            if settings["play_mode"] == "single":
                for item in status["loops"]:
                    if item["index"] != loop_index:
                        client.hit(item["index"], "mute_on")
                        confirmation = self._wait_for_loop(
                            client,
                            item["index"],
                            lambda loop: int(loop.get("state", -1)) in {10, 20},
                        )
                        if not confirmation["observed"]:
                            return {
                                "selected": loop_index,
                                "confirmed": False,
                                "status": "failed",
                                "error": f"Loop {item['index'] + 1} could not be muted.",
                            }
            client.hit(loop_index, "mute_off")
            confirmation = self._wait_for_loop(
                client,
                loop_index,
                lambda loop: int(loop.get("state", -1)) not in {10, 20},
            )
            if not confirmation["observed"]:
                return {"selected": loop_index, "confirmed": False, "status": "failed"}
            self._selected_loop = loop_index
            return {"selected": loop_index, "confirmed": True, "status": "runtime_applied"}

    def play(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            settings = self._load_settings()
            status = self._client_status(client)
            loop = self._validate_loop(status, loop_index)
            if settings["play_mode"] == "single":
                for item in status["loops"]:
                    if item["index"] != loop_index:
                        client.hit(item["index"], "mute_on")
                        confirmation = self._wait_for_loop(
                            client,
                            item["index"],
                            lambda current: int(current.get("state", -1)) in {10, 20},
                        )
                        if not confirmation["observed"]:
                            return {"playing": loop_index, "confirmed": False, "status": "failed"}
            client.hit(loop_index, "mute_off")
            confirmation = self._confirm_loop_playback(
                client, loop_index, frozenset({4, 5, 6, 7, 8, 12})
            )
            if confirmation["observed"]:
                self._selected_loop = loop_index
                return {"playing": loop_index, "confirmed": True, "status": "runtime_applied"}
            return {"playing": loop_index, "confirmed": False, "status": "failed"}

    def record(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            settings = self._load_settings()
            status = self._client_status(client)
            self._validate_loop(status, loop_index)
            if settings["play_mode"] == "single":
                for loop in status["loops"]:
                    if loop["index"] != loop_index:
                        client.hit(loop["index"], "mute_on")
                        confirmation = self._wait_for_loop(
                            client,
                            loop["index"],
                            lambda current: int(current.get("state", -1)) in {10, 20}
                            or int(current.get("next_state", -1)) in {10, 20},
                        )
                        if not confirmation["observed"]:
                            return {
                                "recording": loop_index,
                                "confirmed": False,
                                "status": "partial_failure",
                                "observed": False,
                                "error": f"Loop {loop['index'] + 1} could not be muted.",
                            }
            client.hit(loop_index, "record")
            confirmation = self._confirm_loop_playback(
                client, loop_index, frozenset({1, 2, 3})
            )
            if confirmation["observed"]:
                self._selected_loop = loop_index
                return {"recording": loop_index, "confirmed": True, "status": "runtime_applied"}
            return {"recording": loop_index, "confirmed": False, "status": "failed"}

    def overdub(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            settings = self._load_settings()
            status = self._client_status(client)
            self._validate_loop(status, loop_index)
            if settings["play_mode"] == "single":
                for loop in status["loops"]:
                    if loop["index"] != loop_index:
                        client.hit(loop["index"], "mute_on")
                        confirmation = self._wait_for_loop(
                            client,
                            loop["index"],
                            lambda current: int(current.get("state", -1)) in {10, 20}
                            or int(current.get("next_state", -1)) in {10, 20},
                        )
                        if not confirmation["observed"]:
                            return {
                                "overdubbing": loop_index,
                                "confirmed": False,
                                "status": "partial_failure",
                                "observed": False,
                                "error": f"Loop {loop['index'] + 1} could not be muted.",
                            }
            client.hit(loop_index, "overdub")
            confirmation = self._confirm_loop_playback(
                client, loop_index, frozenset({5})
            )
            if confirmation["observed"]:
                self._selected_loop = loop_index
                return {"overdubbing": loop_index, "confirmed": True, "status": "runtime_applied"}
            return {"overdubbing": loop_index, "confirmed": False, "status": "failed"}

    def stop(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            self._validate_loop(self._client_status(client), loop_index)
            client.hit(loop_index, "pause")
            confirmation = self._confirm_loop_playback(
                client, loop_index, frozenset({14})
            )
            return {
                "stopped": loop_index,
                "confirmed": confirmation["observed"],
                "status": "runtime_applied" if confirmation["observed"] else "failed",
            }

    def mute(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            self._validate_loop(self._client_status(client), loop_index)
            client.hit(loop_index, "mute_on")
            confirmation = self._wait_for_loop(
                client,
                loop_index,
                lambda loop: int(loop.get("state", -1)) in {10, 20},
            )
            return {
                "muted": loop_index,
                "confirmed": confirmation["observed"],
                "status": "runtime_applied" if confirmation["observed"] else "failed",
            }

    def clear(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            self._validate_loop(self._client_status(client), loop_index)
            client.hit(loop_index, "undo_all")
            confirmation = self._wait_for_loop(
                client,
                loop_index,
                lambda loop: not bool(loop.get("has_loop")),
            )
            return {
                "cleared": loop_index,
                "confirmed": confirmation["observed"],
                "status": "runtime_applied" if confirmation["observed"] else "failed",
            }

    def request_phrase_change(self, source_loop: int, target_loop: int, timeout: float = 8.0) -> dict[str, object]:
        with self._lock:
            if self._pending_phrase is not None:
                if (
                    int(self._pending_phrase["source"]) == source_loop
                    and int(self._pending_phrase["target"]) == target_loop
                ):
                    return {"status": "pending", "observed": False, "pending": True}
                raise RuntimeError("Une transition de phrase est déjà en attente.")
            self._pending_phrase = {
                "source": source_loop,
                "target": target_loop,
                "created_at": time.monotonic(),
                "state": "pending",
                "execution_status": "waiting",
                "timeout": timeout,
                "cancelled": False,
                "sent": False,
                "last_position": None,
                "last_length": None,
            }
            self._last_phrase_result = {"status": "pending", "observed": False}
            return {"status": "pending", "observed": False, "pending": True}

    def cancel_phrase_change(self) -> dict[str, object]:
        with self._lock:
            if self._pending_phrase is None:
                return {"status": "cancelled", "observed": True, "pending": False}
            transition = dict(self._pending_phrase)
            transition["cancelled"] = True
            transition["execution_status"] = "cancelled"
            transition["state"] = "cancelled"
            self._pending_phrase = None
            self._last_phrase_result = {"status": "cancelled", "observed": True}
            return {"status": "cancelled", "observed": True, "pending": False}

    def pending_phrase(self) -> dict[str, object] | None:
        with self._lock:
            if self._pending_phrase is None:
                return None
            return dict(self._pending_phrase)

    def last_phrase_result(self) -> dict[str, object] | None:
        with self._lock:
            return dict(self._last_phrase_result) if self._last_phrase_result is not None else None

    def reconcile_pending_phrase(self) -> dict[str, object]:
        with self._lock:
            transition = self._pending_phrase
            if transition is None:
                return {"status": "idle", "observed": True}
            now = time.monotonic()
            if now - float(transition["created_at"]) > float(transition["timeout"]):
                transition["state"] = "failed"
                transition["execution_status"] = "timeout"
                self._pending_phrase = None
                self._last_phrase_result = {"status": "failed", "observed": False, "reason": "timeout"}
                return {"status": "failed", "observed": False, "reason": "timeout"}
            if transition.get("cancelled"):
                self._pending_phrase = None
                return {"status": "cancelled", "observed": True}
            try:
                client = self._factory()
                status = self._client_status(client)
            except (OSError, RuntimeError):
                return {"status": "pending", "observed": False, "reason": "unavailable"}
            loops = status["loops"]
            source = int(transition["source"])
            target = int(transition["target"])
            source_loop = next((loop for loop in loops if loop["index"] == source), None)
            target_loop = next((loop for loop in loops if loop["index"] == target), None)
            if source_loop is None or target_loop is None or not target_loop["has_loop"]:
                self._pending_phrase = None
                self._last_phrase_result = {"status": "failed", "observed": False, "reason": "source_or_target_unavailable"}
                return {"status": "failed", "observed": False, "reason": "source_or_target_unavailable"}
            if int(source_loop["state"]) not in {10, 20, 0}:
                source_state = source_loop
            else:
                self._pending_phrase = None
                self._last_phrase_result = {"status": "cancelled", "observed": True, "reason": "source_stopped"}
                return {"status": "cancelled", "observed": True, "reason": "source_stopped"}
            cycle_len = float(source_state.get("cycle_len", 0.0))
            position = float(source_state.get("loop_position", 0.0))
            last_position = transition.get("last_position")
            boundary_reached = False
            if not transition["sent"]:
                if cycle_len > 0.0:
                    boundary_reached = (
                        last_position is not None
                        and float(last_position) > position + 0.01
                    )
                transition["last_position"] = position
                transition["last_length"] = cycle_len
                if not boundary_reached:
                    transition["state"] = "waiting_boundary"
                    transition["execution_status"] = "waiting_boundary"
                    return {"status": "pending", "observed": False, "reason": "waiting_boundary"}
                try:
                    client.hit(source, "mute_on")
                    client.hit(target, "mute_off")
                except (OSError, RuntimeError):
                    transition["state"] = "failed"
                    transition["execution_status"] = "osc_failed"
                    self._pending_phrase = None
                    self._last_phrase_result = {"status": "failed", "observed": False, "reason": "osc_failed"}
                    return {"status": "failed", "observed": False, "reason": "osc_failed"}
                transition["sent"] = True
                transition["execution_status"] = "sent"
            target_confirmation = self._wait_for_loop(
                client,
                target,
                lambda loop: int(loop.get("state", -1)) in PLAYING_STATES,
            )
            source_confirmation = self._wait_for_loop(
                client,
                source,
                lambda loop: int(loop.get("state", -1)) in {10, 20, 0}
                or int(loop.get("next_state", -1)) in {10, 20, 0},
            )
            if target_confirmation["observed"] and source_confirmation["observed"]:
                self._pending_phrase = None
                self._last_phrase_result = {"status": "runtime_applied", "observed": True}
                return {"status": "runtime_applied", "observed": True}
            if target_confirmation["observed"] and not source_confirmation["observed"]:
                try:
                    client.hit(source, "mute_on")
                except (OSError, RuntimeError):
                    pass
                self._pending_phrase = None
                self._last_phrase_result = {"status": "partial_failure", "observed": False, "reason": "source_muted_not_confirmed"}
                return {
                    "status": "partial_failure",
                    "observed": False,
                    "reason": "source_muted_not_confirmed",
                }
            transition["execution_status"] = "confirming"
            transition["state"] = "confirming"
            return {"status": "pending", "observed": False, "reason": "confirmation"}
