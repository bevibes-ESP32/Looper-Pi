#!/usr/bin/env python3
"""Read-only startup checks for the Looper Pi SooperLooper service."""

from __future__ import annotations

import os
import subprocess
import sys
import time
import traceback
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Protocol

from audio_settings import REQUIRED_JACK_STEREO_PORTS
from looper_controller import (
    LooperControlError,
    LooperController,
    runtime_session_state_lock,
    runtime_session_state_path,
)
from sooperlooper_client import (
    OSC_TIMEOUT,
    SOOPERLOOPER_HOST,
    SOOPERLOOPER_PORT,
    SooperLooperClient,
    SooperLooperError,
)
from transport_client import TransportClientError, request_transport
from transport_protocol import DEFAULT_METER, DEFAULT_TEMPO

PREFLIGHT_TIMEOUT = 2.0
JACK_READY_TIMEOUT = 5.0
READY_TIMEOUT = 15.0
READY_POLL_INTERVAL = 0.25
EXPECTED_VERSION = "1.7.8"
EXPECTED_LOOP_COUNT = 4
EXPECTED_CHANNEL_COUNT = 2
PROC_ROOT = Path("/proc")


class GuardConflict(RuntimeError):
    """A durable conflict prevents the service from starting safely."""


class GuardUnavailable(RuntimeError):
    """A dependency or the engine is not ready yet."""


class GuardInternalError(RuntimeError):
    """The guard itself could not complete a required check."""


class SooperLooperStatusLike(Protocol):
    version: str
    loop_count: int
    loops: tuple[object, ...]


class SooperLooperClientLike(Protocol):
    def status(self) -> SooperLooperStatusLike:
        """Return the read-only engine snapshot."""

    def hit(self, loop_index: int, command: str) -> None:
        """Apply a native loop command."""

    def set_controls(
        self,
        loop_index: int,
        controls: dict[str, float],
    ) -> None:
        """Set native loop controls."""

    def apply_sync_configuration(
        self,
        snapshot: SooperLooperStatusLike,
        eighth_per_cycle: int,
        *,
        enabled: bool = True,
    ) -> bool:
        """Apply the expected synchronization profile."""


ClientFactory = Callable[..., SooperLooperClientLike]
TransportRequest = Callable[..., dict[str, object]]
BackendInitializer = Callable[..., LooperController | None]


def _invalidate_runtime_state(path: Path | None) -> None:
    if path is None:
        raise GuardUnavailable(
            "XDG_RUNTIME_DIR est requis pour invalider l'état backend."
        )
    try:
        with runtime_session_state_lock(path):
            path.unlink(missing_ok=True)
    except OSError as exc:
        raise GuardInternalError(
            "Impossible d'invalider l'ancien état runtime "
            f"{path}: {exc}"
        ) from exc


def _validate_boot_transport(
    status: dict[str, object],
    *,
    require_metronome: bool = True,
) -> None:
    if (
        status.get("state") != "stopped"
        or status.get("running") is not False
        or type(status.get("frame")) is not int
        or status["frame"] != 0
        or status.get("tempo") != DEFAULT_TEMPO
        or status.get("meter") != DEFAULT_METER
    ):
        raise GuardUnavailable(
            "Le transport n'est pas confirmé au snapshot de boot demandé : "
            f"{status!r}"
        )
    if require_metronome:
        metronome = status.get("metronome")
        if (
            not isinstance(metronome, dict)
            or metronome.get("enabled") is not False
        ):
            raise GuardUnavailable(
                "Le métronome n'est pas confirmé désactivé au démarrage."
            )


