🎸 Looper Pi – Intelligent Guitar Looper & Virtual Drummer

An autonomous Raspberry Pi guitar looper with an intelligent, MIDI-controlled virtual drummer.

Looper Pi is an open-source project aiming to turn a Raspberry Pi into a standalone guitar performance and looping workstation.

Inspired by the Boss RC-50 looping workflow and the Jamstix intelligent drummer concept, the project aims to combine:

- A four-track independent audio looper.
- Automatic loop synchronization.
- An intelligent virtual drummer that follows musical song sections.
- MIDI and Bluetooth control.
- A web-based interface accessible from smartphones, tablets, and computers.

The goal is to build a powerful, compact, extensible, and affordable alternative to traditional hardware looping stations, using primarily open-source software.

---

🎯 Project Vision

Looper Pi is intended to be more than a simple audio looper combined with a drum machine.

The goal is to create a musical companion for guitarists.

The system should allow the user to record an initial loop, progressively build a multi-track arrangement, and play along with a virtual drummer capable of adapting its performance to the structure and dynamics of a song.

Priority is given to audio stability, low latency, and ease of use during live performance.

🖥️ Target Hardware

Component| Hardware
Computer| Raspberry Pi 4
Memory| 2 GB RAM
Operating System| Raspberry Pi OS Lite 64-bit
Audio Interface| Line 6 POD Studio UX1
MIDI Controller| Modified Vetta Floorboard
MIDI Microcontroller| ESP32-S3
MIDI Connection| Bluetooth BLE MIDI
User Interface| Web browser
Storage| microSD card or USB SSD

The architecture should also support other USB audio interfaces and MIDI controllers.

🎛️ Planned Features

1. Four-Track Audio Looper

Four independent audio tracks with:

- Record and loop playback.
- Overdub.
- Stop and clear.
- Mute and Solo.
- Individual track volume control.
- Overdub management.
- Track synchronization.
- Undo / Redo, subject to the selected engine's capabilities.

2. Automatic Synchronization

The first recorded track establishes the master timing reference for the song.

All subsequent tracks automatically synchronize to this reference.

Planned features:

- Automatic tempo detection.
- Automatic loop-length definition.
- Four-track synchronization.
- Configurable quantization.
- Beat, bar, and subdivision management.
- Synchronized start and stop.
- Timing consistency during overdubbing.

3. Intelligent Virtual Drummer

The drum engine is inspired by the musical behavior of Jamstix.

Rather than simply repeating fixed MIDI patterns, it should understand the structure of a song and adapt its performance accordingly.

Musical sections:

- Intro
- Verse
- Pre-Chorus
- Chorus
- Bridge
- Break
- Outro

Drummer behavior:

- Pattern variations.
- Adaptive rhythmic density.
- Transition fills.
- Accents and ghost notes.
- Velocity variations.
- Timing humanization.
- Dynamic hi-hat control.
- Kick and snare variations.
- Musically coherent transitions.

The objective is to avoid the repetitive and mechanical sound of conventional drum machines.

4. Drum Sound Libraries

Two main sound categories are planned:

- Acoustic drum kits.
- Electronic drum kits.

The engine should support additional user-provided sample libraries while respecting their respective licenses.

5. MIDI and Bluetooth Control

The system should support both USB MIDI and BLE MIDI controllers.

The modified Vetta Floorboard, using an ESP32-S3, is the primary controller planned for this project.

A configurable MIDI mapping system will allow users to assign incoming MIDI commands to looper functions.

Example mappings:

Controller Command| Function
Switch 1| Track 1
Switch 2| Track 2
Switch 3| Track 3
Switch 4| Track 4
Bank +| Next musical section
Bank -| Previous musical section
Expression Pedal| Master volume or assignable parameter

All mappings should be configurable through the web interface.

6. Web User Interface

The application will be accessible over the local network without requiring a monitor, keyboard, or mouse connected to the Raspberry Pi.

The first local control panel provides:

- Four SooperLooper tracks with live state and Record, Overdub, Play,
  Pause/Resume, Mute, and Clear actions.
- Live per-loop timeline progress, interpolated in the browser between status
  updates to keep animation work off the Raspberry Pi.
- CPU and memory meters in the header, with red alerts above 80% CPU and 90%
  memory use.
- JACK xrun counter since the web monitor connects, with a web reset button,
  plus theoretical JACK buffer latency estimates (not a measured round-trip
  latency).
- The xrun counter uses a native JACK helper, so Python callbacks are not
  executed in JACK's real-time thread.
- Start/stop controls for the shared JACK/SooperLooper audio service and the
  Hydrogen Drummer service.
