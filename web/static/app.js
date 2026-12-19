"use strict";

const requestHeader = { "X-Looper-Pi-Request": "web-ui" };
const STATUS_REFRESH_INTERVAL_MS = 1500;
const CPU_ALERT_THRESHOLD_PERCENT = 80;
const MEMORY_ALERT_THRESHOLD_PERCENT = 90;
const MIDI_LIBRARY_SECTIONS = [
  { key: "intro", catalogKey: "INTRO", label: "Intro", required: true },
  { key: "verse_1", catalogKey: "VERSE", label: "Verse 1", required: true },
  { key: "chorus", catalogKey: "CHORUS", label: "Chorus", required: true },
  { key: "verse_2", catalogKey: "VERSE", label: "Verse 2", required: true },
  { key: "outro", catalogKey: "OUTRO", label: "Outro", required: true },
  { key: "fill", catalogKey: "FILL", label: "Fill (optional)", required: false },
];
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
let audioServiceState = "unknown";
let audioServiceBusy = false;
let drummerServiceState = "unknown";
let drummerServiceBusy = false;
let drummerSelectionBusy = false;
let drummerOptions = null;
let drummerSelection = null;
let drummerHumanizationDraft = null;
let midiLibraryData = null;
let midiLibraryBusy = false;
let serviceGeneration = 0;
let optionsLoadGeneration = 0;
let optionsSaving = false;
let loopRefreshInFlight = false;
let systemRefreshInFlight = false;
let midiRefreshInFlight = false;
let transportRefreshInFlight = false;
const loopMixSettings = new Map();
const loopMixLoading = new Set();
const loopMixErrors = new Map();
const loopMixSaving = new Set();
const loopMixSaveTimers = new Map();
const loopMixPending = new Set();
const loopSyncSettings = new Map();
const loopSyncLoading = new Set();
const loopSyncErrors = new Map();
const loopSyncSaving = new Set();
const loopSyncPending = new Set();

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

function renderOutputDevices(card, savedSettings) {
  const select = document.querySelector("#alsa-output-device");
  select.replaceChildren();
  const playbackDevices = card?.playback_devices || [];
  if (playbackDevices.length === 0) {
    addOption(select, "", "No playback device detected");
    select.disabled = true;
    return;
  }
  select.disabled = false;
  for (const device of playbackDevices) {
    addOption(
      select,
      String(device.number),
      `${device.name} (device ${device.number})`,
    );
  }
  const preferred = String(savedSettings?.alsa_output_device ?? 0);
  select.value = playbackDevices.some(
    (device) => String(device.number) === preferred,
  )
    ? preferred
    : String(playbackDevices[0].number);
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
  renderOutputDevices(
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
  document.querySelector("#alsa-output-device").value =
    String(settings.alsa_output_device ?? 0);
  document.querySelector("#loop-count").value = String(settings.loop_count);
  document.querySelector("#direct-monitor").checked = settings.direct_monitor === true;
  const loopSelect = document.querySelector("#option-loop");
  loopSelect.replaceChildren();
  for (let loop = 0; loop < settings.loop_count; loop += 1) {
    addOption(loopSelect, String(loop), `Loop ${loop + 1}`);
  }
  const syncSource = document.querySelector("#option-sync-source");
  for (let loop = 1; loop <= settings.loop_count; loop += 1) {
    addOption(syncSource, String(loop), `Loop ${loop}`);
  }
  updateTheoreticalLatency();
  renderAudioLoopMix(settings.loop_count);
}

function renderAudioLoopMix(loopCount) {
  const container = document.querySelector("#audio-loop-mix");
  container.replaceChildren();
  for (let loopIndex = 0; loopIndex < loopCount; loopIndex += 1) {
    const row = document.createElement("section");
    row.className = "audio-loop-mix-row";
    row.dataset.loopIndex = String(loopIndex);
    const title = document.createElement("h4");
    title.textContent = `Loop ${loopIndex + 1}`;
    const volume = document.createElement("label");
    volume.className = "audio-mix-fader";
    const volumeLabel = document.createElement("span");
    volumeLabel.textContent = "Volume";
    const volumeValue = document.createElement("output");
    volumeValue.textContent = "--%";
    const volumeInput = document.createElement("input");
    volumeInput.type = "range";
    volumeInput.min = "0";
    volumeInput.max = "2";
    volumeInput.step = "0.01";
    volumeInput.value = "1";
    volumeInput.dataset.audioMix = "volume";
    volumeInput.disabled = true;
    volume.append(volumeLabel, volumeInput, volumeValue);

    const pan = document.createElement("label");
    pan.className = "audio-mix-fader";
    const panLabel = document.createElement("span");
    panLabel.textContent = "Pan";
    const panValue = document.createElement("output");
    panValue.textContent = "Center";
    const panInput = document.createElement("input");
    panInput.type = "range";
    panInput.min = "0";
    panInput.max = "1";
    panInput.step = "0.01";
    panInput.value = "0.5";
    panInput.dataset.audioMix = "pan";
    panInput.disabled = true;
    pan.append(panLabel, panInput, panValue);

    volumeInput.addEventListener("input", () => {
      volumeValue.textContent = `${Math.round(Number(volumeInput.value) * 100)}%`;
      queueAudioMixSave(loopIndex, volumeInput, panInput);
    });
    panInput.addEventListener("input", () => {
      panValue.textContent = panPositionLabel(Number(panInput.value));
      queueAudioMixSave(loopIndex, volumeInput, panInput);
    });
    row.append(title, volume, pan);
    container.append(row);
  }
}

function queueAudioMixSave(loopIndex, volumeInput, panInput) {
  const card = document.querySelector(
    `.loop-card[data-loop-index="${loopIndex}"]`,
  );
  if (card) {
    card.querySelector(".loop-volume").value = volumeInput.value;
    card.querySelector(".loop-volume-value").textContent =
      `${Math.round(Number(volumeInput.value) * 100)}%`;
    setPanControl(
      card.querySelector(".loop-pan-knob"),
      Number(panInput.value),
    );
    card.dataset.mixDirty = "true";
  }
  queueLoopMixSave(loopIndex);
}

function syncAudioLoopMix() {
  for (const [loopIndex, settings] of loopMixSettings) {
    const row = document.querySelector(
      `.audio-loop-mix-row[data-loop-index="${loopIndex}"]`,
    );
    if (!row) continue;
    const volume = row.querySelector('[data-audio-mix="volume"]');
    const pan = row.querySelector('[data-audio-mix="pan"]');
    volume.value = String(settings.wet);
    pan.value = String(settings.pan);
    volume.disabled = !serviceActive;
    pan.disabled = !serviceActive;
    row.querySelector("output").textContent =
      `${Math.round(settings.wet * 100)}%`;
    row.querySelectorAll("output")[1].textContent =
      panPositionLabel(settings.pan);
  }
}

async function loadGlobalTransport() {
  const tempo = document.querySelector("#global-tempo");
  const meter = document.querySelector("#global-time-signature");
  try {
    const result = await request("/api/looper/global");
    tempo.value = String(result.tempo);
    meter.value = result.time_signature;
    document.querySelector("#drummer-tempo").value = String(result.tempo);
  } catch (error) {
    showMessage(error.message, true);
  }
}

async function saveGlobalTransport(event) {
  event?.preventDefault();
  const tempo = document.querySelector("#global-tempo");
  if (!tempo.checkValidity()) return;
  try {
    const result = await request("/api/looper/global", {
      method: "POST",
      body: JSON.stringify({
        tempo: Number(tempo.value),
        time_signature: document.querySelector("#global-time-signature").value,
      }),
    });
    document.querySelector("#global-tempo").value = String(result.tempo);
    document.querySelector("#global-time-signature").value = result.time_signature;
    document.querySelector("#drummer-tempo").value = String(result.tempo);
    await loadMidiLibrary();
    showMessage("Global tempo and time signature applied.");
  } catch (error) {
    showMessage(error.message, true);
  }
}

let globalTransportSaveTimer = null;

function scheduleGlobalTransportSave() {
  if (globalTransportSaveTimer !== null) {
    window.clearTimeout(globalTransportSaveTimer);
  }
  globalTransportSaveTimer = window.setTimeout(() => {
    globalTransportSaveTimer = null;
    void saveGlobalTransport();
  }, 350);
}

async function tapGlobalTempo() {
  const result = await sendDrummerCommand("tap_tempo");
  if (result) {
    await loadGlobalTransport();
  }
}

async function openLooperOptions() {
  if (!serviceActive) {
    showMessage("Start the audio engine before editing SooperLooper settings.", true);
    return;
  }
  const dialog = document.querySelector("#looper-options-dialog");
  dialog.showModal();
  await loadLooperOptions(Number(document.querySelector("#option-loop").value));
}

async function loadLooperOptions(loopIndex) {
  const generation = ++optionsLoadGeneration;
  const loopSelect = document.querySelector("#option-loop");
  const globalFields = document.querySelector("#global-options");
  const trackFields = document.querySelector("#track-options");
  const applyButton = document.querySelector("#apply-looper-options");
  const message = document.querySelector("#looper-options-message");
  loopSelect.disabled = true;
  globalFields.disabled = true;
  trackFields.disabled = true;
  applyButton.disabled = true;
  message.dataset.error = "false";
  message.textContent = "Reading settings from SooperLooper…";

  try {
    const options = await request(`/api/looper/options?loop=${loopIndex}`);
    if (generation !== optionsLoadGeneration) return;
    document.querySelector("#option-loop").value = String(options.loop);
    document.querySelector("#option-tempo").value = String(options.global.tempo);
    document.querySelector("#global-tempo").value = String(options.global.tempo);
    document.querySelector("#drummer-tempo").value = String(options.global.tempo);
    document.querySelector("#option-sync-source").value =
      String(options.global.sync_source);
    document.querySelector("#option-time-signature").value =
      options.global.time_signature;
    document.querySelector("#global-time-signature").value =
      options.global.time_signature;
    document.querySelector("#option-quantize").value =
      String(options.track.quantize);
    document.querySelector("#option-round").checked = options.track.round;
    document.querySelector("#option-sync").checked = options.track.sync;
    document.querySelector("#option-playback-sync").checked =
      options.track.playback_sync;
    document.querySelector("#option-overdub-quantized").checked =
      options.track.overdub_quantized;
    document.querySelector("#option-relative-sync").checked =
      options.track.relative_sync;
    for (const [name, value] of [
      ["feedback", options.track.feedback],
      ["input-gain", options.track.input_gain],
    ]) {
      document.querySelector(`#option-${name}`).value = String(value);
      document.querySelector(`#option-${name}-value`).textContent =
        `${Math.round(value * 100)}%`;
    }
    globalFields.disabled = false;
    trackFields.disabled = false;
    applyButton.disabled = false;
    message.textContent =
      "Settings are applied now and saved for future audio-engine starts.";
  } catch (error) {
    if (generation !== optionsLoadGeneration) return;
    message.dataset.error = "true";
    message.textContent = `Could not load SooperLooper settings: ${error.message}`;
  } finally {
    if (generation === optionsLoadGeneration) loopSelect.disabled = false;
  }
}

async function saveLooperOptions(event) {
  event.preventDefault();
  if (optionsSaving || document.querySelector("#apply-looper-options").disabled) return;
  optionsSaving = true;
  const applyButton = document.querySelector("#apply-looper-options");
  const message = document.querySelector("#looper-options-message");
  applyButton.disabled = true;
  message.dataset.error = "false";
  message.textContent = "Applying SooperLooper settings…";
  const payload = {
    loop: Number(document.querySelector("#option-loop").value),
    global: {
      tempo: Number(document.querySelector("#option-tempo").value),
      sync_source: Number(document.querySelector("#option-sync-source").value),
      time_signature: document.querySelector("#option-time-signature").value,
    },
    track: {
      quantize: Number(document.querySelector("#option-quantize").value),
      round: document.querySelector("#option-round").checked,
      sync: document.querySelector("#option-sync").checked,
      playback_sync: document.querySelector("#option-playback-sync").checked,
      overdub_quantized: document.querySelector("#option-overdub-quantized").checked,
      relative_sync: document.querySelector("#option-relative-sync").checked,
      feedback: Number(document.querySelector("#option-feedback").value),
      input_gain: Number(document.querySelector("#option-input-gain").value),
    },
  };
  try {
    await request("/api/looper/options", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    document.querySelector("#drummer-tempo").value = String(payload.global.tempo);
    document.querySelector("#global-tempo").value = String(payload.global.tempo);
    document.querySelector("#global-time-signature").value =
      payload.global.time_signature;
    await loadMidiLibrary();
    document.querySelector("#looper-options-dialog").close();
    showMessage(
      "SooperLooper settings applied and saved for future audio-engine starts.",
    );
  } catch (error) {
    message.dataset.error = "true";
    message.textContent = `Could not apply SooperLooper settings: ${error.message}`;
  } finally {
    optionsSaving = false;
    applyButton.disabled = false;
  }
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
    if (serviceActive && !loopSyncSettings.has(loop.index)) {
      void loadLoopSyncOptions(loop.index);
    }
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

  const meters = createLoopMeters();
  const syncControls = createLoopSyncControls(loopIndex);
  const footswitchControls = createLoopFootswitchControls(loopIndex);
  const mixControls = createLoopMixControls(loopIndex);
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
  ];
  for (const [action, label] of buttons) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = `button loop-command-button ${action === "clear" ? "button-danger" : "button-secondary"}`;
    button.textContent = label;
    button.disabled = !serviceActive;
    button.addEventListener("click", () => sendLoopCommand(loopIndex, action));
    actions.append(button);
  }
  card.append(
    progressFill,
    heading,
    timeline,
    meters,
    syncControls,
    footswitchControls,
    mixControls,
    message,
    actions,
  );
  syncLoopMixControls(card);
  return card;
}

