"use strict";

const requestHeader = { "X-Looper-Pi-Request": "web-ui" };
const STATUS_REFRESH_INTERVAL_MS = 1500;
const CPU_ALERT_THRESHOLD_PERCENT = 80;
const MEMORY_ALERT_THRESHOLD_PERCENT = 90;
const LOOP_ANIMATING_STATES = new Set([
  "Recording",
  "Waiting to stop",
  "Playing",
  "Overdubbing",
  "Multiplying",
  "Inserting",
  "Replacing",
  "Delay",
  "Muted",
  "Scratching",
  "One shot",
  "Substitute",
]);
const LOOP_PALETTE = shuffleLoopPalette([
  "track-orange",
  "track-yellow",
  "track-teal",
  "track-blue",
  "track-purple",
  "track-coral",
]);
let cards = [];
let currentSettings = null;
let serviceActive = false;
let activeSettingsLoop = null;

function shuffleLoopPalette(palette) {
  for (let index = palette.length - 1; index > 0; index -= 1) {
    const swapIndex = Math.floor(Math.random() * (index + 1));
    [palette[index], palette[swapIndex]] = [palette[swapIndex], palette[index]];
  }
  return palette;
}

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
  updateTheoreticalLatency();
}

function renderLoops(loops) {
  const container = document.querySelector("#loops");
  const existingCards = new Map(
    Array.from(container.children, (card) => [Number(card.dataset.loopIndex), card]),
  );
  const displayedIndexes = new Set();

  loops.forEach((loop, index) => {
    let card = existingCards.get(loop.index);
    if (!card) card = createLoopCard(loop.index);
    displayedIndexes.add(loop.index);
    const currentCard = container.children[index];
    if (currentCard !== card) container.insertBefore(card, currentCard || null);
    updateLoopCard(card, loop);
  });

  for (const card of Array.from(container.children)) {
    if (!displayedIndexes.has(Number(card.dataset.loopIndex))) card.remove();
  }
}

function createLoopCard(loopIndex) {
  const card = document.createElement("article");
  card.className = "loop-card";
  card.dataset.loopIndex = String(loopIndex);
  card.dataset.progress = "0";
  card.classList.add(LOOP_PALETTE[loopIndex % LOOP_PALETTE.length]);

  const progressFill = document.createElement("div");
  progressFill.className = "loop-progress-fill";
  progressFill.setAttribute("aria-hidden", "true");

  const heading = document.createElement("div");
  heading.className = "loop-heading";
  const title = document.createElement("h3");
  title.textContent = `Loop ${loopIndex + 1}`;
  const state = document.createElement("span");
  state.className = "loop-state";
  heading.append(title, state);

  const timeline = document.createElement("div");
  timeline.className = "loop-timeline-meta";
  const timelineLabel = document.createElement("span");
  timelineLabel.className = "loop-timeline-label";
  timelineLabel.textContent = "POSITION";
  const timelineTime = document.createElement("span");
  timelineTime.className = "loop-timeline-time";
  timeline.append(timelineLabel, timelineTime);

  const message = document.createElement("p");
  message.className = "loop-state loop-error";
  const actions = document.createElement("div");
  actions.className = "loop-actions";
  const buttons = [
    ["record", "Record"],
    ["overdub", "Overdub"],
    ["play", "Play / Retrigger"],
    ["pause", "Pause / Resume"],
    ["mute", "Mute"],
    ["clear", "Clear"],
    ["settings", "Mix"],
  ];
  for (const [action, label] of buttons) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = `button ${action === "clear" ? "button-danger" : "button-secondary"}`;
    button.textContent = label;
    button.disabled = !serviceActive;
    button.addEventListener("click", () => {
      if (action === "settings") openLoopSettings(loopIndex);
      else sendLoopCommand(loopIndex, action);
    });
    actions.append(button);
  }
  card.append(progressFill, heading, timeline, message, actions);
  return card;
}

