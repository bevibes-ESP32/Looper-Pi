# Looper-Pi implementation roadmap

## Project goal

Build a Raspberry Pi 4 guitar looper and virtual drummer that work with the
FBV Shortboard MkI through the existing FBVtoBLE MIDI Controller firmware.
The FBV is the live performance controller; the Pi hosts the audio, looper,
drummer, and web interface.

The repository contains system preparation scripts, a tested BLE MIDI gateway,
SooperLooper integration, and the first local web/audio service. Hardware
validation of the new service and web workflow remains outstanding.

## Integration contract with FBVtoBLE

- [ ] Keep the existing FBVtoBLE BLE MIDI peripheral as the pedalboard endpoint;
  make the Raspberry Pi connect to it as a BLE MIDI central.
- [ ] Consume MIDI channel 2 for Looper mode and channel 10 for Drummer mode.
  Leave channel 1 available for ToneXController.
- [x] Confirm BLE MIDI discovery, no-pairing operation, controller-restart
  recovery, and MIDI packet parsing on the target Raspberry Pi.
- [ ] Preserve the controller's existing commands and document any firmware
  changes separately before changing the mapping.
- [ ] Define acknowledgement/feedback behavior. The current controller README
  documents incoming controller actions, but target-to-pedal feedback is not
  yet specified as a complete protocol.

### Existing Looper-mode messages to support

- [ ] Channel 2 Program Change `0..3`: select/operate tracks 1..4 using the
  controller's Record/Overdub action.
- [ ] Channel 2 CC `1..4`: set the selected track's wet/volume level while its
  corresponding A–D switch is held and the expression pedal moves.
- [ ] Channel 2 CC `10`: accept alternating Tap Tempo values.
- [ ] Channel 2 CC `15`: accept the sync-source toggle.
- [ ] Map Bank Down/Up, pause, and long-press clear/Undo All actions to
  undo/redo and track controls as documented by FBVtoBLE; verify the exact
  press/release and long-press event sequence with hardware before binding it.

### Existing Drummer-mode messages to support

- [ ] Consume channel 10 CC `1..14` as switch press (`127`) and release (`0`)
  events. The documented order is Bank Down/Up, A–D, Stomp 1–3, Reverb,
  Tremolo, Modulation, Delay, and Tap.
- [ ] Consume channel 10 CC `15` (Expression) and `16` (Wah).
- [ ] Assign and document the musical meaning of every switch, including
  section navigation, fills, density, and start/stop.

## Phases

### 0. Lock requirements and make an integration test plan

- [ ] Record Raspberry Pi OS version, audio interface, target sample rate,
  buffer size, latency target, and BLE MIDI connection model.
- [x] Select SooperLooper for the first looper release.
- [ ] Decide whether the drummer first uses a proven sample/MIDI engine or a
  custom pattern engine. Keep sample-library licensing explicit.
- [ ] Create a MIDI event table and a hardware test checklist covering every
  FBV switch, pedal gesture, mode, and connection recovery case.

### 1. Raspberry Pi system preparation — in progress

- [ ] Run `install-all.sh` from a clean 64-bit Raspberry Pi OS image and verify
  the manual reboot/resume flow through BLE and SooperLooper installation.
- [ ] Run `scripts/system/01-prepare-audio.sh` on the target Raspberry Pi and
  record its output.
- [ ] Reboot and confirm the audio user permissions, Bluetooth service, and
  installed ALSA/JACK tools.
- [ ] Review the setup script on hardware for safe repeat execution and retain
  its installation log and diagnostics.

### 2. ALSA/JACK audio bring-up — under validation

- [x] Run `scripts/audio/02-configure-ux1-jack.sh` after system preparation and
  reboot; JACK is configured for the UX1 at 44,100 Hz.
- [ ] Confirm that ALSA detects the Line 6 POD Studio UX1 after cold boot.
- [x] Confirm the effective JACK settings for the UX1: 44,100 Hz, 1,024 frames
  per period, and 2 periods.
- [ ] Verify simultaneous guitar capture and output playback with no audible
  feedback loop, clipping, or unexplained channel routing.
- [ ] Measure round-trip latency and monitor xruns/dropouts under sustained load.
  Short full-duplex tests observed zero xruns, but the physical-loopback latency
  measurement was inconclusive.

### 3. UX1 diagnostics — under validation

- [x] Run `scripts/audio/03-diagnose-ux1-jack.sh`; configuration checks pass on
  the target Pi.
- [ ] Save diagnostic output in a hardware validation report.
- [ ] Implement a repeatable diagnostic command/report for device detection,
  capture/playback routing, RMS/peak levels, JACK state, and xruns.
- [x] Verify input capture from the tested mono Line source and audible output
  through both UX1 outputs.
- [ ] Record a known-good hardware configuration for later regression tests.

### 4. BLE MIDI gateway

- [x] Implement BLE MIDI central discovery and connection to `FBVtoMIDI`
  without pairing; resolve it by the standard BLE MIDI service when its name is
  absent from advertisements.
- [x] Parse BLE MIDI timestamps and channelized Program Change/Control Change
  messages; unit-test running status and packet boundaries.
- [x] Route channel 2 and channel 10 Program Change/Control Change events to an
  application queue; ignore channel 1 and other channels.
- [x] Add reconnect behavior and expose connection state and received events
  through the monitor.
- [x] Verify automatic recovery after a controller power cycle; the Pi
  reconnected during a live monitor run.