def initialize_backend_defaults(
    client: SooperLooperClientLike,
    *,
    transport_request: TransportRequest = request_transport,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    timeout: float = READY_TIMEOUT,
    runtime_state_path: Path | None = runtime_session_state_path(),
) -> LooperController:
    try:
        transport_request("prepare_play")
        transport_request(
            "set_settings",
            tempo=DEFAULT_TEMPO,
            meter=DEFAULT_METER,
        )
        transport = transport_request("status")
        metronome = transport.get("metronome")
        if not isinstance(metronome, dict):
            raise GuardUnavailable(
                "Le statut du métronome est absent pendant l'initialisation."
            )
        transport_request(
            "set_metronome",
            enabled=False,
            sound=metronome["sound"],
            volume=metronome["volume"],
        )

        controller = LooperController(
            client=client,
            transport_request=transport_request,
            sleep=sleep,
            monotonic=monotonic,
            runtime_state_path=runtime_state_path,
        )
        result = controller.reset_to_startup_defaults(timeout=timeout)
        final_transport = transport_request("status")
        _validate_boot_transport(final_transport)
        if (
            result.get("mode") != "multi"
            or result.get("sync_enabled") is not True
            or result.get("sync_state") != "on"
        ):
            raise GuardUnavailable(
                "Le snapshot SooperLooper final n'est pas MULTI/SYNC ON."
            )
        tracks = result.get("tracks")
        if not isinstance(tracks, list) or len(tracks) != EXPECTED_LOOP_COUNT:
            raise GuardUnavailable(
                "Le snapshot final ne contient pas exactement quatre pistes."
            )
        if any(
            track.get("state") not in {0, 20}
            or track.get("loop_len") != 0.0
            or track.get("loop_pos") != 0.0
            or track.get("volume_percent") != 100.0
            or track.get("pan_position") != 0.5
            for track in tracks
            if isinstance(track, dict)
        ) or any(not isinstance(track, dict) for track in tracks):
            raise GuardUnavailable(
                "Les pistes ne sont pas confirmées vides avec volume/pan de boot."
            )
        return controller
    except GuardUnavailable:
        raise
    except (
        LooperControlError,
        SooperLooperError,
        TransportClientError,
        KeyError,
        OSError,
        TypeError,
        ValueError,
    ) as exc:
        raise GuardUnavailable(
            f"L'initialisation CONFIG du backend a échoué : {exc}"
        ) from exc


def _read_proc_stat_fields(pid: int, proc_root: Path = PROC_ROOT) -> list[str]:
    path = proc_root / str(pid) / "stat"
    try:
        stat = path.read_text(encoding="ascii")
    except (FileNotFoundError, ProcessLookupError):
        raise
    except PermissionError as exc:
        raise GuardInternalError(
            f"Permission refusée pour lire {path} du processus {pid} : {exc}"
        ) from exc
    except OSError as exc:
        raise GuardInternalError(
            f"Impossible de lire {path} du processus {pid} : {exc}"
        ) from exc
    close_parenthesis = stat.rfind(")")
    if close_parenthesis < 0:
        raise GuardInternalError(f"Statut /proc invalide pour le PID {pid}.")
    fields = stat[close_parenthesis + 2 :].split()
    if not fields:
        raise GuardInternalError(f"Statut /proc incomplet pour le PID {pid}.")
    return fields


def _proc_start_time(pid: int, proc_root: Path = PROC_ROOT) -> int:
    try:
        fields = _read_proc_stat_fields(pid, proc_root)
    except (FileNotFoundError, ProcessLookupError) as exc:
        raise GuardUnavailable(f"Le processus SooperLooper {pid} a disparu.") from exc
    if len(fields) <= 19:
        raise GuardInternalError(f"Statut /proc incomplet pour le PID {pid}.")
    try:
        return int(fields[19])
    except ValueError as exc:
        raise GuardInternalError(
            f"Starttime /proc invalide pour le PID {pid}."
        ) from exc