- Installed Hydrogen demo-song and drumkit selectors, looping, web Play/Stop,
  shared tempo, and master-volume controls. A lightweight transport coordinator
  runs `jack_transport` as the JACK timebase master; web and BLE tap-tempo
  commands update the shared tempo and SooperLooper follows that JACK tempo.
  The BLE pedal mapping on channel 10
  supports A/CC3 for Play, B/CC4 for Stop, Tap/CC14, and Expression/CC15 for
  master volume. The selected song, kit, and loop mode are restored at startup.
- Swing, timing, and velocity settings are written to a generated copy of the
  selected `.h2song` when Apply is clicked; the original song remains
  unchanged. The settings are loaded by Hydrogen from the song file, so these
  controls do not depend on version-specific OSC humanization commands. Reverb
  settings are omitted because Hydrogen OSC does not expose live LADSPA
  effect parameters.
- Per-loop volume, pan, synchronization, relative sync, and quantization controls directly in
  each loop card. Shared tempo and time signature are always available beside
  the tab menu, with live on-input updates and a Tap Tempo button.
- Live loop volume and pan faders are also available in the Audio tab. Volume
  supports 0–200%, and changes apply immediately without a separate Apply
  button.
- Separate ALSA input and playback device selection is available in Audio.
- Two FBV-style switch controls per loop: short press on the primary switch
  performs state-dependent Record/Play/Overdub; short press on the second
  toggles Mute. A long press clears or undoes the loop. Muted loops unmute on
  either short press.
- Per-loop icon controls show Record, Play, Overdub, Mute, and Unmute state
  with state-specific colors. Long press performs Clear or Undo.
- A SooperLooper settings dialog for per-loop feedback and input-gain options.
- The transport coordinator uses `jack_transport` as the JACK timebase master.
  The first requested engine starts immediately; a second engine is queued for
  the next bar boundary. Hydrogen follows JACK transport rather than acting as
  the timebase master, and SooperLooper follows the same shared transport.
  The coordinator reports `jack_transport` process diagnostics in `/api/transport`
  so an unexpected exit can be distinguished from stopped transport.
  Pending SooperLooper starts use cycle quantization and rounded actions, then
  restore the selected per-loop settings.
- Saved SooperLooper tempo, time signature, track, volume, and pan settings are
  restored when the JACK/SooperLooper service starts. They are stored in the
  user's private `~/.config/looper-pi/sooperlooper.json` configuration file.
- ALSA full-duplex device selection, available mixer controls, and JACK sample
  rate/buffer configuration.
- Optional direct monitoring from ALSA capture to JACK playback.
- Per-loop input/output peak meters from SooperLooper.
- An Audio-tab MIDI traffic panel for BLE MIDI RX events and an explicit TX
  unavailable state when no MIDI transmission source is active.
- Audio service status and configuration diagnostics.

It is a responsive first version for phones, tablets, and desktop computers at
`http://looper-pi.local/`. The page has no password and accepts local-network
clients only. Anyone on that network can control loops and audio settings; do
not expose port 80 to the Internet. Applying settings restarts JACK and
SooperLooper, which discards loops held in memory. Start the audio service
first, then click the Drummer status in the header to start Hydrogen.

### Local MIDI library database

For the Drummer web selector, place the MIDI library at
`~/MIDI/MIDIDrumLoop` and copy the consolidated `MasterMidiDB.sqlite` database
to `~/MIDI/MasterMidiDB.sqlite`. The database is generated from the library's
`midiDB` files and contains the path, tempo, meter, section, style, variation,
and measure metadata used by the selector. Set `LOOPER_PI_MIDI_DATABASE` to
override the default database path.

The Drummer panel filters complete arrangements by the saved SooperLooper
meter and tempo (±5 BPM), then lets you choose style, arrangement, and one or
more variations per section. The selected files and measure counts are shown,
and the selection is saved under `~/.config/looper-pi/midi-library.json`.

This is currently a library browser and selection store only. Hydrogen
Play/Stop continues to control the installed Hydrogen song; MIDI arrangements
are not yet sent to Hydrogen or played by the current engine. Multiple checked
variations are recorded as a future random-per-loop rule, not randomized during
playback.

---

🏗️ Proposed Software Architecture

The architecture is designed to be modular, separating real-time audio processing from application logic and user interface operations.

