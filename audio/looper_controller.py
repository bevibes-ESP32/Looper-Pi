"""State-aware actions for Looper-Pi's four SooperLooper tracks."""

from __future__ import annotations

import math
import threading
import time
from contextlib import AbstractContextManager
from dataclasses import asdict
from typing import Callable

from sooperlooper_client import (
    LoopStatus,
    SooperLooperClient,
    SooperLooperError,
    SooperLooperStatus,
)
from transport_client import TransportClientError, request_transport

SINGLE = "single"
MULTI = "multi"
MODES = frozenset({SINGLE, MULTI})
LONG_PRESS_COMMANDS = ("undo", "redo")
STATE_NAMES = {
    -1: "unknown",
    0: "off",
    1: "wait_start",
    2: "recording",
    3: "wait_stop",
    4: "playing",
    5: "overdubbing",
    6: "multiplying",
    7: "inserting",
    8: "replacing",
    9: "delay",
    10: "muted",
    11: "scratching",
    12: "oneshot",
    13: "substitute",
    14: "paused",
    20: "off_muted",
}
WAIT_STATES = frozenset({1, 3})
ACTIVE_STATES = frozenset({1, 2, 3, 5})
OPERATION_STATES = frozenset({2, 5})
TRANSPORT_BBT_FIELDS = (
    "bar",
    "beat",
    "tick",
    "ticks_per_beat",
    "beats_per_bar",
    "beat_type",
    "beats_per_minute",
)


class LooperControlError(RuntimeError):
    """Raised when a track action cannot be carried out safely."""


class LooperActionConflict(LooperControlError):
    """Raised when a track is already transitioning or Single mode is busy."""