def _same_user_process_pids(
    proc_root: Path = PROC_ROOT,
    uid: int | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    timeout: float = PREFLIGHT_TIMEOUT,
) -> list[int]:
    if uid is None:
        get_effective_uid = getattr(os, "geteuid", None)
        expected_uid = get_effective_uid() if get_effective_uid is not None else None
    else:
        expected_uid = uid
    deadline = monotonic() + timeout
    matches: list[int] = []
    try:
        entries = list(proc_root.iterdir())
    except OSError as exc:
        raise GuardInternalError(f"Impossible d'énumérer {proc_root} : {exc}") from exc
    for entry in entries:
        if monotonic() >= deadline:
            raise GuardInternalError(
                "Le contrôle des processus SooperLooper a dépassé son délai."
            )
        if not entry.name.isdigit():
            continue
        try:
            if expected_uid is not None and entry.stat().st_uid != expected_uid:
                continue
            state = _read_proc_stat_fields(int(entry.name), proc_root)[0]
            if state == "Z":
                continue
            names = {
                (entry / "comm").read_text(encoding="utf-8").strip()
            }
            try:
                names.add((entry / "exe").resolve().name)
            except (FileNotFoundError, ProcessLookupError):
                pass
            except PermissionError as exc:
                raise GuardInternalError(
                    f"Permission refusée pour examiner {entry}/exe : {exc}"
                ) from exc
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError as exc:
            raise GuardInternalError(
                f"Permission refusée pour examiner le processus "
                f"{entry.name} : {exc}"
            ) from exc
        except OSError as exc:
            raise GuardInternalError(
                f"Impossible d'examiner le processus {entry.name} : {exc}"
            ) from exc
        if "sooperlooper" in names:
            matches.append(int(entry.name))
    return sorted(matches)


def _udp_port_inodes(
    port: int = SOOPERLOOPER_PORT,
    proc_root: Path = PROC_ROOT,
) -> set[int]:
    inodes: set[int] = set()
    for relative_path in ("net/udp", "net/udp6"):
        path = proc_root / relative_path
        try:
            lines = path.read_text(encoding="ascii").splitlines()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise GuardInternalError(f"Impossible de lire {path} : {exc}") from exc
        for line in lines[1:]:
            fields = line.split()
            if len(fields) <= 9:
                raise GuardInternalError(f"Entrée socket invalide dans {path}.")
            local_address = fields[1]
            try:
                local_port = int(local_address.rsplit(":", 1)[1], 16)
                inode = int(fields[9])
            except (IndexError, ValueError) as exc:
                raise GuardInternalError(f"Entrée socket invalide dans {path}.") from exc
            if local_port == port:
                inodes.add(inode)
    return inodes


def _pid_socket_inodes(pid: int, proc_root: Path = PROC_ROOT) -> set[int]:
    descriptor_path = proc_root / str(pid) / "fd"
    try:
        descriptors = list(descriptor_path.iterdir())
    except FileNotFoundError as exc:
        raise GuardUnavailable(f"Le processus SooperLooper {pid} a disparu.") from exc
    except OSError as exc:
        raise GuardInternalError(
            f"Impossible d'énumérer les descripteurs du PID {pid} : {exc}"
        ) from exc

    inodes: set[int] = set()
    for descriptor in descriptors:
        try:
            target = os.readlink(descriptor)
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError as exc:
            raise GuardInternalError(
                f"Permission refusée pour le descripteur {descriptor} : {exc}"
            ) from exc
        except OSError as exc:
            raise GuardInternalError(
                f"Impossible de lire le descripteur {descriptor} : {exc}"
            ) from exc
        if target.startswith("socket:[") and target.endswith("]"):
            try:
                inodes.add(int(target[8:-1]))
            except ValueError as exc:
                raise GuardInternalError(
                    f"Descripteur socket invalide pour le PID {pid}: {target}"
                ) from exc
    return inodes


