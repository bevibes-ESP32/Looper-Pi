"use strict";

const requestHeader = { "X-Looper-Pi-Request": "web-ui" };
let cards = [];
let currentSettings = null;
let serviceActive = false;

async function request(path, options = {}) {
  const response = await fetch(path, {
    cache: "no-store",
    ...options,
    headers: {
      ...(options.body ? { "Content-Type": "application/json", ...requestHeader } : {}),
      ...(options.headers || {}),
    },
  });
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || `Erreur HTTP ${response.status}`);
  return payload;
}

function showMessage(message, isError = false) {
  const element = document.querySelector("#audio-message");
  element.textContent = message;
  element.dataset.error = String(isError);
}

function addOption(select, value, label) {
  const option = document.createElement("option");
  option.value = value;
  option.textContent = label;
  select.append(option);
}

function selectedCard() {
  const value = document.querySelector("#alsa-device").value;
  const [cardId, deviceNumber] = value.split("|");
  return { cardId, deviceNumber: Number(deviceNumber) };
}

function renderMixerControls(card, savedSettings) {
  const controlSelect = document.querySelector("#mixer-control");
  const valueSelect = document.querySelector("#mixer-value");
  controlSelect.replaceChildren();
  valueSelect.replaceChildren();
  addOption(controlSelect, "", "Aucun changement ALSA");

  for (const control of card?.mixer_controls || []) {
    addOption(controlSelect, control.name, control.name);
  }
  if (savedSettings?.mixer_control) controlSelect.value = savedSettings.mixer_control;
  updateMixerValues(savedSettings?.mixer_value || "");
}

function updateMixerValues(preferredValue = "") {
  const card = cards.find((item) => item.id === selectedCard().cardId);
  const controlName = document.querySelector("#mixer-control").value;
  const control = card?.mixer_controls?.find((item) => item.name === controlName);
  const valueSelect = document.querySelector("#mixer-value");
  valueSelect.replaceChildren();
  valueSelect.disabled = !control;
  if (!control) {
    addOption(valueSelect, "", "—");
    return;
  }
  if (control.kind === "enum" || control.kind === "switch") {
    for (const value of control.options) addOption(valueSelect, value, value);
  } else {
    for (let value = 0; value <= 100; value += 1) {
      addOption(valueSelect, `${value}%`, `${value}%`);
    }
  }
  const defaultValue = control.kind === "volume" ? `${control.value}%` : String(control.value);
  valueSelect.value = preferredValue || defaultValue;
}

async function loadDevices(settings) {
  const result = await request("/api/audio/devices");
  cards = result.cards;
  const select = document.querySelector("#alsa-device");
  select.replaceChildren();
  const deviceOptions = [];
  for (const card of cards) {
    for (const device of card.devices) {
      deviceOptions.push({
        value: `${card.id}|${device}`,
        label: `${card.name} (${card.id}), périphérique ${device}`,
      });
    }
  }
  if (deviceOptions.length === 0) {
    addOption(select, "", "Aucun périphérique ALSA duplex détecté");
    select.disabled = true;
    return;
  }
  select.disabled = false;
  for (const option of deviceOptions) addOption(select, option.value, option.label);
  const preferred = `${settings.alsa_card_id}|${settings.alsa_device}`;
  select.value = deviceOptions.some((option) => option.value === preferred)
    ? preferred
    : deviceOptions[0].value;
  renderMixerControls(
    cards.find((card) => card.id === selectedCard().cardId),
    settings,
  );
}

function populateSettings(settings) {
  currentSettings = settings;
  document.querySelector("#sample-rate").value = String(settings.sample_rate);
  document.querySelector("#period-frames").value = String(settings.period_frames);
  document.querySelector("#periods").value = String(settings.periods);
  document.querySelector("#channels").value = String(settings.channels);
  document.querySelector("#loop-count").value = String(settings.loop_count);
}

function renderLoops(loops) {
  const container = document.querySelector("#loops");
  container.replaceChildren();
  for (const loop of loops) {
    const card = document.createElement("article");
    card.className = "loop-card";
    card.dataset.state = loop.state;
    const heading = document.createElement("div");
    heading.className = "loop-heading";
    const title = document.createElement("h3");
    title.textContent = `Piste ${loop.index + 1}`;
    const state = document.createElement("span");
    state.className = "loop-state";
    state.textContent = loop.state;
    heading.append(title, state);

    const message = document.createElement("p");
    message.className = "loop-state";
    message.textContent = loop.error || "";
    const actions = document.createElement("div");
    actions.className = "loop-actions";
    const buttons = [
      ["record", "Record"],
      ["overdub", "Overdub"],
      ["play", "Play / Re-trigger"],
      ["pause", "Pause / Reprendre"],
      ["mute", "Mute"],
      ["clear", "Effacer"],
    ];
    for (const [action, label] of buttons) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = `button ${action === "clear" ? "button-danger" : "button-secondary"}`;
      button.textContent = label;
      button.disabled = !serviceActive || loop.state === "Unavailable";
      button.addEventListener("click", () => sendLoopCommand(loop.index, action));
      actions.append(button);
    }
    card.append(heading, message, actions);
    container.append(card);
  }
}