function updateLoopCard(card, loop) {
  const previousState = card.dataset.state;
  card.dataset.state = loop.state;
  const state = card.querySelector(".loop-heading .loop-state");
  if (state.textContent !== loop.state) state.textContent = loop.state;
  const message = card.querySelector(".loop-error");
  const nextMessage = loop.error
    || (loop.timeline_error ? `Timeline unavailable: ${loop.timeline_error}` : "");
  if (message.textContent !== nextMessage) message.textContent = nextMessage;

  const progressFill = card.querySelector(".loop-progress-fill");
  const position = Number(loop.position);
  const length = Number(loop.length);
  const hasTimeline = Number.isFinite(position) && position >= 0
    && Number.isFinite(length) && length > 0;
  const progress = hasTimeline ? Math.min(position / length, 1) : 0;
  const hasPosition = Number.isFinite(position) && position >= 0;
  const isAnimating = LOOP_ANIMATING_STATES.has(loop.state) && hasTimeline;
  const wasAnimating = LOOP_ANIMATING_STATES.has(previousState);
  const previousProgress = Number(card.dataset.progress);
  const loopWrapped = isAnimating && progress < previousProgress - 0.5;
  const shouldSetStaticProgress = !isAnimating
    && (wasAnimating || Math.abs(progress - previousProgress) > 0.001);
  if (isAnimating || shouldSetStaticProgress) {
    const displayedProgress = progressFillScale(progressFill);
    for (const animation of progressFill.getAnimations()) animation.cancel();
    const startProgress = loopWrapped ? 1 : displayedProgress;
    const duration = isAnimating
      && !window.matchMedia("(prefers-reduced-motion: reduce)").matches
      ? STATUS_REFRESH_INTERVAL_MS
      : 0;
    progressFill.animate(
      [
        { transform: `scaleX(${startProgress})` },
        { transform: `scaleX(${progress})` },
      ],
      { duration, easing: "linear", fill: "forwards" },
    );
  }
  card.dataset.progress = String(progress);

  const timelineTime = card.querySelector(".loop-timeline-time");
  let nextTimelineTime = "--:--.- / --:--.-";
  if (loop.state === "Recording" && hasPosition) {
    nextTimelineTime = `REC ${formatLoopTime(position)}`;
  } else if (hasTimeline) {
    nextTimelineTime = `${formatLoopTime(position)} / ${formatLoopTime(length)}`;
  }
  if (timelineTime.textContent !== nextTimelineTime) {
    timelineTime.textContent = nextTimelineTime;
  }

  for (const button of card.querySelectorAll("button")) {
    button.disabled = !serviceActive || loop.state === "Unavailable";
  }
}

function progressFillScale(fill) {
  const transform = getComputedStyle(fill).transform;
  return transform === "none" ? 0 : Number(transform.slice(7).split(",")[0]);
}

function formatLoopTime(seconds) {
  const minutes = Math.floor(seconds / 60);
  const remainder = (seconds % 60).toFixed(1).padStart(4, "0");
  return `${String(minutes).padStart(2, "0")}:${remainder}`;
}

function updateSystemMeters(resources) {
  updateSystemMeter(
    "cpu",
    resources?.cpu,
    CPU_ALERT_THRESHOLD_PERCENT,
    `Realtime alert above ${CPU_ALERT_THRESHOLD_PERCENT}%`,
  );
  updateSystemMeter(
    "memory",
    resources?.memory,
    MEMORY_ALERT_THRESHOLD_PERCENT,
    `Red above ${MEMORY_ALERT_THRESHOLD_PERCENT}%`,
  );
}

function updateXrunMeter(xruns) {
  const meter = document.querySelector("#xrun-meter");
  const value = document.querySelector("#xrun-value");
  const detail = document.querySelector("#xrun-detail");
  const hasCount = Number.isInteger(xruns?.count) && xruns.count >= 0;
  meter.dataset.state = hasCount
    ? xruns.count > 0 ? "alert" : "normal"
    : "unknown";
  value.textContent = hasCount ? String(xruns.count) : "--";
  detail.textContent = hasCount ? xruns.scope || "Since monitor connected" : "Unavailable";
  meter.title = xruns?.error || "";
}

