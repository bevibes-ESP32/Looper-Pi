
(() => {
    const xrunCount = document.getElementById("xrun-count");
    const xrunStatus = document.getElementById("xrun-status");
    const xrunLast = document.getElementById("xrun-last");
    const xrunHistory = document.getElementById("xrun-history");
    const xrunReset = document.getElementById("xrun-reset");
    const jackStatus = document.getElementById("jack-status");
    const jackActionStatus = document.getElementById("jack-action-status");
    const jackRestart = document.getElementById("jack-restart");
    const csrfToken = document.querySelector('input[name="csrf_token"]').value;

    async function updateXrunCount() {
        try {
            const response = await fetch("/xruns", {cache: "no-store"});
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || "Lecture du compteur impossible.");
            if (result.status === "active") {
                xrunCount.textContent = new Intl.NumberFormat("fr-FR").format(result.count);
                xrunStatus.className = "success";
                xrunStatus.textContent = "Suivi du journal JACK actif";
                xrunReset.disabled = false;
            } else {
                xrunCount.textContent = "—";
                xrunStatus.className = result.status === "unavailable" ? "error" : "warning";
                xrunStatus.textContent = result.error || "Compteur en démarrage";
                xrunReset.disabled = true;
            }
            if (result.last_occurrence) {
                const occurred = new Date(result.last_occurrence);
                xrunLast.textContent =
                    `Dernière occurrence : ${occurred.toLocaleString("fr-FR")}`;
            } else {
                xrunLast.textContent = "Dernière occurrence : aucune";
            }
            xrunHistory.replaceChildren();
            for (const entry of (result.history || []).slice().reverse()) {
                const item = document.createElement("li");
                item.textContent =
                    `${new Date(entry.occurred_at).toLocaleString("fr-FR")} — ${entry.message}`;
                xrunHistory.append(item);
            }
        } catch (error) {
            xrunCount.textContent = "—";
            xrunStatus.className = "error";
            xrunStatus.textContent = error.message;
            xrunReset.disabled = true;
            xrunLast.textContent = "Dernière occurrence : inconnue";
            xrunHistory.replaceChildren();
        }
    }

    xrunReset.addEventListener("click", async () => {
        xrunReset.disabled = true;
        try {
            const body = new URLSearchParams({csrf_token: csrfToken});
            const response = await fetch("/xruns/reset", {
                method: "POST",
                headers: {"Content-Type": "application/x-www-form-urlencoded"},
                body
            });
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || "Réinitialisation impossible.");
            xrunCount.textContent = "0";
            xrunStatus.className = "success";
            xrunStatus.textContent = "Compteur réinitialisé";
        } catch (error) {
            xrunStatus.className = "error";
            xrunStatus.textContent = error.message;
        } finally {
            await updateXrunCount();
        }
    });

    updateXrunCount();
    window.setInterval(() => {
        if (!document.hidden) updateXrunCount();
    }, 5000);

    jackRestart.addEventListener("click", async () => {
        if (!window.confirm("Le redémarrage interrompt momentanément l’audio et peut couper les loops. Continuer ?")) {
            return;
        }
        jackRestart.disabled = true;
        jackActionStatus.className = "warning";
        jackActionStatus.textContent = "Redémarrage de JACK en cours…";
        try {
            const body = new URLSearchParams({csrf_token: csrfToken});
            const response = await fetch("/jack/restart", {
                method: "POST",
                headers: {"Content-Type": "application/x-www-form-urlencoded"},
                body
            });
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || "Le redémarrage de JACK a échoué.");
            jackStatus.textContent = "active";
            jackActionStatus.className = "success";
            jackActionStatus.textContent = "JACK a redémarré et ses ports audio sont disponibles.";
        } catch (error) {
            jackStatus.textContent = "erreur";
            jackActionStatus.className = "error";
            jackActionStatus.textContent = error.message;
        } finally {
            jackRestart.disabled = false;
        }
    });

    const form = document.querySelector('form[action="/apply"]');
    const audioCard = form.querySelector('[name="audio_card"]');
    const inputSource = form.querySelector('[name="input_source"]');
    const sampleRate = form.querySelector('[name="sample_rate"]');
    const bufferSize = form.querySelector('[name="buffer_size"]');
    const periods = form.querySelector('[name="periods"]');
    const status = document.getElementById("sample-rate-status");
    const detectButton = document.getElementById("detect-sample-rates");
    const latency = document.getElementById("theoretical-latency");
    const applyButton = form.querySelector('button[type="submit"]');
    const controls = [audioCard];
    const looperData = JSON.parse(document.getElementById("looper-data").textContent);
    const audioCardsById = looperData.audio_cards;
    const captureSourcesByCard = looperData.capture_sources;
    let verifiedKey = "";
    let requestId = 0;

    function updateInputSources() {
        const previousValue = inputSource.value;
        const options = captureSourcesByCard[audioCard.value] || [];
        inputSource.replaceChildren();
        if (options.length === 0) {
            const option = document.createElement("option");
            option.value = "";
            option.textContent = "Aucun sélecteur de source détecté";
            inputSource.append(option);
            return;
        }
        for (const source of options) {
            const option = document.createElement("option");
            option.value = source.value;
            option.textContent = source.label;
            inputSource.append(option);
        }
        inputSource.value = options.some(source => source.value === previousValue)
            ? previousValue
            : (options.find(source => source.selected) || options[0]).value;
    }

    function currentKey() {
        return audioCard.value;
    }

    function updateTheoreticalLatency() {
        if (!audioCard.value || !verifiedKey || verifiedKey !== currentKey()) {
            latency.textContent = "—";
            return;
        }
        const rate = Number(sampleRate.value);
        const frames = Number(bufferSize.value);
        const periodCount = Number(periods.value);
        if (!rate || !frames || !periodCount) {
            latency.textContent = "—";
            return;
        }
        const milliseconds = (frames * periodCount * 1000) / rate;
        const formatted = new Intl.NumberFormat("fr-FR", {
            minimumFractionDigits: 2,
            maximumFractionDigits: 2
        }).format(milliseconds);
        latency.textContent = formatted;
    }

    async function detectSampleRates() {
        const key = currentKey();
        verifiedKey = "";
        requestId += 1;
        const currentRequest = requestId;
        updateTheoreticalLatency();

        const selectedCard = audioCardsById[audioCard.value];
        if (!selectedCard) {
            sampleRate.disabled = true;
            applyButton.disabled = true;
            status.className = "warning";
            status.textContent = "Sélectionnez une carte audio compatible pour détecter ses fréquences.";
            updateTheoreticalLatency();
            return;
        }

        controls.forEach(control => { control.disabled = true; });
        detectButton.disabled = true;
        sampleRate.disabled = true;
        applyButton.disabled = true;
        status.className = "warning";
        status.textContent = "Détection ALSA stéréo en cours; JACK peut être brièvement arrêté puis relancé.";

        try {
            const body = new URLSearchParams({
                csrf_token: csrfToken,
                capture_device: selectedCard.capture_device,
                playback_device: selectedCard.playback_device,
                input_channels: "2",
                output_channels: "2"
            });
            const response = await fetch("/sample-rates", {
                method: "POST",
                headers: {"Content-Type": "application/x-www-form-urlencoded"},
                body
            });
            const result = await response.json();
            if (currentRequest !== requestId) return;
            if (!response.ok) throw new Error(result.error || "La détection ALSA a échoué.");

            const previousRate = sampleRate.value;
            sampleRate.replaceChildren();
            if (result.rates.length === 0) {
                const option = document.createElement("option");
                option.value = "";
                option.textContent = "Aucune fréquence commune";
                sampleRate.append(option);
                status.className = "error";
                status.textContent =
                    `Aucune fréquence commune. Entrée: ${result.capture_rates.join(", ")} Hz. ` +
                    `Sortie: ${result.playback_rates.join(", ")} Hz.`;
                updateTheoreticalLatency();
                return;
            }

            for (const rate of result.rates) {
                const option = document.createElement("option");
                option.value = String(rate);
                option.textContent = `${new Intl.NumberFormat("fr-FR").format(rate)} Hz`;
                sampleRate.append(option);
            }
            sampleRate.value = result.rates.includes(Number(previousRate))
                ? previousRate
                : String(result.rates[0]);
            sampleRate.disabled = false;
            verifiedKey = key;
            status.className = "success";
            status.textContent = `Fréquences stéréo détectées: ${result.rates
                .map(rate => `${new Intl.NumberFormat("fr-FR").format(rate)} Hz`)
                .join(", ")}.`;
            updateTheoreticalLatency();
        } catch (error) {
            if (currentRequest !== requestId) return;
            status.className = "error";
            status.textContent = error.message;
        } finally {
            if (currentRequest === requestId) {
                controls.forEach(control => { control.disabled = false; });
                detectButton.disabled = false;
                applyButton.disabled = !verifiedKey || verifiedKey !== currentKey();
                updateTheoreticalLatency();
            }
        }
    }

    detectButton.addEventListener("click", () => {
        if (!window.confirm("La détection peut arrêter brièvement JACK et interrompre le transport et les loops. Continuer ?")) {
            return;
        }
        detectSampleRates();
    });
    audioCard.addEventListener("change", updateInputSources);
    sampleRate.addEventListener("change", updateTheoreticalLatency);
    bufferSize.addEventListener("change", updateTheoreticalLatency);
    periods.addEventListener("change", updateTheoreticalLatency);
    form.addEventListener("submit", event => {
        if (!verifiedKey || verifiedKey !== currentKey()) {
            event.preventDefault();
            status.className = "warning";
            status.textContent = "Détection des fréquences requise avant l'application.";
        }
    });

    if (audioCard.value) {
        updateInputSources();
    } else {
        updateInputSources();
        sampleRate.disabled = true;
        applyButton.disabled = true;
        status.className = "warning";
        status.textContent = "Sélectionnez une carte audio compatible pour détecter ses fréquences.";
        updateTheoreticalLatency();
    }
})();
