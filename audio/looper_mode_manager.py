#!/usr/bin/env python3
"""Central serialized playback mode management for SooperLooper loops."""

from __future__ import annotations

import threading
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
            status = client.status()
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
                keep = min(
                    (loop["index"] for loop in playing),
                    default=None,
                )
                for loop in status["loops"]:
                    if keep is not None and loop["index"] != keep:
                        client.hit(loop["index"], "mute_on")
            settings["play_mode"] = mode
            self._save_settings(settings)
            return {"play_mode": mode, "confirmed": True}

    def select(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            status = client.status()
            loop = next(
                (item for item in status["loops"] if item["index"] == loop_index),
                None,
            )
            if loop is None:
                raise ValueError("Loop index is unavailable.")
            settings = self._load_settings()
            if settings["play_mode"] == "single":
                for item in status["loops"]:
                    if item["index"] != loop_index:
                        client.hit(item["index"], "mute_on")
            client.hit(loop_index, "mute_off")
            return {"selected": loop_index, "confirmed": True}

    def play(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            settings = self._load_settings()
            status = client.status()
            loop = next(
                (item for item in status["loops"] if item["index"] == loop_index),
                None,
            )
            if loop is None:
                raise ValueError("Loop index is unavailable.")
            if settings["play_mode"] == "single":
                for item in status["loops"]:
                    if item["index"] != loop_index:
                        client.hit(item["index"], "mute_on")
            client.hit(loop_index, "mute_off")
            return {"playing": loop_index, "confirmed": True}

    def record(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            settings = self._load_settings()
            status = client.status()
            if settings["play_mode"] == "single":
                for loop in status["loops"]:
                    if loop["index"] != loop_index:
                        client.hit(loop["index"], "mute_on")
            client.hit(loop_index, "record")
            return {"recording": loop_index, "confirmed": True}

    def overdub(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            settings = self._load_settings()
            status = client.status()
            if settings["play_mode"] == "single":
                for loop in status["loops"]:
                    if loop["index"] != loop_index:
                        client.hit(loop["index"], "mute_on")
            client.hit(loop_index, "overdub")
            return {"overdubbing": loop_index, "confirmed": True}

    def stop(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            client.hit(loop_index, "pause")
            return {"stopped": loop_index, "confirmed": True}

    def mute(self, loop_index: int) -> dict[str, object]:
        with self._lock:
            client = self._factory()
            client.hit(loop_index, "mute")
            return {"muted": loop_index, "confirmed": True}