class LooperController:
    def __init__(
        self,
        *,
        client: SooperLooperClient | None = None,
        transport_request: Callable[..., dict[str, object]] | None = None,
        transport_lock: AbstractContextManager[object] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.client = client or SooperLooperClient()
        self.transport_request = transport_request or request_transport
        self.transport_lock = transport_lock or threading.RLock()
        self.sleep = sleep
        self.monotonic = monotonic
        self._lock = threading.RLock()
        self._mode = SINGLE
        self._next_history = ["undo"] * 4
        self._operation_active = [False] * 4
        self._reservations: dict[int, tuple[int, float, bool]] = {}
        self._last_dispatch_at: dict[int, float] = {}
        self._last_clear_at: dict[int, float] = {}

    def status(self) -> dict[str, object]:
        with self._lock:
            snapshot = self.client.status()
            self._reconcile_reservations(snapshot)
            self._reconcile_history(snapshot)
            return self._serialize_status(snapshot)

    def set_mode(self, mode: str) -> dict[str, object]:
        if mode not in MODES:
            raise ValueError("Le mode doit être SINGLE ou MULTI.")
        with self._lock:
            snapshot = self.client.status()
            self._reconcile_reservations(snapshot)
            self._reconcile_history(snapshot)
            if mode == SINGLE:
                active = [
                    loop.index
                    for loop in snapshot.loops
                    if self._is_active(loop)
                ]
                if len(active) > 1:
                    raise LooperActionConflict(
                        "Impossible d’activer SINGLE pendant que plusieurs pistes "
                        "sont en REC/OVERDUB ou en transition."
                    )
            self._mode = mode
            return self._serialize_status(snapshot)

    def dispatch(
        self,
        loop_index: int,
        button: str,
        gesture: str,
    ) -> dict[str, object]:
        if type(loop_index) is not int or not 0 <= loop_index < 4:
            raise ValueError("L’index de piste doit être compris entre 0 et 3.")
        if button not in {"primary", "secondary"}:
            raise ValueError("Bouton de piste invalide.")
        if gesture not in {"short", "long"}:
            raise ValueError("Durée d’appui invalide.")

        with self._lock:
            snapshot = self.client.status()
            self._reconcile_reservations(snapshot)
            self._reconcile_history(snapshot)
            loop = snapshot.loops[loop_index]
            transition_pending = self._is_transition_pending(loop)
            is_clear = button == "secondary" and gesture == "long"
            if transition_pending:
                raise LooperActionConflict(
                    "Une transition SooperLooper est en attente; "
                    "attendez sa confirmation avant une autre commande."
                )
            now = self.monotonic()
            if now - self._last_dispatch_at.get(loop_index, float("-inf")) < 0.15:
                raise LooperActionConflict(
                    "Commande précédente encore en cours de traitement."
                )
            if is_clear and now - self._last_clear_at.get(
                loop_index, float("-inf")
            ) < 0.75:
                raise LooperActionConflict("CLEAR a déjà été envoyé pour cette piste.")

            command: str
            reserve_target: int | None = None
            next_history: str | None = None

            if button == "secondary":
                command = "undo_all" if gesture == "long" else "mute_on"
                if command == "mute_on":
                    reserve_target = 10
            elif gesture == "long":
                command = self._next_history[loop_index]
                next_history = LONG_PRESS_COMMANDS[
                    (LONG_PRESS_COMMANDS.index(command) + 1) % len(LONG_PRESS_COMMANDS)
                ]
            else:
                command, reserve_target = self._primary_short_action(loop)
                if (
                    (command == "record" and reserve_target == 2)
                    or (command == "overdub" and reserve_target == 5)
                ):
                    self._ensure_single_mode_available(snapshot, loop_index)

            if command == "record" and reserve_target == 2:
                self._ensure_transport_rolling()
            elif command == "mute_off" and loop.sync and loop.mute_quantized:
                if math.isclose(snapshot.sync_source, -1.0, abs_tol=0.001):
                    self._ensure_transport_rolling()

            self.client.hit(loop_index, command)
            sent_at = self.monotonic()

            if reserve_target is not None:
                self._reservations[loop_index] = (
                    reserve_target,
                    sent_at,
                    False,
                )
            self._last_dispatch_at[loop_index] = sent_at
            if is_clear:
                self._last_clear_at[loop_index] = sent_at
            if next_history is not None:
                self._next_history[loop_index] = next_history
            elif command in {"record", "overdub"}:
                self._next_history[loop_index] = "undo"
            elif command == "undo_all":
                self._next_history[loop_index] = "redo"

            message = (
                f"Commande native {command} envoyée; "
                "attente de confirmation de l’état SooperLooper."
            )
            if command in {"undo", "redo"}:
                message += (
                    " La disponibilité n’est pas exposée par l’OSC; "
                    "l’alternance locale peut diverger après une action externe."
                )
            elif command == "undo_all":
                message += " UNDO ALL reste récupérable par REDO dans SooperLooper."
            return {
                "ok": True,
                "loop_index": loop_index,
                "command": command,
                "message": message,
            }

    def _is_transition_pending(self, loop: LoopStatus) -> bool:
        reservation = self._reservations.get(loop.index)
        reservation_pending = (
            reservation is not None
            and loop.state != reservation[0]
            and self.monotonic() - reservation[1] < 1.0
        )
        return reservation_pending or (
            loop.waiting
            or loop.state in WAIT_STATES
            or loop.next_state in WAIT_STATES
            or (
                loop.next_state in OPERATION_STATES
                and loop.next_state != loop.state
            )
        )

    def _is_active(self, loop: LoopStatus) -> bool:
        reservation = self._reservations.get(loop.index)
        if reservation is not None:
            target, started_at, observed = reservation
            if loop.state == target:
                del self._reservations[loop.index]
            elif self.monotonic() - started_at >= 1.0:
                del self._reservations[loop.index]
            elif (
                target in OPERATION_STATES
                and loop.waiting
                and loop.next_state == target
            ):
                self._reservations[loop.index] = (target, started_at, True)
            elif target in OPERATION_STATES and not observed:
                return True
        return (
            loop.state in ACTIVE_STATES
            or (
                self._is_transition_pending(loop)
                and loop.next_state in OPERATION_STATES
            )
        )

    def _reconcile_reservations(self, snapshot: SooperLooperStatus) -> None:
        for loop in snapshot.loops:
            self._is_active(loop)

    def _reconcile_history(self, snapshot: SooperLooperStatus) -> None:
        for loop in snapshot.loops:
            operation_active = (
                loop.state in OPERATION_STATES | WAIT_STATES
                or (
                    loop.next_state in OPERATION_STATES
                    and loop.next_state != loop.state
                )
            )
            if operation_active and not self._operation_active[loop.index]:
                self._next_history[loop.index] = "undo"
            self._operation_active[loop.index] = operation_active

    def _ensure_single_mode_available(
        self,
        snapshot: SooperLooperStatus,
        requested_loop: int,
    ) -> None:
        if self._mode != SINGLE:
            return
        if any(
            loop.index != requested_loop and self._is_active(loop)
            for loop in snapshot.loops
        ):
            raise LooperActionConflict(
                "Mode SINGLE : une autre piste est en REC/OVERDUB "
                "ou attend une transition."
            )

    @staticmethod
    def _primary_short_action(
        loop: LoopStatus,
    ) -> tuple[str, int | None]:
        if loop.state in {0, 20} and loop.loop_len <= 0.0:
            return "record", 2
        if loop.state == 2:
            return "record", 4
        if loop.state == 4:
            return "overdub", 5
        if loop.state == 5:
            return "overdub", 4
        if loop.state in {10, 20} and loop.loop_len > 0.0:
            return "mute_off", 4
        if loop.state == 14:
            raise LooperActionConflict(
                "La piste est en PAUSE; PAUSE est distinct de MUTE."
            )
        state_name = STATE_NAMES.get(loop.state, f"unknown ({loop.state})")
        raise LooperActionConflict(
            f"Action courte indisponible pour l’état SooperLooper {state_name}."
        )

    def _ensure_transport_rolling(self) -> None:
        timeout = 5.0
        interval = 0.1
        deadline = self.monotonic() + timeout
        play_requested = False
        with self.transport_lock:
            status = self._transport_status()
            self._validate_transport_status(status)
            while True:
                state = status["state"]
                running = status["running"]
                if state == "rolling" and running is True:
                    return
                if state == "stopped" and running is False:
                    if not play_requested:
                        try:
                            self.transport_request("play")
                        except TransportClientError as exc:
                            raise LooperControlError(str(exc)) from exc
                        play_requested = True
                elif state in {"starting", "network-starting"} and running is True:
                    pass
                else:
                    raise LooperControlError(
                        f"État de transport incohérent pour REC : {state!r}."
                    )

                remaining = deadline - self.monotonic()
                if remaining <= 0:
                    raise LooperControlError(
                        "JACK n’a pas confirmé l’état rolling avec BBT valide; "
                        "aucune commande REC n’a été envoyée."
                    )
                self.sleep(min(interval, remaining))
                status = self._transport_status()
                self._validate_transport_status(status)

    def _transport_status(self) -> dict[str, object]:
        try:
            return self.transport_request("status")
        except TransportClientError as exc:
            raise LooperControlError(
                f"Transport JACK indisponible; aucune commande REC n’a été envoyée. {exc}"
            ) from exc

    @staticmethod
    def _validate_transport_status(status: dict[str, object]) -> None:
        for field in TRANSPORT_BBT_FIELDS:
            value = status.get(field)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
            ):
                raise LooperControlError(
                    f"JACK n’a pas publié un BBT valide ({field}); "
                    "aucune commande REC n’a été envoyée."
                )
        if type(status.get("bar")) is not int or status["bar"] < 1:
            raise LooperControlError("Position de mesure BBT JACK invalide.")
        if type(status.get("beat")) is not int or status["beat"] < 1:
            raise LooperControlError("Position de temps BBT JACK invalide.")
        if type(status.get("tick")) is not int or status["tick"] < 0:
            raise LooperControlError("Position de tick BBT JACK invalide.")
        state = status.get("state")
        running = status.get("running")
        if not isinstance(state, str) or state not in {
            "rolling",
            "stopped",
            "starting",
            "network-starting",
        } or type(running) is not bool:
            raise LooperControlError("État du transport JACK invalide.")
        if state == "rolling" and running is not True:
            raise LooperControlError("JACK annonce rolling sans running confirmé.")
        if state == "stopped" and running is not False:
            raise LooperControlError("JACK annonce stopped avec running incohérent.")

    def _serialize_status(self, snapshot: SooperLooperStatus) -> dict[str, object]:
        tracks = []
        for loop in snapshot.loops:
            track = asdict(loop)
            track["state_name"] = STATE_NAMES.get(
                loop.state, f"unknown ({loop.state})"
            )
            track["next_state_name"] = STATE_NAMES.get(
                loop.next_state, f"unknown ({loop.next_state})"
            )
            track["transition_pending"] = self._is_transition_pending(loop)
            tracks.append(track)
        return {
            "available": True,
            "version": snapshot.version,
            "loop_count": snapshot.loop_count,
            "sync_source": snapshot.sync_source,
            "mode": self._mode,
            "tracks": tracks,
        }
