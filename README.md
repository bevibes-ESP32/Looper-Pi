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

The interface will provide:

- Song overview.
- Four-track control panel.
- Master tempo and musical position.
- Musical section selection.
- Virtual drummer controls.
- Humanization settings.
- MIDI device management.
- Audio configuration.
- System monitoring and diagnostics.

The interface will be responsive and designed for smartphones, tablets, and desktop computers.

---

🏗️ Proposed Software Architecture

The architecture is designed to be modular, separating real-time audio processing from application logic and user interface operations.

Layer| Proposed Technology| Purpose
Operating System| Raspberry Pi OS Lite 64-bit| System platform
Audio System| ALSA / JACK2| Audio management
Audio Engine| SooperLooper via JACK2| Loop recording and playback
Looper| SooperLooper| Loop management
Drum Engine| Sample engine / Hydrogen evaluation| Drum playback and generation
Musical Logic| Python| Sections, variations, and musical rules
MIDI| BlueZ / ALSA MIDI / JACK MIDI| MIDI control
Backend| Python / FastAPI| Application orchestration
Communication| WebSocket| Real-time communication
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

On a fresh 64-bit Raspberry Pi OS installation, connect the UX1 and the FBV
controller and ensure internet access. Download the orchestrator and run it:

```bash
wget -O install-all.sh \
  https://raw.githubusercontent.com/bevibes-ESP32/Looper-Pi/main/install-all.sh
bash install-all.sh
```

The orchestrator downloads and caches the three component installers. The
first run prepares the OS and audio permissions, then stops and asks you to
reboot manually. After reconnecting, run `bash ~/install-all.sh` again; it
resumes at UX1/JACK configuration, then installs the BLE MIDI gateway and
headless SooperLooper. It never reboots automatically. One overall
confirmation is requested, while sudo authentication remains interactive.
If a stage fails, fix the reported cause and rerun the same command; completed
stages are not repeated. The installer cache and state are kept under
`~/.cache/looper-pi-install-all` and `~/.local/state/looper-pi-install-all`;
the log is `~/.local/state/looper-pi-install-all/install.log`. JACK remains
stopped after setup, and SooperLooper is not enabled as a service.
The complete bootstrap/resume flow still needs a final run from a clean OS
image; see `TODO.md`.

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
reboot, then resumes with audio configuration before installing BLE MIDI and
SooperLooper.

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

### BLE MIDI gateway (initial receive monitor)

The initial gateway discovers the `FBVtoMIDI` peripheral by its advertised
name or the standard BLE MIDI service, connects without pairing, and
automatically retries after disconnection. It decodes Program Change and
Control Change messages on channels 2 and 10 into an application queue, without
filtering CC controller numbers or PC program numbers; other channels and MIDI
message types are ignored. It currently logs received events only: it does not
yet bind them to looper/drummer actions.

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
gateway under `/opt/looper-pi`, ensures Bluetooth is enabled, and runs the
service as the current unprivileged user. Pairing is not required. Follow the
logs with `sudo journalctl -u 'looper-pi-ble-midi@pi.service' -f`, replacing
`pi` with the Raspberry Pi username. To stop it:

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

On the Raspberry Pi, the monitor received Program Change 0 on channel 2 when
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
5| Audio engine and synchronization| SooperLooper selected; integration planned
6| Four-track looper| Planned
7| Intelligent virtual drummer| Planned
8| Web interface| Planned
9| Full system integration| Planned
10| Stability testing and optimization| Planned

The initial SooperLooper integration is a dependency-free OSC/UDP client in
`looper/sooperlooper.py` (default engine endpoint `127.0.0.1:9951`). It sends
documented loop hit/down/up and parameter-set messages, and supports one-shot
parameter queries such as loop state. Continuous state updates, MIDI mapping,
engine service setup, and audio routing are not implemented yet.

Debian Trixie does not currently provide a SooperLooper binary package. The
`install-sooperlooper.sh` installer builds the upstream v1.7.9 source without
the GUI, applies the liblo callback-signature compatibility fix needed by
current Debian headers, and installs it under `/usr/local`. Run it as the
regular Pi user with `bash ./install-sooperlooper.sh`; it does not start or
reconfigure JACK and does not create a service.

Manual validation on the Raspberry Pi passed: SooperLooper registered its
loop ports with JACK, and an OSC query for loop 0's `state` returned `0.0`.
This confirms engine startup and OSC communication; audio routing and service
management remain unimplemented.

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