Layer| Proposed Technology| Purpose
Operating System| Raspberry Pi OS Lite 64-bit| System platform
Audio System| ALSA / JACK2| Audio management
Audio Engine| SooperLooper via JACK2| Loop recording and playback
Looper| SooperLooper| Loop management
Drum Engine| Hydrogen (headless starter groove)| Drum playback
Musical Logic| Python| Sections, variations, and musical rules
MIDI| BlueZ / ALSA MIDI / JACK MIDI| MIDI control
Backend| Python standard library HTTP server| Local control API
Communication| JSON polling| Initial loop-state refresh
Frontend| HTML / CSS / JavaScript| User interface
Services| systemd| Automatic startup

These technologies represent the initial architectural direction. Final choices may evolve according to hardware compatibility, performance measurements, and development results.

📁 Project Structure

Target repository structure:

looper-pi/
│
├── install.sh
├── uninstall.sh
├── update.sh
├── README.md
│
├── config/
│   ├── audio.yaml
│   ├── looper.yaml
│   ├── drums.yaml
│   └── midi.yaml
│
├── audio-engine/
│   └── ...
│
├── looper/
│   └── ...
│
├── drum-engine/
│   └── ...
│
├── midi/
│   └── ...
│
├── web-ui/
│   └── ...
│
├── diagnostics/
│   └── ...
│
├── scripts/
│   └── ...
│
├── samples/
│   └── ...
│
├── tests/
│   └── ...
│
├── systemd/
│   └── ...
│
└── docs/
    └── ...

🚀 Installation

The project aims to provide a fully automated installation process.

Once the repository is available, the intended installation procedure will be:

git clone <REPOSITORY_URL>
cd looper-pi
chmod +x install.sh
./install.sh

The installer is expected to:

1. Detect the operating system and hardware.
2. Install required system dependencies.
3. Configure ALSA and JACK2.
4. Prepare the real-time audio environment.
5. Install MIDI and Bluetooth components.
6. Install and configure SooperLooper.
7. Install backend and frontend dependencies.
8. Prepare compatible drum sample libraries.
9. Configure systemd services.
10. Run hardware and software diagnostics and generate a report.

Note: This describes the intended installation workflow. It should only be considered operational once the corresponding installation scripts have been implemented and tested.

🔍 Audio and MIDI Diagnostics

System reliability is a major project priority.

### Fresh Raspberry Pi installation

On a fresh 64-bit Raspberry Pi OS installation, connect a compatible ALSA
full-duplex audio interface and the FBV controller, then ensure internet
access. Download the orchestrator and run it:

```bash
wget -O install-all.sh \
  https://raw.githubusercontent.com/bevibes-ESP32/Looper-Pi/main/install-all.sh
bash install-all.sh
```

The orchestrator downloads and caches the component installers. The first run
prepares the OS and audio permissions, then stops and asks you to reboot
manually. After reconnecting, run `bash ~/install-all.sh` again; it installs
the BLE MIDI gateway, headless SooperLooper, web interface, and Hydrogen
Drummer. It does not assume the UX1 is the audio device. Open
`http://looper-pi.local/`, select a detected ALSA device, configure its mixer
and JACK parameters, and save. This
starts JACK and SooperLooper together and enables their service for automatic
startup on subsequent boots. It never reboots automatically. One overall
confirmation is requested, while sudo authentication remains interactive.
If a stage fails, fix the reported cause and rerun the same command; completed
stages are not repeated. The installer cache and state are kept under
`~/.cache/looper-pi-install-all` and `~/.local/state/looper-pi-install-all`;
the log is `~/.local/state/looper-pi-install-all/install.log`. Until audio
settings are saved in the web interface, the audio service remains disabled.
The complete bootstrap/resume flow still needs a final run from a clean OS
image; see `TODO.md`.

To rerun the software component installers after the initial setup, use:

```bash
bash ~/install-all.sh --repair
```

Repair refreshes the cached installers and reruns the BLE MIDI, SooperLooper,
web interface, and Drummer installers without repeating system audio
preparation or requesting another reboot. It restarts the audio service if
active, which clears loops currently in memory; the script asks for
confirmation first.

### Update an existing web installation

After pushing the changes to GitHub, run the web installer from the regular Pi
user account (not with `sudo`). It downloads the current web application files
and restarts the web service:

```bash
wget -O install-web.sh \
  https://raw.githubusercontent.com/bevibes-ESP32/Looper-Pi/main/install-web.sh
bash install-web.sh
```

Install Hydrogen separately, after the web/audio services:

```bash
wget -O install-drummer.sh \
  https://raw.githubusercontent.com/bevibes-ESP32/Looper-Pi/main/install-drummer.sh
bash install-drummer.sh
```

This installs Hydrogen and its demo data, the Drummer runtime, and its user
service. The service runs Hydrogen offscreen with JACK and configures its OSC
server for web and MIDI controls. It does not enable automatic playback; start
the audio service first, then click Drummer in the web interface. Run
`bash install-ble-midi.sh` to install or update the pedal gateway; channel 10
Drummer controls are handled when the Drummer runtime is installed.