def preflight(
    *,
    proc_root: Path = PROC_ROOT,
    monotonic: Callable[[], float] = time.monotonic,
    timeout: float = PREFLIGHT_TIMEOUT,
    runtime_state_path: Path | None = runtime_session_state_path(),
) -> None:
    _invalidate_runtime_state(runtime_state_path)
    deadline = monotonic() + timeout
    pids = _same_user_process_pids(
        proc_root=proc_root,
        monotonic=monotonic,
        timeout=timeout,
    )
    if pids:
        raise GuardConflict(
            "Une instance SooperLooper existe déjà pour cet utilisateur : "
            + ", ".join(str(pid) for pid in pids)
            + "."
        )
    if monotonic() >= deadline:
        raise GuardInternalError(
            "Le contrôle préalable SooperLooper a dépassé son délai."
        )
    inodes = _udp_port_inodes(proc_root=proc_root)
    if monotonic() >= deadline:
        raise GuardInternalError(
            "Le contrôle préalable SooperLooper a dépassé son délai."
        )
    if inodes:
        raise GuardConflict(
            f"Le port OSC UDP {SOOPERLOOPER_PORT} est déjà occupé "
            f"(inodes : {', '.join(map(str, sorted(inodes)))})."
        )


def jack_ready(
    *,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    timeout: float = JACK_READY_TIMEOUT,
) -> None:
    try:
        result = run(
            ["jack_lsp"],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise GuardUnavailable(
            f"JACK n'a pas répondu dans les {timeout:g} secondes."
        ) from exc
    except OSError as exc:
        raise GuardUnavailable(f"Impossible d'interroger JACK : {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        suffix = f" : {detail}" if detail else ""
        raise GuardUnavailable(
            f"JACK n'est pas disponible (code {result.returncode}){suffix}."
        )
    ports = set(result.stdout.splitlines())
    missing = sorted(REQUIRED_JACK_STEREO_PORTS - ports)
    if missing:
        raise GuardUnavailable(
            "JACK n'expose pas encore les ports stéréo requis : "
            + ", ".join(missing)
            + "."
        )


def _validate_snapshot(snapshot: SooperLooperStatusLike) -> None:
    if snapshot.version != EXPECTED_VERSION:
        raise GuardUnavailable(
            f"SooperLooper répond avec la version {snapshot.version!r}; "
            f"{EXPECTED_VERSION!r} est requise."
        )
    if (
        type(snapshot.loop_count) is not int
        or snapshot.loop_count != EXPECTED_LOOP_COUNT
    ):
        raise GuardUnavailable(
            f"SooperLooper annonce {snapshot.loop_count!r} pistes; "
            f"exactement {EXPECTED_LOOP_COUNT} sont requises."
        )
    loops = snapshot.loops
    if len(loops) != EXPECTED_LOOP_COUNT:
        raise GuardUnavailable(
            f"Le snapshot OSC contient {len(loops)} pistes; "
            f"exactement {EXPECTED_LOOP_COUNT} sont requises."
        )
    for expected_index, loop in enumerate(loops):
        if getattr(loop, "index", None) != expected_index:
            raise GuardUnavailable(
                f"La piste OSC d'index {expected_index} est absente ou mal ordonnée."
            )
        channel_count = getattr(loop, "channel_count", None)
        if (
            type(channel_count) is not int
            or channel_count != EXPECTED_CHANNEL_COUNT
        ):
            raise GuardUnavailable(
                f"La piste {expected_index + 1} a {channel_count!r} canaux; "
                f"exactement {EXPECTED_CHANNEL_COUNT} sont requis."
            )


def _status_phase_timeout(remaining: float) -> float:
    if remaining <= 0.0:
        return 0.0
    return min(OSC_TIMEOUT, max(0.001, remaining / 2.0))


def ready(
    main_pid: int,
    *,
    proc_root: Path = PROC_ROOT,
    client_factory: ClientFactory = SooperLooperClient,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    initializer: BackendInitializer = initialize_backend_defaults,
    runtime_state_path: Path | None = runtime_session_state_path(),
    timeout: float = READY_TIMEOUT,
    poll_interval: float = READY_POLL_INTERVAL,
) -> None:
    _invalidate_runtime_state(runtime_state_path)
    expected_start_time = _proc_start_time(main_pid, proc_root)
    deadline = monotonic() + timeout
    last_error = "SooperLooper n'a pas encore ouvert le port OSC attendu."

    while True:
        remaining = deadline - monotonic()
        if remaining <= 0.0:
            raise GuardUnavailable(
                f"SooperLooper n'est pas prêt dans les {timeout:g} secondes : "
                f"{last_error}"
            )
        if _proc_start_time(main_pid, proc_root) != expected_start_time:
            raise GuardUnavailable(
                f"Le PID principal {main_pid} a été recyclé pendant le contrôle."
            )

        port_inodes = _udp_port_inodes(proc_root=proc_root)
        pid_inodes = _pid_socket_inodes(main_pid, proc_root)
        owned_inodes = port_inodes & pid_inodes
        if port_inodes and port_inodes == owned_inodes:
            phase_timeout = _status_phase_timeout(deadline - monotonic())
            if phase_timeout <= 0.0:
                continue
            client = client_factory(
                host=SOOPERLOOPER_HOST,
                port=SOOPERLOOPER_PORT,
                timeout=phase_timeout,
                enable_peak_meter_updates=False,
            )
            try:
                snapshot = client.status()
                _validate_snapshot(snapshot)
                controller = initializer(
                    client,
                    monotonic=monotonic,
                    sleep=sleep,
                    timeout=max(0.001, deadline - monotonic()),
                    runtime_state_path=runtime_state_path,
                )
            except (
                LooperControlError,
                SooperLooperError,
                GuardUnavailable,
            ) as exc:
                last_error = str(exc)
            else:
                if _proc_start_time(main_pid, proc_root) != expected_start_time:
                    raise GuardUnavailable(
                        f"Le PID principal {main_pid} a été recyclé pendant "
                        "l'initialisation."
                    )
                if monotonic() > deadline:
                    raise GuardUnavailable(
                        "La confirmation OSC est arrivée après le délai de "
                        "démarrage."
                    )
                if controller is not None:
                    try:
                        controller.persist_runtime_state(
                            sooperlooper_pid=main_pid,
                            sooperlooper_start_time=expected_start_time,
                        )
                    except LooperControlError as exc:
                        raise GuardUnavailable(
                            f"État runtime non publié : {exc}"
                        ) from exc
                return
        elif port_inodes:
            last_error = (
                f"UDP {SOOPERLOOPER_PORT} appartient à un autre processus "
                f"(inodes : {', '.join(map(str, sorted(port_inodes)))})."
            )
        remaining = deadline - monotonic()
        if remaining > 0.0:
            sleep(min(poll_interval, remaining))


def _positive_pid(raw: str) -> int:
    try:
        pid = int(raw)
    except ValueError as exc:
        raise GuardInternalError("Le PID principal est invalide.") from exc
    if pid <= 0:
        raise GuardInternalError("Le PID principal est invalide.")
    return pid


def _write_error(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def main(argv: Iterable[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    try:
        if arguments == ["preflight"]:
            preflight()
        elif arguments == ["jack-ready"]:
            jack_ready()
        elif len(arguments) == 2 and arguments[0] == "ready":
            ready(_positive_pid(arguments[1]))
        else:
            raise GuardInternalError(
                "Usage: sooperlooper_service_guard.py "
                "{preflight|jack-ready|ready PID}"
            )
    except GuardConflict as exc:
        _write_error(f"Conflit de démarrage SooperLooper : {exc}")
        return 1
    except GuardUnavailable as exc:
        _write_error(f"SooperLooper indisponible : {exc}")
        return 1
    except GuardInternalError as exc:
        _write_error(f"Erreur interne du garde-fou SooperLooper : {exc}")
        return 255
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return 255
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
