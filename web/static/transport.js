
(() => {
    const csrfToken = document.querySelector('input[name="csrf_token"]').value;
    const playButton = document.getElementById("transport-play");
    const stopButton = document.getElementById("transport-stop");
    const tempoInput = document.getElementById("transport-tempo");
    const meterInput = document.getElementById("transport-meter");
    const stateLabel = document.getElementById("transport-state");
    const barLabel = document.getElementById("transport-bar");
    const timeline = document.getElementById("transport-timeline");
    const message = document.getElementById("transport-message");
    const metronomeEnabled = document.getElementById("metronome-enabled");
    const metronomeVolume = document.getElementById("metronome-volume");
    const metronomeVolumeValue = document.getElementById("metronome-volume-value");
    const metronomeSubdivision = document.getElementById("metronome-subdivision");
    const metronomeSound = document.getElementById("metronome-sound");
    const metronomeAccent = document.getElementById("metronome-accent");
    const metronomeStatus = document.getElementById("metronome-status");
    const diagnosticStatus = document.getElementById(
        "transport-diagnostic-status"
    );
    let polling = false;
    let timer = 0;
    const metronomeControlsInFlight = new Set();
    let metronomeCommandQueue = Promise.resolve();

    function renderTimeline(count, progress) {
        if (timeline.children.length !== count) {
            timeline.replaceChildren();
            for (let index = 0; index < count; index += 1) {
                const cell = document.createElement("span");
                cell.className = "timeline-cell";
                cell.setAttribute("aria-label", `Subdivision ${index + 1}`);
                timeline.append(cell);
            }
            timeline.style.setProperty("--subdivision-count", String(count));
        }
        const current = Math.min(count - 1, Math.floor(progress * count));
        Array.from(timeline.children).forEach((cell, index) => {
            cell.classList.toggle("done", index < current);
            cell.classList.toggle("current", index === current);
        });
    }

    async function updateStatus() {
        if (polling || document.hidden) return;
        polling = true;
        let nextDelay = 1000;
        try {
            const response = await fetch("/transport/status", {cache: "no-store"});
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || "Transport JACK indisponible.");
            const count = Number(result.subdivisions);
            const progress = Number(result.progress);
            if (!Number.isInteger(count) || count < 2 || !Number.isFinite(progress)) {
                throw new Error("Position BBT JACK invalide.");
            }
            const stateLabels = {
                rolling: "En lecture",
                starting: "Démarrage…",
                "network-starting": "Synchronisation réseau…",
                stopped: "Arrêté"
            };
            stateLabel.textContent = stateLabels[result.state] || "État inconnu";
            barLabel.textContent = String(result.bar);
            const metronome = result.metronome || {};
            if (diagnosticStatus) {
                diagnosticStatus.textContent =
                    `Tempo ${Number(result.tempo).toFixed(1)} BPM · `
                    + `Mesure ${result.bar} · Temps ${result.beat} · `
                    + `Tick ${result.tick}/${result.ticks_per_beat} · `
                    + `${stateLabels[result.state] || "État inconnu"}`
                    + (
                        metronome.status === "active"
                            ? ` · Métronome ${metronome.enabled ? "actif" : "désactivé"}`
                            : " · Métronome indisponible"
                    );
            }
            renderTimeline(count, Math.max(0, Math.min(0.999999, progress)));
            if (
                metronomeEnabled
                && !metronomeControlsInFlight.has(metronomeEnabled)
            ) {
                metronomeEnabled.checked = Boolean(metronome.enabled);
            }
            if (
                metronomeVolume
                && !metronomeControlsInFlight.has(metronomeVolume)
            ) {
                metronomeVolume.value = String(Number(metronome.volume ?? 0.35));
            }
            if (
                metronomeSubdivision
                && !metronomeControlsInFlight.has(metronomeSubdivision)
            ) {
                metronomeSubdivision.value = String(
                    Number(metronome.subdivision ?? 1)
                );
            }
            if (
                metronomeSound
                && !metronomeControlsInFlight.has(metronomeSound)
            ) {
                metronomeSound.value = String(
                    metronome.sound ?? "woodblock"
                );
            }
            if (
                metronomeAccent
                && !metronomeControlsInFlight.has(metronomeAccent)
            ) {
                metronomeAccent.checked = Boolean(
                    metronome.accent_first ?? true
                );
            }
            if (metronomeVolumeValue) {
                metronomeVolumeValue.textContent =
                    `${Math.round(Number(metronomeVolume.value) * 100)}%`;
            }
            if (metronome.status === "active") {
                metronomeStatus.className = metronome.enabled ? "success" : "";
                metronomeStatus.textContent = metronome.enabled
                    ? `Actif · ${metronome.tempo ?? "—"} BPM · Mesure ${metronome.bar ?? "—"} · Temps ${metronome.beat ?? "—"}`
                    : "Désactivé";
            } else {
                metronomeStatus.className = "warning";
                metronomeStatus.textContent =
                    metronome.error || "Métronome indisponible.";
            }
            if (document.activeElement !== tempoInput) {
                tempoInput.value = String(result.pending?.tempo ?? result.tempo);
            }
            if (document.activeElement !== meterInput) {
                meterInput.value = result.pending?.meter ?? result.meter;
            }
            if (result.pending) {
                message.className = "warning";
                message.textContent =
                    `Changement prévu au début de la mesure ${result.pending.target_bar}.`;
            } else if (
                message.className !== "error"
                && message.className !== "success"
            ) {
                message.className = "";
                message.textContent = "";
            }
            nextDelay = result.running ? 100 : 1000;
        } catch (error) {
            const errorText = String(error.message || error);

            const isTransient =
                errorText.startsWith("Connexion JACK impossible") ||
                errorText.startsWith("Service transport JACK indisponible") ||
                errorText.startsWith("JACK n'a pas encore publié les champs BBT requis");

            if (isTransient) {
                stateLabel.textContent = "Connexion…";
                message.className = "warning";
                message.textContent = "Connexion au moteur audio en cours. Nouvelle tentative automatique…";
            } else {
                stateLabel.textContent = "Indisponible";
                message.className = "error";
                message.textContent = errorText;
            }

            renderTimeline(8, 0);
        } finally {
            polling = false;
            window.clearTimeout(timer);
            timer = window.setTimeout(updateStatus, nextDelay);
        }
    }

    let settingsCommandQueue = Promise.resolve();
    let settingsTimer = null;

    async function sendCommand(path, values = {}) {
        playButton.disabled = true;
        stopButton.disabled = true;
        tempoInput.disabled = true;
        meterInput.disabled = true;
        message.className = "warning";
        message.textContent = "Commande transport en cours…";
        try {
            const body = new URLSearchParams({csrf_token: csrfToken, ...values});
            const response = await fetch(path, {
                method: "POST",
                headers: {"Content-Type": "application/x-www-form-urlencoded"},
                body
            });
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || "Commande transport impossible.");
            message.className = "success";
            message.textContent = result.message || "Commande appliquée.";
            window.setTimeout(() => {
                if (message.className === "success") {
                    message.className = "";
                    message.textContent = "";
                }
            }, 5000);
            await updateStatus();
        } catch (error) {
            message.className = "error";
            message.textContent = error.message;
        } finally {
            playButton.disabled = false;
            stopButton.disabled = false;
            tempoInput.disabled = false;
            meterInput.disabled = false;
        }
    }

    playButton.addEventListener("click", () => sendCommand("/transport/play"));
    stopButton.addEventListener("click", () => sendCommand("/transport/stop"));
    function updateSettings() {
        window.clearTimeout(settingsTimer);
        const tempo = tempoInput.value;
        const meter = meterInput.value;
        settingsTimer = window.setTimeout(() => {
            settingsCommandQueue = settingsCommandQueue
                .catch(() => {})
                .then(() => sendCommand("/transport/settings", {tempo, meter}));
        }, 250);
    }
    tempoInput.addEventListener("change", updateSettings);
    meterInput.addEventListener("change", updateSettings);

    async function sendMetronomeCommand(control) {
        metronomeControlsInFlight.add(control);
        const next = metronomeCommandQueue.then(async () => {
            try {
                const body = new URLSearchParams({
                    csrf_token: csrfToken,
                    enabled: metronomeEnabled.checked ? "1" : "0",
                    volume: metronomeVolume.value,
                    subdivision: metronomeSubdivision.value,
                    accent_first: metronomeAccent.checked ? "1" : "0",
                    sound: metronomeSound.value,
                });
                const response = await fetch("/transport/metronome", {
                    method: "POST",
                    headers: {"Content-Type": "application/x-www-form-urlencoded"},
                    body
                });
                const result = await response.json();
                if (!response.ok) {
                    throw new Error(result.error || "Commande métronome impossible.");
                }
                metronomeStatus.className = result.persisted === false
                    ? "warning"
                    : "success";
                metronomeStatus.textContent = result.persisted === false
                    ? "Métronome appliqué, mais la persistance a échoué."
                    : "Réglages du métronome appliqués.";
                await updateStatus();
            } catch (error) {
                metronomeStatus.className = "error";
                metronomeStatus.textContent = error.message;
            } finally {
                metronomeControlsInFlight.delete(control);
            }
        });
        metronomeCommandQueue = next.catch(() => undefined);
        await next;
    }

    metronomeEnabled.addEventListener("change", () => sendMetronomeCommand(metronomeEnabled));
    metronomeVolume.addEventListener("input", () => {
        metronomeVolumeValue.textContent =
            `${Math.round(Number(metronomeVolume.value) * 100)}%`;
    });
    metronomeVolume.addEventListener("change", () => sendMetronomeCommand(metronomeVolume));
    metronomeSubdivision.addEventListener("change", () =>
        sendMetronomeCommand(metronomeSubdivision)
    );
    metronomeSound.addEventListener("change", () =>
        sendMetronomeCommand(metronomeSound)
    );
    metronomeAccent.addEventListener("change", () =>
        sendMetronomeCommand(metronomeAccent)
    );
    document.addEventListener("visibilitychange", () => {
        if (!document.hidden) updateStatus();
    });
    updateStatus();
})();