function updateSystemMeter(name, metrics, alertThreshold, idleMessage) {
  const meter = document.querySelector(`#${name}-meter`);
  const gauge = document.querySelector(`#${name}-gauge`);
  const valueLabel = document.querySelector(`#${name}-value`);
  const detail = document.querySelector(`#${name}-detail`);
  const percent = metrics?.percent;
  const hasValue = typeof percent === "number" && Number.isFinite(percent);
  let state = "unknown";
  if (hasValue) state = percent > alertThreshold ? "alert" : "normal";

  meter.dataset.state = state;
  gauge.value = hasValue ? Math.max(0, Math.min(percent, 100)) : 0;
  valueLabel.textContent = hasValue ? `${percent.toFixed(1)}%` : "--%";
  meter.title = metrics?.error || "";

  if (name === "memory") {
    const hasAmounts = Number.isFinite(metrics?.used_bytes)
      && Number.isFinite(metrics?.total_bytes);
    detail.textContent = hasAmounts
      ? `${formatMemory(metrics.used_bytes)} / ${formatMemory(metrics.total_bytes)}`
      : metrics?.error ? "Unavailable" : "Waiting for reading";
    gauge.setAttribute(
      "aria-valuetext",
      hasValue ? `Memory usage ${percent.toFixed(1)} percent` : "Memory usage unavailable",
    );
    return;
  }

  detail.textContent = hasValue ? idleMessage : metrics?.error ? "Unavailable" : "Sampling…";
  gauge.setAttribute(
    "aria-valuetext",
    hasValue ? `Total CPU usage ${percent.toFixed(1)} percent` : "Total CPU usage unavailable",
  );
}

function formatMemory(bytes) {
  const gibibytes = bytes / (1024 ** 3);
  return gibibytes >= 1
    ? `${gibibytes.toFixed(1)} GB`
    : `${Math.round(bytes / (1024 ** 2))} MB`;
}

function updateTheoreticalLatency() {
  const sampleRate = Number(document.querySelector("#sample-rate").value);
  const periodFrames = Number(document.querySelector("#period-frames").value);
  const periods = Number(document.querySelector("#periods").value);
  const directionLabel = document.querySelector("#latency-direction");
  const roundTripLabel = document.querySelector("#latency-round-trip");

  if (
    !Number.isFinite(sampleRate) || sampleRate <= 0
    || !Number.isFinite(periodFrames) || periodFrames <= 0
    || !Number.isFinite(periods) || periods <= 0
  ) {
    directionLabel.textContent = "Unavailable";
    roundTripLabel.textContent = "Unavailable";
    return;
  }

  const directionMilliseconds = (periodFrames * periods * 1000) / sampleRate;
  directionLabel.textContent = `~${directionMilliseconds.toFixed(1)} ms`;
  roundTripLabel.textContent = `~${(directionMilliseconds * 2).toFixed(1)} ms`;
}

function panPositionLabel(value) {
  if (Math.abs(value - 0.5) < 0.005) return "Center";
  return value < 0.5
    ? `L ${Math.round((0.5 - value) * 200)}%`
    : `R ${Math.round((value - 0.5) * 200)}%`;
}

function setPanControl(value) {
  const numericValue = Number(value);
  if (!Number.isFinite(numericValue)) return;
  const pan = Math.max(0, Math.min(1, numericValue));
  const knob = document.querySelector("#track-pan-knob");
  const label = panPositionLabel(pan);
  knob.setAttribute("aria-valuenow", pan.toFixed(2));
  knob.setAttribute("aria-valuetext", label);
  document.querySelector("#track-pan-value").textContent = label;

  const marker = knob.querySelector(".pan-knob-marker");
  for (const animation of marker.getAnimations()) animation.cancel();
  marker.animate(
    [{ transform: `rotate(${pan * 270 - 135}deg)` }],
    { duration: 0, fill: "forwards" },
  );
}

async function openLoopSettings(loopIndex) {
  try {
    const settings = await request(`/api/looper/settings?loop=${loopIndex}`);
    activeSettingsLoop = settings.loop;
    const volume = document.querySelector("#track-volume");
    volume.value = String(settings.wet);
    document.querySelector("#track-volume-value").textContent =
      `${Math.round(settings.wet * 100)}%`;
    document.querySelector("#loop-settings-title").textContent =
      `Loop ${settings.loop + 1} mix`;
    setPanControl(settings.pan);
    document.querySelector("#loop-settings-dialog").showModal();
  } catch (error) {
    showMessage(error.message, true);
  }
}

