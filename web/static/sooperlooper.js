(() => {
    const csrfToken = document.querySelector('input[name="csrf_token"]').value;
    const serviceStatus = document.getElementById("sooperlooper-status");
    const message = document.getElementById("sooperlooper-message");
    const syncToggle = document.getElementById("loop-sync");
    const syncStatus = document.getElementById("loop-sync-status");
    const cards = Array.from(document.querySelectorAll(".looper-track"));
    const inFlightTracks = new Set();
    const trackActions = new Map();
    let polling = false;
    let commandInFlight = false;
    let statusRevision = 0;
    let commandMessageUntil = 0;
    let effectiveSyncProfile = null;

    const stateLabels = {
        0: "Off",
        1: "WaitStart",
        2: "Recording",
        3: "WaitStop",
        4: "Playing",
        5: "Overdubbing",
        6: "Multiplying",
        7: "Inserting",
        8: "Replacing",
        9: "Delay",
        10: "Muted",
        11: "Scratch",
        12: "One shot",
        13: "Substitute",
        14: "Paused",
        15: "Undoing",
        16: "Triggering",
        17: "Undoing",
        18: "Redoing",
        19: "Redoing",
        20: "Off muted"
    };

    function showMessage(text, kind) {
        message.textContent = text;
        message.className = kind || "";
        commandMessageUntil = Date.now() + 3500;
    }

    function setServiceStatus(text, kind) {
        serviceStatus.textContent = text;
        serviceStatus.className = kind;
    }

    function renderProfile(profile) {
        if (!profile) {
            effectiveSyncProfile = null;
            syncToggle.checked = false;
            syncToggle.indeterminate = true;
            syncStatus.textContent = "Le profil SYNC n’est pas confirmé.";
            syncStatus.className = "warning";
            return;
        }
        effectiveSyncProfile = profile.effective;
        syncToggle.indeterminate = effectiveSyncProfile === null;
        syncToggle.checked = Boolean(effectiveSyncProfile);

        const lastResult = profile.last_result || {};
        const requestedLabel = `SYNC ${profile.requested ? "ON" : "OFF"} demandé`;
        const attemptedSync = profile.last_requested === null
            || profile.last_requested === undefined
            ? profile.requested
            : profile.last_requested;
        const attemptedLabel = `SYNC ${attemptedSync ? "ON" : "OFF"} demandé`;
        const effectiveLabel = profile.effective === null
            ? "profil moteur non confirmé"
            : `SYNC ${profile.effective ? "ON" : "OFF"} actuellement confirmé`;
        const persistenceLabel = profile.persisted === true
            ? "Persistance confirmée."
            : "Persistance non confirmée.";
        const rollbackDetail = Array.isArray(lastResult.rollback_not_restored)
            && lastResult.rollback_not_restored.length
            ? `Valeurs non restaurées: ${lastResult.rollback_not_restored.join(", ")}.`
            : Array.isArray(lastResult.rollback_unverified)
                && lastResult.rollback_unverified.length
                ? `Valeurs non vérifiables: ${lastResult.rollback_unverified.join(", ")}.`
                : "";
        if (
            !profile.pending
            && profile.persisted === false
            && lastResult.status === "runtime_applied"
        ) {
            syncStatus.textContent =
                `${effectiveLabel}, mais non persisté. ${lastResult.error || ""}`.trim();
            syncStatus.className = "warning";
        } else if (
            !profile.pending
            && ["failed", "recovery_required"].includes(lastResult.status)
        ) {
            const rollbackLabel = lastResult.rollback_confirmed === true
                ? "Rollback complet confirmé."
                : lastResult.rollback_confirmed === false
                    ? "Rollback incomplet ou non confirmé; récupération manuelle requise."
                    : profile.recovery_required
                        ? "Récupération manuelle requise."
                        : "";
            syncStatus.textContent = [
                `${attemptedLabel} en échec; ${effectiveLabel}.`,
                rollbackLabel,
                rollbackDetail,
                profile.last_error || lastResult.error || "Récupération requise.",
                lastResult.rollback_error || "",
                lastResult.recovery_persistence_error
                    ? `L'alerte de récupération n'a pas été persistée: ${lastResult.recovery_persistence_error}`
                    : "",
            ].filter(Boolean).join(" ");
            syncStatus.className = "warning";
        } else if (profile.pending) {
            syncStatus.textContent =
                `${requestedLabel}; ${effectiveLabel}; en attente que les quatre pistes soient Off ou Paused. `
                + (profile.last_error || lastResult.error || "");
            syncStatus.className = "warning";
        } else if (profile.effective === null || !profile.confirmed) {
            syncStatus.textContent =
                `${requestedLabel}; le profil n’est pas confirmé par les valeurs réelles de SooperLooper.`;
            syncStatus.className = "warning";
        } else if (Boolean(profile.requested) !== Boolean(profile.effective)) {
            syncStatus.textContent =
                `${requestedLabel}; ${effectiveLabel}. La valeur persistée diffère du moteur.`;
            syncStatus.className = "warning";
        } else {
            syncStatus.textContent = profile.effective
                ? `SYNC ON confirmé sur les quatre pistes; quantification au cycle d’une mesure JACK. ${persistenceLabel}`
                : `SYNC OFF confirmé sur les quatre pistes. ${persistenceLabel}`;
            syncStatus.className = "success";
        }
    }

    function renderTrack(card, loop, index) {
        const state = Number.isInteger(loop.state) ? loop.state : NaN;
        const stateName = stateLabels[state] || "État inconnu";
        const pending = Boolean(loop.pending);
        const buttons = loop.buttons || {};
        const led = card.querySelector(".track-led");
        const stateText = card.querySelector(".track-state");
        const primary = card.querySelector('[data-button="primary"]');
        const secondary = card.querySelector('[data-button="secondary"]');

        card.classList.toggle("is-pending", pending);
        card.classList.toggle("is-muted", Boolean(loop.muted));
        card.classList.toggle("is-active", Boolean(loop.playing));
        card.dataset.state = String(state);
        SooperLooperUI.applyLedState(led, loop, stateName);
        stateText.textContent = pending
            ? `${stateName} → ${stateLabels[Number(loop.next_state)] || "transition"}`
            : stateName;
        trackActions.set(index, buttons);

        for (const [button, descriptor, element] of [
            ["primary", buttons.primary, primary],
            ["secondary", buttons.secondary, secondary]
        ]) {
            const action = descriptor || {};
            element.textContent = action.label || "—";
            element.disabled = commandInFlight
                || inFlightTracks.has(index)
                || action.enabled !== true;
            element.dataset.command = action.command || "";
            element.setAttribute(
                "aria-label",
                action.enabled === true
                    ? `${action.label} piste ${index + 1}`
                    : `Aucune action disponible pour la piste ${index + 1}`
            );
            element.title = action.reason || "";
            element.dataset.button = button;
        }
    }

    async function requestStatus() {
        const response = await fetch("/sooperlooper/status", {
            cache: "no-store"
        });
        const result = await response.json();
        if (!response.ok) {
            const error = new Error(
                result.error || "SooperLooper indisponible."
            );
            error.syncProfile = result.sync_profile;
            throw error;
        }
        return result;
    }

    async function updateStatus() {
        if (polling || document.hidden) return;
        polling = true;
        const revisionAtStart = statusRevision;
        try {
            const result = await requestStatus();
            if (revisionAtStart !== statusRevision) return;
            const count = Number(result.loop_count);
            if (
                count !== cards.length
                || !Array.isArray(result.loops)
                || result.loops.length !== cards.length
                || result.loops.some((loop, index) => Number(loop.index) !== index)
            ) {
                throw new Error(
                    `Le service expose ${count} piste(s), l’interface en attend ${cards.length}.`
                );
            }

            syncToggle.disabled = commandInFlight;
            setServiceStatus(
                `Connecté · SooperLooper ${result.version || "version inconnue"}`,
                "success"
            );
            renderProfile(result.sync_profile);

            result.loops.forEach((loop, index) => {
                const card = cards[index];
                if (!card || Number(loop.index) !== index) return;
                renderTrack(card, loop, index);
                const timing = SooperLooperUI.formatTiming(loop, result.transport);
                card.querySelector(".track-position").textContent = timing.position;
                card.querySelector(".track-signature").textContent = timing.signature;
                card.querySelector(".track-length").textContent = timing.length;
            });

            const profileResult = result.sync_profile_result || {};
            const unsafeState = result.loops.some(loop => loop.pending);
            const profileProblem =
                result.sync_profile
                && result.sync_profile.effective === null
                && !result.sync_profile.pending;
            if (profileResult.status === "recovery_required" || profileProblem) {
                showMessage(
                    profileResult.error
                        || "Le profil SYNC diffère des valeurs confirmées du moteur.",
                    "warning"
                );
            } else if (
                result.sync_profile
                && result.sync_profile.pending
            ) {
                showMessage(
                    "Le changement SYNC sera appliqué lorsque les quatre pistes seront Off ou Paused.",
                    "warning"
                );
            } else if (unsafeState && Date.now() > commandMessageUntil) {
                message.textContent = "";
                message.className = "";
            } else if (Date.now() > commandMessageUntil) {
                message.textContent = "";
                message.className = "";
            }
        } catch (error) {
            setServiceStatus("Indisponible", "error");
            if (error.syncProfile) renderProfile(error.syncProfile);
            syncToggle.disabled = true;
            for (const card of cards) {
                const led = card.querySelector(".track-led");
                const timing = SooperLooperUI.formatTiming(null, null);
                SooperLooperUI.applyLedState(
                    led,
                    null,
                    "État inconnu — service indisponible"
                );
                card.querySelector(".track-state").textContent = "État inconnu";
                card.querySelector(".track-position").textContent = timing.position;
                card.querySelector(".track-signature").textContent = timing.signature;
                card.querySelector(".track-length").textContent = timing.length;
                card.classList.remove("is-active", "is-muted", "is-pending");
                for (const button of card.querySelectorAll("button")) {
                    button.disabled = true;
                }
            }
            if (Date.now() > commandMessageUntil) {
                showMessage(error.message, "error");
            }
        } finally {
            polling = false;
            if (!document.hidden) window.setTimeout(updateStatus, 1200);
        }
    }

    async function post(path, values) {
        const form = new URLSearchParams({
            csrf_token: csrfToken,
            ...(values || {})
        });
        const response = await fetch(path, {
            method: "POST",
            headers: {"Content-Type": "application/x-www-form-urlencoded"},
            body: form
        });
        const result = await response.json();
        if (!response.ok && response.status !== 202) {
            throw new Error(result.error || result.message || "Commande refusée.");
        }
        return result;
    }

    async function sendTrackAction(index, buttonName, control) {
        if (control.disabled || inFlightTracks.has(index)) return;
        inFlightTracks.add(index);
        statusRevision += 1;
        for (const item of control.closest(".looper-track").querySelectorAll("button")) {
            item.disabled = true;
        }
        try {
            const result = await post(
                `/sooperlooper/${index}/${buttonName}`,
                {}
            );
            const feedback = SooperLooperUI.commandFeedback(result);
            showMessage(feedback.message, feedback.kind);
        } catch (error) {
            showMessage(error.message, "error");
        } finally {
            inFlightTracks.delete(index);
            statusRevision += 1;
            updateStatus();
        }
    }

    function handleLongPress(index, button) {
        const actions = trackActions.get(index) || {};
        if (button.dataset.button === "primary") {
            if (SooperLooperUI.historyAction(actions)) {
                sendTrackAction(index, "secondary", button);
            } else {
                showMessage(
                    "UNDO/REDO indisponible dans cet état; aucune commande n’a été envoyée.",
                    "warning"
                );
            }
            return;
        }
        if (button.dataset.command === "mute_on") {
            showMessage(
                "CLEAR n’est pas exposé par l’API utilisée. Aucune commande d’effacement n’a été envoyée.",
                "warning"
            );
            return;
        }
        showMessage(
            "Aucune action longue sûre n’est disponible pour ce bouton.",
            "warning"
        );
    }

    for (const card of cards) {
        const index = Number(card.dataset.loop);
        for (const button of card.querySelectorAll("[data-button]")) {
            SooperLooperUI.bindPressActions(
                button,
                () => sendTrackAction(index, button.dataset.button, button),
                () => handleLongPress(index, button)
            );
        }
    }

    syncToggle.addEventListener("change", async () => {
        if (commandInFlight) return;
        const requested = syncToggle.checked;
        syncToggle.checked = Boolean(effectiveSyncProfile);
        syncToggle.indeterminate = effectiveSyncProfile === null;
        commandInFlight = true;
        syncToggle.disabled = true;
        statusRevision += 1;
        try {
            const result = await post("/sooperlooper/loop_sync", {
                value: requested ? "1" : "0"
            });
            showMessage(
                result.message || "Profil SYNC demandé.",
                result.status === "pending" || result.persisted === false
                    ? "warning"
                    : "success"
            );
        } catch (error) {
            showMessage(error.message, "error");
        } finally {
            commandInFlight = false;
            syncToggle.disabled = false;
            statusRevision += 1;
            updateStatus();
        }
    });

    document.addEventListener("visibilitychange", () => {
        if (!document.hidden) updateStatus();
    });
    updateStatus();
})();