function createLoopFootswitchControls(loopIndex) {
  const controls = document.createElement("section");
  controls.className = "loop-footswitch-controls";
  controls.setAttribute("aria-label", `Loop ${loopIndex + 1} footswitch actions`);
  const buttons = document.createElement("div");
  buttons.className = "loop-footswitch-buttons";
  const primary = document.createElement("button");
  primary.type = "button";
  primary.className = "button loop-footswitch-primary";
  primary.textContent = "●";
  primary.setAttribute("aria-label", "Record");
  const mute = document.createElement("button");
  mute.type = "button";
  mute.className = "button loop-footswitch-mute";
  mute.textContent = "🔇";
  mute.setAttribute("aria-label", "Mute");
  setupFootswitchButton(primary, loopIndex, "primary");
  setupFootswitchButton(mute, loopIndex, "mute");
  buttons.append(primary, mute);
  controls.append(buttons);
  return controls;
}

function updateFootswitchButtons(card) {
  const state = card.dataset.state || "";
  const primary = card.querySelector(".loop-footswitch-primary");
  const mute = card.querySelector(".loop-footswitch-mute");
  const muted = state === "Muted" || state === "Off (muted)";
  let primaryAction;
  let primaryIcon;
  let primaryLabel;
  if (muted) {
    primaryAction = "unmute";
    primaryIcon = "🔊";
    primaryLabel = "Unmute";
  } else if (state === "Off") {
    primaryAction = "record";
    primaryIcon = "●";
    primaryLabel = "Record";
  } else if (state === "Playing") {
    primaryAction = "overdub";
    primaryIcon = "⊕";
    primaryLabel = "Overdub";
  } else {
    primaryAction = "play";
    primaryIcon = "▶";
    primaryLabel = "Play";
  }
  primary.dataset.action = primaryAction;
  primary.textContent = primaryIcon;
  primary.title = `${primaryLabel} — hold for Clear`;
  primary.setAttribute("aria-label", primaryLabel);
  mute.dataset.action = muted ? "unmute" : "mute";
  mute.textContent = muted ? "🔊" : "🔇";
  mute.title = muted ? "Unmute — hold for Undo" : "Mute — hold for Undo";
  mute.setAttribute("aria-label", muted ? "Unmute" : "Mute");
}

function setupFootswitchButton(button, loopIndex, kind) {
  let timer = null;
  let longTriggered = false;
  let keyboard = false;

  const cancelTimer = () => {
    if (timer !== null) window.clearTimeout(timer);
    timer = null;
  };
  const begin = (event) => {
    if (event.pointerId !== undefined) {
      button.setPointerCapture(event.pointerId);
    }
    longTriggered = false;
    cancelTimer();
    timer = window.setTimeout(() => {
      longTriggered = true;
      void sendLoopCommand(
        loopIndex,
        kind === "primary" ? "clear" : "undo",
        false,
      );
    }, 650);
  };
  const end = () => {
    cancelTimer();
    if (!longTriggered) {
      const card = document.querySelector(
        `.loop-card[data-loop-index="${loopIndex}"]`,
      );
      const state = card?.dataset.state || "";
      if (kind === "primary") {
        const action = state === "Muted" || state === "Off (muted)"
          ? "mute"
          : state === "Off"
            ? "record"
            : state === "Playing"
              ? "overdub"
              : "play";
        void sendLoopCommand(loopIndex, action, false);
      } else {
        void sendLoopCommand(loopIndex, "mute", false);
      }
    }
  };

  button.addEventListener("pointerdown", begin);
  button.addEventListener("pointerup", end);
  button.addEventListener("pointercancel", cancelTimer);
  button.addEventListener("keydown", (event) => {
    if (!["Enter", " "].includes(event.key) || keyboard) return;
    event.preventDefault();
    keyboard = true;
    begin({});
  });
  button.addEventListener("keyup", (event) => {
    if (!["Enter", " "].includes(event.key) || !keyboard) return;
    event.preventDefault();
    keyboard = false;
    end();
  });
}