async function saveTrackSettings(event) {
  event.preventDefault();
  if (activeSettingsLoop === null) return;
  const pan = Number(document.querySelector("#track-pan-knob").getAttribute("aria-valuenow"));
  const wet = Number(document.querySelector("#track-volume").value);
  try {
    await request("/api/looper/settings", {
      method: "POST",
      body: JSON.stringify({ loop: activeSettingsLoop, wet, pan }),
    });
    document.querySelector("#loop-settings-dialog").close();
    showMessage(`Loop ${activeSettingsLoop + 1} mix settings applied.`);
    await refreshStatus();
  } catch (error) {
    showMessage(error.message, true);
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
    updateSystemMeters(status.system_resources);
    updateXrunMeter(status.xruns);
    const systemError = status.audio_service.error || status.jack.error;
    if (systemError) showMessage(systemError, true);
    else showMessage("");
    renderLoops(status.loops);
    document.querySelector("#last-updated").textContent =
      `Last updated ${new Date().toLocaleTimeString()}`;
  } catch (error) {
    setHeaderStatus("looper", { label: "Unknown", state: "unknown" });
    setHeaderStatus("jack", { label: "Unknown", state: "unknown" });
    updateSystemMeters(null);
    updateXrunMeter(null);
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
  document.querySelector("#track-settings-form").addEventListener("submit", saveTrackSettings);
  document.querySelector("#close-loop-settings").addEventListener("click", () => {
    document.querySelector("#loop-settings-dialog").close();
  });
  document.querySelector("#cancel-loop-settings").addEventListener("click", () => {
    document.querySelector("#loop-settings-dialog").close();
  });
  document.querySelector("#loop-settings-dialog").addEventListener("click", (event) => {
    if (event.target === event.currentTarget) event.currentTarget.close();
  });
  document.querySelector("#track-volume").addEventListener("input", (event) => {
    document.querySelector("#track-volume-value").textContent =
      `${Math.round(Number(event.target.value) * 100)}%`;
  });
  setupPanKnob();
  for (const control of ["#sample-rate", "#period-frames", "#periods"]) {
    document.querySelector(control).addEventListener("change", updateTheoreticalLatency);
  }
  document.querySelector("#stop-audio").addEventListener("click", stopAudio);
  document.querySelector("#alsa-device").addEventListener("change", () => {
    renderMixerControls(cards.find((card) => card.id === selectedCard().cardId), currentSettings);
  });
  document.querySelector("#mixer-control").addEventListener("change", () => updateMixerValues());
  updateTheoreticalLatency();

  try {
    const result = await request("/api/config");
    populateSettings(result.settings);
    await loadDevices(result.settings);
    await refreshStatus();
    window.setInterval(refreshStatus, STATUS_REFRESH_INTERVAL_MS);
  } catch (error) {
    showMessage(error.message, true);
    setHeaderStatus("looper", { label: "Unknown", state: "unknown" });
    setHeaderStatus("jack", { label: "Unknown", state: "unknown" });
    updateSystemMeters(null);
    updateXrunMeter(null);
  }
}

function setupPanKnob() {
  const knob = document.querySelector("#track-pan-knob");
  let dragStart = null;

  knob.addEventListener("pointerdown", (event) => {
    event.preventDefault();
    knob.setPointerCapture(event.pointerId);
    dragStart = {
      pointerId: event.pointerId,
      y: event.clientY,
      value: Number(knob.getAttribute("aria-valuenow")),
    };
  });
  knob.addEventListener("pointermove", (event) => {
    if (!dragStart || event.pointerId !== dragStart.pointerId) return;
    setPanControl(dragStart.value + (dragStart.y - event.clientY) / 120);
  });
  knob.addEventListener("pointerup", () => {
    dragStart = null;
  });
  knob.addEventListener("pointercancel", () => {
    dragStart = null;
  });
  knob.addEventListener("keydown", (event) => {
    const currentValue = Number(knob.getAttribute("aria-valuenow"));
    let nextValue = currentValue;
    if (event.key === "ArrowLeft" || event.key === "ArrowDown") nextValue -= 0.01;
    else if (event.key === "ArrowRight" || event.key === "ArrowUp") nextValue += 0.01;
    else if (event.key === "Home") nextValue = 0;
    else if (event.key === "End") nextValue = 1;
    else return;
    event.preventDefault();
    setPanControl(nextValue);
  });
}

initialize();