async function refreshStatus() {
  try {
    const status = await request("/api/status");
    const active = status.audio_service.state === "active";
    serviceActive = active;
    const jackText = status.jack.state.toLowerCase().includes("started")
      ? "JACK démarré"
      : `JACK : ${status.jack.state}`;
    document.querySelector("#system-status").textContent =
      `${active ? "Audio actif" : "Audio arrêté"} · ${jackText}`;
    const systemError = status.audio_service.error || status.jack.error;
    if (systemError) showMessage(systemError, true);
    else showMessage("");
    renderLoops(status.loops);
    document.querySelector("#last-updated").textContent =
      `Mis à jour à ${new Date().toLocaleTimeString()}`;
  } catch (error) {
    document.querySelector("#system-status").textContent = "Interface indisponible";
    showMessage(error.message, true);
  }
}

async function sendLoopCommand(loop, action) {
  if (action === "clear" && !window.confirm(`Effacer la piste ${loop + 1} et annuler ses opérations ?`)) {
    return;
  }
  try {
    await request("/api/looper/command", {
      method: "POST",
      body: JSON.stringify({ loop, action }),
    });
    await refreshStatus();
  } catch (error) {
    showMessage(error.message, true);
  }
}

async function saveAudioSettings(event) {
  event.preventDefault();
  if (serviceActive && !window.confirm(
    "Redémarrer JACK et SooperLooper arrêtera le moteur et effacera les boucles actuellement en mémoire. Continuer ?",
  )) {
    return;
  }
  if (document.querySelector("#alsa-device").disabled) {
    showMessage("Aucun périphérique duplex ALSA n’est disponible.", true);
    return;
  }
  const device = selectedCard();
  const mixerControl = document.querySelector("#mixer-control").value;
  const mixerValue = document.querySelector("#mixer-value").value;
  const settings = {
    alsa_card_id: device.cardId,
    alsa_device: device.deviceNumber,
    sample_rate: Number(document.querySelector("#sample-rate").value),
    period_frames: Number(document.querySelector("#period-frames").value),
    periods: Number(document.querySelector("#periods").value),
    channels: Number(document.querySelector("#channels").value),
    loop_count: Number(document.querySelector("#loop-count").value),
    mixer_control: mixerControl,
    mixer_value: mixerControl ? mixerValue : "",
  };
  showMessage("Enregistrement et redémarrage du moteur audio…");
  try {
    const result = await request("/api/config", {
      method: "POST",
      body: JSON.stringify({ settings }),
    });
    currentSettings = result.settings;
    showMessage("Réglages enregistrés ; JACK et SooperLooper sont démarrés.");
    await refreshStatus();
  } catch (error) {
    showMessage(error.message, true);
  }
}

async function stopAudio() {
  if (!window.confirm(
    "Arrêter JACK et SooperLooper ? Les boucles en mémoire seront perdues. Le service reste activé pour le prochain démarrage du Pi.",
  )) return;
  try {
    await request("/api/audio/service", {
      method: "POST",
      body: JSON.stringify({ action: "stop" }),
    });
    showMessage("Le moteur audio est arrêté. Il redémarrera au prochain démarrage du Pi.");
    await refreshStatus();
  } catch (error) {
    showMessage(error.message, true);
  }
}

async function initialize() {
  document.querySelector("#audio-form").addEventListener("submit", saveAudioSettings);
  document.querySelector("#stop-audio").addEventListener("click", stopAudio);
  document.querySelector("#alsa-device").addEventListener("change", () => {
    renderMixerControls(cards.find((card) => card.id === selectedCard().cardId), currentSettings);
  });
  document.querySelector("#mixer-control").addEventListener("change", () => updateMixerValues());

  try {
    const result = await request("/api/config");
    populateSettings(result.settings);
    await loadDevices(result.settings);
    await refreshStatus();
    window.setInterval(refreshStatus, 1500);
  } catch (error) {
    showMessage(error.message, true);
    document.querySelector("#system-status").textContent = "Erreur de configuration";
  }
}

initialize();