function createLoopSyncControls(loopIndex) {
  const controls = document.createElement("section");
  controls.className = "loop-sync-controls";
  controls.setAttribute("aria-label", `Loop ${loopIndex + 1} synchronization settings`);
  const title = document.createElement("h4");
  title.textContent = "Synchronization";
  controls.append(title);

  const quantize = document.createElement("label");
  quantize.className = "field loop-sync-quantize";
  const quantizeLabel = document.createElement("span");
  quantizeLabel.textContent = "Quantize";
  const quantizeSelect = document.createElement("select");
  quantizeSelect.className = "loop-sync-quantize-select";
  for (const [value, label] of [
    ["0", "Off"],
    ["1", "Cycle"],
    ["2", "Eighth"],
    ["3", "Loop"],
  ]) {
    addOption(quantizeSelect, value, label);
  }
  quantize.append(quantizeLabel, quantizeSelect);

  const toggles = document.createElement("div");
  toggles.className = "loop-sync-toggles";
  for (const [name, label] of [
    ["round", "Round"],
    ["sync", "Sync"],
    ["playback_sync", "Playback sync"],
    ["overdub_quantized", "Quantized overdub"],
    ["relative_sync", "Relative sync"],
  ]) {
    const toggle = document.createElement("label");
    toggle.className = "loop-sync-toggle";
    const input = document.createElement("input");
    input.type = "checkbox";
    input.dataset.syncControl = name;
    const text = document.createElement("span");
    text.textContent = label;
    toggle.append(input, text);
    toggles.append(toggle);
  }

  const status = document.createElement("p");
  status.className = "loop-sync-status";
  status.setAttribute("aria-live", "polite");

  controls.append(quantize, toggles, status);
  for (const control of controls.querySelectorAll("input, select")) {
    control.addEventListener("change", () => {
      const card = controls.closest(".loop-card");
      card.dataset.syncDirty = "true";
      syncLoopSyncControls(card);
      void saveLoopSyncOptions(loopIndex);
    });
  }
  return controls;
}

async function loadLoopSyncOptions(loopIndex) {
  if (loopSyncSettings.has(loopIndex) || loopSyncLoading.has(loopIndex)) return;
  loopSyncLoading.add(loopIndex);
  const card = document.querySelector(
    `.loop-card[data-loop-index="${loopIndex}"]`,
  );
  if (card) syncLoopSyncControls(card);
  try {
    const result = await request(`/api/looper/options?loop=${loopIndex}`);
    loopSyncSettings.set(loopIndex, result.track);
    loopSyncErrors.delete(loopIndex);
    const currentCard = document.querySelector(
      `.loop-card[data-loop-index="${loopIndex}"]`,
    );
    if (currentCard) {
      currentCard.dataset.syncLoaded = "true";
      syncLoopSyncControls(currentCard);
    }
  } catch (error) {
    loopSyncErrors.set(loopIndex, error.message);
  } finally {
    loopSyncLoading.delete(loopIndex);
    const currentCard = document.querySelector(
      `.loop-card[data-loop-index="${loopIndex}"]`,
    );
    if (currentCard) syncLoopSyncControls(currentCard);
  }
}

async function saveLoopSyncOptions(loopIndex) {
  const settings = loopSyncSettings.get(loopIndex);
  const card = document.querySelector(
    `.loop-card[data-loop-index="${loopIndex}"]`,
  );
  if (!settings || !card) return;
  if (loopSyncSaving.has(loopIndex)) {
    loopSyncPending.add(loopIndex);
    return;
  }
  const quantize = Number(card.querySelector(".loop-sync-quantize-select").value);
  const track = {
    ...settings,
    quantize,
    round: card.querySelector('[data-sync-control="round"]').checked,
    sync: card.querySelector('[data-sync-control="sync"]').checked,
    playback_sync: card.querySelector('[data-sync-control="playback_sync"]').checked,
    relative_sync: card.querySelector(
      '[data-sync-control="relative_sync"]',
    ).checked,
    overdub_quantized: card.querySelector(
      '[data-sync-control="overdub_quantized"]',
    ).checked,
  };
  loopSyncSaving.add(loopIndex);
  syncLoopSyncControls(card);
  try {
    const result = await request("/api/looper/options", {
      method: "POST",
      body: JSON.stringify({
        loop: loopIndex,
        global: {
          tempo: Number(document.querySelector("#global-tempo").value),
          sync_source: -1,
          time_signature: document.querySelector("#global-time-signature").value,
        },
        track,
      }),
    });
    loopSyncSettings.set(loopIndex, result.track);
    loopSyncErrors.delete(loopIndex);
    card.dataset.syncDirty = "false";
    card.dataset.syncLoaded = "true";
    showMessage(`Loop ${loopIndex + 1} synchronization applied.`);
  } catch (error) {
    loopSyncErrors.set(loopIndex, error.message);
    showMessage(error.message, true);
  } finally {
    loopSyncSaving.delete(loopIndex);
    syncLoopSyncControls(card);
    if (loopSyncPending.delete(loopIndex)) {
      void saveLoopSyncOptions(loopIndex);
    }
  }
}

function syncLoopSyncControls(card) {
  const loopIndex = Number(card.dataset.loopIndex);
  const settings = loopSyncSettings.get(loopIndex);
  const loading = loopSyncLoading.has(loopIndex);
  const saving = loopSyncSaving.has(loopIndex);
  const error = loopSyncErrors.get(loopIndex);
  const unavailable = card.dataset.state === "Unavailable";
  const quantize = card.querySelector(".loop-sync-quantize-select");
  const toggles = Array.from(
    card.querySelectorAll("[data-sync-control]"),
  );
  const status = card.querySelector(".loop-sync-status");
  status.hidden = false;

  if (
    settings
    && card.dataset.syncLoaded !== "true"
    && card.dataset.syncDirty !== "true"
  ) {
    quantize.value = String(settings.quantize);
    for (const toggle of toggles) {
      toggle.checked = settings[toggle.dataset.syncControl] === true;
    }
    card.dataset.syncLoaded = "true";
  }

  const canEdit = serviceActive && !unavailable && Boolean(settings) && !saving;
  quantize.disabled = !canEdit;
  for (const toggle of toggles) toggle.disabled = !canEdit;
  if (!serviceActive) {
    status.textContent = "Start the audio engine to edit sync.";
  } else if (unavailable) {
    status.textContent = "Loop controls unavailable.";
  } else if (loading) {
    status.textContent = "Loading synchronization…";
  } else if (error) {
    status.textContent = `Synchronization unavailable: ${error}`;
  } else if (saving) {
    status.textContent = "Applying synchronization…";
  } else if (settings) {
    status.textContent = "";
    status.hidden = true;
  } else {
    status.textContent = "Loading synchronization…";
  }
}

function createLoopMeters() {
  const meters = document.createElement("section");
  meters.className = "loop-level-meters";
  meters.setAttribute("aria-label", "Loop input and output peak levels");
  for (const name of ["output"]) {
    const meter = document.createElement("div");
    meter.className = `loop-level-meter loop-${name}-meter`;
    const label = document.createElement("span");
    label.textContent = name === "input" ? "IN" : "OUT";
    const gauge = document.createElement("progress");
    gauge.max = "1";
    gauge.value = "0";
    gauge.setAttribute("aria-label", `Loop ${name} peak level`);
    const value = document.createElement("output");
    value.textContent = "--%";
    meter.append(label, gauge, value);
    meters.append(meter);
  }
  return meters;
}

function createLoopMixControls(loopIndex) {
  const controls = document.createElement("section");
  controls.className = "loop-mix-controls";
  controls.setAttribute("aria-label", `Loop ${loopIndex + 1} mix controls`);

  const volumeField = document.createElement("label");
  volumeField.className = "field track-volume-field";
  const volumeLabel = document.createElement("span");
  volumeLabel.textContent = "Volume";
  const volumeValue = document.createElement("output");
  volumeValue.className = "loop-volume-value";
  volumeValue.textContent = "--%";
  volumeLabel.append(volumeValue);
  const volume = document.createElement("input");
  volume.className = "loop-volume";
  volume.type = "range";
  volume.min = "0";
  volume.max = "2";
  volume.step = "0.01";
  volume.value = "1";
  volume.setAttribute("aria-label", `Loop ${loopIndex + 1} volume`);
  volume.addEventListener("input", () => {
    volumeValue.textContent = `${Math.round(Number(volume.value) * 100)}%`;
    volume.closest(".loop-card").dataset.mixDirty = "true";
    queueLoopMixSave(loopIndex);
  });
  volumeField.append(volumeLabel, volume);

  const panControl = document.createElement("div");
  panControl.className = "pan-control";
  const panLabel = document.createElement("span");
  panLabel.className = "pan-control-label";
  panLabel.textContent = "Pan";
  const panKnob = document.createElement("button");
  panKnob.className = "pan-knob loop-pan-knob";
  panKnob.type = "button";
  panKnob.setAttribute("role", "slider");
  panKnob.setAttribute("aria-label", `Loop ${loopIndex + 1} pan`);
  panKnob.setAttribute("aria-valuemin", "0");
  panKnob.setAttribute("aria-valuemax", "1");
  panKnob.setAttribute("aria-valuenow", "0.5");
  panKnob.setAttribute("aria-valuetext", "Center");
  const marker = document.createElement("span");
  marker.className = "pan-knob-marker";
  marker.setAttribute("aria-hidden", "true");
  panKnob.append(marker);
  setupPanKnob(panKnob);

  const panValue = document.createElement("output");
  panValue.className = "loop-pan-value";
  panValue.textContent = "Center";
  panControl.append(panLabel, panKnob, panValue);

  const status = document.createElement("p");
  status.className = "loop-mix-status";
  status.setAttribute("aria-live", "polite");
  controls.append(volumeField, panControl, status);
  status.hidden = true;
  return controls;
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
  const syncSettings = loopSyncSettings.get(Number(card.dataset.loopIndex));
  const syncActive = syncSettings && (
    syncSettings.quantize > 0
    || syncSettings.sync
    || syncSettings.playback_sync
    || syncSettings.relative_sync
  );
  const barCount = syncActive && hasTimeline
    ? barCountForLength(length)
    : null;
  if (loop.state === "Recording" && hasPosition) {
    nextTimelineTime = `REC ${formatLoopTime(position)}`;
  } else if (hasTimeline) {
    nextTimelineTime = `${formatLoopTime(position)} / ${formatLoopTime(length)}`;
  }
  if (barCount !== null) {
    nextTimelineTime += ` · ${barCount}`;
  }
  if (timelineTime.textContent !== nextTimelineTime) {
    timelineTime.textContent = nextTimelineTime;
  }

  for (const button of card.querySelectorAll(".loop-command-button")) {
    button.disabled = !serviceActive || loop.state === "Unavailable";
  }
  for (const button of card.querySelectorAll(".loop-footswitch-controls button")) {
    button.disabled = !serviceActive || loop.state === "Unavailable";
  }
  updateFootswitchButtons(card);
  syncLoopMixControls(card, loop);
  syncLoopSyncControls(card);
  updateLoopMeters(card, loop);
}

