
(() => {
    const csrfToken = document.querySelector('input[name="csrf_token"]').value;
    const serviceStatus = document.getElementById("sooperlooper-status");
    const message = document.getElementById("sooperlooper-message");
    const loops = Array.from(document.querySelectorAll(".looper-track"));
    let polling = false;
    let timer = 0;
    const commandQueues = new Map();
    let playbackQueue = Promise.resolve();
    const controlsInFlight = new Set();
    let statusRevision = 0;
    let commandMessageUntil = 0;
    let commandsInFlight = 0;
    let lastTransitionStatusSeen = null;
    let lastRecordingPlaySequenceSeen = null;
    let hasSeenRecordingPlayResult = false;

    const stateLabels = {
        0: "Arrêté",
        1: "En attente",
        2: "Enregistrement",
        3: "Fin d’enregistrement",
        4: "Lecture",
        5: "Overdub",
        6: "Multiplication",
        7: "Insertion",
        8: "Remplacement",
        9: "Délai",
        10: "Muet",
        11: "Scratch",
        12: "Lecture unique",
        13: "Substitution",
        14: "En pause",
        15: "Effacement",
        16: "Déclenchement",
        17: "Annulation",
        18: "Rétablissement",
        19: "Rétablissement complet",
        20: "Arrêt muet"
    };

    function setServiceStatus(text, className) {
        serviceStatus.textContent = text;
        serviceStatus.className = className;
    }

    function clearLoopRuntimeClasses(card) {
        card.classList.remove(
            "is-playing",
            "is-muted",
            "is-audible",
            "is-pending",
            "is-audibility-unknown"
        );
    }

    function panLabel(value) {
        if (Math.abs(value) < 0.02) return "Centre";
        const direction = value < 0 ? "gauche" : "droite";
        return `${Math.round(Math.abs(value) * 100)}% à ${direction}`;
    }

    for (const help of document.querySelectorAll(".sync-help")) {
        const activate = () => {
            document.querySelectorAll(".sync-help.active").forEach(other => {
                if (other !== help) other.classList.remove("active");
            });
            help.classList.toggle("active");
        };
        help.addEventListener("click", activate);
        help.addEventListener("keydown", event => {
            if (event.key === "Enter" || event.key === " ") {
                event.preventDefault();
                activate();
            }
        });
        help.addEventListener("blur", () => help.classList.remove("active"));
    }

    async function updateStatus() {
        if (polling || document.hidden) return;
        polling = true;
        const revisionAtStart = statusRevision;
        let nextDelay = 1200;
        try {
            const response = await fetch("/sooperlooper/status", {cache: "no-store"});
            const result = await response.json();
            if (revisionAtStart !== statusRevision) return;
            if (!response.ok) throw new Error(result.error || "SooperLooper indisponible.");
            const count = Number(result.loop_count);
            const playMode = document.querySelector(
                `input[name="looper-play-mode"][value="${result.play_mode || "multi"}"]`
            );
            if (playMode && !controlsInFlight.has(playMode)) playMode.checked = true;
            const phraseChange = document.getElementById("phrase-change");
            if (
                phraseChange
                && result.phrase_change
                && !controlsInFlight.has(phraseChange)
            ) {
                phraseChange.value = result.phrase_change;
            }
            const loopSync = document.getElementById("loop-sync");
            if (loopSync && !controlsInFlight.has(loopSync)) {
                loopSync.checked = Boolean(
                    result.loop_sync_requested ?? result.loop_sync
                );
            }
            const loopSyncStatus = document.getElementById("loop-sync-status");
            if (loopSyncStatus && result.loop_sync_confirmed !== undefined) {
                if (!result.loop_sync_confirmed) {
                    loopSyncStatus.className = "warning";
                    loopSyncStatus.textContent =
                        "État effectif différent du réglage demandé; vérifiez les pistes.";
                } else if (result.loop_sync_requested) {
                    loopSyncStatus.className = "success";
                    loopSyncStatus.textContent =
                        "Loop Sync actif et confirmé sur les quatre pistes.";
                } else {
                    loopSyncStatus.className = "success";
                    loopSyncStatus.textContent =
                        "Loop Sync désactivé; préférences individuelles confirmées.";
                }
            }
            const transitionStatus = result.phrase_transition_last
                && result.phrase_transition_last.status;
            const transitionStatusChanged =
                transitionStatus !== lastTransitionStatusSeen;
            lastTransitionStatusSeen = transitionStatus;
            const transitionNeedsRecovery = [
                "failed",
                "partial_failure",
                "recovery_required"
            ].includes(transitionStatus);
            const recordingPlayTransition = result.recording_play_transition || {};
            const recordingPlayLast = recordingPlayTransition.last;
            const recordingPlaySequence = recordingPlayLast
                && recordingPlayLast.sequence;
            const recordingPlayChanged =
                recordingPlaySequence !== undefined
                && hasSeenRecordingPlayResult
                && recordingPlaySequence !== lastRecordingPlaySequenceSeen;
            if (recordingPlaySequence !== undefined) {
                lastRecordingPlaySequenceSeen = recordingPlaySequence;
                hasSeenRecordingPlayResult = true;
            }
            const recordingPlayNeedsRecovery =
                recordingPlayLast
                && recordingPlayLast.status === "recovery_required";
            const recordingPlayPending =
                Array.isArray(recordingPlayTransition.pending)
                && recordingPlayTransition.pending.length > 0;
            const recordingPlayPendingError = recordingPlayPending
                && recordingPlayTransition.pending[0].error;
            const unknownAudibility = Array.isArray(
                result.audibility_unknown_loop_indices
            ) && result.audibility_unknown_loop_indices.length > 0;
            const serviceMismatch = count !== loops.length;
            const persistentEngineIssue = Boolean(
                result.settings_warning
                || transitionNeedsRecovery
                || recordingPlayNeedsRecovery
                || unknownAudibility
                || result.loop_sync_confirmed === false
                || serviceMismatch
            );
            if (persistentEngineIssue) {
                message.className =
                    transitionNeedsRecovery
                    || recordingPlayNeedsRecovery
                    || unknownAudibility
                    ? "error"
                    : "warning";
                message.textContent = result.settings_warning
                    || (
                        recordingPlayNeedsRecovery
                            ? recordingPlayLast.error
                                || "PLAY pendant REC n’a pas pu être confirmé; vérifiez l’état moteur."
                            : transitionNeedsRecovery
                                ? "Transition Loop End en échec ou en récupération; vérifiez les pistes."
                                : unknownAudibility
                                ? "Audibilité inconnue sur une ou plusieurs pistes; vérifiez l’état moteur."
                                : serviceMismatch
                                    ? `Le service expose ${count} loop(s), mais l’interface en prévoit ${loops.length}.`
                                    : "Loop Sync demandé, mais l’état effectif diffère des réglages."
                    );
            } else if (commandsInFlight === 0 && result.pending_phrase) {
                message.className = "warning";
                message.textContent =
                    `Transition Loop End en attente vers la loop ${Number(result.pending_phrase.target) + 1}.`;
            } else if (commandsInFlight === 0 && recordingPlayPending) {
                message.className = "warning";
                message.textContent =
                    recordingPlayPendingError
                        ? `PLAY en attente de confirmation OSC : ${recordingPlayPendingError}`
                        : "PLAY en attente de la transition réelle REC → PLAY.";
            } else if (
                commandsInFlight === 0
                && recordingPlayChanged
                && recordingPlayLast.status === "runtime_applied"
            ) {
                message.className = "success";
                message.textContent =
                    "REC terminé et passage en lecture confirmé par SooperLooper.";
                commandMessageUntil = Date.now() + 5000;
            } else if (
                commandsInFlight === 0
                && transitionStatusChanged
                && transitionStatus === "runtime_applied"
            ) {
                message.className = "success";
                message.textContent = "Transition Loop End appliquée et confirmée.";
                commandMessageUntil = Date.now() + 5000;
            } else if (
                commandsInFlight === 0
                && Date.now() >= commandMessageUntil
            ) {
                message.className = "";
                message.textContent = "";
            }
            setServiceStatus(
                `Actif · ${count} loop(s) · SooperLooper ${result.version}`,
                count === loops.length ? "success" : "warning"
            );
            const syncSource = document.getElementById("sooperlooper-sync-source");
            if (syncSource && result.sync_source !== undefined && !controlsInFlight.has(syncSource)) {
                syncSource.value = String(Number(result.sync_source));
            }
            const cycleMode = document.getElementById("sooperlooper-cycle-mode");
            const eighthPerCycle = document.getElementById(
                "sooperlooper-eighth-per-cycle"
            );
            const cycleStatus = document.getElementById(
                "sooperlooper-cycle-status"
            );
            if (cycleMode && result.cycle_mode && !controlsInFlight.has(cycleMode)) {
                cycleMode.value = result.cycle_mode;
            }
            if (
                eighthPerCycle
                && result.eighth_per_cycle_requested !== undefined
                && !controlsInFlight.has(eighthPerCycle)
            ) {
                eighthPerCycle.value = String(
                    Number(result.eighth_per_cycle_requested)
                );
            }
            if (cycleMode && eighthPerCycle) {
                eighthPerCycle.disabled =
                    cycleMode.value !== "custom";
            }
            if (cycleStatus && result.eighth_per_cycle !== undefined) {
                if (result.eighth_per_cycle_pending) {
                    cycleStatus.className = "warning";
                    cycleStatus.textContent =
                        `Cycle demandé : ${result.eighth_per_cycle_requested} croches; application prévue à la mesure suivante.`;
                } else if (
                    result.eighth_per_cycle
                    === result.eighth_per_cycle_requested
                ) {
                    cycleStatus.className = "success";
                    cycleStatus.textContent =
                        `Cycle confirmé : ${result.eighth_per_cycle} croches.`;
                } else {
                    cycleStatus.className = "warning";
                    cycleStatus.textContent =
                        `Cycle demandé : ${result.eighth_per_cycle_requested}; état effectif : ${result.eighth_per_cycle}.`;
                }
            }

            for (const card of loops) {
                const index = Number(card.dataset.loop);
                const selected = result.selected_loop === index;
                const state = document.getElementById(`loop-${index}-state`);
                const position = document.getElementById(`loop-${index}-position`);
                const progress = document.getElementById(`loop-${index}-progress`);
                const volume = document.getElementById(`loop-${index}-volume`);
                const pan = document.getElementById(`loop-${index}-pan`);
                const volumeValue = document.getElementById(`loop-${index}-volume-value`);
                const panValue = document.getElementById(`loop-${index}-pan-value`);
                const sync = document.getElementById(`loop-${index}-sync`);
                const syncEffective = document.getElementById(`loop-${index}-sync-effective`);
                const playbackSync = document.getElementById(`loop-${index}-playback-sync`);
                const round = document.getElementById(`loop-${index}-round`);
                const relativeSync = document.getElementById(`loop-${index}-relative-sync`);
                const muteQuantized = document.getElementById(
                    `loop-${index}-mute-quantized`
                );
                const overdubQuantized = document.getElementById(
                    `loop-${index}-overdub-quantized`
                );
                const quantize = document.getElementById(`loop-${index}-quantize`);
                const diagnostic = document.getElementById(
                    `loop-${index}-diagnostic`
                );
                const loop = result.loops.find(item => item.index === index);
                const hasLoop = Boolean(loop && loop.has_loop);
                card.classList.toggle("selected", selected);
                const selectButton = card.querySelector('button[data-action="select"]');
                if (selectButton) selectButton.setAttribute("aria-pressed", String(selected));

                if (!loop) {
                    clearLoopRuntimeClasses(card);
                    state.textContent = "Indisponible";
                    card.querySelectorAll("button, input").forEach(control => {
                        control.disabled = true;
                    });
                    continue;
                }

                card.classList.toggle("is-playing", Boolean(loop.playing));
                card.classList.toggle("is-muted", Boolean(loop.muted));
                card.classList.toggle("is-audible", Boolean(loop.audible));
                card.classList.toggle("is-pending", Boolean(loop.pending));
                card.classList.toggle(
                    "is-audibility-unknown",
                    loop.audibility_known === false
                );
                const playbackStatus = [
                    loop.playing ? "moteur en lecture" : "moteur arrêté",
                    loop.audibility_known === false
                        ? "audibilité inconnue"
                        : loop.muted
                            ? "mute confirmé"
                            : loop.audible
                                ? loop.pending
                                    ? "sortie potentiellement audible"
                                    : "sortie audible"
                                : "sortie silencieuse",
                    loop.pending ? "commande en attente" : ""
                ].filter(Boolean);
                state.textContent =
                    `${stateLabels[loop.state] || `État ${loop.state}`} · ${playbackStatus.join(" · ")}`;
                if (loop.waiting && loop.next_state >= 0) {
                    state.textContent += ` · en attente de ${stateLabels[loop.next_state] || "la suite"}`;
                }
                const pendingOperation = Boolean(loop.pending)
                    || (Boolean(loop.waiting) && Number(loop.next_state) >= 0)
                    || [1, 3].includes(Number(loop.state));
                const recordingOperation = [1, 2, 3, 5].includes(Number(loop.state));
                const length = Number(loop.loop_length);
                const current = Number(loop.loop_position);
                const timing = loop.timing || {};
                if (!hasLoop) {
                    position.textContent = "Aucune loop enregistrée";
                } else if (timing.mode === "musical") {
                    const durationBars = Number(timing.duration_bars);
                    const durationBeats = Number(timing.duration_remainder_beats);
                    const durationText = durationBeats > 0
                        ? `${durationBars} mesure(s) · ${durationBeats} temps`
                        : `${durationBars} mesure(s)`;
                    position.textContent =
                        `Mesure ${timing.position_bar} · Temps ${timing.position_beat}`
                        + ` / ${durationText}`;
                } else {
                    position.textContent =
                        `${current.toFixed(2)} s / ${length.toFixed(2)} s`;
                }
                if (diagnostic) {
                    const syncText = loop.sync
                        ? "Sync effective"
                        : "Sync inactive";
                    const playbackText = loop.playback_sync
                        ? "Playback sync"
                        : "Playback libre";
                    const quantizeText =
                        `Quantize ${loop.quantize ?? "?"}`;
                    const timingText = timing.mode === "musical"
                        ? "Durée musicale confirmée"
                        : `Durée en secondes (${timing.fallback_reason || "informations insuffisantes"})`;
                    let offsetText = "";
                    const phaseOffset = Number(timing.phase_offset_seconds);
                    if (Number.isFinite(phaseOffset)) {
                        offsetText =
                            ` · Offset JACK ${Math.round(phaseOffset * 1000)} ms`;
                    }
                    const driftPerSecond = Number(timing.drift_per_second);
                    const driftText = Number.isFinite(driftPerSecond)
                        && Math.abs(driftPerSecond) >= 0.0005
                        ? ` · Dérive indicative ${(driftPerSecond * 1000).toFixed(1)} ms/s`
                        : "";
                    diagnostic.textContent =
                        `${syncText} · ${playbackText} · ${quantizeText}`
                        + ` · ${timingText}${offsetText}${driftText}`;
                }
                progress.max = length > 0 ? length : 1;
                progress.value = hasLoop ? Math.min(current, length) : 0;
                if (document.activeElement !== volume && !controlsInFlight.has(volume)) {
                    volume.value = String(loop.volume);
                }
                if (document.activeElement !== pan && !controlsInFlight.has(pan)) {
                    pan.value = String(loop.pan);
                }
                volumeValue.textContent = `${Math.round(Number(volume.value) * 100)}%`;
                panValue.textContent = panLabel(Number(pan.value));
                const syncPreference = Array.isArray(result.individual_sync_preferences)
                    ? result.individual_sync_preferences[index]
                    : loop.sync;
                if (sync && syncPreference !== undefined && !controlsInFlight.has(sync)) {
                    sync.checked = Boolean(syncPreference);
                }
                if (syncEffective && loop.sync !== undefined) {
                    let syncStatus =
                        `Sync effective : ${loop.sync ? "active" : "inactive"}`;
                    if (result.loop_sync_requested) {
                        syncStatus += loop.sync
                            ? (syncPreference ? "" : " (imposée par Loop Sync)")
                            : " (Loop Sync demandé, non confirmé)";
                    }
                    syncEffective.textContent = syncStatus;
                }
                if (playbackSync && loop.playback_sync !== undefined && !controlsInFlight.has(playbackSync)) {
                    playbackSync.checked = Boolean(loop.playback_sync);
                }
                if (round && loop.round !== undefined && !controlsInFlight.has(round)) round.checked = Boolean(loop.round);
                if (relativeSync && loop.relative_sync !== undefined && !controlsInFlight.has(relativeSync)) {
                    relativeSync.checked = Boolean(loop.relative_sync);
                }
                if (
                    muteQuantized
                    && loop.mute_quantized !== undefined
                    && !controlsInFlight.has(muteQuantized)
                ) {
                    muteQuantized.checked = Boolean(loop.mute_quantized);
                }
                if (
                    overdubQuantized
                    && loop.overdub_quantized !== undefined
                    && !controlsInFlight.has(overdubQuantized)
                ) {
                    overdubQuantized.checked = Boolean(loop.overdub_quantized);
                }
                if (quantize && loop.quantize !== undefined && !controlsInFlight.has(quantize)) {
                    quantize.value = String(loop.quantize);
                }
                if (sync) sync.disabled = false;
                if (playbackSync) playbackSync.disabled = false;
                if (round) round.disabled = false;
                if (relativeSync) relativeSync.disabled = false;
                if (muteQuantized) muteQuantized.disabled = false;
                if (overdubQuantized) overdubQuantized.disabled = false;
                if (quantize) quantize.disabled = false;
                card.querySelectorAll("button").forEach(button => {
                    const action = button.dataset.action;
                    const playDuringRecording =
                        action === "play"
                        && [1, 2].includes(Number(loop.state));
                    const unavailable = !hasLoop
                        && !["record", "select"].includes(action)
                        && !playDuringRecording;
                    const busyAction =
                        (pendingOperation
                            && !(action === "play" && Number(loop.state) === 1))
                        || (
                            recordingOperation
                            && ["record", "play", "overdub"].includes(action)
                            && !playDuringRecording
                        );
                    button.disabled =
                        controlsInFlight.has(button)
                        || unavailable
                        || (busyAction && action !== "select");
                });
                volume.disabled = !hasLoop;
                pan.disabled = !hasLoop;
            }
        } catch (error) {
            setServiceStatus("Indisponible", "error");
            message.className = "error";
            message.textContent = error.message;
            const loopSyncStatus = document.getElementById("loop-sync-status");
            if (loopSyncStatus) {
                loopSyncStatus.className = "error";
                loopSyncStatus.textContent = "État Loop Sync inconnu; SooperLooper est indisponible.";
            }
            for (const card of loops) {
                clearLoopRuntimeClasses(card);
                card.querySelectorAll("button, input").forEach(control => {
                    control.disabled = true;
                });
                document.getElementById(`loop-${card.dataset.loop}-state`).textContent =
                    "État inconnu";
                document.getElementById(
                    `loop-${card.dataset.loop}-sync-effective`
                ).textContent = "Sync effective : état inconnu";
            }
        } finally {
            polling = false;
            window.clearTimeout(timer);
            timer = window.setTimeout(updateStatus, nextDelay);
        }
    }

    async function sendCommand(path, values = {}, control = null) {
        statusRevision += 1;
        commandsInFlight += 1;
        if (control) {
            controlsInFlight.add(control);
            control.disabled = true;
        }
        const key = control ? control.id || control.dataset.action || path : path;
        const isPlaybackCommand =
            /^\/sooperlooper\/(?:\d+\/(?:record|play|overdub|mute|clear|stop|select)|(?:play_mode|phrase_change|loop_sync|phrase_cancel))$/.test(path);
        const queued = isPlaybackCommand
            ? playbackQueue
            : (commandQueues.get(key) || Promise.resolve());
        const next = queued.then(async () => {
            if (control) {
                control.disabled = true;
            }
            message.className = "warning";
            message.textContent = "Commande SooperLooper en cours…";
            try {
                const body = new URLSearchParams({csrf_token: csrfToken, ...values});
                const response = await fetch(path, {
                    method: "POST",
                    headers: {"Content-Type": "application/x-www-form-urlencoded"},
                    body
                });
                const result = await response.json();
                if (!response.ok) throw new Error(result.error || "Commande SooperLooper impossible.");
                commandMessageUntil = Date.now() + 5000;
                if (
                    result.status === "recovery_required"
                    || result.status === "partial_failure"
                    || result.status === "failed"
                ) {
                    message.className = "error";
                    message.textContent = result.error || result.message
                        || "Commande échouée ou résultat incertain; vérifiez l’état des pistes.";
                } else if (result.persisted === false) {
                    message.className = "warning";
                    message.textContent = result.message
                        || result.error
                        || "Réglage appliqué mais non persisté.";
                } else if (
                    result.status === "observed"
                    || result.status === "runtime_applied"
                    || result.status === "persisted"
                ) {
                    message.className = "success";
                    message.textContent = result.message || "Commande appliquée et confirmée.";
                } else if (result.status === "pending") {
                    message.className = "warning";
                    message.textContent = result.message || "Commande en attente.";
                } else {
                    message.className = "warning";
                    message.textContent = result.message || "Commande envoyée, état non confirmé.";
                }
                window.setTimeout(() => {
                    if (message.className === "success") {
                        message.className = "";
                        message.textContent = "";
                    }
                }, 5000);
            } catch (error) {
                commandMessageUntil = Date.now() + 5000;
                message.className = "error";
                message.textContent = error.message;
            } finally {
                commandsInFlight = Math.max(0, commandsInFlight - 1);
                if (control) {
                    controlsInFlight.delete(control);
                    control.disabled = false;
                }
                await updateStatus();
            }
        });
        if (isPlaybackCommand) {
            playbackQueue = next.catch(() => undefined);
        } else {
            commandQueues.set(key, next.catch(() => undefined));
        }
        await next;
    }

    for (const card of loops) {
        const index = card.dataset.loop;
        for (const button of card.querySelectorAll("button[data-action]")) {
            button.addEventListener("click", () => {
                if (button.dataset.action === "clear" &&
                    !window.confirm(`Annuler la dernière opération de la loop ${Number(index) + 1} via undo_all ?`)) {
                    return;
                }
                sendCommand(
                    `/sooperlooper/${index}/${button.dataset.action}`,
                    {},
                    button
                );
            });
        }
        for (const input of card.querySelectorAll("input[data-control]")) {
            input.addEventListener("input", () => {
                const value = Number(input.value);
                const output = document.getElementById(
                    `loop-${index}-${input.dataset.control}-value`
                );
                output.textContent = input.dataset.control === "volume"
                    ? `${Math.round(value * 100)}%`
                    : panLabel(value);
            });
            input.addEventListener("change", () => {
                sendCommand(
                    `/sooperlooper/${index}/${input.dataset.control}`,
                    {value: input.value},
                    input
                );
            });
        }
        const sync = document.getElementById(`loop-${index}-sync`);
        const playbackSync = document.getElementById(`loop-${index}-playback-sync`);
        const round = document.getElementById(`loop-${index}-round`);
        const relativeSync = document.getElementById(`loop-${index}-relative-sync`);
        const muteQuantized = document.getElementById(
            `loop-${index}-mute-quantized`
        );
        const overdubQuantized = document.getElementById(
            `loop-${index}-overdub-quantized`
        );
        const quantize = document.getElementById(`loop-${index}-quantize`);
        if (sync) {
            sync.addEventListener("change", () => sendCommand(
                `/sooperlooper/${index}/sync`,
                {value: sync.checked ? "1" : "0"},
                sync
            ));
        }
        if (playbackSync) {
            playbackSync.addEventListener("change", () => sendCommand(
                `/sooperlooper/${index}/playback_sync`,
                {value: playbackSync.checked ? "1" : "0"},
                playbackSync
            ));
        }
        if (round) {
            round.addEventListener("change", () => sendCommand(
                `/sooperlooper/${index}/round`,
                {value: round.checked ? "1" : "0"},
                round
            ));
        }
        if (relativeSync) {
            relativeSync.addEventListener("change", () => sendCommand(
                `/sooperlooper/${index}/relative_sync`,
                {value: relativeSync.checked ? "1" : "0"},
                relativeSync
            ));
        }
        if (muteQuantized) {
            muteQuantized.addEventListener("change", () => sendCommand(
                `/sooperlooper/${index}/mute_quantized`,
                {value: muteQuantized.checked ? "1" : "0"},
                muteQuantized
            ));
        }
        if (overdubQuantized) {
            overdubQuantized.addEventListener("change", () => sendCommand(
                `/sooperlooper/${index}/overdub_quantized`,
                {value: overdubQuantized.checked ? "1" : "0"},
                overdubQuantized
            ));
        }
        if (quantize) {
            quantize.addEventListener("change", () => sendCommand(
                `/sooperlooper/${index}/quantize`,
                {value: quantize.value},
                quantize
            ));
        }
    }

    const syncSource = document.getElementById("sooperlooper-sync-source");
    if (syncSource) {
        syncSource.addEventListener("change", () => sendCommand(
            "/sooperlooper/settings",
            {sync_source: syncSource.value},
            syncSource
        ));
    }
    const cycleMode = document.getElementById("sooperlooper-cycle-mode");
    const eighthPerCycle = document.getElementById(
        "sooperlooper-eighth-per-cycle"
    );
    function sendCyclePolicy() {
        if (!cycleMode || !eighthPerCycle) return;
        sendCommand(
            "/sooperlooper/cycle_policy",
            {
                cycle_mode: cycleMode.value,
                eighth_per_cycle: eighthPerCycle.value,
            },
            cycleMode
        );
    }
    if (cycleMode) {
        cycleMode.addEventListener("change", sendCyclePolicy);
    }
    if (eighthPerCycle) {
        eighthPerCycle.addEventListener("change", sendCyclePolicy);
    }
    for (const playMode of document.querySelectorAll('input[name="looper-play-mode"]')) {
        playMode.addEventListener("change", () => sendCommand(
            "/sooperlooper/play_mode",
            {value: playMode.value},
            playMode
        ));
    }
    const phraseChange = document.getElementById("phrase-change");
    if (phraseChange) {
        phraseChange.addEventListener("change", () => sendCommand(
            "/sooperlooper/phrase_change",
            {value: phraseChange.value},
            phraseChange
        ));
    }
    const loopSync = document.getElementById("loop-sync");
    if (loopSync) {
        loopSync.addEventListener("change", () => sendCommand(
            "/sooperlooper/loop_sync",
            {value: loopSync.checked ? "1" : "0"},
            loopSync
        ));
    }
    const phraseCancel = document.getElementById("phrase-cancel");
    if (phraseCancel) {
        phraseCancel.addEventListener("click", () => sendCommand(
            "/sooperlooper/phrase_cancel",
            {},
            phraseCancel
        ));
    }

    document.addEventListener("visibilitychange", () => {
        if (!document.hidden) updateStatus();
    });
    updateStatus();
})();
