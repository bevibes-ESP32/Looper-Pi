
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
            if (result.settings_warning) {
                message.className = "warning";
                message.textContent = result.settings_warning;
            }
            const playMode = document.querySelector(
                `input[name="looper-play-mode"][value="${result.play_mode || "multi"}"]`
            );
            if (playMode) playMode.checked = true;
            const phraseChange = document.getElementById("phrase-change");
            if (phraseChange && result.phrase_change) {
                phraseChange.value = result.phrase_change;
            }
            const loopSync = document.getElementById("loop-sync");
            if (loopSync && result.loop_sync !== undefined) {
                loopSync.checked = Boolean(result.loop_sync);
            }
            if (Date.now() >= commandMessageUntil && !result.settings_warning) {
                if (result.pending_phrase) {
                    message.className = "warning";
                    message.textContent =
                        `Transition Loop End en attente vers la loop ${Number(result.pending_phrase.target) + 1}.`;
                } else if (result.phrase_transition_last) {
                    if (result.phrase_transition_last.status === "runtime_applied") {
                        message.className = "success";
                        message.textContent = "Transition Loop End appliquée et confirmée.";
                    } else if (
                        result.phrase_transition_last.status === "partial_failure"
                        || result.phrase_transition_last.status === "recovery_required"
                    ) {
                        message.className = "error";
                        message.textContent =
                            "Transition Loop End incomplète; vérifiez l’état des pistes.";
                    } else if (result.phrase_transition_last.status === "failed") {
                        message.className = "error";
                        message.textContent = "Transition Loop End échouée ou expirée.";
                    }
                } else if (
                    message.className !== "error"
                    && message.className !== "success"
                ) {
                    message.className = "";
                    message.textContent = "";
                }
            }
            setServiceStatus(
                `Actif · ${count} loop(s) · SooperLooper ${result.version}`,
                count === loops.length ? "success" : "warning"
            );
            if (count !== loops.length) {
                message.className = "warning";
                message.textContent =
                    `Le service expose ${count} loop(s), mais l’interface en prévoit ${loops.length}.`;
            } else if (
                Date.now() >= commandMessageUntil
                && !result.settings_warning
                && message.className !== "error"
                && message.className !== "success"
            ) {
                message.className = "";
                message.textContent = "";
            }
            const syncSource = document.getElementById("sooperlooper-sync-source");
            if (syncSource && result.sync_source !== undefined && !controlsInFlight.has(syncSource)) {
                syncSource.value = String(Number(result.sync_source));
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
                const quantize = document.getElementById(`loop-${index}-quantize`);
                const loop = result.loops.find(item => item.index === index);
                const hasLoop = Boolean(loop && loop.has_loop);
                card.classList.toggle("selected", selected);
                const selectButton = card.querySelector('button[data-action="select"]');
                if (selectButton) selectButton.setAttribute("aria-pressed", String(selected));

                if (!loop) {
                    state.textContent = "Indisponible";
                    card.querySelectorAll("button, input").forEach(control => {
                        control.disabled = true;
                    });
                    continue;
                }

                state.textContent = stateLabels[loop.state] || `État ${loop.state}`;
                if (loop.waiting && loop.next_state >= 0) {
                    state.textContent += ` · en attente de ${stateLabels[loop.next_state] || "la suite"}`;
                }
                const pendingOperation =
                    (Boolean(loop.waiting) && Number(loop.next_state) >= 0)
                    || [1, 3].includes(Number(loop.state));
                const recordingOperation = [1, 2, 3, 5].includes(Number(loop.state));
                const length = Number(loop.loop_length);
                const current = Number(loop.loop_position);
                position.textContent = hasLoop
                    ? `${current.toFixed(1)} s / ${length.toFixed(1)} s`
                    : "Aucune loop enregistrée";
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
                    syncEffective.textContent = `Sync effective : ${loop.sync ? "active" : "inactive"}`
                        + (
                            result.loop_sync_requested && !syncPreference
                                ? " (imposée par Loop Sync)"
                                : ""
                        );
                }
                if (playbackSync && loop.playback_sync !== undefined && !controlsInFlight.has(playbackSync)) {
                    playbackSync.checked = Boolean(loop.playback_sync);
                }
                if (round && loop.round !== undefined && !controlsInFlight.has(round)) round.checked = Boolean(loop.round);
                if (relativeSync && loop.relative_sync !== undefined && !controlsInFlight.has(relativeSync)) {
                    relativeSync.checked = Boolean(loop.relative_sync);
                }
                if (quantize && loop.quantize !== undefined && !controlsInFlight.has(quantize)) {
                    quantize.value = String(loop.quantize);
                }
                if (sync) sync.disabled = false;
                if (playbackSync) playbackSync.disabled = false;
                if (round) round.disabled = false;
                if (relativeSync) relativeSync.disabled = false;
                if (quantize) quantize.disabled = false;
                card.querySelectorAll("button").forEach(button => {
                    const action = button.dataset.action;
                    const unavailable = !hasLoop && !["record", "select"].includes(action);
                    const busyAction =
                        pendingOperation
                        || (recordingOperation && ["record", "play", "overdub"].includes(action));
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
            for (const card of loops) {
                card.querySelectorAll("button, input").forEach(control => {
                    control.disabled = true;
                });
                document.getElementById(`loop-${card.dataset.loop}-state`).textContent =
                    "État inconnu";
            }
        } finally {
            polling = false;
            window.clearTimeout(timer);
            timer = window.setTimeout(updateStatus, nextDelay);
        }
    }

    async function sendCommand(path, values = {}, control = null) {
        statusRevision += 1;
        if (control) control.disabled = true;
        const key = control ? control.id || control.dataset.action || path : path;
        const isPlaybackCommand =
            /^\/sooperlooper\/(?:\d+\/(?:record|play|overdub|mute|clear|stop|select)|(?:play_mode|phrase_change|loop_sync|phrase_cancel))$/.test(path);
        const queued = isPlaybackCommand
            ? playbackQueue
            : (commandQueues.get(key) || Promise.resolve());
        const next = queued.then(async () => {
            if (control) {
                controlsInFlight.add(control);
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
