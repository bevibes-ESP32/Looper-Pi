#!/usr/bin/env python3
"""Central serialized playback mode management for SooperLooper loops."""

from __future__ import annotations

import math
import threading
import time
from contextlib import contextmanager
from typing import Callable

from sooperlooper_control import (
    MAX_WEB_LOOPS,
    SooperLooperError,
    sooperlooper_mutation_lock,
)
from transport_protocol import eighths_per_bar


PLAYING_STATES = frozenset({4, 5, 6, 7, 8, 9, 11, 12, 13, 16})
CONFIRMED_PLAYING_STATES = frozenset({4, 5, 6, 7, 8, 9, 11, 12, 13})
RECORDING_STATES = frozenset({1, 2, 3, 5})
MUTED_STATES = frozenset({10, 20})
RUNNING_STATES = PLAYING_STATES | frozenset({10})
SILENT_STATES = frozenset({0, 10, 14, 20})
KNOWN_AUDIBILITY_STATES = frozenset(range(15)) | frozenset({20})
PLAY_BOUNDARY_GRACE_SECONDS = 0.5
SAFE_SYNC_PROFILE_STATES = frozenset({0, 14})
# SooperLooper keeps completed transition targets in nextState until another
# operation updates it; restrict the field to destinations used by v1.7.8.
KNOWN_SYNC_PROFILE_NEXT_STATES = frozenset(
    {-1, 4, 5, 6, 7, 8, 10, 12, 13, 14, 16}
)