function updateLoopMeters(card, loop) {
  for (const [name, value] of [["output", loop.output_level]]) {
    const meter = card.querySelector(`.loop-${name}-meter`);
    const gauge = meter.querySelector("progress");
    const label = meter.querySelector("output");
    const level = typeof value === "number" && Number.isFinite(value)
      ? Math.max(0, Math.min(value, 1))
      : null;
    gauge.value = level === null ? 0 : level;
    gauge.setAttribute(
      "aria-valuetext",
      level === null ? `${name} level unavailable` : `${name} level ${Math.round(level * 100)} percent`,
    );
    label.textContent = level === null ? "--%" : `${Math.round(level * 100)}%`;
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

function barCountForLength(seconds) {
  const tempo = Number(document.querySelector("#global-tempo").value);
  const meter = document.querySelector("#global-time-signature").value;
  const match = /^(\d+)\/(\d+)$/.exec(meter);
  if (
    !Number.isFinite(tempo)
    || tempo <= 0
    || !match
    || seconds <= 0
  ) {
    return null;
  }
  const numerator = Number(match[1]);
  const denominator = Number(match[2]);
  const barSeconds = (60 / tempo) * numerator * 4 / denominator;
  const bars = seconds / barSeconds;
  const rounded = Math.round(bars * 10) / 10;
  const label = Number.isInteger(rounded)
    ? String(rounded)
    : rounded.toFixed(1);
  return `${label} ${rounded === 1 ? "bar" : "bars"}`;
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
  const reset = document.querySelector("#reset-xruns");
  const hasCount = Number.isInteger(xruns?.count) && xruns.count >= 0;
  meter.dataset.state = hasCount
    ? xruns.count > 0 ? "alert" : "normal"
    : "unknown";
  value.textContent = hasCount ? String(xruns.count) : "--";
  detail.textContent = hasCount ? xruns.scope || "Since monitor connected" : "Unavailable";
  reset.disabled = !hasCount;
  meter.title = xruns?.error || "";
}


async function resetXrunCounter() {
  const button = document.querySelector("#reset-xruns");
  button.disabled = true;
  try {
    await request("/api/xruns/reset", {
      method: "POST",
      body: JSON.stringify({}),
    });
    await refreshStatus();
    showMessage("JACK XRUN counter reset.");
  } catch (error) {
    showMessage(error.message, true);
  } finally {
    button.disabled = false;
  }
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

function setPanControl(knob, value) {
  const numericValue = Number(value);
  if (!Number.isFinite(numericValue)) return;
  const pan = Math.max(0, Math.min(1, numericValue));
  const label = panPositionLabel(pan);
  knob.setAttribute("aria-valuenow", pan.toFixed(2));
  knob.setAttribute("aria-valuetext", label);
  knob.closest(".pan-control").querySelector("output").textContent = label;

  const marker = knob.querySelector(".pan-knob-marker");
  for (const animation of marker.getAnimations()) animation.cancel();
  marker.animate(
    [{ transform: `rotate(${pan * 270 - 135}deg)` }],
    { duration: 0, fill: "forwards" },
  );
}

function syncLoopMixControls(card, loop = null) {
  const loopIndex = Number(card.dataset.loopIndex);
  const settings = loopMixSettings.get(loopIndex);
  const loading = loopMixLoading.has(loopIndex);
  const error = loopMixErrors.get(loopIndex);
  const saving = loopMixSaving.has(loopIndex);
  const unavailable = loop?.state === "Unavailable";
  const volume = card.querySelector(".loop-volume");
  const volumeValue = card.querySelector(".loop-volume-value");
  const panKnob = card.querySelector(".loop-pan-knob");
  const status = card.querySelector(".loop-mix-status");

  if (settings && card.dataset.mixLoaded !== "true" && card.dataset.mixDirty !== "true") {
    volume.value = String(settings.wet);
    volumeValue.textContent = `${Math.round(settings.wet * 100)}%`;
    setPanControl(panKnob, settings.pan);
    card.dataset.mixLoaded = "true";
  }

  const canEdit = serviceActive && !unavailable && Boolean(settings) && !saving;
  volume.disabled = !canEdit;
  panKnob.disabled = !canEdit;
  if (!serviceActive) {
    status.textContent = "Start the audio engine to edit mix.";
    status.hidden = false;
  } else if (unavailable) {
    status.textContent = "Loop controls unavailable.";
    status.hidden = false;
  } else if (loading) {
    status.textContent = "Loading mix settings…";
    status.hidden = false;
  } else if (error) {
    status.textContent = `Mix settings unavailable: ${error}`;
    status.hidden = false;
  } else if (saving) {
    status.textContent = "Applying mix…";
    status.hidden = false;
  } else if (settings && card.dataset.mixDirty === "true") {
    status.textContent = "Unapplied changes";
    status.hidden = false;
  } else if (settings) {
    status.textContent = "";
    status.hidden = true;
  } else {
    status.textContent = "Loading mix settings…";
    status.hidden = false;
  }

  if (serviceActive && !unavailable && !settings && !loading && !error) {
    void loadLoopSettings(loopIndex);
  }
}

async function loadLoopSettings(loopIndex) {
  const generation = serviceGeneration;
  loopMixLoading.add(loopIndex);
  const card = document.querySelector(`.loop-card[data-loop-index="${loopIndex}"]`);
  if (card) syncLoopMixControls(card);
  try {
    const settings = await request(`/api/looper/settings?loop=${loopIndex}`);
    if (generation === serviceGeneration) loopMixSettings.set(loopIndex, settings);
    syncAudioLoopMix();
  } catch (error) {
    if (generation === serviceGeneration) loopMixErrors.set(loopIndex, error.message);
  } finally {
    if (generation === serviceGeneration) {
      loopMixLoading.delete(loopIndex);
      const currentCard = document.querySelector(
        `.loop-card[data-loop-index="${loopIndex}"]`,
      );
      if (currentCard) syncLoopMixControls(currentCard);
    }
  }
}

async function saveLoopMixSettings(loopIndex) {
  const card = document.querySelector(`.loop-card[data-loop-index="${loopIndex}"]`);
  if (!card || !loopMixSettings.has(loopIndex)) return;
  if (loopMixSaving.has(loopIndex)) {
    loopMixPending.add(loopIndex);
    return;
  }
  const pan = Number(card.querySelector(".loop-pan-knob").getAttribute("aria-valuenow"));
  const wet = Number(card.querySelector(".loop-volume").value);
  const generation = serviceGeneration;
  loopMixSaving.add(loopIndex);
  syncLoopMixControls(card);
  try {
    const settings = await request("/api/looper/settings", {
      method: "POST",
      body: JSON.stringify({ loop: loopIndex, wet, pan }),
    });
    if (generation === serviceGeneration) {
      loopMixSettings.set(loopIndex, settings);
      syncAudioLoopMix();
      card.dataset.mixDirty = "false";
      card.dataset.mixLoaded = "false";
      showMessage(`Loop ${loopIndex + 1} mix settings applied.`);
    }

  } catch (error) {
    showMessage(error.message, true);
  } finally {
    if (generation === serviceGeneration) {
      loopMixSaving.delete(loopIndex);
      syncLoopMixControls(card);
      if (loopMixPending.delete(loopIndex)) {
        void saveLoopMixSettings(loopIndex);
      }
    }
  }

}

function queueLoopMixSave(loopIndex) {
  const existing = loopMixSaveTimers.get(loopIndex);
  if (existing !== undefined) window.clearTimeout(existing);
  const timer = window.setTimeout(() => {
    loopMixSaveTimers.delete(loopIndex);
    void saveLoopMixSettings(loopIndex);
  }, 120);
  loopMixSaveTimers.set(loopIndex, timer);
}

async function refreshStatus() {
  if (loopRefreshInFlight) return;
  loopRefreshInFlight = true;
  try {
    const status = await request("/api/status");
    const serviceState = status.audio_service.state.toLowerCase();
    setAudioServiceState(serviceState);
    const looperStatus = serviceState === "active"
      ? { label: "Running", state: "running" }
      : serviceState === "inactive"
        ? { label: "Stopped", state: "stopped" }
        : serviceState === "failed"
          ? { label: "Error", state: "error" }
          : serviceState === "activating"
            ? { label: "Starting", state: "unknown" }
            : serviceState === "deactivating"
              ? { label: "Stopping", state: "unknown" }
              : { label: "Unknown", state: "unknown" };
    setHeaderStatus("looper", looperStatus);
    const systemError = status.audio_service.error;
    if (systemError) showMessage(systemError, true);
    else showMessage("");
    renderLoops(status.loops);
    document.querySelector("#last-updated").textContent =
      `Last updated ${new Date().toLocaleTimeString()}`;
  } catch (error) {
    setAudioServiceState("unknown");
    setHeaderStatus("looper", { label: "Unknown", state: "unknown" });
    showMessage(error.message, true);
  } finally {
    loopRefreshInFlight = false;
  }
}

function scheduleLoopRefresh() {
  window.setTimeout(async () => {
    await refreshStatus();
    scheduleLoopRefresh();
  }, STATUS_REFRESH_INTERVAL_MS);
}

function scheduleSystemRefresh() {
  window.setTimeout(async () => {
    await refreshSystemStatus();
    scheduleSystemRefresh();
  }, 5000);
}

function scheduleMidiRefresh() {
  window.setTimeout(async () => {
    await refreshMidiEvents();
    scheduleMidiRefresh();
  }, 3000);
}

async function refreshSystemStatus() {
  if (systemRefreshInFlight) return;
  systemRefreshInFlight = true;
  try {
    const status = await request("/api/system");
    const serviceState = status.audio_service.state.toLowerCase();
    setAudioServiceState(serviceState);
    const jackState = status.jack.state.toLowerCase();
    const jackStatus = jackState.includes("started")
      ? { label: "Running", state: "running" }
      : jackState.includes("stopped")
        ? { label: "Stopped", state: "stopped" }
        : jackState === "unknown"
          ? { label: "Unknown", state: "unknown" }
          : { label: status.jack.state, state: "unknown" };
    updateDrummerService(status.drummer_service);
    setHeaderStatus("jack", jackStatus);
    updateSystemMeters(status.system_resources);
    updateXrunMeter(status.xruns);
  } catch (error) {
    updateDrummerService({ state: "unknown", error: error.message });
    setHeaderStatus("jack", { label: "Unknown", state: "unknown" });
    updateSystemMeters(null);
    updateXrunMeter(null);
  } finally {
    systemRefreshInFlight = false;
  }
}

async function refreshTransportStatus() {
  if (transportRefreshInFlight) return;
  transportRefreshInFlight = true;
  try {
    const status = await request("/api/transport");
    if (status.ok === false) {
      document.querySelector("#transport-status").textContent =
        status.error || "Transport unavailable";
      document.querySelector("#transport-play").disabled = true;
      document.querySelector("#transport-stop").disabled = true;
      return;
    }
    const bar = document.querySelector("#transport-bar");
    const timeline = document.querySelector("#transport-timeline");
    const progress = document.querySelector("#transport-timeline-progress");
    const statusLabel = document.querySelector("#transport-status");
    const play = document.querySelector("#transport-play");
    const stop = document.querySelector("#transport-stop");
    const percent = Math.max(0, Math.min(1, Number(status.progress) || 0));
    bar.textContent = `BAR ${status.bar || "—"}`;
    progress.style.width = `${percent * 100}%`;
    timeline.setAttribute("aria-valuenow", String(Math.round(percent * 100)));
    statusLabel.textContent = status.transport_running
      ? `${status.tempo} BPM · ${status.meter}`
      : "Stopped";
    play.disabled = status.transport_running;
    stop.disabled = !status.transport_running;
  } catch (_error) {
    document.querySelector("#transport-status").textContent =
      "Transport unavailable";
    document.querySelector("#transport-play").disabled = true;
    document.querySelector("#transport-stop").disabled = true;
  } finally {
    transportRefreshInFlight = false;
  }
}

async function setTransport(action) {
  try {
    await request("/api/transport", {
      method: "POST",
      body: JSON.stringify({ action }),
    });
    await refreshTransportStatus();
  } catch (error) {
    document.querySelector("#transport-status").textContent = error.message;
  }
}

function scheduleTransportRefresh() {
  window.setTimeout(async () => {
    await refreshTransportStatus();
    scheduleTransportRefresh();
  }, 500);
}

async function refreshMidiEvents() {
  if (midiRefreshInFlight) return;
  midiRefreshInFlight = true;
  const status = document.querySelector("#midi-traffic-status");
  try {
    const result = await request("/api/midi/events");
    const groups = { RX: [], TX: [] };
    for (const event of result.events || []) {
      const direction = event.direction === "TX" ? "TX" : "RX";
      groups[direction].push(event);
    }
    for (const direction of ["RX", "TX"]) {
      const list = document.querySelector(`#midi-${direction.toLowerCase()}-list`);
      list.replaceChildren();
      const events = groups[direction].slice(-50).reverse();
      if (events.length === 0) {
        const empty = document.createElement("p");
        empty.className = "muted";
        empty.textContent = direction === "TX"
          ? "No MIDI TX source is active."
          : "No MIDI RX events recorded.";
        list.append(empty);
        continue;
      }
      for (const event of events) {
        const row = document.createElement("p");
        row.className = "midi-event";
        const message = event.kind === "control_change"
          ? `CC ${event.data1}=${event.data2}`
          : event.kind === "program_change"
            ? `PC ${event.data1}`
            : event.kind || "MIDI";
        row.textContent = `CH ${event.channel} · ${message}`;
        list.append(row);
      }
    }
    status.textContent = result.error || (
      result.invalid_lines
        ? `${result.events.length} events · ${result.invalid_lines} invalid log lines`
        : `${result.events.length} recorded events`
    );
  } catch (error) {
    status.textContent = error.message;
  } finally {
    midiRefreshInFlight = false;
  }
}

function setAudioServiceState(state) {
  const nextActive = state === "active";
  if (nextActive !== serviceActive) {
    resetLoopMixSettings();
    loopSyncSettings.clear();
    loopSyncLoading.clear();
    loopSyncErrors.clear();
    loopSyncSaving.clear();
    loopSyncPending.clear();
    for (const card of document.querySelectorAll(".loop-card")) {
      card.dataset.syncLoaded = "false";
      card.dataset.syncDirty = "false";
    }
  }
  serviceActive = nextActive;
  audioServiceState = state;
  updateServiceButtons();
  for (const card of document.querySelectorAll(".loop-card")) {
    syncLoopMixControls(card);
  }
}

function resetLoopMixSettings() {
  serviceGeneration += 1;
  loopMixSettings.clear();
  loopMixLoading.clear();
  loopMixErrors.clear();
  loopMixSaving.clear();
  loopMixPending.clear();
  for (const timer of loopMixSaveTimers.values()) window.clearTimeout(timer);
  loopMixSaveTimers.clear();
  for (const card of document.querySelectorAll(".loop-card")) {
    card.dataset.mixLoaded = "false";
    card.dataset.mixDirty = "false";
  }
}

function updateServiceButtons() {
  const action = audioServiceState === "active"
    ? "STOP"
    : ["inactive", "failed"].includes(audioServiceState)
      ? "START"
      : audioServiceState === "activating"
        ? "STARTING"
        : audioServiceState === "deactivating"
          ? "STOPPING"
          : "—";
  const canToggle = ["active", "inactive", "failed"].includes(audioServiceState);
  for (const name of ["looper", "jack"]) {
    const button = document.querySelector(`#${name}-indicator`);
    const actionLabel = document.querySelector(`#${name}-action`);
    button.disabled = audioServiceBusy || !canToggle;
    actionLabel.textContent = audioServiceBusy ? "WAIT" : action;
    const stateLabel = audioServiceState === "active" ? "running" : audioServiceState;
    button.setAttribute(
      "aria-label",
      `${action === "STOP" ? "Stop" : "Start"} the combined JACK and SooperLooper audio service; currently ${stateLabel}.`,
    );
    button.title = `${action === "STOP" ? "Stop" : "Start"} JACK and SooperLooper together`;
  }
}

function updateDrummerService(service) {
  drummerServiceState = service.state;
  const statuses = {
    active: { label: "Running", state: "running", action: "STOP" },
    inactive: { label: "Stopped", state: "stopped", action: "START" },
    failed: { label: "Error", state: "error", action: "START" },
    activating: { label: "Starting", state: "unknown", action: "STARTING" },
    deactivating: { label: "Stopping", state: "unknown", action: "STOPPING" },
    "not-installed": { label: "Unavailable", state: "offline", action: "—" },
  };
  const status = statuses[service.state] || {
    label: "Unknown",
    state: "unknown",
    action: "—",
  };
  const indicator = document.querySelector("#drummer-indicator");
  setHeaderStatus("drummer", status);
  const canToggle = ["active", "inactive", "failed"].includes(service.state);
  indicator.disabled = drummerServiceBusy || !canToggle;
  indicator.querySelector("#drummer-action").textContent =
    drummerServiceBusy ? "WAIT" : status.action;
  indicator.setAttribute(
    "aria-label",
    `${status.action === "STOP" ? "Stop" : "Start"} Hydrogen Drummer; currently ${status.label.toLowerCase()}.`,
  );
  indicator.title = service.error || `${status.action === "STOP" ? "Stop" : "Start"} Hydrogen Drummer`;
  document.querySelector("#drummer-engine-state").textContent =
    service.error || `Hydrogen service is ${status.label.toLowerCase()}.`;

  const controlsEnabled = service.state === "active";
  for (const selector of [
    "#drummer-play",
    "#drummer-stop",
    "#global-tap-tempo",
    "#drummer-tempo",
    "#drummer-set-tempo",
    "#drummer-volume",
  ]) {
    document.querySelector(selector).disabled = !controlsEnabled;
  }
  const humanizationEnabled = controlsEnabled && drummerOptions !== null;
  for (const selector of [
    "#drummer-swing",
    "#drummer-timing",
    "#drummer-velocity",
  ]) {
    document.querySelector(selector).disabled =
      !humanizationEnabled || drummerSelectionBusy;
  }
  document.querySelector("#drummer-apply-humanization").disabled =
    !humanizationEnabled
    || drummerSelectionBusy
    || !isDrummerHumanizationDirty();
  const selectionControlsEnabled = controlsEnabled
    && !drummerSelectionBusy
    && drummerOptions !== null;
  document.querySelector("#drummer-song").disabled =
    !selectionControlsEnabled || drummerOptions.songs.length === 0;
  document.querySelector("#drummer-kit").disabled =
    !selectionControlsEnabled || drummerOptions.kits.length === 0;
  document.querySelector("#drummer-loop").disabled = !selectionControlsEnabled;
}

async function changeDrummerService() {
  if (drummerServiceBusy) return;
  const action = drummerServiceState === "active" ? "stop" : "start";
  drummerServiceBusy = true;
  updateDrummerService({ state: drummerServiceState });
  showDrummerMessage(action === "stop" ? "Stopping Hydrogen…" : "Starting Hydrogen…");
  try {
    await request("/api/drummer/service", {
      method: "POST",
      body: JSON.stringify({ action }),
    });
    await refreshStatus();
    showDrummerMessage(action === "stop" ? "Hydrogen stopped." : "Hydrogen is starting.");
  } catch (error) {
    showDrummerMessage(error.message, true);
  } finally {
    drummerServiceBusy = false;
    updateDrummerService({ state: drummerServiceState });
  }
}

function showDrummerMessage(message, isError = false) {
  const element = document.querySelector("#drummer-message");
  element.textContent = message;
  element.dataset.error = String(isError);
}

function updateDrummerSelection(selection) {
  drummerSelection = selection;
  if (!drummerOptions) return;
  document.querySelector("#drummer-song").value = selection.song || "";
  document.querySelector("#drummer-kit").value = selection.kit || "";
  document.querySelector("#drummer-loop").checked = selection.loop;
  drummerHumanizationDraft = { ...selection.humanization };
  for (const name of ["swing", "timing", "velocity"]) {
    const value = selection.humanization[name];
    document.querySelector(`#drummer-${name}`).value = String(value);
    document.querySelector(`#drummer-${name}-value`).textContent =
      `${Math.round(value * 100 / 127)}%`;
  }
  const song = drummerOptions.songs.find((option) => option.id === selection.song);
  const kit = drummerOptions.kits.find((option) => option.id === selection.kit);
  document.querySelector("#drummer-current-title").textContent =
    `${kit ? kit.name : "Song default kit"} · ${song ? song.name : "No demo song"}`;
}

async function loadDrummerOptions() {
  try {
    const result = await request("/api/drummer/options");
    drummerOptions = result;
    document.querySelector("#drummer-tempo").value = String(result.shared_tempo);
    for (const [selector, options] of [
      ["#drummer-song", result.songs],
      ["#drummer-kit", result.kits],
    ]) {
      const element = document.querySelector(selector);
      element.replaceChildren();
      for (const option of options) addOption(element, option.id, option.name);
      if (options.length === 0) addOption(element, "", "None installed");
    }
    updateDrummerSelection(result.selection);
    document.querySelector("#drummer-capability-note").textContent =
      "Apply stops and reloads the selected song with these saved settings. The original song is kept unchanged. LADSPA reverb parameters are not exposed through Hydrogen OSC.";
    updateDrummerService({ state: drummerServiceState });
  } catch (error) {
    showDrummerMessage(error.message, true);
  }
}

function selectedMidiArrangement() {
  if (!midiLibraryData) return null;
  const selectedId = document.querySelector("#drummer-midi-arrangement").value;
  return midiLibraryData.arrangements.find((group) => group.id === selectedId) || null;
}

function readMidiSelectionDraft() {
  const group = selectedMidiArrangement();
  if (!group) return null;
  const sections = {};
  for (const section of MIDI_LIBRARY_SECTIONS) {
    sections[section.key] = Array.from(
      document.querySelectorAll(
        `#drummer-midi-sections input[data-midi-section="${section.key}"]:checked`,
      ),
      (input) => input.value,
    );
  }
  return { arrangementId: group.id, sections };
}

function renderMidiSections(group, savedSelection, draft) {
  const container = document.querySelector("#drummer-midi-sections");
  container.replaceChildren();
  if (!group) {
    document.querySelector("#drummer-midi-random-note").textContent = "";
    return;
  }

  for (const section of MIDI_LIBRARY_SECTIONS) {
    const variations = group.sections[section.catalogKey] || [];
    const card = document.createElement("section");
    card.className = "drummer-midi-section";
    const heading = document.createElement("h4");
    heading.textContent = section.label;
    card.append(heading);
    const list = document.createElement("div");
    list.className = "drummer-midi-variations";
    if (variations.length === 0) {
      const empty = document.createElement("p");
      empty.className = "muted";
      empty.textContent = section.required ? "No matching variations." : "No matching fills.";
      list.append(empty);
    }

    const savedIds = savedSelection?.[section.key];
    const draftIds = draft?.sections?.[section.key];
    let selectedIds = Array.isArray(draftIds) ? draftIds : savedIds;
    if (!Array.isArray(selectedIds)) selectedIds = variations[0] ? [variations[0].id] : [];
    const validIds = new Set(variations.map((variation) => variation.id));
    selectedIds = selectedIds.filter((id) => validIds.has(id));
    if (selectedIds.length === 0 && !Array.isArray(draftIds) && !Array.isArray(savedIds)
        && variations[0]) {
      selectedIds = [variations[0].id];
    }

    variations.forEach((variation, index) => {
      const label = document.createElement("label");
      label.className = "drummer-midi-variation";
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.id = `drummer-midi-${section.key}-${index}`;
      checkbox.value = variation.id;
      checkbox.checked = selectedIds.includes(variation.id);
      checkbox.dataset.midiSection = section.key;
      checkbox.addEventListener("change", updateMidiSelectionSummary);
      const name = document.createElement("span");
      name.className = "drummer-midi-variation-name";
      const variationLabel = Number.isInteger(variation.variation)
        ? `Var ${String(variation.variation).padStart(2, "0")} · `
        : "";
      name.textContent = `${variationLabel}${variation.name}`;
      const bars = document.createElement("small");
      bars.className = "drummer-midi-variation-bars";
      bars.textContent = Number.isInteger(variation.bars)
        ? `${variation.bars} ${variation.bars === 1 ? "bar" : "bars"}`
        : "Measures unknown";
      const intensity = document.createElement("div");
      intensity.className = "drummer-midi-variation-intensity";
      const intensityValues = [
        variation.intensity,
        variation.intensity2,
      ].filter((value) => Number.isInteger(value));
      const intensityLabel = document.createElement("span");
      intensityLabel.textContent = intensityValues.length
        ? `Intensity ${intensityValues.join(" / ")}`
        : "Intensity unavailable";
      const intensityGauge = document.createElement("progress");
      intensityGauge.max = "100";
      intensityGauge.value = String(
        intensityValues.length
          ? Math.max(0, Math.min(100, intensityValues[0]))
          : 0,
      );
      intensityGauge.setAttribute(
        "aria-label",
        intensityValues.length
          ? `Sequence intensity ${intensityValues[0]}`
          : "Sequence intensity unavailable",
      );
      intensity.append(intensityLabel, intensityGauge);
      label.append(checkbox, name, bars, intensity);
      list.append(label);
    });
    card.append(list);
    container.append(card);
  }
  updateMidiSelectionSummary();
}

function updateMidiSelectionSummary() {
  const selectedCounts = MIDI_LIBRARY_SECTIONS.map((section) => (
    document.querySelectorAll(
      `#drummer-midi-sections input[data-midi-section="${section.key}"]:checked`,
    ).length
  ));
  const randomSections = selectedCounts.filter((count) => count > 1).length;
  document.querySelector("#drummer-midi-random-note").textContent = randomSections
    ? `${randomSections} section${randomSections === 1 ? "" : "s"} with multiple choices will be marked for random-per-loop selection.`
    : "First variation is selected by default. Choose multiple variations to mark a random-per-loop set.";
}

function renderMidiLibrary(preferredArrangementId = null, preferredDraft = null) {
  if (!midiLibraryData) return;
  const styleSelect = document.querySelector("#drummer-midi-style");
  const arrangementSelect = document.querySelector("#drummer-midi-arrangement");
  const currentStyleId = styleSelect.value;
  const currentArrangementId = arrangementSelect.value;
  const draft = preferredDraft || readMidiSelectionDraft();
  const saved = midiLibraryData.saved_selection;

  styleSelect.replaceChildren();
  addOption(styleSelect, "", `All styles (${midiLibraryData.styles.length})`);
  for (const style of midiLibraryData.styles) {
    addOption(styleSelect, style.id, `${style.name} (${style.count})`);
  }
  styleSelect.value = midiLibraryData.styles.some((style) => style.id === currentStyleId)
    ? currentStyleId
    : "";

  const styleId = styleSelect.value;
  const groups = midiLibraryData.arrangements.filter((group) => (
    !styleId || group.styles.some((style) => style.id === styleId)
  ));
  arrangementSelect.replaceChildren();
  if (groups.length === 0) {
    addOption(arrangementSelect, "", "No matching arrangements");
    arrangementSelect.disabled = true;
    document.querySelector("#drummer-midi-status").textContent =
      "No complete arrangements match the current filters.";
    renderMidiSections(null, null, null);
    updateMidiLibraryControls();
    return;
  }
  for (const group of groups) {
    addOption(
      arrangementSelect,
      group.id,
      `${group.name} · ${group.tempo_bpm} BPM · ${group.time_signature}`,
    );
  }
  const preferredId = preferredArrangementId
    || (groups.some((group) => group.id === currentArrangementId) ? currentArrangementId : "")
    || (groups.some((group) => group.id === saved?.arrangement_id) ? saved.arrangement_id : "")
    || groups[0].id;
  arrangementSelect.value = preferredId;
  const selectedGroup = groups.find((group) => group.id === preferredId) || groups[0];
  const selectedDraft = draft?.arrangementId === selectedGroup.id ? draft : null;
  const savedSections = saved?.arrangement_id === selectedGroup.id ? saved.sections : null;
  renderMidiSections(selectedGroup, savedSections, selectedDraft);
  document.querySelector("#drummer-midi-status").textContent =
    `${groups.length} complete arrangement${groups.length === 1 ? "" : "s"} match `
    + `${midiLibraryData.tempo_bpm} BPM ±${midiLibraryData.tempo_tolerance_bpm} and `
    + `${midiLibraryData.time_signature}.`;
  updateMidiLibraryControls();
}

function updateMidiLibraryControls() {
  const enabled = midiLibraryData !== null && !midiLibraryBusy;
  document.querySelector("#drummer-midi-style").disabled = !enabled;
  const arrangementSelect = document.querySelector("#drummer-midi-arrangement");
  arrangementSelect.disabled = !enabled || !arrangementSelect.value;
  document.querySelector("#drummer-midi-save").disabled =
    !enabled || !selectedMidiArrangement();
  for (const checkbox of document.querySelectorAll("#drummer-midi-sections input")) {
    checkbox.disabled = midiLibraryBusy;
  }
}

async function loadMidiLibrary() {
  midiLibraryBusy = true;
  updateMidiLibraryControls();
  document.querySelector("#drummer-midi-status").textContent = "Loading MIDI database…";
  try {
    midiLibraryData = await request("/api/drummer/midi-library");
    const session = document.querySelector("#drummer-midi-session");
    session.textContent =
      `${midiLibraryData.time_signature} · ${midiLibraryData.tempo_bpm} BPM `
      + `(±${midiLibraryData.tempo_tolerance_bpm})`;
    renderMidiLibrary();
  } catch (error) {
    midiLibraryData = null;
    document.querySelector("#drummer-midi-session").textContent =
      "Active session filters unavailable.";
    document.querySelector("#drummer-midi-status").textContent = error.message;
    document.querySelector("#drummer-midi-sections").replaceChildren();
    document.querySelector("#drummer-midi-random-note").textContent = "";
  } finally {
    midiLibraryBusy = false;
    updateMidiLibraryControls();
  }
}

async function saveMidiLibrarySelection() {
  const group = selectedMidiArrangement();
  if (!group || midiLibraryBusy) return;
  const sections = {};
  for (const section of MIDI_LIBRARY_SECTIONS) {
    sections[section.key] = Array.from(
      document.querySelectorAll(
        `#drummer-midi-sections input[data-midi-section="${section.key}"]:checked`,
      ),
      (input) => input.value,
    );
  }
  midiLibraryBusy = true;
  updateMidiLibraryControls();
  try {
    const result = await request("/api/drummer/midi-library", {
      method: "POST",
      body: JSON.stringify({
        arrangement_id: group.id,
        style_id: document.querySelector("#drummer-midi-style").value
          || group.styles[0].id,
        sections,
      }),
    });
    midiLibraryData.saved_selection = result.selection;
    document.querySelector("#drummer-midi-status").textContent =
      `Saved ${result.selection.arrangement_name} for ${result.selection.time_signature} `
      + `at ${result.selection.tempo_bpm} BPM.`;
    showDrummerMessage(
      result.selection.random_each_loop
        ? "MIDI arrangement saved. Multiple variations are marked for future random-per-loop playback."
        : "MIDI arrangement selection saved.",
    );
  } catch (error) {
    showDrummerMessage(error.message, true);
  } finally {
    midiLibraryBusy = false;
    updateMidiLibraryControls();
  }
}

async function sendDrummerCommand(command, value) {
  const payload = value === undefined ? { command } : { command, value };
  try {
    const result = await request("/api/drummer/command", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    if (result.selection) updateDrummerSelection(result.selection);
    if (command === "tempo" || command === "tap_tempo") {
      document.querySelector("#drummer-tempo").value = String(result.value);
      await loadMidiLibrary();
    }
    const messages = {
      play: "Playback started.",
      stop: "Playback stopped.",
      tempo: `Tempo set to ${value} BPM.`,
      master_volume: `Master volume set to ${Math.round(value * 100)}%.`,
      select_song: "Demo song loaded.",
      select_kit: "Drumkit loaded.",
      loop_mode: `Loop playback ${value ? "enabled" : "disabled"}.`,
      humanization: "Humanization settings applied.",
      tap_tempo: "Tap tempo sent.",
    };
    showDrummerMessage(messages[command] || "Drummer command sent.");
    return result;
  } catch (error) {
    showDrummerMessage(error.message, true);
    return null;
  }
}

async function changeDrummerOption(command, control, key) {
  if (drummerSelectionBusy) return;
  const previous = drummerSelection ? drummerSelection[key] : "";
  drummerSelectionBusy = true;
  updateDrummerService({ state: drummerServiceState });
  const result = await sendDrummerCommand(command, control.value);
  if (!result) control.value = previous || "";
  drummerSelectionBusy = false;
  updateDrummerService({ state: drummerServiceState });
}

async function changeDrummerLoop(control) {
  if (drummerSelectionBusy) return;
  const previous = drummerSelection ? drummerSelection.loop : true;
  drummerSelectionBusy = true;
  updateDrummerService({ state: drummerServiceState });
  const result = await sendDrummerCommand("loop_mode", control.checked);
  if (!result) control.checked = previous;
  drummerSelectionBusy = false;
  updateDrummerService({ state: drummerServiceState });
}

async function changeDrummerHumanization() {
  if (drummerSelectionBusy) return;
  const value = {};
  for (const name of ["swing", "timing", "velocity"]) {
    value[name] = Number(document.querySelector(`#drummer-${name}`).value);
  }
  drummerSelectionBusy = true;
  updateDrummerService({ state: drummerServiceState });
  const result = await sendDrummerCommand("humanization", value);
  drummerSelectionBusy = false;
  updateDrummerService({ state: drummerServiceState });
}

function isDrummerHumanizationDirty() {
  if (!drummerSelection || !drummerHumanizationDraft) return false;
  return ["swing", "timing", "velocity"].some(
    (name) => drummerHumanizationDraft[name] !== drummerSelection.humanization[name],
  );
}

function setHeaderStatus(name, status) {
  const indicator = document.querySelector(`#${name}-indicator`);
  indicator.dataset.state = status.state;
  document.querySelector(`#${name}-status`).textContent = status.label;
}

async function sendLoopCommand(loop, action, confirmClear = true) {
  if (action === "clear" && confirmClear && !window.confirm(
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
  await persistSettings(event, false, false);
}

async function persistSettings(event, includeAudioSettings, confirmRestart = true) {
  event.preventDefault();
  if (confirmRestart && serviceActive && !window.confirm(
    "Restarting JACK and SooperLooper will stop the audio engine and clear loops currently in memory. Continue?",
  )) {
    return;
  }
  if (!includeAudioSettings && !currentSettings?.alsa_card_id) {
    showMessage("Save an audio device in the Audio tab before applying the loop count.", true);
    return;
  }
  if (
    includeAudioSettings
    && (
      document.querySelector("#alsa-device").disabled
      || document.querySelector("#alsa-output-device").disabled
    )
  ) {
    showMessage("No compatible ALSA input/output device is available.", true);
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
      alsa_output_device: Number(
        document.querySelector("#alsa-output-device").value,
      ),
      sample_rate: Number(document.querySelector("#sample-rate").value),
      period_frames: Number(document.querySelector("#period-frames").value),
      periods: Number(document.querySelector("#periods").value),
      channels: Number(document.querySelector("#channels").value),
      loop_count: Number(document.querySelector("#loop-count").value),
      direct_monitor: document.querySelector("#direct-monitor").checked,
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
    resetLoopMixSettings();
    currentSettings = result.settings;
    showMessage("Settings saved; JACK and SooperLooper are running.");
    await refreshStatus();
  } catch (error) {
    showMessage(error.message, true);
  }
}

async function changeAudioService(action) {
  if (audioServiceBusy) return;
  if (action === "stop" && !window.confirm(
    "Stop JACK and SooperLooper together? Loops in memory will be lost. The service remains enabled for the next Pi startup.",
  )) return;
  audioServiceBusy = true;
  updateServiceButtons();
  showMessage(action === "stop" ? "Stopping the audio engine…" : "Starting the audio engine…");
  try {
    await request("/api/audio/service", {
      method: "POST",
      body: JSON.stringify({ action }),
    });
    showMessage(action === "stop"
      ? "JACK and SooperLooper are stopped. The service remains enabled for the next Pi startup."
      : "Starting JACK and SooperLooper…");
    await refreshStatus();
  } catch (error) {
    showMessage(error.message, true);
  } finally {
    audioServiceBusy = false;
    updateServiceButtons();
  }
}

async function toggleAudioService() {
  const action = audioServiceState === "active" ? "stop" : "start";
  await changeAudioService(action);
}

async function stopAudio() {
  await changeAudioService("stop");
}

async function initialize() {
  setupTabs();
  document.querySelector("#audio-form").addEventListener("submit", saveAudioSettings);
  document.querySelector("#loop-count").addEventListener("change", saveLoopSettings);
  document.querySelector("#looper-options-form").addEventListener("submit", saveLooperOptions);
  document.querySelector("#close-looper-options").addEventListener("click", () => {
    document.querySelector("#looper-options-dialog").close();
  });
  document.querySelector("#cancel-looper-options").addEventListener("click", () => {
    document.querySelector("#looper-options-dialog").close();
  });
  document.querySelector("#looper-options-dialog").addEventListener("click", (event) => {
    if (event.target === event.currentTarget) event.currentTarget.close();
  });
  document.querySelector("#option-loop").addEventListener("change", (event) => {
    void loadLooperOptions(Number(event.target.value));
  });
  for (const [control, output] of [
    ["#option-feedback", "#option-feedback-value"],
    ["#option-input-gain", "#option-input-gain-value"],
  ]) {
    document.querySelector(control).addEventListener("input", (event) => {
      document.querySelector(output).textContent =
        `${Math.round(Number(event.target.value) * 100)}%`;
    });
  }
  document.querySelector("#looper-indicator").addEventListener("click", toggleAudioService);
  document.querySelector("#global-transport-form").addEventListener(
    "submit",
    saveGlobalTransport,
  );
  document.querySelector("#global-tempo").addEventListener(
    "input",
    scheduleGlobalTransportSave,
  );
  document.querySelector("#global-time-signature").addEventListener(
    "change",
    () => void saveGlobalTransport(),
  );
  document.querySelector("#global-tap-tempo").addEventListener("click", () => {
    void tapGlobalTempo();
  });
  document.querySelector("#transport-play").addEventListener("click", () => {
    void setTransport("start");
  });
  document.querySelector("#transport-stop").addEventListener("click", () => {
    void setTransport("stop");
  });
  document.querySelector("#reset-xruns").addEventListener("click", () => {
    void resetXrunCounter();
  });
  document.querySelector("#drummer-indicator").addEventListener("click", changeDrummerService);
  document.querySelector("#jack-indicator").addEventListener("click", toggleAudioService);
  document.querySelector("#drummer-play").addEventListener("click", () => {
    void sendDrummerCommand("play");
  });
  document.querySelector("#drummer-stop").addEventListener("click", () => {
    void sendDrummerCommand("stop");
  });
  document.querySelector("#drummer-midi-style").addEventListener("change", () => {
    renderMidiLibrary();
  });
  document.querySelector("#drummer-midi-arrangement").addEventListener("change", () => {
    const group = selectedMidiArrangement();
    const saved = midiLibraryData?.saved_selection;
    const savedSections = saved?.arrangement_id === group?.id ? saved.sections : null;
    renderMidiSections(group, savedSections, null);
    updateMidiLibraryControls();
  });
  document.querySelector("#drummer-midi-save").addEventListener("click", () => {
    void saveMidiLibrarySelection();
  });
  document.querySelector("#drummer-tempo-form").addEventListener("submit", (event) => {
    event.preventDefault();
    void sendDrummerCommand("tempo", Number(document.querySelector("#drummer-tempo").value));
  });
  document.querySelector("#drummer-volume").addEventListener("input", (event) => {
    document.querySelector("#drummer-volume-value").textContent =
      `${Math.round(Number(event.target.value) * 100)}%`;
  });
  document.querySelector("#drummer-volume").addEventListener("change", (event) => {
    void sendDrummerCommand("master_volume", Number(event.target.value));
  });
  document.querySelector("#drummer-song").addEventListener("change", (event) => {
    void changeDrummerOption("select_song", event.currentTarget, "song");
  });
  document.querySelector("#drummer-kit").addEventListener("change", (event) => {
    void changeDrummerOption("select_kit", event.currentTarget, "kit");
  });
  document.querySelector("#drummer-loop").addEventListener("change", (event) => {
    void changeDrummerLoop(event.currentTarget);
  });
  for (const name of ["swing", "timing", "velocity"]) {
    const slider = document.querySelector(`#drummer-${name}`);
    slider.addEventListener("input", (event) => {
      drummerHumanizationDraft[name] = Number(event.target.value);
      document.querySelector(`#drummer-${name}-value`).textContent =
        `${Math.round(drummerHumanizationDraft[name] * 100 / 127)}%`;
      updateDrummerService({ state: drummerServiceState });
    });
  }
  document.querySelector("#drummer-apply-humanization").addEventListener("click", () => {
    void changeDrummerHumanization();
  });
  for (const control of ["#sample-rate", "#period-frames", "#periods"]) {
    document.querySelector(control).addEventListener("change", updateTheoreticalLatency);
  }
  document.querySelector("#stop-audio").addEventListener("click", stopAudio);
  document.querySelector("#alsa-device").addEventListener("change", () => {
    const card = cards.find((item) => item.id === selectedCard().cardId);
    renderMixerControls(card, currentSettings);
    renderOutputDevices(card, currentSettings);
  });
  document.querySelector("#mixer-control").addEventListener("change", () => updateMixerValues());
  updateTheoreticalLatency();
  void loadMidiLibrary();

  try {
    const result = await request("/api/config");
    populateSettings(result.settings);
    await loadGlobalTransport();
    await loadDevices(result.settings);
    await loadDrummerOptions();
    await refreshStatus();
    await refreshSystemStatus();
    await refreshMidiEvents();
    await refreshTransportStatus();
    void scheduleLoopRefresh();
    void scheduleSystemRefresh();
    void scheduleMidiRefresh();
    void scheduleTransportRefresh();
  } catch (error) {
    showMessage(error.message, true);
    setHeaderStatus("looper", { label: "Unknown", state: "unknown" });
    updateDrummerService({ state: "unknown", error: error.message });
    setHeaderStatus("jack", { label: "Unknown", state: "unknown" });
    updateServiceButtons();
    updateSystemMeters(null);
    updateXrunMeter(null);
  }
}

function setupPanKnob(knob) {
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
    setPanControl(knob, dragStart.value + (dragStart.y - event.clientY) / 120);
    knob.closest(".loop-card").dataset.mixDirty = "true";
  });
  knob.addEventListener("pointerup", () => {
    dragStart = null;
    queueLoopMixSave(Number(knob.closest(".loop-card").dataset.loopIndex));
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
    setPanControl(knob, nextValue);
    knob.closest(".loop-card").dataset.mixDirty = "true";
    queueLoopMixSave(Number(knob.closest(".loop-card").dataset.loopIndex));
  });
}

initialize();
