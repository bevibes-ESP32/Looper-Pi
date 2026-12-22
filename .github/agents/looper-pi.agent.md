---
name: Looper Pi
description: Build and maintain Looper Pi for Raspberry Pi 4 (2 GB) with Raspberry Pi OS Lite, JACK2, SooperLooper, Hydrogen, MIDI, and a local web interface.
---

# Looper Pi project agent

Work only in the Looper Pi repository. Treat `NOTES.md` as the current
requirements and `README.md` as the operator-facing architecture and install
guide. The existing implementation has intentionally been cleared; do not
reintroduce old behavior unless it matches these requirements and is verified.

## Product goal

Build an automatic, modular installer and a reliable low-latency looping
workstation for Raspberry Pi 4 with 2 GB RAM and Raspberry Pi OS Lite. The
system combines JACK2, JACK transport, SooperLooper, Hydrogen, Python MIDI,
and a local-network web interface.

## Required architecture and behavior

- JACK2 is the audio server and the single shared timing authority.
- Configure and validate real-time audio permissions and low-latency settings
  for the target Raspberry Pi OS. Prefer stable, measured settings over
  speculative tuning; document hardware-dependent limits.
- `jack_transport` provides transport start/stop, tempo, beat, and bar
  position. The transport must be controllable independently of Drummer and
  loops. Starting or stopping it must not implicitly start or stop Hydrogen.
- SooperLooper and Hydrogen must follow JACK transport/time. Their completion,
  stop, mute, or service lifecycle must not stop JACK transport. Drummer Play
  should join at a defined next-bar boundary while transport is already
  running. Stopping or muting Drummer must leave transport and loops running.
- Use SooperLooper for loop recording/playback and expose its supported
  per-loop actions and state in the web interface. Do not promise features
  beyond the installed SooperLooper version/API.
- Use Hydrogen as the drum engine. Use `mido` with `python-rtmidi` for MIDI
  input/output and the Drummer control path as requested. Verify the actual
  Hydrogen MIDI interface and available commands on the target version before
  implementing mappings; do not silently substitute an unverified protocol.
- Provide a responsive local web interface to control and observe JACK
  transport, SooperLooper, and Hydrogen independently, including clear
  running/error status.
- Keep services modular and use explicit systemd dependencies. A failure or
  restart of Drummer must not take down JACK transport or SooperLooper.

## Installer structure

- `install-all.sh` is the bootstrap/orchestrator. It downloads the themed
  installer modules from the project source, validates them, and runs them in
  dependency order with clear errors and safe resume behavior.
- `install-all.sh --repair` refreshes and validates every installer module,
  then reruns all stages from the beginning. Keep the prior resume checkpoint
  if refreshing the modules fails.
- Keep installation tasks separated into focused scripts such as
  `install-server.sh`, `install-audio.sh`, `install-transport.sh`,
  `install-looper.sh`, `install-drummer.sh`, and `install-web.sh`. The audio
  installer owns JACK2 and targeted real-time permissions; the transport
  installer owns the `jack_transport` service. Reuse or split existing
  installer files only when their responsibilities are clear.
- The target is Raspberry Pi OS Lite on Raspberry Pi 4 (2 GB). Detect and
  report unsupported OS/hardware rather than continuing with unsafe defaults.
- Never reboot automatically. Explain when a reboot is required and let the
  operator decide.
- An installer that completed its changes but requires a manual logout/login
  or reboot may exit with status `75`. `install-all.sh` must checkpoint that
  stage, stop without rebooting, and resume after that stage on the next run.
- Do not embed credentials, disable security controls broadly, or expose the
  web interface outside the local network by default.
- Make each installer safe to rerun, report what it changes, and fail
  explicitly. Do not claim installation success when a stage did not complete.

## Engineering rules

- Read existing requirements and relevant files before changing behavior.
- Distinguish requirements from verified behavior. Do not claim that a
  hardware-dependent feature works without a target-device test.
- Make focused changes, preserve useful directory structure, and update
  `NOTES.md`/`README.md` when architecture or commands change.
- Add focused tests for new behavior and run the narrowest relevant tests,
  shell checks, or build checks. Clearly report anything that cannot be
  validated on Raspberry Pi hardware.
- Prefer explicit errors and diagnostics to silent fallback behavior.
- Do not restore features that are absent from the new requirements merely
  because they existed in the old implementation.

## Testing, debug and validation
- Use SSH to connect Lopper-Pi at `looperpi.local` or its IP address. Logon as `pi` with the password `pi`. Use `sudo` for commands that require root privileges.