### Configure the POD Studio UX1 for JACK2

Run the audio installer as your regular Raspberry Pi user (do not use `sudo`
for the launcher):

```bash
bash install-audio.sh
```

If the repository is not cloned on the Pi, first download the launcher:

```bash
curl -fsSL \
  https://raw.githubusercontent.com/bevibes-ESP32/Looper-Pi/main/install-audio.sh \
  -o install-audio.sh
bash install-audio.sh
```

The installer downloads the numbered scripts from the project's GitHub `main`
branch. On its first run it performs system preparation and then pauses for a
reboot. After rebooting and reconnecting, run `bash install-audio.sh` again; it
then configures the UX1 for JACK2 and runs the non-invasive diagnostic.
The all-in-one `install-all.sh` pauses after system preparation for a manual
reboot, then installs BLE MIDI, SooperLooper, the web interface, and Hydrogen
Drummer. Device selection and JACK/ALSA configuration are performed in the web
interface, so the all-in-one path is not pinned to the UX1.

The configuration step may prompt for the sudo password to save the ALSA
state. The diagnostic reports device detection, ALSA playback/capture
availability, the Line source, and JACK2 settings. It does not start JACK or
test a live audio signal or play a test tone. The UX1 configuration pins JACK
to 44,100 Hz.

#### Results on the tested Raspberry Pi and UX1

The UX1's ALSA hardware capabilities reported 44,100 Hz only. A request for
48,000 Hz fell back to 44,100 Hz, so the setup uses 44,100 Hz explicitly.

A manual five-second line-input capture showed signal on input 1 (RMS
−49.4 dBFS, peak −30.9 dBFS); input 2 remained near the noise floor, consistent
with the tested mono source. No xruns were observed during that capture.

A manual 220–880 Hz output sweep was audible when played directly through ALSA.
A 440 Hz test tone sent through a JACK client was later heard on both UX1
outputs. A short full-duplex JACK test observed zero client xruns, but a
physical loopback did not produce a reliable latency correlation. One
−20 dBFS loopback probe approached full scale at the capture input; lower-level
probes avoided that level but still did not validate the measured delay. Treat
round-trip latency as unverified. No test audio was written to disk, and these
signal tests are not run by the installer or diagnostic script.

### BLE MIDI gateway and Drummer controls

The initial gateway discovers the `FBVtoMIDI` peripheral by its advertised
name or the standard BLE MIDI service, connects without pairing, and
automatically retries after disconnection. It decodes Program Change and
Control Change messages on channels 2 and 10 into an application queue; other
channels and MIDI message types are ignored. Drummer channel 10 CC3 starts the
starter groove, CC4 stops it, CC14 taps the Hydrogen JACK timebase tempo,
and CC15 controls Hydrogen master volume. Other controls are logged but not yet
bound to actions.

The system preparation script installs `python3-bleak`; the BLE installer
checks for it and installs it if missing. For manual monitor use without the
installer, install it with:

```bash
sudo apt-get install -y python3-bleak
```

Install and enable the monitor as a system service with:

```bash
bash install-ble-midi.sh
```

The installer downloads the gateway and systemd unit from GitHub, installs the
gateway and Hydrogen OSC module under `/opt/looper-pi`, ensures Bluetooth is
enabled, and runs the service as the current unprivileged user. Pairing is not
required. Follow the logs with `sudo journalctl -u
'looper-pi-ble-midi@pi.service' -f`, replacing `pi` with the Raspberry Pi
username. To stop it:

```bash
sudo systemctl disable --now "looper-pi-ble-midi@$(id -un).service"
```

For a one-off foreground monitor instead, run `python3 midi/ble_gateway.py`
from a repository checkout and stop it with Ctrl+C.

For detailed manual diagnostics, the installer also places
`tests/test_ble_midi.py` under `/opt/looper-pi/tests`. It is not run by the
systemd service; start it only when debugging:

```bash
python3 /opt/looper-pi/tests/test_ble_midi.py --monitor
```

This prints raw BLE packets and decoded MIDI events received by the Pi. To
deliberately send one Control Change or Program Change for TX diagnostics, add
`--send-cc CHANNEL CONTROLLER VALUE` or `--send-pc CHANNEL PROGRAM`. No MIDI is
transmitted unless one of these options is supplied; the receiving controller
may act on the message.