- [x] Verify recovery across a Raspberry Pi restart, including automatic
  systemd startup.
- [x] Confirm live channel 2 CC1–CC4 during expression movement and channel 10
  CC2/CC3 switch press/release plus CC15 expression events.
- [x] Bind channel 10 CC3/CC4 to Hydrogen Play/Stop, CC14 to Tap Tempo, and
  CC15 to master volume.
- [x] Verify BLE MIDI event reception during simultaneous JACK audio playback;
  no audio or BLE defects were observed.
- [x] Verify all channel 10 Drummer controls, including CC16.
- [x] Run a longer-duration BLE and audio stability test; no defects were
  observed.

### 5. Four-track looper — first end-to-end performance path

- [x] Install SooperLooper on the Raspberry Pi and verify it starts as a JACK
  client and responds to OSC; loop ports appeared and a `state` query returned
  successfully.
- [x] Implement a tested SooperLooper OSC transport for loop hit/down/up and
  parameter-set messages.
- [x] Query SooperLooper loop parameters and decode the OSC response.
- [ ] Implement an engine adapter so MIDI, web controls, and the audio engine
  do not depend directly on one looper implementation.
- [x] Query SooperLooper state for four loops and display the states in the
  local web interface.
- [x] Add web controls for Record, Overdub, Trigger/Play, Pause, Mute, and
  undo-all/Clear for each loop.
- [ ] Map FBV events to state-dependent loop operations and add Solo.
- [ ] Support the FBV channel 2 mapping for track selection/actions,
  pause/clear, undo/redo, Tap Tempo, sync-source toggle, and expression volume.
- [ ] Implement first-track master timing, subsequent-track alignment,
  quantization, and synchronized start/stop.
- [ ] Test overdub behavior, undo/redo limits, stop/clear edge cases, and
  recovery after an engine or audio-device restart.

### 6. Shared tempo and musical transport

- [ ] Establish one authoritative tempo and transport state shared by looper,
  drummer, web interface, and MIDI gateway.
- [ ] Define how Tap Tempo, detected loop length, and user-entered BPM interact.
- [ ] Send MIDI Clock/Start/Continue/Stop where supported; document that MIDI
  Clock is system real-time and is not assigned to a MIDI channel.
- [ ] Verify that tempo changes and transport transitions do not desynchronize
  active loops or drummer sections.

### 7. Virtual drummer

- [x] Select Hydrogen and integrate a headless, JACK-routed starter groove with
  web Play/Stop, tempo, and master-volume controls.
- [ ] Integrate the starter groove on Raspberry Pi hardware and verify sound,
  service restart behavior, and pedal control.
- [ ] Implement licensed acoustic/electronic kits and a documented method to
  add user-provided libraries without redistributing unlicensed samples.
- [ ] Implement sections (intro, verse, pre-chorus, chorus, bridge, break,
  outro), transitions/fills, density, accents, and humanization.
- [ ] Bind the remaining channel 10 switch and expression events to drummer
  actions; provide useful defaults and configurable mappings.
- [ ] Keep drummer timing locked to the shared tempo and looper transport.

### 8. Backend, web interface, and configuration

- [x] Implement the initial local HTTP API for track state, audio status, and
  settings.
- [ ] Implement a WebSocket/event stream for track state,
  tempo/position, sections, drummer controls, MIDI/BLE state, and diagnostics.
- [x] Build the first responsive four-loop panel for mobile, tablet, and
  desktop.
- [x] Persist validated ALSA/JACK configuration and SooperLooper global,
  per-loop, volume, and pan settings; restore SooperLooper settings on
  audio-service start.
- [x] Show CPU, memory, JACK xrun, and theoretical buffer-latency diagnostics.
- [x] Add per-loop volume and pan controls in a mix dialog, including linked
  stereo panning that preserves the stereo image at center.
- [ ] Add editable MIDI mappings, drum settings, and richer system diagnostics.
- [ ] Ensure web actions and physical pedal actions update the same application
  state and are reflected consistently in the interface.

### 9. Installation and service lifecycle

- [ ] Implement idempotent install, update, and uninstall workflows.
- [x] Add an installer and systemd template for the BLE MIDI gateway; the
  service runs as the invoking user and starts after Bluetooth.
- [x] Add a user service that starts JACK before SooperLooper and stops JACK
  with the engine.
- [x] Add an optional Hydrogen Drummer user service tied to the audio service
  and install its starter kit and song.
- [x] Add a local web service on port 80 and an Avahi hostname for
  `looper-pi.local`.
- [ ] Validate boot-time startup, service restart behavior, mDNS access, and
  audio-device changes on the Raspberry Pi.
- [ ] Add health checks, useful logs, and restart/recovery behavior without
  masking audio or MIDI failures.
- [ ] Document backup/restore for configuration and user sample locations.

### 10. Integration, performance, and release validation

- [ ] Test the complete FBV → BLE MIDI → Pi → looper/drummer path on hardware.
- [ ] Verify every Looper and Drummer switch, expression gesture, mode change,
  tap, and feedback event against the integration checklist.
- [ ] Run long-duration audio/MIDI tests on the Raspberry Pi 4 with the target
  2 GB memory configuration; measure CPU, memory, latency, and xruns.
- [ ] Test cold boot, BLE reconnect, audio-interface disconnect/reconnect,
  process restart, and power recovery.
- [ ] Document known limitations, supported hardware, installation, operation,
  and a reproducible release procedure.
