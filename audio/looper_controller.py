"""State-aware actions for Looper-Pi's four SooperLooper tracks."""

from __future__ import annotations

import math
import threading
import time
from contextlib import AbstractContextManager
from dataclasses import asdict
from typing import Callable, NoReturn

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
    15: "undo_all",
    16: "trigger_play",
    17: "undo",
    18: "redo",
    19: "redo_all",
    20: "off_muted",
}
WAIT_STATES = frozenset({1, 3})
ENGINE_TRANSITION_STATES = frozenset({1, 3, 15, 16, 17, 18, 19})
ACTIVE_STATES = frozenset({1, 2, 3, 5})
OPERATION_STATES = frozenset({2, 5})
SILENT_STATES = frozenset({0, 10, 14, 20})
RECONCILE_TIMEOUT = 5.0
RECONCILE_POLL_INTERVAL = 0.05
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
        self._initialized = False
        self._next_history = ["undo"] * 4
        self._operation_active = [False] * 4
        self._reservations: dict[int, tuple[int, float, bool]] = {}
        self._last_dispatch_at: dict[int, float] = {}
        self._last_clear_at: dict[int, float] = {}

    def status(self) -> dict[str, object]:
        with self._lock:
            snapshot = self._prepare_snapshot()
            if self._mode == SINGLE:
                snapshot = self._reconcile_single_audibility(snapshot)
            self._reconcile_reservations(snapshot)
            self._reconcile_history(snapshot)
            return self._serialize_status(snapshot)

    def set_mode(self, mode: str) -> dict[str, object]:
        if mode not in MODES:
            raise ValueError("Le mode doit être SINGLE ou MULTI.")
        with self._lock:
            if mode == MULTI and not self._initialized:
                snapshot = self._read_valid_snapshot()
                snapshot = self._wait_for_stable_snapshot(snapshot)
                self._mode = MULTI
                self._initialized = True
                self._reconcile_reservations(snapshot)
                self._reconcile_history(snapshot)
                return self._serialize_status(snapshot)

            snapshot = self._prepare_snapshot()
            self._reconcile_reservations(snapshot)
            self._reconcile_history(snapshot)
            if mode == SINGLE:
                self._ensure_single_mode_available(snapshot, requested_loop=None)
                snapshot = self._reconcile_single_audibility(snapshot)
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
            snapshot = self._read_valid_snapshot()
            preview = snapshot.loops[loop_index]
            if self._engine_transition_pending(preview):
                raise LooperActionConflict(
                    "Une transition SooperLooper est en attente; "
                    "attendez sa confirmation avant une autre commande."
                )
            if button == "primary" and gesture == "short" and (
                preview.state == 4
                or (
                    preview.state in {0, 20}
                    and preview.loop_len <= 0.0
                )
            ):
                self._ensure_single_mode_available(snapshot, loop_index)
            snapshot = self._prepare_snapshot(
                snapshot=snapshot,
            )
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

            if self._mode == SINGLE:
                preferred_loop = (
                    loop_index
                    if command in {"record", "overdub", "mute_off", "undo", "redo"}
                    else None
                )
                snapshot = self._reconcile_single_audibility(
                    snapshot,
                    preferred_loop=preferred_loop,
                )
                loop = snapshot.loops[loop_index]
                if self._is_transition_pending(loop):
                    raise LooperActionConflict(
                        "La piste a commencé une transition pendant "
                        "l’arbitrage SINGLE; aucune commande n’a été envoyée."
                    )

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
        return reservation_pending or self._engine_transition_pending(loop)

    @staticmethod
    def _engine_transition_pending(loop: LoopStatus) -> bool:
        return (
            loop.waiting
            or loop.state in ENGINE_TRANSITION_STATES
            or loop.next_state in ENGINE_TRANSITION_STATES
            or loop.next_state != loop.state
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

    def _read_valid_snapshot(self) -> SooperLooperStatus:
        snapshot = self.client.status()
        if (
            snapshot.version != "1.7.8"
            or type(snapshot.loop_count) is not int
            or snapshot.loop_count < 4
            or len(snapshot.loops) != 4
            or isinstance(snapshot.sync_source, bool)
            or not isinstance(snapshot.sync_source, (int, float))
            or not math.isfinite(float(snapshot.sync_source))
        ):
            raise LooperControlError(
                "État OSC SooperLooper incomplet ou non vérifié."
            )
        for expected_index, loop in enumerate(snapshot.loops):
            if (
                loop.index != expected_index
                or type(loop.state) is not int
                or loop.state not in STATE_NAMES
                or type(loop.next_state) is not int
                or loop.state == -1
                or loop.next_state not in STATE_NAMES
                or loop.next_state == -1
                or isinstance(loop.loop_len, bool)
                or not isinstance(loop.loop_len, (int, float))
                or not math.isfinite(loop.loop_len)
                or loop.loop_len < 0.0
                or isinstance(loop.loop_pos, bool)
                or not isinstance(loop.loop_pos, (int, float))
                or not math.isfinite(loop.loop_pos)
                or loop.loop_pos < 0.0
                or type(loop.waiting) is not bool
                or type(loop.sync) is not bool
                or type(loop.mute_quantized) is not bool
            ):
                raise LooperControlError(
                    f"État OSC incomplet ou incohérent pour la piste "
                    f"{expected_index + 1}; aucune décision SINGLE n’a été prise."
                )
        return snapshot

    def _prepare_snapshot(
        self,
        *,
        snapshot: SooperLooperStatus | None = None,
    ) -> SooperLooperStatus:
        if snapshot is None:
            snapshot = self._read_valid_snapshot()
        snapshot = self._wait_for_stable_snapshot(snapshot)
        if not self._initialized:
            if self._mode == SINGLE:
                snapshot = self._reconcile_single_audibility(snapshot)
            self._initialized = True
        return snapshot

    def _wait_for_stable_snapshot(
        self,
        snapshot: SooperLooperStatus,
        *,
        timeout: float = RECONCILE_TIMEOUT,
    ) -> SooperLooperStatus:
        deadline = self.monotonic() + timeout
        while any(self._engine_transition_pending(loop) for loop in snapshot.loops):
            remaining = deadline - self.monotonic()
            if remaining <= 0.0:
                raise LooperControlError(
                    "SooperLooper n’a pas confirmé la fin des transitions; "
                    "aucune décision SINGLE n’a été validée."
                )
            self.sleep(min(RECONCILE_POLL_INTERVAL, remaining))
            snapshot = self._read_valid_snapshot()
        return snapshot

    @staticmethod
    def _is_audible(loop: LoopStatus) -> bool:
        return loop.state not in SILENT_STATES

    def _reconcile_single_audibility(
        self,
        snapshot: SooperLooperStatus,
        *,
        preferred_loop: int | None = None,
    ) -> SooperLooperStatus:
        deadline = self.monotonic() + RECONCILE_TIMEOUT
        while True:
            active = [
                loop.index for loop in snapshot.loops if self._is_active(loop)
            ]
            if len(active) > 1:
                raise LooperActionConflict(
                    "Impossible de valider SINGLE pendant que plusieurs pistes "
                    "sont en REC/OVERDUB ou en transition."
                )
            if active:
                keeper = active[0]
                if preferred_loop is not None and preferred_loop != keeper:
                    raise LooperActionConflict(
                        "Une autre piste est engagée en REC/OVERDUB; "
                        "elle doit rester la seule piste audible en SINGLE."
                    )
            elif preferred_loop is not None:
                keeper = preferred_loop
            else:
                audible = [
                    loop.index
                    for loop in snapshot.loops
                    if self._is_audible(loop)
                ]
                keeper = min(audible) if audible else None

            candidate = next(
                (
                    loop
                    for loop in snapshot.loops
                    if loop.index != keeper and self._is_audible(loop)
                ),
                None,
            )
            if candidate is None:
                return snapshot

            remaining = deadline - self.monotonic()
            if remaining <= 0.0:
                self._refresh_after_reconcile_failure(
                    "Délai dépassé pendant la réconciliation SINGLE."
                )
            try:
                self.client.hit(candidate.index, "mute_on")
            except SooperLooperError as exc:
                self._refresh_after_reconcile_failure(
                    f"Échec de mute_on sur la piste {candidate.index + 1}: {exc}"
                )
            snapshot = self._wait_for_mute_confirmation(
                candidate.index,
                expected_loop_len=candidate.loop_len,
                deadline=deadline,
            )

    def _wait_for_mute_confirmation(
        self,
        loop_index: int,
        *,
        expected_loop_len: float,
        deadline: float,
    ) -> SooperLooperStatus:
        while True:
            try:
                snapshot = self._read_valid_snapshot()
            except (LooperControlError, SooperLooperError) as exc:
                self._refresh_after_reconcile_failure(
                    f"Relecture OSC impossible après mute_on: {exc}"
                )
            try:
                snapshot = self._wait_for_stable_snapshot(
                    snapshot,
                    timeout=max(0.0, deadline - self.monotonic()),
                )
            except LooperControlError as exc:
                self._refresh_after_reconcile_failure(str(exc))
            loop = snapshot.loops[loop_index]
            if loop.state == 10:
                if not math.isclose(
                    loop.loop_len,
                    expected_loop_len,
                    rel_tol=0.0,
                    abs_tol=0.001,
                ):
                    self._refresh_after_reconcile_failure(
                        f"La longueur de boucle de la piste {loop_index + 1} "
                        "a changé pendant mute_on."
                    )
                return snapshot
            remaining = deadline - self.monotonic()
            if remaining <= 0.0:
                self._refresh_after_reconcile_failure(
                    f"SooperLooper n’a pas confirmé mute_on sur la piste "
                    f"{loop_index + 1}; le mode SINGLE reste non validé."
                )
            self.sleep(min(RECONCILE_POLL_INTERVAL, remaining))

    def _refresh_after_reconcile_failure(self, message: str) -> NoReturn:
        try:
            self._read_valid_snapshot()
        except (LooperControlError, SooperLooperError) as exc:
            raise LooperControlError(
                f"{message} Relecture OSC également impossible: {exc}"
            ) from exc
        raise LooperControlError(f"{message} Les états OSC ont été relus.")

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
        requested_loop: int | None,
    ) -> None:
        if self._mode != SINGLE:
            return
        active = [loop for loop in snapshot.loops if self._is_active(loop)]
        busy = (
            len(active) > 1
            if requested_loop is None
            else any(loop.index != requested_loop for loop in active)
        )
        if busy:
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