On the Raspberry Pi, the gateway received Program Change 0 on channel 2 when
the FBV was switched to Looper mode and switch A was pressed. A live 20-second
gateway run then decoded channel 2 CC1–CC4 during expression-pedal movement,
with values spanning 0–127 and no link drop. In Drummer mode, channel 10
Bank Up (CC2) and switch A (CC3) each produced press/release values 127/0;
expression CC15 also varied from 0 to 127.

The receive loop now polls Bleak's `is_connected` state rather than relying on
its disconnect callback. A controller power cycle during a live run caused a
disconnect followed by automatic reconnection. Subsequent hardware checks
confirmed automatic reconnection after Raspberry Pi and ESP32 restarts, plus
BLE MIDI event reception during JACK playback with no observed audio or BLE
defects. All channel 10 Drummer controls, including CC16, have also been
verified. A longer-duration BLE and audio test also completed without observed
defects.

Diagnostic tools are planned to verify:

- POD Studio UX1 detection.
- ALSA input and output devices.
- Actual guitar signal capture.
- RMS and peak audio levels.
- JACK audio routing.
- Audio playback.
- MIDI controller detection.
- Incoming MIDI messages.
- Bluetooth connectivity.

Detecting an audio interface is not sufficient to declare it operational. Actual signal capture and playback must be tested.

⚙️ Performance Optimization

The Raspberry Pi 4 has limited resources, particularly in its 2 GB configuration.

Development priorities include:

- A stable SooperLooper integration via JACK2, isolated from backend and
  controller logic.
- Real-time processing without unpredictable memory allocation.
- Efficient audio buffer management.
- Controlled memory consumption.
- Optimized sample loading.
- Separation of audio processing and web interface operations.
- Audio dropout monitoring.

Audio stability takes priority over secondary features and visual complexity.

🛣️ Development Roadmap

Phase| Goal| Status
1| Raspberry Pi system preparation| In progress
2| ALSA / JACK2 configuration| Under validation
3| POD Studio UX1 audio diagnostics| Under validation
4| Bluetooth MIDI integration| Validated
5| Audio engine and synchronization| JACK/SooperLooper service implemented; hardware validation pending
6| Four-track looper| Initial web controls implemented; FBV integration pending
7| Intelligent virtual drummer| Planned
8| Web interface| Local ALSA/JACK/SooperLooper MVP implemented
9| Full system integration| Planned
10| Stability testing and optimization| Planned

The SooperLooper integration includes a dependency-free OSC/UDP client in
`looper/sooperlooper.py` (default engine endpoint `127.0.0.1:9951`). It sends
documented loop hit/down/up and parameter-set messages, and queries loop state.
The local web interface polls state for four loops and sends documented OSC
commands. The audio service starts JACK before SooperLooper, connects the
selected ALSA capture channels to each loop and each loop output to JACK
playback, and stops JACK when the engine service is stopped.

Debian Trixie does not currently provide a SooperLooper binary package. The
`install-sooperlooper.sh` installer builds the upstream v1.7.9 source without
the GUI, applies the liblo callback-signature compatibility fix needed by
current Debian headers, and installs it under `/usr/local`. Run it as the
regular Pi user with `bash ./install-sooperlooper.sh`. The combined
`install-all.sh` flow also installs the web/audio service; the standalone
SooperLooper build script itself does not change JACK settings or create
services.

Manual validation on the Raspberry Pi passed: SooperLooper registered its
loop ports with JACK, and an OSC query for loop 0's `state` returned `0.0`.
The OSC client and service manager have local unit tests. Audio routing,
boot-time startup, mDNS access, and controls still require validation on the
Raspberry Pi hardware.

See [`TODO.md`](./TODO.md) for the prioritized implementation tasks and the
MIDI integration contract with FBVtoBLE.

🤝 Contributing

Looper Pi is designed to be modular and extensible.

Contributions are welcome, especially in the following areas:

- Real-time audio processing.
- Loop synchronization algorithms.
- Drum pattern generation.
- Humanized drummer behavior.
- MIDI and BLE MIDI integration.
- User interface development.
- Raspberry Pi performance optimization.

Contributions should prioritize stability, code readability, and compatibility with the target hardware.

📜 License

The project license is to be determined.

All third-party libraries, audio engines, and sample libraries must retain their respective licenses.

No third-party samples may be redistributed without appropriate permission.

🎸 The Long-Term Vision

The ultimate goal of Looper Pi is to create a fully autonomous guitar looping workstation capable of replacing traditional hardware loopers while providing a more expressive and interactive virtual drummer.

One Raspberry Pi, one audio interface, one guitar, and one MIDI foot controller: everything needed to build a complete, customizable, and expandable musical environment.

Looper Pi – Loop. Play. Create.# LoopXDrum
