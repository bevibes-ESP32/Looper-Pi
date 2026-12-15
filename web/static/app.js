"use strict";

const requestHeader = { "X-Looper-Pi-Request": "web-ui" };
let cards = [];
let currentSettings = null;
let serviceActive = false;

function setupTabs() {
  const tabs = Array.from(document.querySelectorAll('[role="tab"]'));
  tabs.forEach((tab, index) => {
    tab.addEventListener("click", () => activateTab(index, false));
    tab.addEventListener("keydown", (event) => {
      let nextIndex = index;
      if (event.key === "ArrowRight") nextIndex = (index + 1) % tabs.length;
      else if (event.key === "ArrowLeft") nextIndex = (index + tabs.length - 1) % tabs.length;
      else if (event.key === "Home") nextIndex = 0;
      else if (event.key === "End") nextIndex = tabs.length - 1;
      else return;
      event.preventDefault();
      activateTab(nextIndex, true);
    });
  });

  function activateTab(activeIndex, moveFocus) {
    tabs.forEach((tab, index) => {
      const active = index === activeIndex;
      tab.classList.toggle("is-active", active);
      tab.setAttribute("aria-selected", String(active));
      tab.tabIndex = active ? 0 : -1;
      document.getElementById(tab.getAttribute("aria-controls")).hidden = !active;
    });
    if (moveFocus) tabs[activeIndex].focus();
  }
}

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
  if (!response.ok) throw new Error(payload.error || `HTTP error ${response.status}`);
  return payload;
}

function showMessage(message, isError = false) {
  const element = document.querySelector("#action-message");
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
  addOption(controlSelect, "", "No ALSA change");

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
        label: `${card.name} (${card.id}), device ${device}`,
      });
    }
  }
  if (deviceOptions.length === 0) {
    addOption(select, "", "No duplex ALSA device detected");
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
    title.textContent = `Loop ${loop.index + 1}`;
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
      ["play", "Play / Retrigger"],
      ["pause", "Pause / Resume"],
      ["mute", "Mute"],
      ["clear", "Clear"],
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
    const audioServiceState = status.audio_service.state.toLowerCase();
    const looperStatus = audioServiceState === "active"
      ? { label: "Running", state: "running" }
      : audioServiceState === "inactive"
        ? { label: "Stopped", state: "stopped" }
        : audioServiceState === "failed"
          ? { label: "Error", state: "error" }
          : { label: "Unknown", state: "unknown" };
    const jackState = status.jack.state.toLowerCase();
    const jackStatus = jackState.includes("started")
      ? { label: "Running", state: "running" }
      : jackState.includes("stopped")
        ? { label: "Stopped", state: "stopped" }
        : jackState === "unknown"
          ? { label: "Unknown", state: "unknown" }
          : { label: status.jack.state, state: "unknown" };
    setHeaderStatus("looper", looperStatus);
    setHeaderStatus("jack", jackStatus);
    const systemError = status.audio_service.error || status.jack.error;
    if (systemError) showMessage(systemError, true);
    else showMessage("");
    renderLoops(status.loops);
    document.querySelector("#last-updated").textContent =
      `Last updated ${new Date().toLocaleTimeString()}`;
  } catch (error) {
    setHeaderStatus("looper", { label: "Unknown", state: "unknown" });
    setHeaderStatus("jack", { label: "Unknown", state: "unknown" });
    showMessage(error.message, true);
  }
}

function setHeaderStatus(name, status) {
  const indicator = document.querySelector(`#${name}-indicator`);
  indicator.dataset.state = status.state;
  document.querySelector(`#${name}-status`).textContent = status.label;
}

async function sendLoopCommand(loop, action) {
  if (action === "clear" && !window.confirm(
    `Clear Loop ${loop + 1} and undo its recorded operations?`,
  )) {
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
  await persistSettings(event, true);
}

async function saveLoopSettings(event) {
  await persistSettings(event, false);
}

async function persistSettings(event, includeAudioSettings) {
  event.preventDefault();
  if (serviceActive && !window.confirm(
    "Restarting JACK and SooperLooper will stop the audio engine and clear loops currently in memory. Continue?",
  )) {
    return;
  }
  if (!includeAudioSettings && !currentSettings?.alsa_card_id) {
    showMessage("Save an audio device in the Audio tab before applying the loop count.", true);
    return;
  }
  if (includeAudioSettings && document.querySelector("#alsa-device").disabled) {
    showMessage("No duplex ALSA device is available.", true);
    return;
  }
  let settings;
  if (includeAudioSettings) {
    const device = selectedCard();
    const mixerControl = document.querySelector("#mixer-control").value;
    const mixerValue = document.querySelector("#mixer-value").value;
    settings = {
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
  } else {
    settings = {
      ...currentSettings,
      loop_count: Number(document.querySelector("#loop-count").value),
    };
  }
  showMessage("Saving settings and restarting the audio engine...");
  try {
    const result = await request("/api/config", {
      method: "POST",
      body: JSON.stringify({ settings }),
    });
    currentSettings = result.settings;
    showMessage("Settings saved; JACK and SooperLooper are running.");
    await refreshStatus();
  } catch (error) {
    showMessage(error.message, true);
  }
}

async function stopAudio() {
  if (!window.confirm(
    "Stop JACK and SooperLooper? Loops in memory will be lost. The service will remain enabled for the next Pi startup.",
  )) return;
  try {
    await request("/api/audio/service", {
      method: "POST",
      body: JSON.stringify({ action: "stop" }),
    });
    showMessage("The audio engine is stopped. It will restart the next time the Pi boots.");
    await refreshStatus();
  } catch (error) {
    showMessage(error.message, true);
  }
}

async function initialize() {
  setupTabs();
  document.querySelector("#audio-form").addEventListener("submit", saveAudioSettings);
  document.querySelector("#loop-settings-form").addEventListener("submit", saveLoopSettings);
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
    setHeaderStatus("looper", { label: "Unknown", state: "unknown" });
    setHeaderStatus("jack", { label: "Unknown", state: "unknown" });
  }
}

initialize();
