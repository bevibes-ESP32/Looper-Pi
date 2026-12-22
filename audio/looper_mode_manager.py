#!/usr/bin/env python3
"""Central serialized playback mode management for SooperLooper loops."""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Callable

from sooperlooper_control import MAX_WEB_LOOPS, SooperLooperError


PLAYING_STATES = frozenset({4, 5, 6, 7, 8, 12})
RECORDING_STATES = frozenset({1, 2, 3, 5})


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

    @contextmanager
    def operation_lock(self):
        with self._lock:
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
    def _is_audible(loop: dict[str, object]) -> bool:
        return int(loop.get("state", -1)) in (PLAYING_STATES | RECORDING_STATES) or (
            bool(loop.get("waiting", False))
            and int(loop.get("next_state", -1)) in (PLAYING_STATES | RECORDING_STATES)
        )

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
                "status": "partial_failure",
                "confirmed": False,
                "observed": False,
                "failed_tracks": conflicts,
                "error": "Another loop is recording or has a pending recording operation.",
            }

        for loop in status["loops"]:
            loop_index = int(loop["index"])
            if loop_index == target_loop or not self._is_audible(loop):
                continue
            command_error = None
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
                return {
                    "status": (
                        "recovery_required"
                        if confirmation["status"] == "unavailable"
                        else "partial_failure"
                    ),
                    "confirmed": False,
                    "observed": False,
                    "failed_tracks": [loop_index],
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
                "error": f"Single mode could not verify all other loops: {exc}",
            }
        active = [
            int(loop["index"])
            for loop in final_status["loops"]
            if loop["index"] != target_loop and self._is_audible(loop)
        ]
        if active:
            return {
                "status": "partial_failure",
                "confirmed": False,
                "observed": False,
                "failed_tracks": active,
                "error": "Other loops remain audible or have pending playback.",
            }
        return {
            "status": "runtime_applied",
            "confirmed": True,
            "observed": True,
            "loops": final_status["loops"],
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
        with self._lock:
            client = self._factory()
            settings = self._load_settings()
            preferences = [
                bool(loop_settings["sync"])
                for loop_settings in settings["loops"]
            ]
            previous_loop_sync = bool(settings["loop_sync"])
            try:
                _, previous_state = self._read_sync_state(client)
            except (SooperLooperError, OSError):
                raise
            except RuntimeError as exc:
                return self._sync_result(
                    "failed",
                    False,
                    False,
                    None,
                    previous_loop_sync,
                    error=str(exc),
                )
            desired_state = {
                loop_index: (True if enabled else preferences[loop_index])
                for loop_index in range(MAX_WEB_LOOPS)
            }
            try:
                self._update_settings(
                    lambda current: self._set_loop_sync_setting(current, enabled)
                )
            except (OSError, ValueError, RuntimeError) as exc:
                return self._sync_result(
                    "failed",
                    False,
                    False,
                    previous_state,
                    previous_loop_sync,
                    error=str(exc),
                )

            command_failures: list[int] = []
            for loop_index in range(MAX_WEB_LOOPS):
                try:
                    client.set_sync(loop_index, desired_state[loop_index])
                except (OSError, RuntimeError):
                    command_failures.append(loop_index)
            confirmed, observed_state = self._wait_for_sync_state(
                client,
                desired_state,
            )
            if confirmed:
                changed_tracks = [
                    index for index in range(MAX_WEB_LOOPS)
                    if previous_state[index] != observed_state[index]
                ]
                return self._sync_result(
                    "runtime_applied",
                    True,
                    True,
                    observed_state,
                    enabled,
                    changed_tracks=changed_tracks,
                )

            changed_tracks = (
                [
                    index for index in range(MAX_WEB_LOOPS)
                    if observed_state[index] != previous_state[index]
                ]
                if observed_state is not None
                else []
            )
            rollback_failures: list[int] = []
            for loop_index in range(MAX_WEB_LOOPS):
                try:
                    client.set_sync(loop_index, previous_state[loop_index])
                except (OSError, RuntimeError):
                    rollback_failures.append(loop_index)
            rollback_confirmed, rollback_state = self._wait_for_sync_state(
                client,
                previous_state,
            )
            rollback_unconfirmed_tracks = (
                [
                    index for index in range(MAX_WEB_LOOPS)
                    if rollback_state[index] != previous_state[index]
                ]
                if rollback_state is not None
                else list(range(MAX_WEB_LOOPS))
            )
            settings_restored = True
            rollback_error = ""
            try:
                self._update_settings(
                    lambda current: self._set_loop_sync_setting(
                        current,
                        previous_loop_sync,
                    )
                )
            except (OSError, ValueError, RuntimeError) as exc:
                settings_restored = False
                rollback_error = str(exc)

            recovery_required = not rollback_confirmed or not settings_restored
            result_state = rollback_state if rollback_state is not None else observed_state
            errors = []
            if command_failures:
                errors.append(
                    "OSC command outcome uncertain for tracks "
                    + ", ".join(str(index + 1) for index in command_failures)
                )
            rollback_reported_tracks = sorted(
                set(rollback_unconfirmed_tracks)
            )
            if rollback_reported_tracks:
                errors.append(
                    "rollback could not be confirmed for tracks "
                    + ", ".join(str(index + 1) for index in rollback_reported_tracks)
                )
            elif rollback_failures:
                errors.append(
                    "rollback command returned errors, but runtime readback matched the prior state"
                )
            if rollback_error:
                errors.append(f"settings rollback failed: {rollback_error}")
            return self._sync_result(
                "recovery_required" if recovery_required else "failed",
                False,
                False,
                result_state,
                previous_loop_sync if settings_restored else enabled,
                changed_tracks=changed_tracks,
                uncertain_tracks=(
                    list(range(MAX_WEB_LOOPS))
                    if observed_state is None
                    else []
                ),
                rollback_confirmed=rollback_confirmed,
                rollback_tracks=rollback_reported_tracks,
                error="; ".join(errors) or "Effective Sync did not match the requested state.",
            )

    @staticmethod
    def _set_loop_sync_setting(
        settings: dict[str, object],
        enabled: bool,
    ) -> dict[str, object]:
        settings["loop_sync"] = enabled
        settings.pop("loop_sync_before", None)
        return settings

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

    def _wait_for_sync_state(
        self,
        client,
        expected: dict[int, bool],
        attempts: int = 6,
    ) -> tuple[bool, dict[int, bool] | None]:
        last_state = None
        for attempt in range(attempts):
            try:
                _, last_state = self._read_sync_state(client)
                if last_state == expected:
                    return True, last_state
            except (OSError, RuntimeError, KeyError, TypeError, ValueError):
                last_state = None
            if attempt + 1 < attempts:
                time.sleep(0.05)
        return False, last_state

    @staticmethod
    def _sync_result(
        status: str,
        confirmed: bool,
        persisted: bool,
        state: dict[int, bool] | None,
        loop_sync_requested: bool,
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
            "loop_sync_requested": loop_sync_requested,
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
        if value not in {-3.0, -2.0, -1.0, 0.0}:
            raise ValueError("Unsupported sync source.")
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

    def set_sync_control(
        self,
        loop_index: int,
        control: str,
        value: object,
    ) -> dict[str, object]:
        if control not in {"sync", "playback_sync", "quantize", "round", "relative_sync"}:
            raise ValueError("Unsupported SooperLooper control.")
        if control in {"sync", "playback_sync", "round", "relative_sync"}:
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
                try:
                    self._update_settings(
                        lambda current: self._set_individual_sync_preference(
                            current,
                            loop_index,
                            bool(normalized_value),
                        )
                    )
                except (OSError, ValueError, RuntimeError) as exc:
                    return {
                        "status": "failed",
                        "observed": False,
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
                result = self.set_loop_sync(True)
                result["individual_sync_preference"] = bool(normalized_value)
                result["persisted_preference"] = True
                return result

            if control == "sync":
                client.set_sync(loop_index, bool(normalized_value))
            elif control == "playback_sync":
                client.set_playback_sync(loop_index, bool(normalized_value))
            elif control == "round":
                client.set_round(loop_index, bool(normalized_value))
            elif control == "relative_sync":
                client.set_relative_sync(loop_index, bool(normalized_value))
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
                result = self._enforce_single_playback(
                    client,
                    status,
                    keep if keep is not None else -1,
                )
                if not result["confirmed"]:
                    return {"play_mode": mode, **result}
            persisted = True
            persistence_error = ""
            try:
                self._update_settings(lambda current: {**current, "play_mode": mode})
            except (OSError, ValueError, RuntimeError) as exc:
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
            loop = self._validate_loop(status, loop_index)
            settings = self._load_settings()
            if settings["play_mode"] == "single":
                result = self._enforce_single_playback(client, status, loop_index)
                if not result["confirmed"]:
                    return {"selected": loop_index, **result}
            self._selected_loop = loop_index
            return {
                "selected": loop_index,
                "confirmed": True,
                "status": "runtime_applied",
                "audible": self._is_confirmed_playing(loop),
            }

    def play(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            settings = self._load_settings()
            status = self._client_status(client)
            loop = self._validate_loop(status, loop_index)
            if self._has_pending_operation(loop) or self._is_recording_or_pending(loop):
                raise RuntimeError("The target loop already has a pending or active operation.")
            if settings["play_mode"] == "single":
                result = self._enforce_single_playback(client, status, loop_index)
                if not result["confirmed"]:
                    return {"playing": loop_index, **result}
            command_error = None
            try:
                client.hit(loop_index, "mute_off")
            except (OSError, RuntimeError) as exc:
                command_error = str(exc)
            confirmation = self._confirm_loop_playback(
                client, loop_index, frozenset({4, 5, 6, 7, 8, 12})
            )
            if confirmation["observed"]:
                self._selected_loop = loop_index
                return {
                    "playing": loop_index,
                    "confirmed": True,
                    "observed": True,
                    "status": "runtime_applied",
                }
            pending = confirmation["loop"]
            is_pending = (
                pending is not None
                and bool(pending.get("waiting", False))
                and int(pending.get("next_state", -1)) in PLAYING_STATES
            )
            return {
                "playing": loop_index,
                "confirmed": False,
                "observed": pending is not None,
                "status": (
                    "recovery_required"
                    if confirmation["status"] == "unavailable"
                    else "pending" if is_pending else "failed"
                ),
                "pending": is_pending,
                "error": confirmation.get("error") or (
                    f"OSC play command failed: {command_error}"
                    if command_error
                    else None
                ),
            }

    def record(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            settings = self._load_settings()
            status = self._client_status(client)
            loop = self._validate_loop(status, loop_index)
            if self._has_pending_operation(loop) or self._is_recording_or_pending(loop):
                raise RuntimeError("The target loop already has a pending or active operation.")
            if settings["play_mode"] == "single":
                result = self._enforce_single_playback(client, status, loop_index)
                if not result["confirmed"]:
                    return {"recording": loop_index, **result}
            client.hit(loop_index, "record")
            confirmation = self._confirm_loop_playback(
                client, loop_index, frozenset({2})
            )
            if confirmation["observed"]:
                self._selected_loop = loop_index
                return {
                    "recording": loop_index,
                    "confirmed": True,
                    "observed": True,
                    "status": "runtime_applied",
                }
            pending = confirmation["loop"]
            is_pending = (
                pending is not None
                and bool(pending.get("waiting", False))
                and int(pending.get("next_state", -1)) == 2
            )
            return {
                "recording": loop_index,
                "confirmed": False,
                "observed": pending is not None,
                "status": (
                    "recovery_required"
                    if confirmation["status"] == "unavailable"
                    else "pending" if is_pending else "failed"
                ),
                "pending": is_pending,
                "error": confirmation.get("error"),
            }

    def overdub(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            settings = self._load_settings()
            status = self._client_status(client)
            loop = self._validate_loop(status, loop_index)
            if self._has_pending_operation(loop) or self._is_recording_or_pending(loop):
                raise RuntimeError("The target loop already has a pending or active operation.")
            if not bool(loop.get("has_loop", False)):
                raise ValueError("Cannot overdub a loop without recorded audio.")
            if settings["play_mode"] == "single":
                result = self._enforce_single_playback(client, status, loop_index)
                if not result["confirmed"]:
                    return {"overdubbing": loop_index, **result}
            client.hit(loop_index, "overdub")
            confirmation = self._confirm_loop_playback(
                client, loop_index, frozenset({5})
            )
            if confirmation["observed"]:
                self._selected_loop = loop_index
                return {
                    "overdubbing": loop_index,
                    "confirmed": True,
                    "observed": True,
                    "status": "runtime_applied",
                }
            pending = confirmation["loop"]
            is_pending = (
                pending is not None
                and bool(pending.get("waiting", False))
                and int(pending.get("next_state", -1)) == 5
            )
            return {
                "overdubbing": loop_index,
                "confirmed": False,
                "observed": pending is not None,
                "status": (
                    "recovery_required"
                    if confirmation["status"] == "unavailable"
                    else "pending" if is_pending else "failed"
                ),
                "pending": is_pending,
                "error": confirmation.get("error"),
            }

    def stop(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            status = self._client_status(client)
            self._validate_loop(status, loop_index)
            if self._load_settings()["play_mode"] == "single":
                focus = self._single_invariant_target(status, loop_index)
                result = self._enforce_single_playback(client, status, focus)
                if not result["confirmed"]:
                    return {"stopped": loop_index, **result}
            client.hit(loop_index, "pause")
            confirmation = self._confirm_loop_playback(
                client, loop_index, frozenset({14})
            )
            return {
                "stopped": loop_index,
                "confirmed": confirmation["observed"],
                "observed": confirmation["loop"] is not None,
                "status": (
                    "runtime_applied"
                    if confirmation["observed"]
                    else "recovery_required"
                    if confirmation["status"] == "unavailable"
                    else "failed"
                ),
                "error": confirmation.get("error"),
            }

    def mute(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            status = self._client_status(client)
            self._validate_loop(status, loop_index)
            if self._load_settings()["play_mode"] == "single":
                focus = self._single_invariant_target(status, loop_index)
                result = self._enforce_single_playback(client, status, focus)
                if not result["confirmed"]:
                    return {"muted": loop_index, **result}
            client.hit(loop_index, "mute_on")
            confirmation = self._wait_for_loop(
                client,
                loop_index,
                self._is_muted,
            )
            return {
                "muted": loop_index,
                "confirmed": confirmation["observed"],
                "observed": confirmation["loop"] is not None,
                "status": (
                    "runtime_applied"
                    if confirmation["observed"]
                    else "recovery_required"
                    if confirmation["status"] == "unavailable"
                    else "failed"
                ),
                "error": confirmation.get("error"),
            }

    def clear(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            status = self._client_status(client)
            self._validate_loop(status, loop_index)
            if self._load_settings()["play_mode"] == "single":
                focus = self._single_invariant_target(status, loop_index)
                result = self._enforce_single_playback(client, status, focus)
                if not result["confirmed"]:
                    return {"cleared": loop_index, **result}
            client.hit(loop_index, "undo_all")
            confirmation = self._wait_for_loop(
                client,
                loop_index,
                lambda loop: not bool(loop.get("has_loop")),
            )
            return {
                "cleared": loop_index,
                "confirmed": confirmation["observed"],
                "observed": confirmation["loop"] is not None,
                "status": (
                    "runtime_applied"
                    if confirmation["observed"]
                    else "recovery_required"
                    if confirmation["status"] == "unavailable"
                    else "failed"
                ),
                "error": confirmation.get("error"),
            }

    def request_phrase_change(self, source_loop: int, target_loop: int) -> dict[str, object]:
        with self._lock:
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
            grace = max(2.0, cycle_len * 0.1)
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
                    grace = max(2.0, cycle_len * 0.1)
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
                grace = max(2.0, cycle_len * 0.1)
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
                        grace = max(2.0, cycle_len * 0.1)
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
                    grace = max(2.0, cycle_len * 0.1)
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
                    return {"status": "recovery_required", "observed": False, "reason": "source_mute_outcome_uncertain"}
                return {"status": "pending", "observed": False, "reason": "source_mute_sent"}

            phase = transition["phase"]
            source_muted = self._is_muted(source_loop)
            target_playing = self._is_playing(target_loop)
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
                        return {
                            "status": "recovery_required",
                            "observed": False,
                            "reason": "source_mute_wait_expired",
                        }
                    if any(
                        loop["index"] not in {source, target} and self._is_playing(loop)
                        for loop in loops
                    ):
                        transition["state"] = "recovery_required"
                        return {
                            "status": "recovery_required",
                            "observed": False,
                            "reason": "source_mute_not_confirmed_with_other_playback",
                        }
                    return self._finish_phrase_failure("source_mute_not_observed")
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
                    if loop["index"] not in {source, target} and self._is_playing(loop)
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
                    if loop["index"] not in {source, target} and self._is_playing(loop)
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
    def _is_muted(loop: dict[str, object]) -> bool:
        state = int(loop.get("state", -1))
        next_state = int(loop.get("next_state", -1))
        waiting = bool(loop.get("waiting", False))
        return state in {10, 20} and not (waiting and next_state in PLAYING_STATES)

    @staticmethod
    def _is_playing(loop: dict[str, object]) -> bool:
        state = int(loop.get("state", -1))
        next_state = int(loop.get("next_state", -1))
        return state in PLAYING_STATES or (
            bool(loop.get("waiting", False)) and next_state in PLAYING_STATES
        )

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
            return int(loop.get("next_state", -1)) in PLAYING_STATES
        return int(loop.get("state", -1)) in PLAYING_STATES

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