class LooperModeManager:
    def __init__(
        self,
        load_settings: Callable[[], dict[str, object]],
        save_settings: Callable[[dict[str, object]], object],
        factory,
        clock: Callable[[], float] = time.monotonic,
        transport_status: Callable[[], dict[str, object]] | None = None,
        update_settings: Callable[
            [Callable[[dict[str, object]], dict[str, object]]],
            dict[str, object],
        ] | None = None,
    ) -> None:
        self._load_settings = load_settings
        self._save_settings = save_settings
        self._factory = factory
        self._clock = clock
        self._transport_status = transport_status
        self._update_settings_callback = update_settings
        self._lock = threading.RLock()
        self._selected_loop: int | None = None
        self._pending_phrase: dict[str, object] | None = None
        self._last_phrase_result: dict[str, object] | None = None
        self._pending_recording_plays: dict[int, dict[str, object]] = {}
        self._recording_play_sequence = 0
        self._last_recording_play: dict[str, object] | None = None
        self._pending_sync_profile: bool | None = None
        self._last_sync_profile_result: dict[str, object] | None = None
        self._sync_recovery_required = False
        self._sync_recovery_error = ""
        self._last_cycle_policy_result: dict[str, object] = {
            "status": "not_observed",
            "observed": False,
        }
        self._undo_uncertain_loops: set[int] = set()

    @contextmanager
    def operation_lock(self):
        with self._lock:
            with sooperlooper_mutation_lock():
                yield

    def _client_status(self, client):
        status = client.status()
        loops = status.get("loops", [])
        if not isinstance(loops, list):
            raise RuntimeError("SooperLooper returned an invalid loop status.")
        return status

    def _wait_for_loop(self, client, loop_index: int, predicate: Callable[[dict[str, object]], bool],
                        attempts: int = 6, delay: float = 0.05) -> dict[str, object]:
        last = None
        last_error = None
        for attempt in range(attempts):
            try:
                status = self._client_status(client)
                last = next(
                    (loop for loop in status["loops"] if loop.get("index") == loop_index),
                    None,
                )
                if last is not None and predicate(last):
                    return {"status": "runtime_applied", "observed": True, "loop": last}
            except (RuntimeError, OSError) as exc:
                last_error = exc
            if attempt + 1 < attempts:
                time.sleep(delay)
        return {
            "status": "unavailable" if last is None and last_error is not None else "failed",
            "observed": False,
            "loop": last,
            "error": str(last_error) if last_error is not None else None,
        }

    def _confirm_loop_playback(self, client, loop_index: int, states: frozenset[int]):
        return self._wait_for_loop(
            client,
            loop_index,
            lambda loop: int(loop.get("state", -1)) in states
            and (
                not bool(loop.get("waiting", False))
                or int(loop.get("next_state", -1)) in states
            ),
        )

    def _seconds_until_next_bar(self) -> tuple[float | None, str | None]:
        if self._transport_status is None:
            return None, "JACK transport status is unavailable."
        try:
            transport = self._transport_status()
            if not isinstance(transport, dict):
                return None, "JACK transport returned an invalid status."
            tempo = float(transport["tempo"])
            beats_per_bar = int(transport["beats_per_bar"])
            beat = int(transport["beat"])
            tick = float(transport["tick"])
            ticks_per_beat = float(transport["ticks_per_beat"])
        except (OSError, RuntimeError, KeyError, TypeError, ValueError) as exc:
            return None, f"Could not read JACK BBT: {exc}"
        if (
            transport.get("running") is not True
            or not math.isfinite(tempo)
            or tempo <= 0.0
            or beats_per_bar <= 0
            or not 1 <= beat <= beats_per_bar
            or not math.isfinite(tick)
            or not math.isfinite(ticks_per_beat)
            or ticks_per_beat <= 0.0
            or not 0.0 <= tick < ticks_per_beat
        ):
            return None, "JACK BBT is unavailable or invalid."
        beats_remaining = beats_per_bar - (beat - 1 + tick / ticks_per_beat)
        if beats_remaining <= 0.0:
            return None, "JACK BBT has no valid next-bar interval."
        return (
            beats_remaining * 60.0 / tempo + PLAY_BOUNDARY_GRACE_SECONDS,
            None,
        )

    def _pending_recording_play_result(
        self,
        loop_index: int,
        transition: dict[str, object],
    ) -> dict[str, object]:
        result: dict[str, object] = {
            "playing": loop_index,
            "confirmed": False,
            "observed": True,
            "status": "pending",
            "pending": True,
            "phase": transition["phase"],
            "message": "PLAY en attente de la transition REC → PLAY.",
        }
        command_error = transition.get("command_error")
        if command_error:
            result["error"] = f"OSC record command outcome is uncertain: {command_error}"
        return result

    def _finish_recording_play(
        self,
        client,
        loop_index: int,
        status: str,
        error: str | None = None,
    ) -> dict[str, object]:
        transition = self._pending_recording_plays.pop(loop_index)
        result: dict[str, object] = {
            "playing": loop_index,
            "confirmed": status == "runtime_applied",
            "observed": True,
            "status": status,
            "pending": False,
            "phase": transition["phase"],
        }
        if error:
            result["error"] = error
        if status == "runtime_applied":
            result = self._with_single_verification(
                client,
                str(transition["play_mode"]),
                loop_index,
                result,
            )
        self._recording_play_sequence += 1
        self._last_recording_play = {
            **result,
            "sequence": self._recording_play_sequence,
        }
        return result

    def recording_play_status(self) -> dict[str, object]:
        with self._lock:
            return {
                "pending": [
                    {
                        "loop_index": loop_index,
                        "phase": transition["phase"],
                        "error": transition.get("command_error"),
                    }
                    for loop_index, transition in self._pending_recording_plays.items()
                ],
                "last": (
                    dict(self._last_recording_play)
                    if self._last_recording_play is not None
                    else None
                ),
            }

    def _advance_recording_play(
        self,
        client,
        loop_index: int,
        loop: dict[str, object],
    ) -> dict[str, object]:
        transition = self._pending_recording_plays[loop_index]
        state = int(loop.get("state", -1))
        waiting = bool(loop.get("waiting", False))
        next_state = int(loop.get("next_state", -1))
        now = self._clock()
        phase = str(transition["phase"])
        command_error = transition.get("command_error")

        if phase == "waiting_for_recording":
            if state == 2 and not waiting:
                timeout, error = self._seconds_until_next_bar()
                if timeout is None:
                    return self._finish_recording_play(
                        client,
                        loop_index,
                        "recovery_required",
                        error,
                    )
                transition["phase"] = "waiting_for_stop"
                transition["deadline"] = now + timeout
                try:
                    client.hit(loop_index, "record")
                except (OSError, RuntimeError) as exc:
                    transition["command_error"] = str(exc)
                    command_error = str(exc)
                try:
                    status = self._client_status(client)
                    current = self._validate_loop(status, loop_index)
                except (OSError, RuntimeError, ValueError) as exc:
                    return self._finish_recording_play(
                        client,
                        loop_index,
                        "recovery_required",
                        f"Could not confirm the record hit: {exc}",
                    )
                return self._advance_recording_play(client, loop_index, current)
            if (
                state == 1
                or (
                    waiting
                    and next_state == 2
                )
            ) and now <= float(transition["deadline"]):
                return self._pending_recording_play_result(loop_index, transition)
            if state == 4 and not waiting:
                return self._finish_recording_play(
                    client,
                    loop_index,
                    "runtime_applied",
                    str(command_error) if command_error else None,
                )
            return self._finish_recording_play(
                client,
                loop_index,
                "recovery_required",
                "REC did not reach Recording before the next-bar deadline.",
            )

        if phase == "waiting_for_stop":
            if state == 3 and waiting and next_state == 4:
                transition["phase"] = "waiting_for_playing"
                return self._pending_recording_play_result(loop_index, transition)
            if state == 4 and not waiting:
                return self._finish_recording_play(
                    client,
                    loop_index,
                    "runtime_applied",
                    str(command_error) if command_error else None,
                )
            if state == 2 and now <= float(transition["deadline"]):
                if command_error:
                    return self._finish_recording_play(
                        client,
                        loop_index,
                        "recovery_required",
                        f"OSC record command failed: {command_error}",
                    )
                return self._pending_recording_play_result(loop_index, transition)
            return self._finish_recording_play(
                client,
                loop_index,
                "recovery_required",
                (
                    f"OSC record command failed: {command_error}"
                    if command_error
                    else "SooperLooper did not confirm WaitStop before the next-bar deadline."
                ),
            )

        if phase == "waiting_for_playing":
            if state == 4 and not waiting:
                return self._finish_recording_play(
                    client,
                    loop_index,
                    "runtime_applied",
                    str(command_error) if command_error else None,
                )
            if (
                state == 3
                and waiting
                and next_state == 4
                and now <= float(transition["deadline"])
            ):
                return self._pending_recording_play_result(loop_index, transition)
            return self._finish_recording_play(
                client,
                loop_index,
                "recovery_required",
                (
                    f"OSC record command failed: {command_error}"
                    if command_error
                    else "SooperLooper did not confirm Playing before the next-bar deadline."
                ),
            )

        return self._finish_recording_play(
            client,
            loop_index,
            "recovery_required",
            "Unknown REC → PLAY transition phase.",
        )

    def reconcile_pending_recording_plays(self) -> dict[str, object]:
        with self._lock:
            if not self._pending_recording_plays:
                return {"status": "idle"}
            client = self._factory()
            try:
                status = self._client_status(client)
            except (OSError, RuntimeError) as exc:
                now = self._clock()
                for loop_index, transition in list(
                    self._pending_recording_plays.items()
                ):
                    if now > float(transition["deadline"]):
                        self._finish_recording_play(
                            client,
                            loop_index,
                            "recovery_required",
                            f"Could not read SooperLooper status before the deadline: {exc}",
                        )
                return {"status": "pending", "error": str(exc)}
            loops = {
                int(loop["index"]): loop
                for loop in status["loops"]
                if isinstance(loop, dict) and "index" in loop
            }
            results = []
            for loop_index in list(self._pending_recording_plays):
                loop = loops.get(loop_index)
                if loop is None:
                    results.append(
                        self._finish_recording_play(
                            client,
                            loop_index,
                            "recovery_required",
                            "The requested loop disappeared during REC → PLAY.",
                        )
                    )
                    continue
                results.append(
                    self._advance_recording_play(client, loop_index, loop)
                )
            return {"status": "pending", "transitions": results}

    def _validate_loop(self, status: dict[str, object], loop_index: int) -> dict[str, object]:
        loop = next(
            (item for item in status["loops"] if item.get("index") == loop_index),
            None,
        )
        if loop is None:
            raise ValueError("Loop index is unavailable.")
        return loop

    @staticmethod
    def _is_recording_or_pending(loop: dict[str, object]) -> bool:
        return int(loop.get("state", -1)) in RECORDING_STATES or (
            bool(loop.get("waiting", False))
            and int(loop.get("next_state", -1)) in RECORDING_STATES
        )

    @staticmethod
    def _is_pending(loop: dict[str, object]) -> bool:
        return (
            bool(loop.get("waiting", False))
            or int(loop.get("state", -1)) in {1, 3}
        )

    @staticmethod
    def _is_playing(loop: dict[str, object]) -> bool:
        state = int(loop.get("state", -1))
        next_state = int(loop.get("next_state", -1))
        return state in RUNNING_STATES or (
            bool(loop.get("waiting", False)) and next_state in RUNNING_STATES
        )

    @staticmethod
    def _is_muted(loop: dict[str, object]) -> bool:
        state = int(loop.get("state", -1))
        return state in MUTED_STATES and not (
            bool(loop.get("waiting", False))
            and int(loop.get("next_state", -1)) not in SILENT_STATES
        )

    @staticmethod
    def _is_audible(loop: dict[str, object]) -> bool:
        state = int(loop.get("state", -1))
        return state not in SILENT_STATES or (
            bool(loop.get("waiting", False))
            and int(loop.get("next_state", -1)) not in SILENT_STATES
        )

    @classmethod
    def loop_runtime_state(cls, loop: dict[str, object]) -> dict[str, bool]:
        state = int(loop.get("state", -1))
        next_state = int(loop.get("next_state", -1))
        waiting = bool(loop.get("waiting", False))
        return {
            "playing": cls._is_playing(loop),
            "muted": cls._is_muted(loop),
            "audible": cls._is_audible(loop),
            "pending": cls._is_pending(loop),
            "audibility_known": (
                state in KNOWN_AUDIBILITY_STATES
                and (not waiting or next_state in KNOWN_AUDIBILITY_STATES)
            ),
        }

    @classmethod
    def annotate_loop_runtime(
        cls,
        loops: list[dict[str, object]],
        undo_uncertain_loops: set[int] | None = None,
    ) -> list[dict[str, object]]:
        undo_uncertain_loops = undo_uncertain_loops or set()
        return [
            {
                **loop,
                **cls.loop_runtime_state(loop),
                "buttons": cls.contextual_buttons(
                    loop,
                    int(loop.get("index", -1)) in undo_uncertain_loops,
                ),
            }
            for loop in loops
        ]

    @classmethod
    def contextual_buttons(
        cls,
        loop: dict[str, object],
        undo_uncertain: bool = False,
    ) -> dict[str, dict[str, object]]:
        disabled = {"command": None, "label": "—", "enabled": False}
        if cls._is_pending(loop):
            return {"primary": dict(disabled), "secondary": dict(disabled)}

        state = int(loop.get("state", -1))
        has_loop = bool(loop.get("has_loop", False))
        actions: dict[str, dict[str, object]] = {
            "primary": dict(disabled),
            "secondary": dict(disabled),
        }
        if state == 0:
            actions["primary"] = {
                "command": "trigger" if has_loop else "record",
                "label": "PLAY" if has_loop else "REC",
                "enabled": True,
            }
        elif state == 2:
            actions["primary"] = {
                "command": "record",
                "label": "PLAY",
                "enabled": True,
            }
            actions["secondary"] = {
                "command": "pause",
                "label": "STOP",
                "enabled": True,
            }
        elif state == 4:
            actions["primary"] = {
                "command": "overdub",
                "label": "OVERDUB",
                "enabled": True,
            }
            actions["secondary"] = {
                "command": "mute_on",
                "label": "MUTE",
                "enabled": True,
            }
        elif state == 5:
            actions["primary"] = {
                "command": "overdub",
                "label": "PLAY",
                "enabled": True,
            }
            actions["secondary"] = {
                "command": "pause",
                "label": "STOP",
                "enabled": True,
            }
        elif state == 10:
            actions["primary"] = {
                "command": "mute_off",
                "label": "UNMUTE",
                "enabled": True,
            }
        elif state == 14:
            actions["primary"] = {
                "command": "pause",
                "label": "PLAY",
                "enabled": True,
            }
            if has_loop:
                actions["secondary"] = (
                    {
                        "command": None,
                        "label": "UNDO?",
                        "enabled": False,
                        "reason": "Undo result is uncertain; do not repeat it.",
                    }
                    if undo_uncertain
                    else {
                        "command": "undo",
                        "label": "UNDO",
                        "enabled": True,
                    }
                )
        return actions

    def undo_uncertain_loops(self) -> set[int]:
        with self._lock:
            return set(self._undo_uncertain_loops)

    def _single_invariant_target(
        self,
        status: dict[str, object],
        requested_loop: int,
    ) -> int:
        active = [
            int(loop["index"])
            for loop in status["loops"]
            if self._is_audible(loop)
        ]
        if requested_loop in active:
            return requested_loop
        if self._selected_loop in active:
            return int(self._selected_loop)
        return min(active) if active else requested_loop

    @staticmethod
    def _has_pending_operation(loop: dict[str, object]) -> bool:
        return (
            bool(loop.get("waiting", False))
            or int(loop.get("state", -1)) in {1, 3}
        )

    def _enforce_single_playback(
        self,
        client,
        status: dict[str, object],
        target_loop: int,
    ) -> dict[str, object]:
        conflicts = [
            int(loop["index"])
            for loop in status["loops"]
            if loop["index"] != target_loop and self._is_recording_or_pending(loop)
        ]
        if conflicts:
            return {
                "status": "recovery_required",
                "confirmed": False,
                "observed": True,
                "failed_tracks": conflicts,
                "audible_tracks": [
                    int(loop["index"])
                    for loop in status["loops"]
                    if self._is_audible(loop)
                ],
                "observed_loops": status["loops"],
                "error": "Another loop is recording or has a pending recording operation.",
            }

        for loop in status["loops"]:
            loop_index = int(loop["index"])
            if loop_index == target_loop or not self._is_audible(loop):
                continue
            command_error = None
            pending_mute = (
                bool(loop.get("waiting", False))
                and int(loop.get("next_state", -1)) in MUTED_STATES
            )
            if not pending_mute:
                try:
                    client.hit(loop_index, "mute_on")
                except (OSError, RuntimeError) as exc:
                    command_error = str(exc)
            confirmation = self._wait_for_loop(
                client,
                loop_index,
                lambda current: not self._is_audible(current),
            )
            if not confirmation["observed"]:
                confirmation_loop = confirmation["loop"]
                pending_mute_confirmation = (
                    confirmation_loop is not None
                    and bool(confirmation_loop.get("waiting", False))
                    and int(confirmation_loop.get("next_state", -1))
                    in MUTED_STATES
                )
                if pending_mute_confirmation:
                    observed_loops = status["loops"]
                    try:
                        observed_loops = self._client_status(client)["loops"]
                    except (OSError, RuntimeError):
                        pass
                    return {
                        "status": "pending",
                        "confirmed": False,
                        "observed": True,
                        "pending": True,
                        "failed_tracks": [loop_index],
                        "audible_tracks": [
                            int(loop["index"])
                            for loop in observed_loops
                            if self._is_audible(loop)
                        ],
                        "observed_loops": observed_loops,
                        "error": "A quantized mute is waiting for a sync boundary.",
                    }
                observed_loops = status["loops"]
                try:
                    observed_loops = self._client_status(client)["loops"]
                except (OSError, RuntimeError):
                    pass
                return {
                    "status": "recovery_required",
                    "confirmed": False,
                    "observed": confirmation["loop"] is not None,
                    "failed_tracks": [loop_index],
                    "audible_tracks": [
                        int(loop["index"])
                        for loop in observed_loops
                        if self._is_audible(loop)
                    ],
                    "observed_loops": observed_loops,
                    "error": (
                        confirmation.get("error")
                        or (
                            f"OSC mute command failed: {command_error}"
                            if command_error
                            else None
                        )
                        or f"Loop {loop_index + 1} could not be muted."
                    ),
                }

        try:
            final_status = self._client_status(client)
        except (OSError, RuntimeError) as exc:
            return {
                "status": "recovery_required",
                "confirmed": False,
                "observed": False,
                "audible_tracks": [
                    int(loop["index"])
                    for loop in status["loops"]
                    if self._is_audible(loop)
                ],
                "observed_loops": status["loops"],
                "error": f"Single mode could not verify all other loops: {exc}",
            }
        active = [
            int(loop["index"])
            for loop in final_status["loops"]
            if loop["index"] != target_loop and self._is_audible(loop)
        ]
        if active:
            return {
                "status": "recovery_required",
                "confirmed": False,
                "observed": True,
                "failed_tracks": active,
                "audible_tracks": active + (
                    [target_loop]
                    if any(
                        int(loop["index"]) == target_loop and self._is_audible(loop)
                        for loop in final_status["loops"]
                    )
                    else []
                ),
                "observed_loops": final_status["loops"],
                "error": "Other loops remain audible or have pending playback.",
            }
        return {
            "status": "runtime_applied",
            "confirmed": True,
            "observed": True,
            "loops": final_status["loops"],
            "observed_loops": final_status["loops"],
            "audible_tracks": [
                int(loop["index"])
                for loop in final_status["loops"]
                if self._is_audible(loop)
            ],
        }

    def _verify_single_playback(
        self,
        client,
        preferred_loop: int,
    ) -> dict[str, object]:
        try:
            status = self._client_status(client)
        except (OSError, RuntimeError) as exc:
            return {
                "status": "recovery_required",
                "confirmed": False,
                "observed": False,
                "audible_tracks": None,
                "observed_loops": None,
                "error": f"Single mode could not read back loop state: {exc}",
            }
        target_loop = self._single_invariant_target(status, preferred_loop)
        return self._enforce_single_playback(client, status, target_loop)

    def _with_single_verification(
        self,
        client,
        play_mode: str,
        preferred_loop: int,
        result: dict[str, object],
    ) -> dict[str, object]:
        if play_mode != "single":
            return result
        verification = self._verify_single_playback(client, preferred_loop)
        if not verification["confirmed"]:
            return {
                **result,
                **verification,
                "status": "recovery_required",
                "confirmed": False,
            }
        return {
            **result,
            "audible_tracks": verification["audible_tracks"],
            "observed_loops": verification["observed_loops"],
        }

    def playing_loop_indices(self, loops: list[dict[str, object]]) -> list[int]:
        return [
            int(loop["index"])
            for loop in loops
            if self._is_playing(loop)
        ]

    @staticmethod
    def is_playback_confirmed(loop: dict[str, object]) -> bool:
        return LooperModeManager._is_confirmed_playing(loop)

    def status(self) -> dict[str, object]:
        with self._lock:
            settings = self._load_settings()
            loops = self._factory().status()["loops"]
            return {"settings": settings, "loops": loops}

    def set_phrase_change(self, value: str) -> dict[str, object]:
        if value not in {"immediate", "loop_end"}:
            raise ValueError("Phrase change must be immediate or loop_end.")
        with self._lock:
            try:
                self._update_settings(
                    lambda current: {**current, "phrase_change": value}
                )
            except (OSError, ValueError, RuntimeError) as exc:
                return {
                    "status": "runtime_applied",
                    "persisted": False,
                    "observed": True,
                    "confirmed": False,
                    "error": str(exc),
                }
            return {
                "status": "persisted",
                "persisted": True,
                "observed": True,
                "confirmed": True,
            }

    def set_loop_sync(self, enabled: bool) -> dict[str, object]:
        if type(enabled) is not bool:
            raise ValueError("SYNC profile must be a boolean.")
        with self._lock, sooperlooper_mutation_lock():
            self._refresh_sync_recovery_state()
            if self._sync_recovery_required:
                result = {
                    **(self._last_sync_profile_result or {}),
                    "status": "recovery_required",
                    "pending": False,
                    "confirmed": False,
                    "persisted": False,
                    "requested": enabled,
                    "error": self._sync_recovery_error or (
                        "A previous SYNC rollback is unconfirmed; "
                        "manual recovery is required before another change."
                    ),
                }
                self._last_sync_profile_result = result
                return result
            client = self._factory()
            status = self._read_sync_profile_status(client)
            self._pending_sync_profile = enabled
            self._last_sync_profile_result = None
            return self._apply_pending_sync_profile(client, status)

    @staticmethod
    def _sync_profile_values(enabled: bool) -> dict[str, object]:
        return {
            "sync": enabled,
            "playback_sync": enabled,
            "quantize": 1 if enabled else 0,
            "overdub_quantized": enabled,
            "round": False,
            "relative_sync": False,
            "mute_quantized": False,
        }

    def _read_sync_profile_status(self, client) -> dict[str, object]:
        status = self._client_status(client)
        loops = status["loops"]
        indexes = [loop.get("index") for loop in loops if isinstance(loop, dict)]
        if (
            status.get("loop_count", len(loops)) != MAX_WEB_LOOPS
            or len(loops) != MAX_WEB_LOOPS
            or indexes != list(range(MAX_WEB_LOOPS))
        ):
            raise RuntimeError(
                f"SYNC profile requires exactly {MAX_WEB_LOOPS} available tracks."
            )
        try:
            float(status["sync_source"])
            int(status["eighth_per_cycle"])
            for loop in loops:
                for control in self._sync_profile_values(True):
                    if control not in loop:
                        raise KeyError(control)
                if type(loop["state"]) is not int:
                    raise TypeError("state must be an integer.")
                if type(loop["next_state"]) is not int:
                    raise TypeError("next_state must be an integer.")
                if type(loop["waiting"]) is not bool:
                    raise TypeError("waiting must be a boolean.")
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(
                "SooperLooper returned incomplete SYNC profile state."
            ) from exc
        return status

    def _read_sync_profile_safety(self, client) -> dict[str, object]:
        safety_reader = getattr(type(client), "sync_safety_status", None)
        status = (
            client.sync_safety_status()
            if safety_reader is not None
            else self._client_status(client)
        )
        if not isinstance(status, dict):
            raise RuntimeError("SooperLooper returned invalid track safety state.")
        loops = status.get("loops")
        if not isinstance(loops, list):
            raise RuntimeError("SooperLooper returned invalid track safety state.")
        indexes = [loop.get("index") for loop in loops if isinstance(loop, dict)]
        if (
            status.get("loop_count", len(loops)) != MAX_WEB_LOOPS
            or len(loops) != MAX_WEB_LOOPS
            or indexes != list(range(MAX_WEB_LOOPS))
        ):
            raise RuntimeError(
                f"SYNC profile requires exactly {MAX_WEB_LOOPS} available tracks."
            )
        try:
            for loop in loops:
                if type(loop["state"]) is not int:
                    raise TypeError("state must be an integer.")
                if type(loop["next_state"]) is not int:
                    raise TypeError("next_state must be an integer.")
                if type(loop["waiting"]) is not bool:
                    raise TypeError("waiting must be a boolean.")
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(
                "SooperLooper returned incomplete track safety state."
            ) from exc
        return status

    @staticmethod
    def _sync_profile_is_safe(status: dict[str, object]) -> bool:
        loops = status.get("loops")
        if (
            not isinstance(loops, list)
            or status.get("loop_count", len(loops)) != MAX_WEB_LOOPS
            or len(loops) != MAX_WEB_LOOPS
            or [
                loop.get("index")
                for loop in loops
                if isinstance(loop, dict)
            ]
            != list(range(MAX_WEB_LOOPS))
        ):
            return False
        for loop in loops:
            if not isinstance(loop, dict):
                return False
            if (
                type(loop.get("state")) is not int
                or loop["state"] not in SAFE_SYNC_PROFILE_STATES
                or type(loop.get("waiting")) is not bool
                or loop["waiting"]
                or type(loop.get("next_state")) is not int
                or loop["next_state"] not in KNOWN_SYNC_PROFILE_NEXT_STATES
            ):
                return False
        return True

    def _sync_profile_cycle_target(self) -> tuple[int | None, str | None]:
        if self._transport_status is None:
            return None, "JACK transport status is unavailable."
        try:
            transport = self._transport_status()
            if not isinstance(transport, dict):
                return None, "JACK transport returned an invalid status."
            if isinstance(transport.get("pending"), dict):
                return None, "Waiting for the pending JACK meter change."
            meter = transport.get("meter")
            if not isinstance(meter, str):
                return None, "JACK meter is unavailable."
            return eighths_per_bar(meter), None
        except (OSError, RuntimeError, KeyError, TypeError, ValueError) as exc:
            return None, f"Could not read the JACK meter: {exc}"

    @staticmethod
    def _sync_profile_matches(
        status: dict[str, object],
        enabled: bool,
        cycle_target: int | None,
    ) -> bool:
        try:
            if not math.isclose(
                float(status["sync_source"]),
                -1.0,
                abs_tol=0.001,
            ):
                return False
            if enabled and (
                cycle_target is None
                or int(status["eighth_per_cycle"]) != cycle_target
            ):
                return False
            expected = LooperModeManager._sync_profile_values(enabled)
            for loop in status["loops"]:
                if any(loop.get(key) != value for key, value in expected.items()):
                    return False
            return True
        except (KeyError, TypeError, ValueError):
            return False

    def _write_sync_profile(
        self,
        client,
        status: dict[str, object],
        enabled: bool,
        cycle_target: int | None,
    ) -> None:
        client.set_global("sync_source", -1.0)
        if cycle_target is not None:
            client.set_eighth_per_cycle(cycle_target)
        values = self._sync_profile_values(enabled)
        setters = {
            "sync": client.set_sync,
            "playback_sync": client.set_playback_sync,
            "quantize": client.set_quantize,
            "overdub_quantized": client.set_overdub_quantized,
            "round": client.set_round,
            "relative_sync": client.set_relative_sync,
            "mute_quantized": client.set_mute_quantized,
        }
        for loop_index in range(MAX_WEB_LOOPS):
            for control, value in values.items():
                if status["loops"][loop_index].get(control) != value:
                    setters[control](loop_index, value)

    def _confirm_sync_profile(
        self,
        client,
        enabled: bool,
        cycle_target: int | None,
    ) -> tuple[dict[str, object] | None, str | None]:
        last_status = None
        last_error = None
        for attempt in range(6):
            try:
                last_status = self._read_sync_profile_status(client)
                last_error = None
                if self._sync_profile_matches(last_status, enabled, cycle_target):
                    return last_status, None
            except (OSError, RuntimeError, KeyError, TypeError, ValueError) as exc:
                last_error = str(exc)
            if attempt < 5:
                time.sleep(0.05)
        return last_status, last_error

    def _restore_sync_profile(
        self,
        client,
        previous: dict[str, object],
    ) -> dict[str, object]:
        controls = tuple(self._sync_profile_values(True))
        labels = ["sync_source", "eighth_per_cycle"] + [
            f"loop {loop_index + 1} {control}"
            for loop_index in range(MAX_WEB_LOOPS)
            for control in controls
        ]
        write_errors = []

        def attempt_restore(label: str, operation, *arguments) -> None:
            try:
                operation(*arguments)
            except (
                SooperLooperError,
                OSError,
                RuntimeError,
                AttributeError,
                KeyError,
                TypeError,
                ValueError,
            ) as exc:
                write_errors.append(f"{label}: {exc}")

        attempt_restore(
            "sync_source",
            client.set_global,
            "sync_source",
            float(previous["sync_source"]),
        )
        attempt_restore(
            "eighth_per_cycle",
            client.set_eighth_per_cycle,
            int(previous["eighth_per_cycle"]),
        )
        setters = {
            "sync": client.set_sync,
            "playback_sync": client.set_playback_sync,
            "quantize": client.set_quantize,
            "overdub_quantized": client.set_overdub_quantized,
            "round": client.set_round,
            "relative_sync": client.set_relative_sync,
            "mute_quantized": client.set_mute_quantized,
        }
        for loop_index, loop in enumerate(previous["loops"]):
            for control in controls:
                attempt_restore(
                    f"loop {loop_index + 1} {control}",
                    setters[control],
                    loop_index,
                    loop[control],
                )

        last_status = None
        last_differences = None
        last_read_error = None
        for attempt in range(6):
            try:
                current = self._read_sync_profile_status(client)
                differences = []
                if not math.isclose(
                    float(current["sync_source"]),
                    float(previous["sync_source"]),
                    abs_tol=0.001,
                ):
                    differences.append("sync_source")
                if int(current["eighth_per_cycle"]) != int(
                    previous["eighth_per_cycle"]
                ):
                    differences.append("eighth_per_cycle")
                for loop_index, (actual, expected) in enumerate(
                    zip(current["loops"], previous["loops"])
                ):
                    for control in controls:
                        if actual.get(control) != expected.get(control):
                            differences.append(
                                f"loop {loop_index + 1} {control}"
                            )
                last_status = current
                last_differences = differences
                last_read_error = None
                if not differences:
                    return {
                        "confirmed": True,
                        "restored": labels,
                        "not_restored": [],
                        "unverified": [],
                        "write_errors": write_errors,
                        "error": None,
                    }
            except (OSError, RuntimeError, KeyError, TypeError, ValueError) as exc:
                last_status = None
                last_differences = None
                last_read_error = str(exc)
            if attempt < 5:
                time.sleep(0.05)

        if last_status is None:
            not_restored = []
            unverified = labels
            verification_error = (
                last_read_error
                if last_read_error is not None
                else "SooperLooper did not return verifiable profile values."
            )
        else:
            not_restored = last_differences or []
            unverified = []
            verification_error = "Snapshot values still differ after rollback."
        errors = list(write_errors)
        if verification_error:
            errors.append(verification_error)
        return {
            "confirmed": False,
            "restored": [
                label
                for label in labels
                if label not in not_restored and label not in unverified
            ],
            "not_restored": not_restored,
            "unverified": unverified,
            "write_errors": write_errors,
            "error": "; ".join(errors),
        }

    @staticmethod
    def _sync_profile_matches_snapshot(
        status: dict[str, object],
        snapshot: dict[str, object],
    ) -> bool:
        try:
            if not math.isclose(
                float(status["sync_source"]),
                float(snapshot["sync_source"]),
                abs_tol=0.001,
            ) or int(status["eighth_per_cycle"]) != int(
                snapshot["eighth_per_cycle"]
            ):
                return False
            for current, previous in zip(status["loops"], snapshot["loops"]):
                for control in LooperModeManager._sync_profile_values(True):
                    if current.get(control) != previous.get(control):
                        return False
            return True
        except (KeyError, TypeError, ValueError):
            return False

    def _apply_pending_sync_profile(
        self,
        client,
        status: dict[str, object],
    ) -> dict[str, object]:
        enabled = self._pending_sync_profile
        if enabled is None:
            return {"status": "idle", "observed": True}
        if not self._sync_profile_is_safe(status):
            result = {
                "status": "pending",
                "pending": True,
                "confirmed": False,
                "persisted": False,
                "requested": enabled,
                "error": "SYNC profile waits until all four tracks are Off or Paused.",
            }
            self._last_sync_profile_result = result
            return result

        cycle_target = None
        if enabled:
            cycle_target, error = self._sync_profile_cycle_target()
            if error is not None:
                result = {
                    "status": "pending",
                    "pending": True,
                    "confirmed": False,
                    "persisted": False,
                    "requested": enabled,
                    "error": error,
                }
                self._last_sync_profile_result = result
                return result

        try:
            status = self._read_sync_profile_status(client)
        except (SooperLooperError, OSError, RuntimeError, KeyError, TypeError, ValueError) as exc:
            result = {
                "status": "pending",
                "pending": True,
                "confirmed": False,
                "persisted": False,
                "requested": enabled,
                "error": f"Final track safety check failed: {exc}",
            }
            self._last_sync_profile_result = result
            return result
        if not self._sync_profile_is_safe(status):
            result = {
                "status": "pending",
                "pending": True,
                "confirmed": False,
                "persisted": False,
                "requested": enabled,
                "error": "SYNC profile waits until all four tracks are Off or Paused.",
            }
            self._last_sync_profile_result = result
            return result

        snapshot = {
            "sync_source": status["sync_source"],
            "eighth_per_cycle": status["eighth_per_cycle"],
            "loops": [
                {
                    control: loop[control]
                    for control in self._sync_profile_values(True)
                }
                for loop in status["loops"]
            ],
        }
        try:
            if not self._sync_profile_matches(status, enabled, cycle_target):
                self._write_sync_profile(client, status, enabled, cycle_target)
            observed, confirm_error = self._confirm_sync_profile(
                client,
                enabled,
                cycle_target,
            )
            if observed is None or not self._sync_profile_matches(
                observed,
                enabled,
                cycle_target,
            ):
                raise RuntimeError(
                    confirm_error
                    or "SooperLooper did not confirm the requested SYNC profile."
                )
        except (OSError, RuntimeError, KeyError, TypeError, ValueError) as exc:
            rollback = self._restore_sync_profile(
                client,
                snapshot,
            )
            self._pending_sync_profile = None
            recovery_persistence_error = None
            if not rollback["confirmed"]:
                self._sync_recovery_required = True
                self._sync_recovery_error = (
                    rollback["error"] or "Rollback could not be confirmed."
                )
                recovery_persisted = True
                try:
                    self._update_settings(
                        lambda current: {
                            **current,
                            "sync_recovery_required": True,
                            "sync_recovery_error": self._sync_recovery_error,
                        }
                    )
                except (OSError, ValueError, RuntimeError) as persist_exc:
                    recovery_persisted = False
                    recovery_persistence_error = str(persist_exc)
                    self._sync_recovery_error = (
                        f"{self._sync_recovery_error}; "
                        f"recovery state could not be persisted: {persist_exc}"
                    )
            result = {
                "status": "failed" if rollback["confirmed"] else "recovery_required",
                "pending": False,
                "confirmed": False,
                "persisted": False,
                "requested": enabled,
                "rollback_confirmed": rollback["confirmed"],
                "rollback_restored": rollback["restored"],
                "rollback_not_restored": rollback["not_restored"],
                "rollback_unverified": rollback["unverified"],
                "rollback_write_errors": rollback["write_errors"],
                "error": str(exc),
                "rollback_error": rollback["error"],
                "recovery_persisted": (
                    recovery_persisted if not rollback["confirmed"] else None
                ),
                "recovery_persistence_error": recovery_persistence_error,
            }
            self._last_sync_profile_result = result
            return result

        def persist_profile(current: dict[str, object]) -> dict[str, object]:
            current["sync_source"] = -1.0
            current["loop_sync"] = enabled
            current["cycle_mode"] = "measure"
            if cycle_target is not None:
                current["eighth_per_cycle"] = cycle_target
            current["eighth_per_cycle_pending"] = False
            for loop in current["loops"]:
                loop.update(self._sync_profile_values(enabled))
            return current

        persisted = True
        persistence_error = None
        try:
            self._update_settings(persist_profile)
        except (OSError, ValueError, RuntimeError) as exc:
            persisted = False
            persistence_error = str(exc)
        self._pending_sync_profile = None
        result = {
            "status": "runtime_applied",
            "pending": False,
            "confirmed": True,
            "persisted": persisted,
            "requested": enabled,
            "effective": enabled,
            "eighth_per_cycle": cycle_target,
            "error": persistence_error,
        }
        self._last_sync_profile_result = result
        return result

    def reconcile_pending_sync_profile(self) -> dict[str, object]:
        with self._lock, sooperlooper_mutation_lock():
            self._refresh_sync_recovery_state()
            if self._sync_recovery_required:
                result = {
                    "status": "recovery_required",
                    "pending": self._pending_sync_profile is not None,
                    "confirmed": False,
                    "requested": self._pending_sync_profile,
                    "error": self._sync_recovery_error or (
                        "A previous SYNC rollback is unconfirmed; "
                        "manual recovery is required."
                    ),
                }
                self._last_sync_profile_result = result
                return result
            if self._pending_sync_profile is None:
                return {"status": "idle", "observed": True}
            try:
                client = self._factory()
                safety_status = self._read_sync_profile_safety(client)
                if not self._sync_profile_is_safe(safety_status):
                    return self._apply_pending_sync_profile(
                        client,
                        safety_status,
                    )
                status = self._read_sync_profile_status(client)
            except (
                SooperLooperError,
                OSError,
                RuntimeError,
                KeyError,
                TypeError,
                ValueError,
            ) as exc:
                result = {
                    "status": "recovery_required",
                    "pending": True,
                    "confirmed": False,
                    "requested": self._pending_sync_profile,
                    "error": str(exc),
                }
                self._last_sync_profile_result = result
                return result
            return self._apply_pending_sync_profile(client, status)

    def has_pending_sync_profile(self) -> bool:
        with self._lock:
            return self._pending_sync_profile is not None

    def record_sync_worker_failure(self, error: str) -> None:
        with self._lock:
            self._last_sync_profile_result = {
                "status": "recovery_required",
                "pending": self._pending_sync_profile is not None,
                "confirmed": False,
                "persisted": False,
                "requested": self._pending_sync_profile,
                "error": error,
            }

    def _refresh_sync_recovery_state(self) -> None:
        settings = self._load_settings()
        if settings.get("sync_recovery_required") is True:
            self._sync_recovery_required = True
            self._sync_recovery_error = str(
                settings.get("sync_recovery_error", "")
            )

    def sync_profile_status(
        self,
        status: dict[str, object] | None,
        transport: dict[str, object] | None,
    ) -> dict[str, object]:
        with self._lock:
            settings = self._load_settings()
            if settings.get("sync_recovery_required") is True:
                self._sync_recovery_required = True
                self._sync_recovery_error = str(
                    settings.get("sync_recovery_error", "")
                )
            target = None
            if transport is not None and not isinstance(transport.get("pending"), dict):
                meter = transport.get("meter")
                if isinstance(meter, str):
                    try:
                        target = eighths_per_bar(meter)
                    except ValueError:
                        target = None
            effective = None
            if status is not None:
                if self._sync_profile_matches(status, False, None):
                    effective = False
                elif target is not None and self._sync_profile_matches(
                    status,
                    True,
                    target,
                ):
                    effective = True
            last_result = self._last_sync_profile_result
            if last_result is None and self._sync_recovery_required:
                last_result = {
                    "status": "recovery_required",
                    "pending": False,
                    "confirmed": False,
                    "persisted": False,
                    "error": self._sync_recovery_error,
                }
            requested = (
                self._pending_sync_profile
                if self._pending_sync_profile is not None
                else (
                    bool(last_result["requested"])
                    if last_result is not None
                    and type(last_result.get("requested")) is bool
                    else bool(settings["loop_sync"])
                )
            )
            last_status = last_result.get("status") if last_result else None
            last_error = (
                last_result.get("error")
                if last_result and last_result.get("error")
                else None
            )
            return {
                "requested": requested,
                "effective": effective,
                "applied": effective,
                "persisted_profile": bool(settings["loop_sync"]),
                "confirmed": effective is not None,
                "pending": self._pending_sync_profile is not None,
                "recovery_required": self._sync_recovery_required,
                "recovery_error": self._sync_recovery_error or None,
                "transaction_status": last_status,
                "last_requested": (
                    last_result.get("requested") if last_result else None
                ),
                "persisted": (
                    last_result.get("persisted") if last_result else None
                ),
                "last_error": last_error,
                "last_result": last_result,
            }

    def _update_settings(
        self,
        mutator: Callable[[dict[str, object]], dict[str, object]],
    ) -> dict[str, object]:
        if self._update_settings_callback is not None:
            return self._update_settings_callback(mutator)
        settings = self._load_settings()
        updated = mutator(settings)
        self._save_settings(updated)
        return updated

    def _read_sync_state(self, client) -> tuple[dict[str, object], dict[int, bool]]:
        status = self._client_status(client)
        loops = status["loops"]
        indexes = [loop.get("index") for loop in loops]
        loop_count = status.get("loop_count", len(loops))
        if (
            loop_count != MAX_WEB_LOOPS
            or len(loops) != MAX_WEB_LOOPS
            or set(indexes) != set(range(MAX_WEB_LOOPS))
        ):
            raise RuntimeError(
                f"Loop Sync requires exactly {MAX_WEB_LOOPS} available tracks."
            )
        try:
            state = {
                int(loop["index"]): bool(loop["sync"])
                for loop in loops
            }
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError("SooperLooper returned an incomplete Sync state.") from exc
        return status, state

    @staticmethod
    def _sync_result(
        status: str,
        confirmed: bool,
        persisted: bool,
        state: dict[int, bool] | None,
        loop_sync_requested: bool,
        loop_sync_confirmed: bool | None = None,
        **extra: object,
    ) -> dict[str, object]:
        effective_state = (
            [bool(state[index]) for index in range(MAX_WEB_LOOPS)]
            if state is not None
            else None
        )
        loop_sync_effective = bool(
            loop_sync_requested
            and effective_state is not None
            and all(effective_state)
        )
        return {
            "status": status,
            "observed": state is not None,
            "confirmed": confirmed,
            "persisted": persisted,
            "loop_sync": loop_sync_effective,
            "loop_sync_effective": loop_sync_effective,
            "loop_sync_requested": loop_sync_requested,
            "loop_sync_confirmed": (
                confirmed
                if loop_sync_confirmed is None
                else loop_sync_confirmed
            ),
            "effective_sync_state": effective_state,
            **extra,
        }

    @staticmethod
    def _set_phrase_phase(
        transition: dict[str, object],
        phase: str,
        execution_status: str,
        timestamp: float,
    ) -> None:
        transition["phase"] = phase
        transition["state"] = phase
        transition["execution_status"] = execution_status
        transition["phase_started_at"] = timestamp

    def set_sync_source(self, value: float) -> dict[str, object]:
        if value != -1.0:
            raise ValueError("JACK Transport is the only supported sync source.")
        with self._lock:
            client = self._factory()
            client.set_global("sync_source", value)
            observed = False
            last_error = None
            for attempt in range(6):
                try:
                    status = client.status()
                    last_error = None
                    if abs(float(status["sync_source"]) - value) < 0.01:
                        observed = True
                        break
                except (OSError, RuntimeError, KeyError, TypeError, ValueError) as exc:
                    last_error = exc
                if attempt + 1 < 6:
                    time.sleep(0.05)
            if not observed:
                return {
                    "status": "recovery_required" if last_error else "sent",
                    "observed": False,
                    "persisted": False,
                    "confirmed": False,
                    "error": str(last_error) if last_error else None,
                }
            try:
                self._update_settings(
                    lambda current: {**current, "sync_source": value}
                )
                persisted = True
            except (OSError, ValueError, RuntimeError) as exc:
                return {
                    "status": "runtime_applied",
                    "observed": True,
                    "persisted": False,
                    "confirmed": False,
                    "error": str(exc),
                }
            return {
                "status": "runtime_applied",
                "observed": True,
                "persisted": persisted,
                "confirmed": True,
            }

    def set_cycle_policy(
        self,
        mode: str,
        custom_eighth_per_cycle: int | None = None,
    ) -> dict[str, object]:
        if mode not in {"measure", "custom"}:
            raise ValueError("Cycle mode must be measure or custom.")
        with self._lock:
            target = 0
            pending = False
            if mode == "measure":
                if self._transport_status is None:
                    raise RuntimeError("JACK transport status is unavailable.")
                transport = self._transport_status()
                pending_status = transport.get("pending")
                meter = (
                    pending_status.get("meter")
                    if isinstance(pending_status, dict)
                    else transport.get("meter")
                )
                if not isinstance(meter, str):
                    raise RuntimeError("JACK meter is unavailable.")
                target = eighths_per_bar(meter)
                pending = isinstance(pending_status, dict)
            else:
                if (
                    isinstance(custom_eighth_per_cycle, bool)
                    or not isinstance(custom_eighth_per_cycle, int)
                    or not 1 <= custom_eighth_per_cycle <= 2048
                ):
                    raise ValueError(
                        "Custom eighth_per_cycle must be an integer from 1 to 2048."
                    )
                target = custom_eighth_per_cycle

            persisted = True
            persistence_error = ""
            try:
                self._update_settings(
                    lambda current: {
                        **current,
                        "cycle_mode": mode,
                        "eighth_per_cycle": target,
                        "eighth_per_cycle_pending": pending,
                    }
                )
            except (OSError, ValueError, RuntimeError) as exc:
                persisted = False
                persistence_error = str(exc)
            if pending:
                return {
                    "status": "pending",
                    "observed": False,
                    "confirmed": False,
                    "persisted": persisted,
                    "cycle_mode": mode,
                    "eighth_per_cycle": target,
                    "pending": True,
                    "error": persistence_error or None,
                }

            client = self._factory()
            try:
                client.set_eighth_per_cycle(target)
            except (OSError, RuntimeError) as exc:
                return {
                    "status": "recovery_required",
                    "observed": False,
                    "confirmed": False,
                    "persisted": persisted,
                    "cycle_mode": mode,
                    "eighth_per_cycle": target,
                    "error": str(exc),
                }
            confirmed = False
            last_error = None
            for attempt in range(6):
                try:
                    status = client.status()
                    last_error = None
                    if int(status["eighth_per_cycle"]) == target:
                        confirmed = True
                        break
                except (
                    OSError,
                    RuntimeError,
                    KeyError,
                    TypeError,
                    ValueError,
                ) as exc:
                    last_error = exc
                if attempt + 1 < 6:
                    time.sleep(0.05)
            if not confirmed:
                return {
                    "status": "recovery_required" if last_error else "failed",
                    "observed": False,
                    "confirmed": False,
                    "persisted": persisted,
                    "cycle_mode": mode,
                    "eighth_per_cycle": target,
                    "error": str(last_error) if last_error else None,
                }
            return {
                "status": "runtime_applied",
                "observed": True,
                "confirmed": True,
                "persisted": persisted,
                "cycle_mode": mode,
                "eighth_per_cycle": target,
                "error": persistence_error or None,
            }

    def reconcile_cycle_policy(self) -> dict[str, object]:
        with self._lock, sooperlooper_mutation_lock():
            settings = self._load_settings()
            if settings["cycle_mode"] != "measure":
                result = {"status": "idle", "observed": True}
                self._last_cycle_policy_result = result
                return result
            if self._transport_status is None:
                result = {
                    "status": "recovery_required",
                    "observed": False,
                    "error": "JACK transport status is unavailable.",
                }
                self._last_cycle_policy_result = result
                return result
            transport = self._transport_status()
            if not isinstance(transport, dict):
                result = {
                    "status": "recovery_required",
                    "observed": False,
                    "error": "JACK transport returned an invalid status.",
                }
                self._last_cycle_policy_result = result
                return result
            if isinstance(transport.get("pending"), dict):
                result = {"status": "pending", "observed": False, "pending": True}
                self._last_cycle_policy_result = result
                return result
            meter = transport.get("meter")
            if not isinstance(meter, str):
                result = {
                    "status": "recovery_required",
                    "observed": False,
                    "error": "JACK meter is unavailable.",
                }
                self._last_cycle_policy_result = result
                return result
            target = eighths_per_bar(meter)
            if (
                int(settings["eighth_per_cycle"]) == target
                and not bool(settings.get("eighth_per_cycle_pending", False))
            ):
                result = {"status": "idle", "observed": True}
            else:
                result = self.set_cycle_policy("measure")
            self._last_cycle_policy_result = result
            return result

    def cycle_policy_status(self) -> dict[str, object]:
        with self._lock:
            return dict(self._last_cycle_policy_result)

    def set_sync_control(
        self,
        loop_index: int,
        control: str,
        value: object,
    ) -> dict[str, object]:
        if control not in {
            "sync",
            "playback_sync",
            "quantize",
            "round",
            "relative_sync",
            "mute_quantized",
            "overdub_quantized",
        }:
            raise ValueError("Unsupported SooperLooper control.")
        if control in {
            "sync",
            "playback_sync",
            "round",
            "relative_sync",
            "mute_quantized",
            "overdub_quantized",
        }:
            if type(value) is not bool:
                raise ValueError(f"{control} must be a boolean.")
            normalized_value: bool | int = value
        else:
            if type(value) is not int or value not in {0, 1, 2, 3}:
                raise ValueError("Quantize must be an integer from 0 to 3.")
            normalized_value = value
        with self._lock:
            client = self._factory()
            status = self._client_status(client)
            self._validate_loop(status, loop_index)
            settings = self._load_settings()
            if control == "sync" and bool(settings["loop_sync"]):
                preference = bool(normalized_value)
                persisted_preference = (
                    bool(settings["loops"][loop_index]["sync"]) == preference
                )
                if not persisted_preference:
                    try:
                        self._update_settings(
                            lambda current: self._set_individual_sync_preference(
                                current,
                                loop_index,
                                preference,
                            )
                        )
                        persisted_preference = True
                    except (OSError, ValueError, RuntimeError) as exc:
                        return {
                            "status": "failed",
                            "observed": True,
                            "confirmed": False,
                            "persisted": False,
                            "individual_sync_preference": bool(
                                settings["loops"][loop_index]["sync"]
                            ),
                            "effective_sync_state": [
                                bool(item["sync"])
                                for item in status["loops"]
                            ],
                            "error": str(exc),
                        }
                try:
                    _, effective_state = self._read_sync_state(client)
                except (SooperLooperError, OSError):
                    raise
                except RuntimeError as exc:
                    return {
                        "status": "recovery_required",
                        "observed": False,
                        "confirmed": False,
                        "persisted": persisted_preference,
                        "individual_sync_preference": preference,
                        "persisted_preference": persisted_preference,
                        "loop_sync_requested": True,
                        "effective_sync_state": None,
                        "error": str(exc),
                    }
                if all(effective_state.values()):
                    return self._sync_result(
                        "runtime_applied",
                        True,
                        persisted_preference,
                        effective_state,
                        True,
                        individual_sync_preference=preference,
                        persisted_preference=persisted_preference,
                    )
                result = self.set_loop_sync(True)
                result["individual_sync_preference"] = bool(normalized_value)
                result["persisted_preference"] = persisted_preference
                result["persisted"] = persisted_preference
                return result

            if control == "sync":
                client.set_sync(loop_index, bool(normalized_value))
            elif control == "playback_sync":
                client.set_playback_sync(loop_index, bool(normalized_value))
            elif control == "round":
                client.set_round(loop_index, bool(normalized_value))
            elif control == "relative_sync":
                client.set_relative_sync(loop_index, bool(normalized_value))
            elif control == "mute_quantized":
                client.set_mute_quantized(loop_index, bool(normalized_value))
            elif control == "overdub_quantized":
                client.set_overdub_quantized(loop_index, bool(normalized_value))
            else:
                client.set_quantize(loop_index, int(normalized_value))
            observed = False
            last_status = None
            last_error = None
            for attempt in range(6):
                try:
                    current_status = client.status()
                    last_error = None
                    last_status = current_status
                    current = next(
                        item for item in current_status["loops"] if item["index"] == loop_index
                    )
                    if control == "quantize":
                        observed = int(current["quantize"]) == normalized_value
                    else:
                        observed = bool(current[control]) == normalized_value
                except (
                    OSError,
                    RuntimeError,
                    KeyError,
                    StopIteration,
                    TypeError,
                    ValueError,
                ) as exc:
                    last_error = exc
                if observed:
                    break
                if attempt + 1 < 6:
                    time.sleep(0.05)
            if not observed:
                return {
                    "status": (
                        "recovery_required"
                        if last_status is None and last_error
                        else "sent"
                    ),
                    "observed": False,
                    "persisted": False,
                    "confirmed": False,
                    "effective_sync_state": (
                        [bool(item["sync"]) for item in last_status["loops"]]
                        if last_status is not None
                        else None
                    ),
                    "error": str(last_error) if last_error else None,
                }

            def update_control(current_settings: dict[str, object]) -> dict[str, object]:
                current_settings["loops"][loop_index][control] = normalized_value
                return current_settings

            try:
                self._update_settings(update_control)
                persisted = True
            except (OSError, ValueError, RuntimeError) as exc:
                return {
                    "status": "runtime_applied",
                    "observed": True,
                    "persisted": False,
                    "confirmed": False,
                    "error": str(exc),
                }
            return {
                "status": "runtime_applied",
                "observed": True,
                "persisted": persisted,
                "confirmed": True,
                "effective_sync_state": [
                    bool(item["sync"]) for item in last_status["loops"]
                ] if last_status is not None else None,
            }

    @staticmethod
    def _set_individual_sync_preference(
        settings: dict[str, object],
        loop_index: int,
        enabled: bool,
    ) -> dict[str, object]:
        settings["loops"][loop_index]["sync"] = enabled
        return settings

    def set_play_mode(self, mode: str) -> dict[str, object]:
        if mode not in {"single", "multi"}:
            raise ValueError("Play mode must be single or multi.")
        with self._lock:
            if self._pending_phrase is not None:
                raise RuntimeError("The mode cannot change during a pending phrase transition.")
            client = self._factory()
            status = self._client_status(client)
            if any(self._is_recording_or_pending(loop) for loop in status["loops"]):
                raise RuntimeError(
                    "The mode cannot be changed during recording or overdub."
                )
            keep = None
            single_result = None
            if mode == "single":
                playing = [
                    loop
                    for loop in status["loops"]
                    if self._is_confirmed_playing(loop)
                ]
                keep = self._selected_loop if self._selected_loop is not None and any(
                    loop["index"] == self._selected_loop for loop in playing
                ) else min(
                    (loop["index"] for loop in playing),
                    default=None,
                )
                single_result = self._enforce_single_playback(
                    client,
                    status,
                    keep if keep is not None else -1,
                )
                if not single_result["confirmed"]:
                    return {"play_mode": mode, **single_result}
            persisted = True
            persistence_error = ""
            try:
                self._update_settings(lambda current: {**current, "play_mode": mode})
            except (OSError, ValueError, RuntimeError) as exc:
                persisted = False
                persistence_error = str(exc)
            if mode == "single" and keep is not None:
                self._selected_loop = keep
            result = {
                "play_mode": mode,
                "confirmed": True,
                "status": "runtime_applied",
                "observed": True,
                "persisted": persisted,
                "error": persistence_error or None,
            }
            if single_result is not None:
                result.update(
                    {
                        "audible_tracks": single_result["audible_tracks"],
                        "observed_loops": single_result["observed_loops"],
                    }
                )
            return result

    def select(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            status = self._client_status(client)
            loop = self._validate_loop(status, loop_index)
            settings = self._load_settings()
            if settings["play_mode"] == "single":
                result = self._enforce_single_playback(client, status, loop_index)
                if not result["confirmed"]:
                    return {"selected": loop_index, **result}
            self._selected_loop = loop_index
            observed_loop = next(
                (
                    item for item in (
                        result["loops"]
                        if settings["play_mode"] == "single"
                        else status["loops"]
                    )
                    if int(item["index"]) == loop_index
                ),
                loop,
            )
            return {
                "selected": loop_index,
                "confirmed": True,
                "status": "runtime_applied",
                **self.loop_runtime_state(observed_loop),
                **(
                    {
                        "audible_tracks": result["audible_tracks"],
                        "observed_loops": result["observed_loops"],
                    }
                    if settings["play_mode"] == "single"
                    else {}
                ),
            }

    def perform_contextual_action(
        self,
        loop_index: int,
        button: str,
    ) -> dict[str, object]:
        if button not in {"primary", "secondary"}:
            raise ValueError("Button must be primary or secondary.")
        with self._lock:
            client = self._factory()
            status = self._client_status(client)
            loop = self._validate_loop(status, loop_index)
            action = self.contextual_buttons(
                loop,
                loop_index in self._undo_uncertain_loops,
            )[button]
            command = action["command"]
            if not action["enabled"] or not isinstance(command, str):
                raise RuntimeError("No action is available for this track state.")

            state_before = int(loop.get("state", -1))
            has_loop_before = bool(loop.get("has_loop", False))
            length_before = loop.get("loop_length")
            if command == "record":
                target_states = {1, 2} if state_before == 0 else {3, 4}
            elif command == "trigger":
                target_states = {4, 16}
            elif command == "overdub":
                target_states = {5} if state_before == 4 else {4}
            elif command == "mute_on":
                target_states = {10}
            elif command == "mute_off":
                target_states = {4}
            elif command == "pause":
                target_states = {4} if state_before == 14 else {14}
            else:
                target_states = set()

            command_error = None
            try:
                client.hit(loop_index, command)
            except (OSError, RuntimeError) as exc:
                command_error = str(exc)

            def observed_transition(after: dict[str, object]) -> bool:
                state_after = int(after.get("state", -1))
                waiting = bool(after.get("waiting", False))
                next_state = int(after.get("next_state", -1))
                if command == "undo":
                    return (
                        state_after != state_before
                        or bool(after.get("has_loop", False)) != has_loop_before
                        or after.get("loop_length") != length_before
                    )
                return state_after in target_states or (
                    waiting and next_state in target_states
                )

            confirmation = self._wait_for_loop(
                client,
                loop_index,
                observed_transition,
            )
            after = confirmation.get("loop")
            if confirmation["observed"] and isinstance(after, dict):
                pending = self._is_pending(after) or int(after.get("state", -1)) in {
                    16,
                    15,
                    17,
                    18,
                    19,
                }
                return {
                    "status": "pending" if pending else "runtime_applied",
                    "observed": True,
                    "confirmed": not pending,
                    "pending": pending,
                    "button": button,
                    "command": command,
                    "command_error": command_error,
                    "loop": after,
                }

            message = (
                "Undo was sent but its result cannot be confirmed from OSC state; "
                "do not repeat it until the track is inspected."
                if command == "undo"
                else "SooperLooper did not confirm the requested state transition."
            )
            if command == "undo":
                self._undo_uncertain_loops.add(loop_index)
            return {
                "status": "recovery_required",
                "observed": confirmation.get("loop") is not None,
                "confirmed": False,
                "pending": False,
                "button": button,
                "command": command,
                "command_error": command_error,
                "error": confirmation.get("error") or message,
                "loop": confirmation.get("loop"),
            }

    def play(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            settings = self._load_settings()
            status = self._client_status(client)
            loop = self._validate_loop(status, loop_index)
            if loop_index in self._pending_recording_plays:
                return self._pending_recording_play_result(
                    loop_index,
                    self._pending_recording_plays[loop_index],
                )
            state = int(loop.get("state", -1))
            waiting = bool(loop.get("waiting", False))
            next_state = int(loop.get("next_state", -1))
            if state == 1:
                timeout, error = self._seconds_until_next_bar()
                if timeout is None:
                    return {
                        "playing": loop_index,
                        "confirmed": False,
                        "observed": True,
                        "status": "recovery_required",
                        "pending": False,
                        "error": error,
                    }
                transition = {
                    "phase": "waiting_for_recording",
                    "deadline": self._clock() + timeout,
                    "play_mode": str(settings["play_mode"]),
                    "command_error": None,
                }
                self._pending_recording_plays[loop_index] = transition
                return self._pending_recording_play_result(loop_index, transition)
            if state == 2 and not waiting:
                timeout, error = self._seconds_until_next_bar()
                if timeout is None:
                    return {
                        "playing": loop_index,
                        "confirmed": False,
                        "observed": True,
                        "status": "recovery_required",
                        "pending": False,
                        "error": error,
                    }
                transition = {
                    "phase": "waiting_for_stop",
                    "deadline": self._clock() + timeout,
                    "play_mode": str(settings["play_mode"]),
                    "command_error": None,
                }
                self._pending_recording_plays[loop_index] = transition
                try:
                    client.hit(loop_index, "record")
                except (OSError, RuntimeError) as exc:
                    transition["command_error"] = str(exc)
                try:
                    fresh_status = self._client_status(client)
                    fresh_loop = self._validate_loop(fresh_status, loop_index)
                except (OSError, RuntimeError, ValueError) as exc:
                    return self._finish_recording_play(
                        client,
                        loop_index,
                        "recovery_required",
                        f"Could not confirm the record hit: {exc}",
                    )
                return self._advance_recording_play(client, loop_index, fresh_loop)
            if state == 3 and waiting and next_state == 4:
                timeout, error = self._seconds_until_next_bar()
                if timeout is None:
                    return {
                        "playing": loop_index,
                        "confirmed": False,
                        "observed": True,
                        "status": "recovery_required",
                        "pending": False,
                        "error": error,
                    }
                transition = {
                    "phase": "waiting_for_playing",
                    "deadline": self._clock() + timeout,
                    "play_mode": str(settings["play_mode"]),
                    "command_error": None,
                }
                self._pending_recording_plays[loop_index] = transition
                return self._pending_recording_play_result(loop_index, transition)
            if self._is_recording_or_pending(loop):
                raise RuntimeError("The target loop already has a pending or active operation.")
            if self._has_pending_operation(loop):
                pending = (
                    bool(loop.get("waiting", False))
                    and int(loop.get("next_state", -1)) in PLAYING_STATES
                )
                if pending:
                    return {
                        "playing": loop_index,
                        "confirmed": False,
                        "observed": True,
                        "status": "pending",
                        "pending": True,
                        "error": "The play operation is waiting for a sync boundary.",
                    }
                raise RuntimeError("The target loop already has a pending operation.")
            if settings["play_mode"] == "single":
                result = self._enforce_single_playback(client, status, loop_index)
                if not result["confirmed"]:
                    return {"playing": loop_index, **result}
            command_error = None
            state = int(loop.get("state", -1))
            command = (
                "trigger"
                if state in {0, 9, 20}
                else "mute_off"
                if state in MUTED_STATES
                else "pause"
                if state == 14
                else None
            )
            if command is not None:
                try:
                    client.hit(loop_index, command)
                except (OSError, RuntimeError) as exc:
                    command_error = str(exc)
            confirmation = self._confirm_loop_playback(
                client, loop_index, CONFIRMED_PLAYING_STATES
            )
            if confirmation["observed"]:
                self._selected_loop = loop_index
                result = {
                    "playing": loop_index,
                    "confirmed": True,
                    "observed": True,
                    "status": "runtime_applied",
                }
                return self._with_single_verification(
                    client,
                    str(settings["play_mode"]),
                    loop_index,
                    result,
                )
            pending = confirmation["loop"]
            is_pending = (
                command_error is None
                and pending is not None
                and bool(pending.get("waiting", False))
                and int(pending.get("next_state", -1)) in PLAYING_STATES
            )
            result = {
                "playing": loop_index,
                "confirmed": False,
                "observed": pending is not None,
                "status": (
                    "recovery_required"
                    if confirmation["status"] == "unavailable" or command_error
                    else "pending" if is_pending else "failed"
                ),
                "pending": is_pending,
                "error": confirmation.get("error") or (
                    f"OSC play command failed: {command_error}"
                    if command_error
                    else None
                ),
            }
            return self._with_single_verification(
                client,
                str(settings["play_mode"]),
                loop_index,
                result,
            )

    def record(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            settings = self._load_settings()
            status = self._client_status(client)
            loop = self._validate_loop(status, loop_index)
            if self._has_pending_operation(loop):
                pending = (
                    bool(loop.get("waiting", False))
                    and int(loop.get("next_state", -1)) == 2
                ) or int(loop.get("state", -1)) in {1, 3}
                if pending:
                    return {
                        "recording": loop_index,
                        "confirmed": False,
                        "observed": True,
                        "status": "pending",
                        "pending": True,
                        "error": "The record operation is waiting for a sync boundary.",
                    }
            if self._is_recording_or_pending(loop):
                raise RuntimeError("The target loop already has a pending or active operation.")
            if settings["play_mode"] == "single":
                result = self._enforce_single_playback(client, status, loop_index)
                if not result["confirmed"]:
                    return {"recording": loop_index, **result}
            command_error = None
            try:
                client.hit(loop_index, "record")
            except (OSError, RuntimeError) as exc:
                command_error = str(exc)
            confirmation = self._confirm_loop_playback(
                client, loop_index, frozenset({2})
            )
            if confirmation["observed"]:
                self._selected_loop = loop_index
                result = {
                    "recording": loop_index,
                    "confirmed": True,
                    "observed": True,
                    "status": "runtime_applied",
                    "error": command_error,
                }
                return self._with_single_verification(
                    client,
                    str(settings["play_mode"]),
                    loop_index,
                    result,
                )
            pending = confirmation["loop"]
            is_pending = (
                pending is not None
                and bool(pending.get("waiting", False))
                and int(pending.get("next_state", -1)) == 2
            )
            result = {
                "recording": loop_index,
                "confirmed": False,
                "observed": pending is not None,
                "status": (
                    "recovery_required"
                    if confirmation["status"] == "unavailable" or command_error
                    else "pending" if is_pending else "failed"
                ),
                "pending": is_pending,
                "error": confirmation.get("error") or command_error,
            }
            return self._with_single_verification(
                client,
                str(settings["play_mode"]),
                loop_index,
                result,
            )

    def overdub(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            settings = self._load_settings()
            status = self._client_status(client)
            loop = self._validate_loop(status, loop_index)
            if self._has_pending_operation(loop):
                pending = (
                    bool(loop.get("waiting", False))
                    and int(loop.get("next_state", -1)) == 5
                )
                if pending:
                    return {
                        "overdubbing": loop_index,
                        "confirmed": False,
                        "observed": True,
                        "status": "pending",
                        "pending": True,
                        "error": "The overdub operation is waiting for a sync boundary.",
                    }
            if self._is_recording_or_pending(loop):
                raise RuntimeError("The target loop already has a pending or active operation.")
            if not bool(loop.get("has_loop", False)):
                raise ValueError("Cannot overdub a loop without recorded audio.")
            if settings["play_mode"] == "single":
                result = self._enforce_single_playback(client, status, loop_index)
                if not result["confirmed"]:
                    return {"overdubbing": loop_index, **result}
            command_error = None
            try:
                client.hit(loop_index, "overdub")
            except (OSError, RuntimeError) as exc:
                command_error = str(exc)
            confirmation = self._confirm_loop_playback(
                client, loop_index, frozenset({5})
            )
            if confirmation["observed"]:
                self._selected_loop = loop_index
                result = {
                    "overdubbing": loop_index,
                    "confirmed": True,
                    "observed": True,
                    "status": "runtime_applied",
                    "error": command_error,
                }
                return self._with_single_verification(
                    client,
                    str(settings["play_mode"]),
                    loop_index,
                    result,
                )
            pending = confirmation["loop"]
            is_pending = (
                pending is not None
                and bool(pending.get("waiting", False))
                and int(pending.get("next_state", -1)) == 5
            )
            result = {
                "overdubbing": loop_index,
                "confirmed": False,
                "observed": pending is not None,
                "status": (
                    "recovery_required"
                    if confirmation["status"] == "unavailable" or command_error
                    else "pending" if is_pending else "failed"
                ),
                "pending": is_pending,
                "error": confirmation.get("error") or command_error,
            }
            return self._with_single_verification(
                client,
                str(settings["play_mode"]),
                loop_index,
                result,
            )

    def stop(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            status = self._client_status(client)
            self._validate_loop(status, loop_index)
            play_mode = str(self._load_settings()["play_mode"])
            if play_mode == "single":
                focus = self._single_invariant_target(status, loop_index)
                result = self._enforce_single_playback(client, status, focus)
                if not result["confirmed"]:
                    return {"stopped": loop_index, **result}
            command_error = None
            try:
                client.hit(loop_index, "pause")
            except (OSError, RuntimeError) as exc:
                command_error = str(exc)
            confirmation = self._confirm_loop_playback(
                client, loop_index, frozenset({14})
            )
            result = {
                "stopped": loop_index,
                "confirmed": confirmation["observed"],
                "observed": confirmation["loop"] is not None,
                "status": (
                    "runtime_applied"
                    if confirmation["observed"]
                    else "recovery_required"
                    if confirmation["status"] == "unavailable" or command_error
                    else "failed"
                ),
                "error": confirmation.get("error") or command_error,
            }
            return self._with_single_verification(
                client, play_mode, loop_index, result
            )

    def mute(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            status = self._client_status(client)
            self._validate_loop(status, loop_index)
            play_mode = str(self._load_settings()["play_mode"])
            if play_mode == "single":
                focus = self._single_invariant_target(status, loop_index)
                result = self._enforce_single_playback(client, status, focus)
                if not result["confirmed"]:
                    return {"muted": loop_index, **result}
            command_error = None
            try:
                client.hit(loop_index, "mute_on")
            except (OSError, RuntimeError) as exc:
                command_error = str(exc)
            confirmation = self._wait_for_loop(
                client,
                loop_index,
                self._is_muted,
            )
            loop_state = confirmation["loop"]
            pending_mute = (
                loop_state is not None
                and bool(loop_state.get("waiting", False))
                and int(loop_state.get("next_state", -1)) in MUTED_STATES
            )
            result = {
                "muted": loop_index,
                "confirmed": confirmation["observed"],
                "observed": confirmation["loop"] is not None,
                "status": (
                    "runtime_applied"
                    if confirmation["observed"]
                    else "pending"
                    if pending_mute and not command_error
                    else "recovery_required"
                    if confirmation["status"] == "unavailable" or command_error
                    else "failed"
                ),
                "pending": pending_mute,
                "error": confirmation.get("error") or command_error,
            }
            return self._with_single_verification(
                client, play_mode, loop_index, result
            )



    def request_phrase_change(self, source_loop: int, target_loop: int) -> dict[str, object]:
        with self._lock:
            if self._pending_phrase is not None:
                if (
                    int(self._pending_phrase["source"]) == source_loop
                    and int(self._pending_phrase["target"]) == target_loop
                ):
                    return {
                        "status": "pending",
                        "observed": False,
                        "pending": True,
                        "phase": self._pending_phrase["phase"],
                    }
                raise RuntimeError("Une transition de phrase est déjà en attente.")
            if source_loop == target_loop:
                raise ValueError("Source and target loops must be different.")
            try:
                status = self._client_status(self._factory())
            except (OSError, RuntimeError) as exc:
                raise SooperLooperError("SooperLooper is unavailable.") from exc
            source = next(
                (loop for loop in status["loops"] if loop["index"] == source_loop),
                None,
            )
            target = next(
                (loop for loop in status["loops"] if loop["index"] == target_loop),
                None,
            )
            if source is None:
                raise ValueError("Source loop is unavailable.")
            if not self._is_confirmed_playing(source):
                raise ValueError("Source loop is not currently playing.")
            if target is None:
                raise ValueError("Target loop is unavailable.")
            if self._is_pending(target):
                raise ValueError("Target loop already has a pending operation.")
            if not bool(target["has_loop"]):
                raise ValueError("Target loop has no recorded loop.")
            cycle_len = float(source.get("cycle_len", 0.0))
            position = float(source.get("loop_position", 0.0))
            if cycle_len <= 0.0:
                raise ValueError("Source loop has no valid cycle length.")
            now = self._clock()
            remaining = cycle_len - (position % cycle_len)
            if remaining <= 0.001:
                remaining = cycle_len
            grace = self._boundary_grace(cycle_len)
            self._pending_phrase = {
                "source": source_loop,
                "target": target_loop,
                "sync_source": float(status.get("sync_source", -1.0)),
                "created_at": now,
                "timeout_at": now + remaining + grace,
                "state": "waiting_boundary",
                "execution_status": "waiting",
                "cancelled": False,
                "phase": "waiting_boundary",
                "last_position": position,
                "last_sample_at": now,
                "cycle_len": cycle_len,
                "outage_started": None,
                "transport_paused_at": None,
            }
            self._last_phrase_result = {"status": "pending", "observed": False}
            return {"status": "pending", "observed": False, "pending": True}

    def cancel_phrase_change(self) -> dict[str, object]:
        with self._lock:
            if self._pending_phrase is None:
                return {"status": "cancelled", "observed": True, "pending": False}
            if self._pending_phrase["phase"] != "waiting_boundary":
                return {
                    "status": "recovery_required",
                    "observed": False,
                    "pending": True,
                    "reason": "transition_already_started",
                }
            self._pending_phrase = None
            self._last_phrase_result = {"status": "cancelled", "observed": True}
            return {"status": "cancelled", "observed": True, "pending": False}

    def pending_phrase(self) -> dict[str, object] | None:
        with self._lock:
            if self._pending_phrase is None:
                return None
            return dict(self._pending_phrase)

    def selected_loop(self) -> int | None:
        with self._lock:
            return self._selected_loop

    def last_phrase_result(self) -> dict[str, object] | None:
        with self._lock:
            return dict(self._last_phrase_result) if self._last_phrase_result is not None else None

    def reconcile_pending_phrase(self) -> dict[str, object]:
        with self._lock:
            transition = self._pending_phrase
            if transition is None:
                return {"status": "idle", "observed": True}
            now = self._clock()
            try:
                client = self._factory()
                status = self._client_status(client)
            except (OSError, RuntimeError):
                if transition["outage_started"] is None:
                    transition["outage_started"] = now
                return {"status": "pending", "observed": False, "reason": "unavailable"}
            loops = status["loops"]
            source = int(transition["source"])
            target = int(transition["target"])
            source_loop = next((loop for loop in loops if loop["index"] == source), None)
            target_loop = next((loop for loop in loops if loop["index"] == target), None)
            if source_loop is None:
                if transition["phase"] == "waiting_boundary":
                    return self._finish_phrase_failure("source_unavailable")
                transition["state"] = "recovery_required"
                return {
                    "status": "recovery_required",
                    "observed": False,
                    "reason": "source_unavailable_after_transition",
                }
            if target_loop is None:
                if transition["phase"] == "waiting_boundary":
                    return self._finish_phrase_failure("target_unavailable")
                target_loop = {
                    "index": target,
                    "state": 0,
                    "next_state": -1,
                    "waiting": False,
                    "has_loop": False,
                }
            cycle_len = float(source_loop.get("cycle_len", 0.0))
            position = float(source_loop.get("loop_position", 0.0))
            previous = float(transition["last_position"])
            old_cycle_len = float(transition["cycle_len"])
            if transition["phase"] == "waiting_boundary" and cycle_len <= 0.0:
                return self._finish_phrase_failure("invalid_cycle_length")
            outage_started = transition.get("outage_started")
            if outage_started is not None:
                if cycle_len > 0.0:
                    remaining = cycle_len - (position % cycle_len)
                    if remaining <= 0.001:
                        remaining = cycle_len
                    grace = self._boundary_grace(cycle_len)
                    transition["cycle_len"] = cycle_len
                    transition["last_position"] = position
                    transition["last_sample_at"] = now
                    transition["timeout_at"] = now + remaining + grace
                transition["outage_started"] = None
                return {
                    "status": "pending",
                    "observed": False,
                    "reason": "recovered_after_outage",
                }
            if (
                transition["phase"] == "waiting_boundary"
                and abs(cycle_len - old_cycle_len) > max(0.02, old_cycle_len * 0.02)
            ):
                remaining = cycle_len - (position % cycle_len)
                if remaining <= 0.001:
                    remaining = cycle_len
                grace = self._boundary_grace(cycle_len)
                transition["cycle_len"] = cycle_len
                transition["last_position"] = position
                transition["last_sample_at"] = now
                transition["timeout_at"] = now + remaining + grace
                return {"status": "pending", "observed": False, "reason": "cycle_changed"}

            if transition["phase"] == "waiting_boundary":
                if (
                    float(transition["sync_source"]) == -1.0
                    and self._transport_status is not None
                ):
                    try:
                        transport = self._transport_status()
                        running = transport.get("running")
                        if not isinstance(running, bool):
                            raise RuntimeError("JACK transport status is invalid.")
                    except (OSError, RuntimeError, KeyError, TypeError):
                        if transition["transport_paused_at"] is None:
                            transition["transport_paused_at"] = now
                        transition["last_position"] = position
                        transition["last_sample_at"] = now
                        return {
                            "status": "pending",
                            "observed": False,
                            "reason": "transport_unavailable",
                        }
                    if not running:
                        if transition["transport_paused_at"] is None:
                            transition["transport_paused_at"] = now
                        transition["last_position"] = position
                        transition["last_sample_at"] = now
                        return {
                            "status": "pending",
                            "observed": False,
                            "reason": "transport_stopped",
                        }
                    if transition["transport_paused_at"] is not None:
                        remaining = cycle_len - (position % cycle_len)
                        if remaining <= 0.001:
                            remaining = cycle_len
                        grace = self._boundary_grace(cycle_len)
                        transition["last_position"] = position
                        transition["last_sample_at"] = now
                        transition["timeout_at"] = now + remaining + grace
                        transition["transport_paused_at"] = None
                        return {
                            "status": "pending",
                            "observed": False,
                            "reason": "transport_resumed",
                        }
                if not self._will_remain_playing(source_loop):
                    self._pending_phrase = None
                    self._last_phrase_result = {
                        "status": "cancelled",
                        "observed": True,
                        "reason": "source_stopped",
                    }
                    return dict(self._last_phrase_result)
                remaining = cycle_len - (previous % cycle_len)
                if remaining <= 0.001:
                    remaining = cycle_len
                wrap_threshold = max(0.005, min(0.05, cycle_len * 0.02))
                elapsed = max(0.0, now - float(transition["last_sample_at"]))
                position_wrapped = position < previous - wrap_threshold
                elapsed_boundary = elapsed >= remaining
                wrapped = (
                    position_wrapped
                    and previous >= cycle_len * 0.8
                    and elapsed >= max(0.0, remaining - wrap_threshold)
                )
                expected_position = (
                    previous + (elapsed % cycle_len)
                ) % cycle_len
                normalized_position = position % cycle_len
                phase_error = abs(normalized_position - expected_position)
                phase_error = min(phase_error, cycle_len - phase_error)
                discontinuity_tolerance = max(0.15, cycle_len * 0.02)
                position_changed = abs(normalized_position - (previous % cycle_len)) > wrap_threshold
                if position_changed and phase_error > discontinuity_tolerance:
                    remaining = cycle_len - (position % cycle_len)
                    if remaining <= 0.001:
                        remaining = cycle_len
                    grace = self._boundary_grace(cycle_len)
                    transition["last_position"] = position
                    transition["last_sample_at"] = now
                    transition["timeout_at"] = now + remaining + grace
                    return {
                        "status": "pending",
                        "observed": False,
                        "reason": "position_discontinuity",
                    }
                boundary_reached = wrapped or elapsed_boundary
                transition["last_position"] = position
                transition["last_sample_at"] = now
                if not boundary_reached and now > float(transition["timeout_at"]):
                    return self._finish_phrase_failure("boundary_timeout")
                if not boundary_reached:
                    return {"status": "pending", "observed": False, "reason": "waiting_boundary"}
                self._set_phrase_phase(
                    transition,
                    "source_mute_sent",
                    "source_mute_sent",
                    now,
                )
                transition["command_sent_at"] = now
                try:
                    client.hit(source, "mute_on")
                except (OSError, RuntimeError):
                    transition["execution_status"] = "source_mute_uncertain"
                    transition["state"] = "recovery_required"
                    self._last_phrase_result = {
                        "status": "recovery_required",
                        "observed": True,
                        "confirmed": False,
                        "reason": "source_mute_outcome_uncertain",
                    }
                    return {
                        **self._last_phrase_result,
                        "pending": True,
                        "phase": transition["phase"],
                        "observed_loops": loops,
                        "audible_tracks": [
                            int(loop["index"])
                            for loop in loops
                            if self._is_audible(loop)
                        ],
                    }
                return {"status": "pending", "observed": False, "reason": "source_mute_sent"}

            phase = transition["phase"]
            source_muted = self._is_muted(source_loop)
            target_playing = self._is_audible(target_loop)
            target_confirmed = self._is_confirmed_playing(target_loop)
            if phase == "source_mute_sent":
                if source_muted:
                    self._set_phrase_phase(
                        transition,
                        "source_mute_confirmed",
                        "source_mute_confirmed",
                        now,
                    )
                    phase = "source_mute_confirmed"
                elif target_playing:
                    if not transition.get("source_recovery_sent"):
                        transition["source_recovery_sent"] = True
                        transition["command_sent_at"] = now
                        transition["state"] = "recovery_required"
                        transition["execution_status"] = "source_mute_recovery_sent"
                        try:
                            client.hit(source, "mute_on")
                        except (OSError, RuntimeError):
                            transition["execution_status"] = "source_mute_recovery_uncertain"
                        return {
                            "status": "recovery_required",
                            "observed": False,
                            "reason": "source_mute_recovery",
                        }
                    return {
                        "status": "recovery_required",
                        "observed": False,
                        "reason": "source_and_target_may_be_audible",
                    }
                elif now - float(transition["command_sent_at"]) > self._confirmation_timeout(
                    source_loop,
                    {0, 10, 20},
                ):
                    if bool(source_loop.get("waiting", False)):
                        transition["state"] = "recovery_required"
                        transition["execution_status"] = "source_mute_wait_expired"
                        return {
                            "status": "recovery_required",
                            "observed": True,
                            "reason": "source_mute_wait_expired",
                            "pending": True,
                            "phase": transition["phase"],
                            "observed_loops": loops,
                        }
                    if any(
                        loop["index"] not in {source, target} and self._is_audible(loop)
                        for loop in loops
                    ):
                        transition["state"] = "recovery_required"
                        transition["execution_status"] = (
                            "source_mute_not_confirmed_with_other_playback"
                        )
                        return {
                            "status": "recovery_required",
                            "observed": True,
                            "reason": "source_mute_not_confirmed_with_other_playback",
                            "pending": True,
                            "phase": transition["phase"],
                            "observed_loops": loops,
                        }
                    transition["state"] = "recovery_required"
                    transition["execution_status"] = "source_mute_not_observed"
                    self._last_phrase_result = {
                        "status": "recovery_required",
                        "observed": True,
                        "confirmed": False,
                        "reason": "source_mute_not_observed",
                    }
                    return {
                        **self._last_phrase_result,
                        "pending": True,
                        "phase": transition["phase"],
                        "observed_loops": loops,
                        "audible_tracks": [
                            int(loop["index"])
                            for loop in loops
                            if self._is_audible(loop)
                        ],
                    }
                else:
                    return {
                        "status": (
                            "recovery_required"
                            if transition["execution_status"] == "source_mute_uncertain"
                            else "pending"
                        ),
                        "observed": False,
                        "reason": "awaiting_source_mute_confirmation",
                    }

            if phase == "source_mute_confirmed":
                other_audible = [
                    loop for loop in loops
                    if loop["index"] not in {source, target} and self._is_audible(loop)
                ]
                sent_mutes = set(transition.get("other_mute_sent", []))
                unconfirmed_others = []
                for loop in other_audible:
                    index = int(loop["index"])
                    if index not in sent_mutes:
                        sent_mutes.add(index)
                        transition["other_mute_sent"] = sorted(sent_mutes)
                        transition["other_mute_sent_at"] = now
                        try:
                            client.hit(index, "mute_on")
                        except (OSError, RuntimeError):
                            transition["state"] = "recovery_required"
                            transition["execution_status"] = "other_mute_uncertain"
                    unconfirmed_others.append(index)
                if unconfirmed_others:
                    waiting_others = [
                        loop for loop in other_audible
                        if bool(loop.get("waiting", False))
                        and int(loop.get("next_state", -1)) in {0, 10, 20}
                    ]
                    wait_timeout = max(
                        [1.0]
                        + [
                            self._confirmation_timeout(loop, {0, 10, 20})
                            for loop in waiting_others
                        ]
                    )
                    if now - float(transition.get("other_mute_sent_at", now)) > wait_timeout:
                        transition["state"] = "recovery_required"
                        return {
                            "status": "recovery_required",
                            "observed": False,
                            "reason": "other_tracks_not_confirmed_muted",
                            "tracks": unconfirmed_others,
                        }
                    return {
                        "status": (
                            "recovery_required"
                            if transition["state"] == "recovery_required"
                            else "pending"
                        ),
                        "observed": False,
                        "reason": "muting_other_tracks_before_target",
                    }
                if target_confirmed:
                    self._set_phrase_phase(
                        transition,
                        "target_play_confirmed",
                        "target_play_confirmed",
                        now,
                    )
                    phase = "target_play_confirmed"
                elif target_playing:
                    return {
                        "status": "pending",
                        "observed": False,
                        "reason": "target_play_pending",
                    }
                else:
                    self._set_phrase_phase(
                        transition,
                        "target_unmute_sent",
                        "target_unmute_sent",
                        now,
                    )
                    transition["command_sent_at"] = now
                    try:
                        client.hit(target, "mute_off")
                    except (OSError, RuntimeError):
                        transition["execution_status"] = "target_unmute_uncertain"
                        transition["state"] = "recovery_required"
                        return {
                            "status": "recovery_required",
                            "observed": False,
                            "reason": "target_unmute_outcome_uncertain",
                        }
                    return {
                        "status": "pending",
                        "observed": False,
                        "reason": "target_unmute_sent",
                    }

            if phase == "target_unmute_sent":
                if target_confirmed and source_muted:
                    self._set_phrase_phase(
                        transition,
                        "target_play_confirmed",
                        "target_play_confirmed",
                        now,
                    )
                    phase = "target_play_confirmed"
                elif not source_muted:
                    if not transition.get("source_recovery_sent"):
                        transition["source_recovery_sent"] = True
                        transition["command_sent_at"] = now
                        transition["state"] = "recovery_required"
                        transition["execution_status"] = "source_mute_recovery_sent"
                        try:
                            client.hit(source, "mute_on")
                        except (OSError, RuntimeError):
                            transition["execution_status"] = "source_mute_recovery_uncertain"
                        return {
                            "status": "recovery_required",
                            "observed": False,
                            "reason": "source_mute_recovery",
                        }
                    return {
                        "status": "recovery_required",
                        "observed": False,
                        "reason": "source_and_target_may_be_audible",
                    }
                elif target_playing:
                    transition["state"] = "pending"
                    target_waiting_timeout = self._confirmation_timeout(
                        target_loop,
                        PLAYING_STATES,
                    )
                    if now - float(transition["command_sent_at"]) > target_waiting_timeout:
                        transition["state"] = "recovery_required"
                        return {
                            "status": "recovery_required",
                            "observed": False,
                            "reason": "target_play_transition_wait_expired",
                        }
                    return {
                        "status": "pending",
                        "observed": False,
                        "reason": "target_play_pending",
                    }
                elif now - float(transition["command_sent_at"]) > 1.0:
                    if source_muted:
                        self._set_phrase_phase(
                            transition,
                            "source_restore_sent",
                            "source_restore_sent",
                            now,
                        )
                        transition["command_sent_at"] = now
                        try:
                            client.hit(source, "mute_off")
                        except (OSError, RuntimeError):
                            transition["execution_status"] = "source_restore_uncertain"
                            transition["state"] = "recovery_required"
                            return {
                                "status": "recovery_required",
                                "observed": False,
                                "reason": "source_restore_outcome_uncertain",
                            }
                        return {
                            "status": "recovery_required",
                            "observed": False,
                            "reason": "restoring_source_after_target_failure",
                        }
                    return self._finish_phrase_failure("target_play_not_observed")
                else:
                    return {
                        "status": (
                            "recovery_required"
                            if transition["execution_status"] == "target_unmute_uncertain"
                            else "pending"
                        ),
                        "observed": False,
                        "reason": "awaiting_target_play_confirmation",
                    }

            if phase == "source_restore_sent":
                if target_confirmed and source_muted:
                    return self._finish_phrase_success()
                if target_confirmed and not source_muted:
                    if not transition.get("source_recovery_sent"):
                        transition["source_recovery_sent"] = True
                        transition["command_sent_at"] = now
                        transition["state"] = "recovery_required"
                        transition["execution_status"] = "source_mute_recovery_sent"
                        try:
                            client.hit(source, "mute_on")
                        except (OSError, RuntimeError):
                            transition["execution_status"] = "source_mute_recovery_uncertain"
                    return {
                        "status": "recovery_required",
                        "observed": False,
                        "reason": "source_and_target_may_be_audible",
                    }
                if self._is_confirmed_playing(source_loop) and not target_playing:
                    return self._finish_phrase_failure(
                        "target_play_not_observed_source_restored",
                        state="partial_failure",
                    )
                if now - float(transition["command_sent_at"]) > 1.0:
                    transition["state"] = "recovery_required"
                    return {
                        "status": "recovery_required",
                        "observed": False,
                        "reason": "source_restore_not_confirmed",
                    }
                return {
                    "status": "recovery_required",
                    "observed": False,
                    "reason": "confirming_source_restore",
                }

            if phase == "target_play_confirmed":
                if not source_muted:
                    if not transition.get("source_recovery_sent"):
                        transition["source_recovery_sent"] = True
                        transition["command_sent_at"] = now
                        transition["state"] = "recovery_required"
                        transition["execution_status"] = "source_mute_recovery_sent"
                        try:
                            client.hit(source, "mute_on")
                        except (OSError, RuntimeError):
                            transition["execution_status"] = "source_mute_recovery_uncertain"
                        return {
                            "status": "recovery_required",
                            "observed": False,
                            "reason": "source_mute_recovery",
                        }
                    return {
                        "status": "recovery_required",
                        "observed": False,
                        "reason": "source_and_target_may_be_audible",
                    }
                other_audible = [
                    loop for loop in loops
                    if loop["index"] not in {source, target} and self._is_audible(loop)
                ]
                if other_audible:
                    transition["phase"] = "source_mute_confirmed"
                    transition["state"] = "recovery_required"
                    transition["execution_status"] = "muting_other_tracks"
                    return {
                        "status": "recovery_required",
                        "observed": False,
                        "reason": "other_tracks_may_be_audible",
                    }
                if target_confirmed:
                    return self._finish_phrase_success()

            return {"status": "pending", "observed": False, "reason": transition["phase"]}

    @staticmethod
    def _is_confirmed_playing(loop: dict[str, object]) -> bool:
        state = int(loop.get("state", -1))
        next_state = int(loop.get("next_state", -1))
        waiting = bool(loop.get("waiting", False))
        return state in PLAYING_STATES and (
            not waiting or next_state in PLAYING_STATES
        )

    @staticmethod
    def _confirmation_timeout(
        loop: dict[str, object],
        expected_next_states: frozenset[int] | set[int],
    ) -> float:
        if (
            bool(loop.get("waiting", False))
            and int(loop.get("next_state", -1)) in expected_next_states
        ):
            return max(1.0, float(loop.get("cycle_len", 0.0)) + 1.0)
        return 1.0

    @staticmethod
    def _will_remain_playing(loop: dict[str, object]) -> bool:
        if bool(loop.get("waiting", False)):
            return int(loop.get("next_state", -1)) in RUNNING_STATES
        return int(loop.get("state", -1)) in RUNNING_STATES

    @staticmethod
    def _boundary_grace(cycle_len: float) -> float:
        return cycle_len * 0.1

    def _finish_phrase_success(self) -> dict[str, object]:
        self._pending_phrase = None
        self._last_phrase_result = {
            "status": "runtime_applied",
            "observed": True,
            "confirmed": True,
        }
        return dict(self._last_phrase_result)

    def _finish_phrase_failure(
        self,
        reason: str,
        state: str = "failed",
    ) -> dict[str, object]:
        self._pending_phrase = None
        self._last_phrase_result = {
            "status": state,
            "observed": False,
            "confirmed": False,
            "reason": reason,
        }
        return dict(self._last_phrase_result)
