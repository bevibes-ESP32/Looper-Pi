"""State-aware actions for Looper-Pi's four SooperLooper tracks."""

from __future__ import annotations

import json
import math
import os
import threading
import time
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Callable, Iterator, NoReturn

try:
    import fcntl
except ImportError:
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None

from sooperlooper_client import (
    LoopStatus,
    SooperLooperClient,
    SooperLooperError,
    SooperLooperStatus,
    amplitude_to_db,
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
EXCLUSIVE_FINISH_STATES = frozenset({2, 5, 6, 7, 8, 13})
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
_runtime_session_thread_locks: dict[str, threading.RLock] = {}
_runtime_session_thread_locks_guard = threading.Lock()


@contextmanager
def runtime_session_state_lock(path: Path) -> Iterator[None]:
    lock_path = path.with_name(f".{path.name}.lock")
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = os.path.abspath(lock_path)
    with _runtime_session_thread_locks_guard:
        thread_lock = _runtime_session_thread_locks.setdefault(
            key,
            threading.RLock(),
        )
    with thread_lock:
        lock_file = lock_path.open("a+b")
        acquired = False
        try:
            if fcntl is not None:
                fcntl.flock(
                    lock_file.fileno(),
                    fcntl.LOCK_EX,
                )
                acquired = True
            elif msvcrt is not None:
                lock_file.seek(0, os.SEEK_END)
                if lock_file.tell() == 0:
                    lock_file.write(b"\0")
                    lock_file.flush()
                lock_file.seek(0)
                msvcrt.locking(
                    lock_file.fileno(),
                    msvcrt.LK_LOCK,
                    1,
                )
                acquired = True
            else:
                raise OSError("Aucun verrou fichier inter-processus n'est disponible.")
            yield
        finally:
            if acquired and fcntl is not None:
                fcntl.flock(
                    lock_file.fileno(),
                    fcntl.LOCK_UN,
                )
            elif acquired and msvcrt is not None:
                lock_file.seek(0)
                msvcrt.locking(
                    lock_file.fileno(),
                    msvcrt.LK_UNLCK,
                    1,
                )
            lock_file.close()


def pan_position_to_controls(position: object) -> tuple[float, float]:
    if (
        isinstance(position, bool)
        or not isinstance(position, (int, float))
    ):
        raise ValueError("La position PAN doit être numérique.")
    value = float(position)
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise ValueError("La position PAN doit être comprise entre 0 et 1.")
    return max(0.0, 2.0 * value - 1.0), min(1.0, 2.0 * value)


def runtime_session_state_path() -> Path | None:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime_dir:
        return None
    return Path(runtime_dir) / "looper-pi-session.json"


def read_runtime_session_state(
    path: Path,
) -> tuple[str, bool, int, int]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise LooperControlError(
            f"Impossible de lire l’état runtime Looper-Pi {path}: {exc}"
        ) from exc
    if (
        not isinstance(data, dict)
        or data.get("mode") not in MODES
        or type(data.get("sync_enabled")) is not bool
        or type(data.get("sooperlooper_pid")) is not int
        or data["sooperlooper_pid"] <= 0
        or type(data.get("sooperlooper_start_time")) is not int
        or data["sooperlooper_start_time"] < 0
    ):
        raise LooperControlError(
            f"État runtime Looper-Pi invalide dans {path}."
        )
    return (
        data["mode"],
        data["sync_enabled"],
        data["sooperlooper_pid"],
        data["sooperlooper_start_time"],
    )


def runtime_sooperlooper_matches(
    pid: int,
    start_time: int,
    *,
    proc_root: Path = Path("/proc"),
) -> bool:
    try:
        stat = (proc_root / str(pid) / "stat").read_text(encoding="ascii")
    except (FileNotFoundError, ProcessLookupError, OSError):
        return False
    close_parenthesis = stat.rfind(")")
    if close_parenthesis < 0:
        return False
    fields = stat[close_parenthesis + 2 :].split()
    if len(fields) <= 19:
        return False
    try:
        return fields[0] != "Z" and int(fields[19]) == start_time
    except ValueError:
        return False


def pan_controls_to_position(pan_1: object, pan_2: object) -> float:
    values = (pan_1, pan_2)
    if any(
        isinstance(value, bool) or not isinstance(value, (int, float))
        for value in values
    ):
        raise ValueError("Les contrôles PAN doivent être numériques.")
    left, right = (float(value) for value in values)
    if (
        not math.isfinite(left)
        or not math.isfinite(right)
        or not 0.0 <= left <= 1.0
        or not 0.0 <= right <= 1.0
    ):
        raise ValueError("Les contrôles PAN doivent être compris entre 0 et 1.")
    return (left + right) / 2.0


def jack_bar_eighths(beats_per_bar: object, beat_type: object) -> int:
    if (
        isinstance(beats_per_bar, bool)
        or isinstance(beat_type, bool)
        or not isinstance(beats_per_bar, (int, float))
        or not isinstance(beat_type, (int, float))
    ):
        raise ValueError("La signature JACK doit être numérique.")
    beats = float(beats_per_bar)
    denominator = float(beat_type)
    if (
        not math.isfinite(beats)
        or not math.isfinite(denominator)
        or beats <= 0.0
        or denominator not in {4.0, 8.0}
    ):
        raise ValueError("La signature JACK est invalide.")
    # SooperLooper interprets tempo as quarter-note BPM and advances each
    # eighth_per_cycle unit in 30 / tempo seconds. The JACK transport tempo
    # is expressed in the selected beat type, so a JACK bar always needs two
    # SooperLooper eighth units per JACK beat.
    eighths = beats * 2.0
    if (
        eighths < 1.0
        or eighths > 2048.0
        or not math.isclose(eighths, round(eighths), abs_tol=0.001)
    ):
        raise ValueError(
            "La signature JACK ne correspond pas à un nombre entier "
            "de croches par mesure."
        )
    return int(round(eighths))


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
        sync_preferences_path: Path | None = None,
        runtime_state_path: Path | None = runtime_session_state_path(),
    ) -> None:
        self.client = client or SooperLooperClient()
        self.transport_request = transport_request or request_transport
        self.transport_lock = transport_lock or threading.RLock()
        self.sleep = sleep
        self.monotonic = monotonic
        self._lock = threading.RLock()
        self._runtime_state_path = runtime_state_path
        initial_mode = MULTI
        initial_sync_enabled = True
        self._runtime_sooperlooper_pid: int | None = None
        self._runtime_sooperlooper_start_time: int | None = None
        self._runtime_state_error: str | None = None
        if runtime_state_path is not None and runtime_state_path.exists():
            try:
                (
                    initial_mode,
                    initial_sync_enabled,
                    self._runtime_sooperlooper_pid,
                    self._runtime_sooperlooper_start_time,
                ) = read_runtime_session_state(runtime_state_path)
            except LooperControlError as exc:
                self._runtime_state_error = str(exc)
        self._mode = initial_mode
        self._initialized = False
        self._next_history = ["undo"] * 4
        self._operation_active = [False] * 4
        self._reservations: dict[int, tuple[int, float, bool]] = {}
        self._last_dispatch_at: dict[int, float] = {}
        self._last_clear_at: dict[int, float] = {}
        self._desired_sync_enabled = initial_sync_enabled
        self._sync_persistence_error = None
        self._sync_reconciliation_pending = True
        self._sync_operation_error: str | None = None
        self._sync_ambiguous = False
        self._sync_change_lock = threading.Lock()

    def status(self) -> dict[str, object]:
        try:
            with self._runtime_mutation_critical_section():
                snapshot = self._prepare_snapshot(strict_sync=False)
                if self._mode == SINGLE:
                    snapshot = self._reconcile_single_audibility(snapshot)
                self._reconcile_reservations(snapshot)
                self._reconcile_history(snapshot)
                return self._serialize_status(snapshot)
        except SooperLooperError:
            if self._desired_sync_enabled is not None:
                self._sync_reconciliation_pending = True
            raise

    def reset_to_startup_defaults(
        self,
        *,
        timeout: float = RECONCILE_TIMEOUT,
    ) -> dict[str, object]:
        with (
            self._lock,
            self._runtime_session_critical_section(),
        ):
            deadline = self.monotonic() + timeout
            for loop_index in range(4):
                self.client.hit(loop_index, "undo_all")

            snapshot = self._read_valid_snapshot()
            while any(
                loop.state not in {0, 20}
                or loop.loop_len != 0.0
                or loop.loop_pos != 0.0
                or self._engine_transition_pending(loop)
                for loop in snapshot.loops
            ):
                remaining = deadline - self.monotonic()
                if remaining <= 0.0:
                    raise LooperControlError(
                        "SooperLooper n’a pas confirmé la remise à zéro des "
                        "quatre pistes."
                    )
                self.sleep(min(RECONCILE_POLL_INTERVAL, remaining))
                snapshot = self._read_valid_snapshot()

            self._desired_sync_enabled = True
            self._sync_reconciliation_pending = False
            self._sync_ambiguous = False
            self._sync_operation_error = None
            snapshot = self._ensure_sync_configuration(snapshot, enabled=True)

            per_loop_defaults = {
                "wet": 1.0,
                "pan_1": 0.0,
                "pan_2": 1.0,
                "mute_quantized": 0.0,
                "overdub_quantized": 0.0,
                "rec_thresh": 0.0,
                "autoset_latency": 1.0,
            }
            for loop_index in range(4):
                self.client.set_controls(loop_index, per_loop_defaults)

            while True:
                snapshot = self._read_valid_snapshot()
                valid = self.confirmed_sync_state(snapshot) == "on"
                valid = valid and all(
                    loop.state in {0, 20}
                    and loop.loop_len == 0.0
                    and loop.loop_pos == 0.0
                    and math.isclose(loop.wet, 1.0, abs_tol=0.001)
                    and math.isclose(loop.pan_1, 0.0, abs_tol=0.001)
                    and math.isclose(loop.pan_2, 1.0, abs_tol=0.001)
                    and not loop.mute_quantized
                    and not loop.overdub_quantized
                    and math.isclose(loop.rec_thresh, 0.0, abs_tol=0.001)
                    and loop.autoset_latency
                    for loop in snapshot.loops
                )
                if valid:
                    break
                remaining = deadline - self.monotonic()
                if remaining <= 0.0:
                    raise LooperControlError(
                        "SooperLooper n’a pas confirmé la configuration de "
                        "démarrage des pistes."
                    )
                self.sleep(min(RECONCILE_POLL_INTERVAL, remaining))

            self._mode = MULTI
            self._initialized = True
            self._reservations.clear()
            self._last_dispatch_at.clear()
            self._last_clear_at.clear()
            self._next_history = ["undo"] * 4
            self._operation_active = [False] * 4
            return self._serialize_status(snapshot)

    def persist_runtime_state(
        self,
        *,
        sooperlooper_pid: int | None = None,
        sooperlooper_start_time: int | None = None,
    ) -> None:
        with self._runtime_session_critical_section():
            self._persist_runtime_state_locked(
                sooperlooper_pid=sooperlooper_pid,
                sooperlooper_start_time=sooperlooper_start_time,
            )

    @contextmanager
    def _runtime_session_critical_section(
        self,
        path: Path | None = None,
    ) -> Iterator[None]:
        path = path or self._runtime_state_path
        if path is None:
            yield
            return
        try:
            with runtime_session_state_lock(path):
                yield
        except OSError as exc:
            raise LooperControlError(
                f"Impossible de verrouiller l’état runtime Looper-Pi {path}: "
                f"{exc}"
            ) from exc

    @contextmanager
    def _runtime_mutation_critical_section(self) -> Iterator[None]:
        with self._lock:
            with self._runtime_session_critical_section():
                self._validate_runtime_state_generation()
                yield

    def _persist_runtime_state_locked(
        self,
        *,
        sooperlooper_pid: int | None = None,
        sooperlooper_start_time: int | None = None,
    ) -> None:
        identity = self._validate_runtime_state_generation(
            sooperlooper_pid=sooperlooper_pid,
            sooperlooper_start_time=sooperlooper_start_time,
        )
        if identity is None:
            return
        path, pid, start_time = identity
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            temporary.write_text(
                json.dumps(
                    {
                        "mode": self._mode,
                        "sync_enabled": self._desired_sync_enabled,
                        "sooperlooper_pid": pid,
                        "sooperlooper_start_time": start_time,
                    },
                    separators=(",", ":"),
                ) + "\n",
                encoding="utf-8",
            )
            os.replace(temporary, path)
            self._runtime_sooperlooper_pid = pid
            self._runtime_sooperlooper_start_time = start_time
        except OSError as exc:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
            raise LooperControlError(
                f"Impossible d’enregistrer l’état runtime Looper-Pi : {exc}"
            ) from exc

    def hydrate_runtime_session_state(
        self,
        path: Path,
        *,
        proc_root: Path = Path("/proc"),
    ) -> tuple[str, bool, int, int]:
        with self._lock:
            with self._runtime_session_critical_section(path):
                mode, sync_enabled, pid, start_time = (
                    read_runtime_session_state(path)
                )
                if not runtime_sooperlooper_matches(
                    pid,
                    start_time,
                    proc_root=proc_root,
                ):
                    raise LooperControlError(
                        "Le fichier runtime ne correspond plus au backend actif."
                    )
                if not runtime_sooperlooper_matches(
                    pid,
                    start_time,
                    proc_root=proc_root,
                ):
                    raise LooperControlError(
                        "Le backend SooperLooper a changé pendant "
                        "l’initialisation du contrôleur Web."
                    )
                self._runtime_state_path = path
                self._runtime_sooperlooper_pid = pid
                self._runtime_sooperlooper_start_time = start_time
                self._runtime_state_error = None
                self._mode = mode
                self._desired_sync_enabled = sync_enabled
                return mode, sync_enabled, pid, start_time

    def _validate_runtime_state_generation(
        self,
        *,
        sooperlooper_pid: int | None = None,
        sooperlooper_start_time: int | None = None,
    ) -> tuple[Path, int, int] | None:
        path = self._runtime_state_path
        if path is None:
            if sooperlooper_pid is not None or sooperlooper_start_time is not None:
                raise LooperControlError(
                    "XDG_RUNTIME_DIR est requis pour publier l’état backend."
                )
            return
        pid = (
            sooperlooper_pid
            if sooperlooper_pid is not None
            else self._runtime_sooperlooper_pid
        )
        start_time = (
            sooperlooper_start_time
            if sooperlooper_start_time is not None
            else self._runtime_sooperlooper_start_time
        )
        if (
            type(pid) is not int
            or pid <= 0
            or type(start_time) is not int
            or start_time < 0
        ):
            raise LooperControlError(
                "L’identité SooperLooper du fichier runtime n’est pas disponible."
            )
        identity_is_explicit = (
            sooperlooper_pid is not None
            and sooperlooper_start_time is not None
        )
        process_is_active = runtime_sooperlooper_matches(pid, start_time)
        current_identity: tuple[int, int] | None = None
        if path.exists():
            try:
                _, _, current_pid, current_start_time = (
                    read_runtime_session_state(path)
                )
            except LooperControlError as exc:
                raise LooperControlError(
                    "Impossible de valider la génération backend avant "
                    "l’écriture de l’état runtime."
                ) from exc
            current_identity = (current_pid, current_start_time)
        if not process_is_active:
            if current_identity is not None and current_identity != (
                pid,
                start_time,
            ):
                raise LooperControlError(
                    "Refus d’écraser l’état runtime d’une génération "
                    "SooperLooper plus récente."
                )
            raise LooperControlError(
                "L’identité SooperLooper du contrôleur n’est plus active."
            )
        if (
            current_identity is not None
            and current_identity != (pid, start_time)
        ):
            raise LooperControlError(
                "Refus d’écraser l’état runtime d’une génération "
                "SooperLooper plus récente."
            )
        if not identity_is_explicit and current_identity is None:
            raise LooperControlError(
                "L’état runtime de la génération SooperLooper actuelle "
                "n’est pas disponible."
            )
        return path, pid, start_time

    def set_mode(self, mode: str) -> dict[str, object]:
        if mode not in MODES:
            raise ValueError("Le mode doit être SINGLE ou MULTI.")
        with self._runtime_mutation_critical_section():
            if mode == MULTI and not self._initialized:
                snapshot = self._read_valid_snapshot()
                snapshot = self._wait_for_stable_snapshot(snapshot)
                if self._sync_reconciliation_pending:
                    snapshot = self._reconcile_sync_preference(snapshot)
                self._mode = MULTI
                self._initialized = True
                self._reconcile_reservations(snapshot)
                self._reconcile_history(snapshot)
                result = self._serialize_status(snapshot)
                self._persist_runtime_state_locked()
                return result

            snapshot = self._prepare_snapshot()
            self._reconcile_reservations(snapshot)
            self._reconcile_history(snapshot)
            if mode == SINGLE:
                self._ensure_single_mode_available(
                    snapshot,
                    requested_loop=None,
                )
                snapshot = self._reconcile_single_audibility(snapshot)
            self._mode = mode
            result = self._serialize_status(snapshot)
            self._persist_runtime_state_locked()
            return result

    def set_sync_enabled(self, enabled: object) -> dict[str, object]:
        if type(enabled) is not bool:
            raise ValueError("L’état SYNC doit être un booléen.")
        if not self._sync_change_lock.acquire(blocking=False):
            raise LooperActionConflict("Une modification SYNC est déjà en cours.")
        try:
            with self._runtime_mutation_critical_section():
                self._sync_ambiguous = False
                snapshot = self._read_valid_snapshot()
                if any(
                    loop.state in {2, 5}
                    or self._is_transition_pending(loop)
                    for loop in snapshot.loops
                ):
                    raise LooperActionConflict(
                        "SYNC ne peut pas changer pendant REC, OVERDUB ou "
                        "une transition SooperLooper."
                    )
                try:
                    snapshot = self._ensure_sync_configuration(
                        snapshot,
                        enabled=enabled,
                    )
                except (LooperControlError, SooperLooperError) as exc:
                    self._sync_reconciliation_pending = False
                    self._sync_operation_error = str(exc)
                    self._sync_ambiguous = True
                    try:
                        snapshot = self._read_valid_snapshot()
                    except (LooperControlError, SooperLooperError):
                        pass
                    raise
                self._desired_sync_enabled = enabled
                self._sync_reconciliation_pending = False
                self._sync_ambiguous = False
                self._sync_operation_error = None
                self._sync_persistence_error = None
                self._reconcile_reservations(snapshot)
                self._reconcile_history(snapshot)
                result = self._serialize_status(snapshot)
                self._persist_runtime_state_locked()
                return result
        finally:
            self._sync_change_lock.release()

    def set_volume(
        self,
        loop_index: int,
        volume_percent: object,
    ) -> dict[str, object]:
        if type(loop_index) is not int or not 0 <= loop_index < 4:
            raise ValueError("L’index de piste doit être compris entre 0 et 3.")
        if (
            isinstance(volume_percent, bool)
            or not isinstance(volume_percent, (int, float))
        ):
            raise ValueError("Le volume doit être numérique.")
        volume = float(volume_percent)
        if not math.isfinite(volume) or not 0.0 <= volume <= 100.0:
            raise ValueError("Le volume doit être compris entre 0 et 100 %.")
        return self._set_loop_controls(
            loop_index,
            {"wet": volume / 100.0},
        )

    def set_pan(
        self,
        loop_index: int,
        position: object,
    ) -> dict[str, object]:
        if type(loop_index) is not int or not 0 <= loop_index < 4:
            raise ValueError("L’index de piste doit être compris entre 0 et 3.")
        pan_1, pan_2 = pan_position_to_controls(position)
        return self._set_loop_controls(
            loop_index,
            {"pan_1": pan_1, "pan_2": pan_2},
        )

    def _set_loop_controls(
        self,
        loop_index: int,
        controls: dict[str, float],
    ) -> dict[str, object]:
        with self._runtime_mutation_critical_section():
            self._read_valid_snapshot()
            self.client.set_controls(loop_index, controls)
            deadline = self.monotonic() + 1.0
            snapshot: SooperLooperStatus | None = None
            while self.monotonic() < deadline:
                snapshot = self._read_valid_snapshot()
                loop = snapshot.loops[loop_index]
                actual = {
                    "wet": loop.wet,
                    "pan_1": loop.pan_1,
                    "pan_2": loop.pan_2,
                }
                if all(
                    math.isclose(
                        actual[control],
                        expected,
                        rel_tol=0.0,
                        abs_tol=0.002,
                    )
                    for control, expected in controls.items()
                ):
                    return self._serialize_status(snapshot)
                self.sleep(min(0.03, deadline - self.monotonic()))
            assert snapshot is not None
            raise LooperControlError(
                f"SooperLooper n’a pas confirmé les contrôles de la piste "
                f"{loop_index + 1}."
            )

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

        with self._runtime_mutation_critical_section():
            snapshot = self._read_valid_snapshot()
            preview = snapshot.loops[loop_index]
            empty_record_request = (
                button == "primary"
                and gesture == "short"
                and preview.state in {0, 20}
                and preview.loop_len <= 0.0
            )
            if self._engine_transition_pending(preview):
                raise LooperActionConflict(
                    "Une transition SooperLooper est en attente; "
                    "attendez sa confirmation avant une autre commande."
                )
            initial_transfer_source: LoopStatus | None = None
            if empty_record_request and self._mode == SINGLE:
                if any(
                    self._is_transition_pending(loop)
                    for loop in snapshot.loops
                ):
                    self._single_transfer_source(snapshot, loop_index)
                snapshot = self._wait_for_stable_snapshot(snapshot)
                if self._sync_reconciliation_pending:
                    snapshot = self._reconcile_sync_preference(snapshot)
                initial_transfer_source = self._single_transfer_source(
                    snapshot,
                    loop_index,
                )
            snapshot = self._prepare_snapshot(
                snapshot=snapshot,
                sync_configured=(
                    empty_record_request and self._mode == SINGLE
                ),
            )
            preview = snapshot.loops[loop_index]
            if button == "primary" and gesture == "short" and preview.state == 4:
                self._ensure_single_mode_available(snapshot, loop_index)
            self._reconcile_reservations(snapshot)
            self._reconcile_history(snapshot)
            loop = snapshot.loops[loop_index]
            transfer_source_index: int | None = None
            if empty_record_request and self._mode == SINGLE:
                transfer_source = self._single_transfer_source(
                    snapshot,
                    loop_index,
                )
                initial_source_index = (
                    None
                    if initial_transfer_source is None
                    else initial_transfer_source.index
                )
                current_source_index = (
                    None if transfer_source is None else transfer_source.index
                )
                if current_source_index != initial_source_index:
                    raise LooperActionConflict(
                        "L’état des pistes a changé pendant la préparation du "
                        "transfert REC; aucune commande n’a été envoyée."
                    )
                if transfer_source is not None:
                    transfer_source_index = transfer_source.index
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
                    if (
                        command == "record"
                        and reserve_target == 2
                        and empty_record_request
                        and self._mode == SINGLE
                    ):
                        if transfer_source_index is None:
                            self._ensure_single_mode_available(
                                snapshot,
                                loop_index,
                            )
                        else:
                            command = "record_exclusive"
                    else:
                        self._ensure_single_mode_available(snapshot, loop_index)

            if self._mode == SINGLE:
                if command == "record_exclusive":
                    preferred_loop = transfer_source_index
                else:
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

            prearm_candidate = (
                command in {"record", "record_exclusive"}
                and reserve_target == 2
                and empty_record_request
                and loop.sync
                and loop.quantize == 1
                and math.isclose(
                    snapshot.sync_source,
                    -1.0,
                    abs_tol=0.001,
                )
            )
            prearmed_record = False
            if prearm_candidate:
                prearmed_record = self._prepare_transport_for_prearmed_record()
            if (
                command in {"record", "record_exclusive"}
                and reserve_target == 2
                and not prearm_candidate
            ):
                self._ensure_transport_rolling()
            elif command == "mute_off" and loop.sync and loop.mute_quantized:
                if math.isclose(snapshot.sync_source, -1.0, abs_tol=0.001):
                    self._ensure_transport_rolling()

            if transfer_source_index is not None:
                latest_snapshot = self._read_valid_snapshot()
                self._reconcile_reservations(latest_snapshot)
                latest_source = self._single_transfer_source(
                    latest_snapshot,
                    loop_index,
                )
                if (
                    latest_source is None
                    or latest_source.index != transfer_source_index
                    or latest_snapshot.loops[loop_index].state not in {0, 20}
                    or latest_snapshot.loops[loop_index].loop_len > 0.0
                ):
                    raise LooperActionConflict(
                        "Les états ont changé avant record_exclusive; "
                        "aucune commande n’a été envoyée."
                    )
                snapshot = latest_snapshot

            if prearmed_record:
                self._arm_prepared_record(loop_index, command)
            else:
                self.client.hit(loop_index, command)
            sent_at = self.monotonic()

            if prearmed_record:
                transport_start_attempted = False
                try:
                    self._wait_for_prearmed_record(loop_index)
                    transport_start_attempted = True
                    self._ensure_transport_rolling("start")
                    self._wait_for_recording_confirmation(loop_index)
                except (LooperControlError, SooperLooperError) as exc:
                    recovered = (
                        command == "record_exclusive"
                        and transport_start_attempted
                        and self._recover_prearmed_exclusive_after_start_error(
                            loop_index,
                        )
                    )
                    if not recovered:
                        rollback_error: Exception | None = None
                        try:
                            self._cancel_prearmed_record(
                                loop_index,
                                stop_transport=transport_start_attempted,
                            )
                        except (
                            LooperControlError,
                            SooperLooperError,
                        ) as cancellation_exc:
                            rollback_error = cancellation_exc
                        detail = (
                            f" Échec de l’annulation : {rollback_error}"
                            if rollback_error is not None
                            else " L’armement REC a été annulé."
                        )
                        raise LooperControlError(
                            f"Le premier REC synchronisé n’a pas pu démarrer : "
                            f"{exc}.{detail}"
                        ) from exc

            if reserve_target is not None:
                self._reservations[loop_index] = (
                    reserve_target,
                    sent_at,
                    False,
                )
            if transfer_source_index is not None:
                self._reservations[transfer_source_index] = (
                    4,
                    sent_at,
                    False,
                )
                self._last_dispatch_at[transfer_source_index] = sent_at
            self._last_dispatch_at[loop_index] = sent_at
            if is_clear:
                self._last_clear_at[loop_index] = sent_at
            if next_history is not None:
                self._next_history[loop_index] = next_history
            elif command in {"record", "record_exclusive", "overdub"}:
                self._next_history[loop_index] = "undo"
            elif command == "undo_all":
                self._next_history[loop_index] = "redo"

            transfer_confirmed = False
            if transfer_source_index is not None:
                snapshot = self._wait_for_transfer_confirmation(
                    transfer_source_index,
                    loop_index,
                )
                try:
                    snapshot = self._reconcile_single_audibility(
                        snapshot,
                        preferred_loop=loop_index,
                    )
                except LooperControlError as exc:
                    raise LooperControlError(
                        "record_exclusive a été confirmé, mais l’audibilité "
                        "SINGLE n’a pas pu être réconciliée; aucune restauration "
                        f"automatique n’a été tentée. {exc}"
                    ) from exc
                source_after = snapshot.loops[transfer_source_index]
                target_after = snapshot.loops[loop_index]
                if (
                    source_after.state not in {10, 20}
                    or target_after.state != 2
                    or self._engine_transition_pending(source_after)
                    or self._engine_transition_pending(target_after)
                ):
                    raise LooperControlError(
                        "Transfert record_exclusive envoyé, mais les états "
                        "finaux SINGLE ne sont pas confirmés; aucune seconde "
                        "commande n’a été envoyée."
                    )
                self._reconcile_reservations(snapshot)
                self._reconcile_history(snapshot)
                transfer_confirmed = True

            message = (
                f"Commande native {command} envoyée; "
                "attente de confirmation de l’état SooperLooper."
            )
            if transfer_confirmed:
                message = (
                    f"Transfert record_exclusive confirmé : la piste "
                    f"{transfer_source_index + 1} a terminé son opération et "
                    f"est muette en lecture interne; la piste {loop_index + 1} "
                    "est en REC."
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
            or type(snapshot.eighth_per_cycle) is not int
            or not 1 <= snapshot.eighth_per_cycle <= 2048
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
                or type(loop.playback_sync) is not bool
                or type(loop.relative_sync) is not bool
                or type(loop.round_mode) is not bool
                or type(loop.autoset_latency) is not bool
                or type(loop.quantize) is not int
                or loop.quantize not in range(4)
                or isinstance(loop.rec_thresh, bool)
                or not isinstance(loop.rec_thresh, (int, float))
                or not math.isfinite(float(loop.rec_thresh))
                or not 0.0 <= loop.rec_thresh <= 1.0
                or type(loop.round_integer_tempo) is not bool
                or type(loop.overdub_quantized) is not bool
                or type(loop.channel_count) is not int
                or loop.channel_count != 2
                or isinstance(loop.wet, bool)
                or not isinstance(loop.wet, (int, float))
                or not math.isfinite(float(loop.wet))
                or not 0.0 <= loop.wet <= 1.0
                or isinstance(loop.pan_1, bool)
                or not isinstance(loop.pan_1, (int, float))
                or not math.isfinite(float(loop.pan_1))
                or not 0.0 <= loop.pan_1 <= 1.0
                or isinstance(loop.pan_2, bool)
                or not isinstance(loop.pan_2, (int, float))
                or not math.isfinite(float(loop.pan_2))
                or not 0.0 <= loop.pan_2 <= 1.0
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
        sync_configured: bool = False,
        strict_sync: bool = True,
    ) -> SooperLooperStatus:
        if snapshot is None:
            snapshot = self._read_valid_snapshot()
        snapshot = self._wait_for_stable_snapshot(snapshot)
        if (
            not sync_configured
            and self._desired_sync_enabled is not None
            and not self._sync_ambiguous
        ):
            snapshot = self._reconcile_sync_preference(
                snapshot,
                strict=strict_sync,
            )
        if not self._initialized:
            if self._mode == SINGLE:
                snapshot = self._reconcile_single_audibility(snapshot)
            self._initialized = True
        return snapshot

    @staticmethod
    def _sync_configuration_matches(
        snapshot: SooperLooperStatus,
        eighth_per_cycle: int,
        enabled: bool,
    ) -> bool:
        if not enabled:
            return (
                math.isclose(snapshot.sync_source, 0.0, abs_tol=0.001)
                and all(
                    not loop.sync
                    and not loop.playback_sync
                    and loop.quantize == 0
                    and not loop.relative_sync
                    and not loop.round_mode
                    for loop in snapshot.loops
                )
            )
        if (
            not math.isclose(snapshot.sync_source, -1.0, abs_tol=0.001)
            or snapshot.eighth_per_cycle != eighth_per_cycle
        ):
            return False
        return all(
            loop.sync
            and loop.playback_sync
            and loop.quantize == 1
            and not loop.relative_sync
            and not loop.round_mode
            for loop in snapshot.loops
        )

    @staticmethod
    def confirmed_sync_state(snapshot: SooperLooperStatus) -> str:
        all_on = (
            math.isclose(snapshot.sync_source, -1.0, abs_tol=0.001)
            and all(
                loop.sync
                and loop.playback_sync
                and loop.quantize == 1
                and not loop.relative_sync
                and not loop.round_mode
                for loop in snapshot.loops
            )
        )
        all_off = (
            math.isclose(snapshot.sync_source, 0.0, abs_tol=0.001)
            and all(
                not loop.sync
                and not loop.playback_sync
                and loop.quantize == 0
                and not loop.relative_sync
                and not loop.round_mode
                for loop in snapshot.loops
            )
        )
        if all_on:
            return "on"
        if all_off:
            return "off"
        return "mixed"

    def _ensure_sync_configuration(
        self,
        snapshot: SooperLooperStatus,
        *,
        enabled: bool | None = None,
    ) -> SooperLooperStatus:
        target_enabled = (
            self._desired_sync_enabled if enabled is None else enabled
        )
        if target_enabled is None:
            return snapshot
        if target_enabled:
            transport = self._transport_status()
            self._validate_transport_status(transport)
            eighth_per_cycle = jack_bar_eighths(
                transport["beats_per_bar"],
                transport["beat_type"],
            )
        else:
            eighth_per_cycle = snapshot.eighth_per_cycle
        if self._sync_configuration_matches(
            snapshot,
            eighth_per_cycle,
            target_enabled,
        ):
            return snapshot

        self.client.apply_sync_configuration(
            snapshot,
            eighth_per_cycle,
            enabled=target_enabled,
        )
        deadline = self.monotonic() + 1.0
        while self.monotonic() < deadline:
            snapshot = self._read_valid_snapshot()
            if self._sync_configuration_matches(
                snapshot,
                eighth_per_cycle,
                target_enabled,
            ):
                return snapshot
            self.sleep(min(0.03, deadline - self.monotonic()))
        raise LooperControlError(
            "SooperLooper n’a pas confirmé la configuration synchronisée JACK."
        )

    def _reconcile_sync_preference(
        self,
        snapshot: SooperLooperStatus,
        *,
        strict: bool = True,
    ) -> SooperLooperStatus:
        desired = self._desired_sync_enabled
        if desired is None or self._sync_ambiguous:
            self._sync_reconciliation_pending = False
            return snapshot
        state = self.confirmed_sync_state(snapshot)
        if state == "mixed":
            self._sync_reconciliation_pending = False
            if self._sync_operation_error is None:
                self._sync_operation_error = (
                    "Configuration SYNC OSC mixte entre les pistes."
                )
            if strict:
                raise LooperControlError(self._sync_operation_error)
            return snapshot
        try:
            snapshot = self._ensure_sync_configuration(
                snapshot,
                enabled=desired,
            )
        except (LooperControlError, SooperLooperError) as exc:
            self._sync_reconciliation_pending = False
            self._sync_operation_error = str(exc)
            if strict:
                raise
            try:
                return self._read_valid_snapshot()
            except (LooperControlError, SooperLooperError):
                raise exc
        self._sync_reconciliation_pending = False
        self._sync_operation_error = None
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

    def _wait_for_transfer_confirmation(
        self,
        source_index: int,
        target_index: int,
    ) -> SooperLooperStatus:
        deadline = self.monotonic() + RECONCILE_TIMEOUT
        while True:
            try:
                snapshot = self._read_valid_snapshot()
            except (LooperControlError, SooperLooperError) as exc:
                raise LooperControlError(
                    "record_exclusive a été envoyé, mais la relecture OSC "
                    f"n’a pas permis de confirmer le transfert: {exc}; "
                    "aucune seconde commande n’a été envoyée."
                ) from exc

            source = snapshot.loops[source_index]
            target = snapshot.loops[target_index]
            source_stable_playing = (
                source.state == 4
                and not self._engine_transition_pending(source)
            )
            target_stable_recording = (
                target.state == 2
                and not self._engine_transition_pending(target)
            )
            target_waiting_to_start = (
                target.state == 1
                and target.waiting
                and target.next_state in {-1, 2}
            )

            if (
                target.state == 2
                and source.state in {2, 3, 5}
            ):
                raise LooperControlError(
                    "record_exclusive a révélé deux pistes simultanément "
                    "engagées; aucune autre commande n’a été envoyée."
                )
            if source_stable_playing and (
                target_stable_recording or target_waiting_to_start
            ):
                return snapshot

            remaining = deadline - self.monotonic()
            if remaining <= 0.0:
                raise LooperControlError(
                    "Délai dépassé après record_exclusive sans confirmation "
                    "des états source/cible; aucune seconde commande n’a été "
                    "envoyée."
                )
            self.sleep(min(RECONCILE_POLL_INTERVAL, remaining))

    def _single_transfer_source(
        self,
        snapshot: SooperLooperStatus,
        target_index: int,
    ) -> LoopStatus | None:
        pending = [
            loop
            for loop in snapshot.loops
            if self._is_transition_pending(loop)
        ]
        if pending:
            indices = ", ".join(str(loop.index + 1) for loop in pending)
            raise LooperActionConflict(
                "Transfert REC refusé : une transition SooperLooper est en "
                f"cours sur la ou les pistes {indices}; aucune commande OSC "
                "n’a été envoyée."
            )

        sources = [
            loop
            for loop in snapshot.loops
            if loop.index != target_index and loop.state in OPERATION_STATES
        ]
        if len(sources) > 1:
            raise LooperActionConflict(
                "Transfert REC refusé : plusieurs pistes sont en REC/OVERDUB; "
                "aucune source ne sera choisie arbitrairement."
            )
        if not sources:
            return None

        additional_operations = [
            loop
            for loop in snapshot.loops
            if loop.index != target_index
            and loop.index != sources[0].index
            and loop.state in EXCLUSIVE_FINISH_STATES
        ]
        if additional_operations:
            indices = ", ".join(
                str(loop.index + 1) for loop in additional_operations
            )
            raise LooperActionConflict(
                "Transfert REC refusé : record_exclusive interromprait aussi "
                f"une autre opération sur les pistes {indices}."
            )

        source = sources[0]
        target = snapshot.loops[target_index]
        self._validate_transfer_sync(source, target, snapshot)
        return source

    def _validate_transfer_sync(
        self,
        source: LoopStatus,
        target: LoopStatus,
        snapshot: SooperLooperStatus,
    ) -> None:
        if source.sync != target.sync:
            raise LooperActionConflict(
                "Transfert REC refusé : Sync diffère entre la source et la "
                "cible; les frontières de transition ne sont pas garanties."
            )

        if not source.sync:
            if target.rec_thresh > 0.0:
                raise LooperActionConflict(
                    "Transfert REC refusé : le seuil REC de la cible peut "
                    "retarder son démarrage après la fin de la source."
                )
            if source.state == 2 and source.round_integer_tempo:
                raise LooperActionConflict(
                    "Transfert REC refusé : round_integer_tempo peut retarder "
                    "la fin de la source."
                )
            if (
                source.state == 5
                and source.overdub_quantized
                and source.quantize != 0
            ):
                raise LooperActionConflict(
                    "Transfert REC refusé : l’overdub source attend une "
                    "frontière quantifiée alors que la cible démarrerait "
                    "immédiatement."
                )
            return

        if source.quantize == 0 or source.quantize != target.quantize:
            raise LooperActionConflict(
                "Transfert REC refusé : les réglages Quantize de la source "
                "et de la cible ne définissent pas la même frontière."
            )
        if source.state == 5 and not source.overdub_quantized:
            raise LooperActionConflict(
                "Transfert REC refusé : l’overdub source n’est pas quantifié "
                "et ne peut pas être aligné sur le démarrage de la cible."
            )

        sync_source = round(snapshot.sync_source)
        if not math.isclose(
            snapshot.sync_source,
            sync_source,
            abs_tol=0.001,
        ):
            raise LooperActionConflict(
                "Transfert REC refusé : sync_source n’est pas un index connu."
            )
        if sync_source == 0 or sync_source not in {-3, -2, -1, 1, 2, 3, 4}:
            raise LooperActionConflict(
                "Transfert REC refusé : aucune source de synchronisation "
                "partagée et vérifiable n’est disponible."
            )
        if sync_source > 0:
            sync_loop_index = sync_source - 1
            if sync_loop_index in {source.index, target.index}:
                raise LooperActionConflict(
                    "Transfert REC refusé : la source de synchronisation est "
                    "la piste source ou la piste cible."
                )
            sync_loop = snapshot.loops[sync_loop_index]
            if (
                sync_loop.state != 4
                or sync_loop.loop_len <= 0.0
                or self._is_transition_pending(sync_loop)
            ):
                raise LooperActionConflict(
                    "Transfert REC refusé : la boucle source de synchronisation "
                    "n’est pas en lecture stable."
                )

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

    @classmethod
    def _primary_display_action(cls, loop: LoopStatus) -> str | None:
        try:
            command, reserve_target = cls._primary_short_action(loop)
        except LooperActionConflict:
            return None
        return {
            ("record", 2): "record",
            ("record", 4): "play",
            ("overdub", 5): "overdub",
            ("overdub", 4): "play",
            ("mute_off", 4): "unmute",
        }.get((command, reserve_target))

    def _prepare_transport_for_prearmed_record(self) -> bool:
        with self.transport_lock:
            status = self._transport_status()
            self._validate_transport_status(status)
            if status["state"] == "stopped" and status["running"] is False:
                try:
                    self.transport_request("prepare_play")
                except TransportClientError as exc:
                    raise LooperControlError(str(exc)) from exc
                return True
            if status["state"] == "rolling" and status["running"] is True:
                return False
        self._ensure_transport_rolling()
        return False

    def _arm_prepared_record(
        self,
        loop_index: int,
        command: str,
    ) -> None:
        snapshot = self._read_valid_snapshot()
        loop = snapshot.loops[loop_index]
        if (
            loop.state not in {0, 20}
            or loop.loop_len != 0.0
            or loop.waiting
            or self._engine_transition_pending(loop)
            or not loop.sync
            or not loop.playback_sync
            or loop.quantize != 1
            or not math.isclose(
                snapshot.sync_source,
                -1.0,
                abs_tol=0.001,
            )
        ):
            raise LooperActionConflict(
                "La piste n’est plus vide et synchronisée après la préparation "
                "JACK; aucune commande REC n’a été envoyée."
            )
        self.client.hit(loop_index, command)

    def _wait_for_prearmed_record(
        self,
        loop_index: int,
    ) -> SooperLooperStatus:
        deadline = self.monotonic() + RECONCILE_TIMEOUT
        while True:
            snapshot = self._read_valid_snapshot()
            loop = snapshot.loops[loop_index]
            if loop.state == 1 and loop.waiting and loop.loop_len == 0.0:
                return snapshot
            remaining = deadline - self.monotonic()
            if remaining <= 0.0:
                raise LooperControlError(
                    "SooperLooper n’a pas confirmé l’armement REC en WaitStart."
                )
            self.sleep(min(RECONCILE_POLL_INTERVAL, remaining))

    def _wait_for_recording_confirmation(
        self,
        loop_index: int,
    ) -> SooperLooperStatus:
        deadline = self.monotonic() + RECONCILE_TIMEOUT
        while True:
            snapshot = self._read_valid_snapshot()
            loop = snapshot.loops[loop_index]
            if loop.state == 2 and not self._engine_transition_pending(loop):
                return snapshot
            remaining = deadline - self.monotonic()
            if remaining <= 0.0:
                raise LooperControlError(
                    "SooperLooper n’a pas confirmé le passage REC en Recording."
                )
            self.sleep(min(RECONCILE_POLL_INTERVAL, remaining))

    def _recover_prearmed_exclusive_after_start_error(
        self,
        loop_index: int,
    ) -> bool:
        try:
            transport = self._transport_status()
            self._validate_transport_status(transport)
        except LooperControlError as exc:
            raise LooperControlError(
                "L’état JACK est inconnu après l’échec de réponse start; "
                "aucun rollback destructif n’a été tenté."
            ) from exc

        if (
            transport["state"] == "stopped"
            and transport["running"] is False
        ):
            return False
        if (
            transport["state"] != "rolling"
            or transport["running"] is not True
        ):
            raise LooperControlError(
                "L’état JACK est transitoire après l’échec de réponse start; "
                "aucun rollback destructif n’a été tenté."
            )

        try:
            self._wait_for_recording_confirmation(loop_index)
        except (LooperControlError, SooperLooperError) as exc:
            raise LooperControlError(
                "JACK tourne après l’échec de réponse start, mais le REC de la "
                "piste cible n’a pas été confirmé; contenu conservé et état "
                "signalé."
            ) from exc
        return True

    def _cancel_prearmed_record(
        self,
        loop_index: int,
        *,
        stop_transport: bool,
    ) -> None:
        if stop_transport:
            try:
                self.transport_request("stop")
            except TransportClientError as exc:
                raise LooperControlError(
                    "JACK n’a pas pu être arrêté; aucun nettoyage destructif "
                    f"n’a été tenté : {exc}"
                ) from exc

        try:
            transport = self._transport_status()
            self._validate_transport_status(transport)
            if transport["state"] != "stopped" or transport["running"] is not False:
                raise LooperControlError(
                    "JACK n’est pas confirmé arrêté; aucun nettoyage "
                    f"destructif n’a été tenté (état {transport['state']!r})."
                )
        except (LooperControlError, SooperLooperError) as exc:
            if isinstance(exc, LooperControlError):
                raise
            raise LooperControlError(
                f"État JACK non vérifié pendant l’annulation : {exc}"
            ) from exc

        rollback_error: Exception | None = None
        sync_restore_error: Exception | None = None
        undo_attempted = False
        empty_track_verified = False
        try:
            snapshot = self._read_valid_snapshot()
            loop = snapshot.loops[loop_index]
            if loop.state in {0, 20} and loop.loop_len == 0.0:
                empty_track_verified = True
            elif (
                loop.state != 1
                or not loop.waiting
                or loop.loop_len != 0.0
                or not loop.sync
                or loop.quantize != 1
                or not math.isclose(
                    snapshot.sync_source,
                    -1.0,
                    abs_tol=0.001,
                )
            ):
                raise LooperControlError(
                    "La propriété de l’armement REC ne peut plus être démontrée; "
                    "aucune commande destructive n’a été envoyée."
                )
            else:
                try:
                    transport = self._transport_status()
                    self._validate_transport_status(transport)
                    if (
                        transport["state"] != "stopped"
                        or transport["running"] is not False
                    ):
                        raise LooperControlError(
                            "JACK a changé d’état avant l’annulation; aucune "
                            "commande destructive n’a été envoyée."
                        )
                except (LooperControlError, SooperLooperError) as exc:
                    if isinstance(exc, LooperControlError):
                        raise
                    raise LooperControlError(
                        "État JACK non vérifié avant l’annulation : "
                        f"{exc}"
                    ) from exc
                snapshot = self._read_valid_snapshot()
                loop = snapshot.loops[loop_index]
                if (
                    loop.state != 1
                    or not loop.waiting
                    or loop.loop_len != 0.0
                    or not loop.sync
                    or loop.quantize != 1
                    or not math.isclose(
                        snapshot.sync_source,
                        -1.0,
                        abs_tol=0.001,
                    )
                ):
                    raise LooperControlError(
                        "L’état de la piste a changé juste avant l’annulation; "
                        "aucune commande destructive n’a été envoyée."
                    )
                try:
                    undo_attempted = True
                    self.client.hit(loop_index, "undo_all")
                except SooperLooperError as exc:
                    raise LooperControlError(
                        f"Impossible d’annuler le WaitStart REC : {exc}"
                    ) from exc

                deadline = self.monotonic() + RECONCILE_TIMEOUT
                while True:
                    snapshot = self._read_valid_snapshot()
                    loop = snapshot.loops[loop_index]
                    if (
                        loop.state in {0, 20}
                        and not loop.waiting
                        and loop.loop_len == 0.0
                    ):
                        break
                    remaining = deadline - self.monotonic()
                    if remaining <= 0.0:
                        raise LooperControlError(
                            "L’annulation du WaitStart a été envoyée, mais "
                            "SooperLooper n’a pas confirmé une piste vide."
                        )
                    self.sleep(min(RECONCILE_POLL_INTERVAL, remaining))
        except (LooperControlError, SooperLooperError) as exc:
            rollback_error = exc
        finally:
            if undo_attempted or empty_track_verified:
                try:
                    snapshot = self._read_valid_snapshot()
                    loop = snapshot.loops[loop_index]
                    if not loop.sync:
                        self.client.set_controls(loop_index, {"sync": 1.0})
                        deadline = self.monotonic() + RECONCILE_TIMEOUT
                        while True:
                            snapshot = self._read_valid_snapshot()
                            loop = snapshot.loops[loop_index]
                            if loop.sync:
                                break
                            remaining = deadline - self.monotonic()
                            if remaining <= 0.0:
                                raise LooperControlError(
                                    "SYNC n’a pas été confirmé après le "
                                    "rollback REC."
                                )
                            self.sleep(
                                min(
                                    RECONCILE_POLL_INTERVAL,
                                    remaining,
                                )
                            )
                except (LooperControlError, SooperLooperError) as exc:
                    sync_restore_error = exc

        if rollback_error is not None or sync_restore_error is not None:
            details = []
            if rollback_error is not None:
                details.append(f"annulation: {rollback_error}")
            if sync_restore_error is not None:
                details.append(f"restauration SYNC: {sync_restore_error}")
            raise LooperControlError(
                "Rollback REC incomplet; " + "; ".join(details) + "."
            )

    def _ensure_transport_rolling(self, start_command: str = "play") -> None:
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
                            self.transport_request(start_command)
                        except TransportClientError as exc:
                            raise LooperControlError(str(exc)) from exc
                        play_requested = True
                        status = self._transport_status()
                        self._validate_transport_status(status)
                        continue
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
                        "le REC n’a pas été confirmé."
                    )
                self.sleep(min(interval, remaining))
                status = self._transport_status()
                self._validate_transport_status(status)

    def _transport_status(self) -> dict[str, object]:
        try:
            return self.transport_request("status")
        except TransportClientError as exc:
            raise LooperControlError(
                f"Transport JACK indisponible; action REC bloquée. {exc}"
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
                    "action REC bloquée."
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
            peak_meter_amplitude = (
                None if snapshot.peak_meter_error else loop.out_peak_meter
            )
            peak_meter_db = amplitude_to_db(peak_meter_amplitude)
            if peak_meter_db is None:
                track["out_peak_meter"] = None
            else:
                track["out_peak_meter"] = peak_meter_amplitude
            track["out_peak_meter_db"] = peak_meter_db
            for control in (
                "quantize",
                "rec_thresh",
                "round_integer_tempo",
                "overdub_quantized",
            ):
                track.pop(control)
            track["state_name"] = STATE_NAMES.get(
                loop.state, f"unknown ({loop.state})"
            )
            track["next_state_name"] = STATE_NAMES.get(
                loop.next_state, f"unknown ({loop.next_state})"
            )
            track["transition_pending"] = self._is_transition_pending(loop)
            track["primary_action"] = self._primary_display_action(loop)
            track["next_history"] = self._next_history[loop.index]
            track["volume_percent"] = loop.wet * 100.0
            track["pan_position"] = pan_controls_to_position(
                loop.pan_1,
                loop.pan_2,
            )
            tracks.append(track)
        sync_state = self.confirmed_sync_state(snapshot)
        sync_error = self._sync_operation_error
        if sync_state == "on":
            try:
                transport = self._transport_status()
                self._validate_transport_status(transport)
                expected_eighths = jack_bar_eighths(
                    transport["beats_per_bar"],
                    transport["beat_type"],
                )
                if snapshot.eighth_per_cycle != expected_eighths:
                    sync_state = "mixed"
            except (LooperControlError, ValueError) as exc:
                sync_state = "unknown"
                sync_error = (
                    f"{sync_error}; {exc}" if sync_error else str(exc)
                )
        return {
            "available": True,
            "version": snapshot.version,
            "loop_count": snapshot.loop_count,
            "sync_source": snapshot.sync_source,
            "eighth_per_cycle": snapshot.eighth_per_cycle,
            "sync_enabled": (
                True if sync_state == "on"
                else False if sync_state == "off"
                else None
            ),
            "sync_state": sync_state,
            "desired_sync_enabled": self._desired_sync_enabled,
            "sync_error": sync_error,
            "sync_ambiguous": self._sync_ambiguous,
            "sync_persistence_error": self._sync_persistence_error,
            "peak_meter_error": snapshot.peak_meter_error,
            "mode": self._mode,
            "tracks": tracks,
        }
