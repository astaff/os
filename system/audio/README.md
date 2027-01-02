# Audio on Apple Silicon MacBooks

Run `os-audio status` to see the default devices, the microphone behind
**Automatic Microphone**, and the links recording applications actually use.
The command only reads the graph and relevant Hex preferences. It works
without Hex.

## Starting a call

1. Set the call application to **System default** for its microphone and
   speakers. A saved device inside an app can override the system choice.
2. Use `os-audio desk` to prefer a USB mic, then the processed internal array.
   This leaves the current output alone. You can listen on a Bluetooth
   headset in stereo while using a desk mic.
3. For a walk, run `os-audio headset` before starting capture. This selects
   the current Bluetooth output and its own microphone. If there is more
   than one possible headset, pass the desired output's exact node name
   from `os-audio status` as `os-audio headset SINK`.
4. Press **Ctrl+Alt+M** in niri to toggle the default mic mute. Check
   `os-audio status` for a second mute on the physical device.

WirePlumber requests the headset profile when a recorder needs the Bluetooth
microphone and restores stereo after capture ends. Other apps holding the
mic can keep the headset in duplex mode. Wait for the mic before speaking.
Radio negotiation and cold device changes can lose words. No backup mic is
opened in advance and there is no rolling audio buffer.

| Event | Automatic Microphone | Playback |
| --- | --- | --- |
| No recorder | One preferred input can be linked but remains idle | Normal desktop selection |
| USB mic lost | Use the processed array if present | Unchanged |
| Headset mic lost in headset mode | Try USB, then the array | Unchanged while the output exists |
| Bluetooth or built-in headphone output lost | Continue on the current working input | Hold on **Private Playback (silent)** |
| Same headset returns | Keep a working mic until capture ends | Resume on that headset |
| No eligible input | Keep the virtual source, with no physical feed | Independent of input |

A new device never preempts a working input mid-recording. Running the
same mode command again explicitly reselects the preferred input. The mode
survives WirePlumber restarts and starts at desk in a new PipeWire session.
The automatic route excludes the analog jack, raw array, speaker feedback
channels, monitors and other virtual microphones.
Plugging in a wired headset leaves saved input and output choices intact.
Select the wired mic or headphones explicitly in the desktop and check the
active output before playing audio. Use `os-audio desk` to return to
automatic input.

Loss of Bluetooth or the Mac's wired headphone output holds all playback
following that output, including music. Bluetooth resumes by device address.
Analog headphones resume by port because the jack cannot identify which
pair was plugged in. USB sound cards and display outputs keep their normal
fallback behavior. Other outputs cannot take over a hold by appearing.
Choose another output in the desktop or use `os-audio output SINK`. Use the
command to release a held app even when that sink is already the desktop
default. The silent sink keeps the app clock moving. **An authorized meeting
recording can still contain the remote audio while playback is silent.**
The hold applies to WirePlumber-managed streams. Apps that recreate a stream
with an explicit speaker target, access ALSA hardware directly or make
their own graph links control their own destination.

## Options and Hex

Merge the desired keys into the local `system/host.json`. Existing host
files inherit missing keys from [the flake](../flake.nix).

| Key | Default | Effect |
| --- | --- | --- |
| `audioAop` | `true` | Use Aurora's PipeWire, UCM and protected speaker stack. Disabling it excludes the internal speaker card and the automatic policy. |
| `audioAopAutoProtect` | `true` | Start the protection and migration units automatically. Manual mode retains the safety gates. |
| `audioRouting` | `true` | Install the automatic microphone and private output policy with AOP. |
| `hex` | `true` | Enable system-wide [Hex 3.9.1](https://github.com/anomalyco/hex/releases/tag/v3.9.1) offline voice dictation & meeting capture with pre-baked Parakeet TDT v3 (`Q8_0`) and Silero VAD (`v6.2`) GGUF weights. |

The routing and privacy features work independently of Hex. `hex` is enabled
by default (`"hex": false` in `host.json` disables it) and pre-bakes
Parakeet TDT v3 + Silero VAD into `/nix/store` so dictation works offline on
first boot without Home Manager. A **new** profile starts with
Parakeet v3, automatic language selection, Shift paste, system-default input,
release while idle, Bluetooth mics allowed, meetings enabled with Hex's
**Ask** policy, automatic stopping off, and
[Choose meeting audio](https://anoma.ly/hex/labs/) enabled.
**Ctrl+Shift+Space** toggles dictation and **Alt+Shift+V** pastes
the last dictation.

Activation leaves an existing settings file alone. To opt an existing
profile into the five audio settings, run `os-audio hex`. This leaves the
model, meeting permission policy and saved meeting audio choice alone.
Review any existing recording rules in Hex before enabling meetings.

For independent remote audio, start playback in the call app and run
`os-audio status`. Copy its entry under **Playing apps** into
`os-audio hex APP`, quoting names with spaces. This also applies the five
audio settings. Hex can follow the application's playback streams even
when an output disappears. It can only record streams the app still
produces. A browser can mix several tabs under one identifier.
`os-audio hex all` explicitly selects all output monitors, including
unrelated sounds. This is also Hex's initial choice until you pick an app.
None of these commands starts a recording.

Hex decides when a meeting starts and stops. Its Linux
[call detector](https://github.com/anomalyco/hex/blob/v3.9.1/src/meeting/detection/detector.rs#L431-L485)
can recognize an app from microphone activity alone. Even with the global
**Always record** setting, an unidentified browser page can still prompt.
Check the recording indicator when joining and leaving. If you mute inside
the call app, Hex can still hear its own mic input. Use the system input
mute when both should be silent and check for app-specific mic overrides.

**Keep one microphone in use.** The automatic route only opens one input.
If a call app pins a different device while Hex follows the default, both
can be open. Choosing an app in Hex selects its playback only. Check
`os-audio status` for multiple active microphone paths. Set both clients
to the system default and choose the mic once on the desktop.

## Inspecting a problem

```sh
os-audio --watch
os-audio --json
os-audio --watch --meeting latest
os-audio --meeting latest
os-audio --json --meeting /path/to/meeting-directory
```

- Graph watch prints changes once a second, including actual mic and Hex
  system-track links, mute, errors, Bluetooth profile and codec where
  available. A linked public Bluetooth mic can still be waiting for a
  transport. A saved default can also refer to an absent device.
- If profile switching was disabled in saved settings, check
  `wpctl settings bluetooth.autoswitch-to-headset-profile`. Use
  `wpctl settings bluetooth.autoswitch-to-headset-profile true` to enable
  it for the current session. An explicit input chosen in an app can
  bypass automatic routing. Check the application's settings too.
- With `--meeting` the tool reads the local Hex manifest, `microphone.wav`
  and `system.wav`. It reports each track independently, including first
  arrival, dropped packets, reported gaps, invalid samples, and the longest
  exact-zero interval and its offset. A positive first-packet offset means
  the microphone started later than system audio. This can happen with
  zero reported gaps. An intentional mute or pause can also produce zeros.
  Silence never triggers a device change.
- While recording, the scanner examines the last three seconds and reports
  a stalled track if its frame count stops increasing for three seconds.
  Watch follows one meeting through capture. Without `--watch`, `latest`
  picks the newest finished or interrupted meeting and scans the full
  tracks in bounded chunks. If Hex has deleted audio, the remaining
  manifest fields can still be useful.
- Diagnostics do not open a mic, read transcripts, send data or change
  settings. Graph output can contain app names and Bluetooth identifiers.
  Redact those before posting logs.

## Protected speakers

Use the protected playback sink and the processed mic. Keep the raw amplifier
and sense PCMs out of desktop selection. On M4 split-jack models the jack and
microphone array are separate cards (hide the speaker-only card while keeping
its UCM mux); on M1–M3 unified-card models the jack shares the primary card
so only raw speaker/sense PCMs are hidden. The patch does not change any
speaker gains, kernel limits, lease requirements or self-checks.

First boot stages firmware under `/var/lib/os/firmware`. Aurora owns
provisioning, hardware checks, the interface switch and rollback. A manifest
alone cannot mark an upgrade successful. Only the old two-field first-boot
marker is ignored. Verified upgrade records stay in place.

For an optional installer collection, use a trusted macOS session **on
the destination Mac** with Python 3 and `cryptography` available to
`python3 -I`. Keep staging outside the repository and the Nix store.

```sh
./system/audio/collect-macos-speaker-tuning.sh --out "$STAGING/firmware"
```

This fetches the pinned collector, verifies its archive hash, and reads the
pinned Apple restore image by ranges. The script refuses to overwrite
`apple/audio-tuning`. Include it in the installer firmware tree, for example
under `os-firstboot/firmware/apple/audio-tuning` on the ESP, keeping the
complete directory together. The developer overrides `--speakerguardd DIR`
and `--ipsw URL` require trusted sources.

The boot upgrade can use this collection offline after checking the file
records, release, board, unit, acoustic ID, speaker selection and calibration.
The installer and media must be trusted. Bundle hashes detect corruption
but cannot authenticate an untrusted installer. Missing or unsuitable
collections fall back to Aurora's pinned restore-image path. Short presets
that need additional parameters require that path as well. A network outage
can defer the upgrade. See `systemctl status aurora-speaker-upgrade` and
`systemctl status speakerguardd-v2`. Never use raw speaker playback to
work around a failed gate.

## Reverting

Choose a physical input and a normal output before disabling `audioRouting`.
The next configuration without that policy uses ordinary WirePlumber
routing, including its normal output fallback behavior. Leave `audioAop`
and `audioAopAutoProtect` enabled to retain speaker protection. Disabling
`hex` removes the managed app and shortcuts while preserving local settings,
models and recordings.

See [the audit and verification notes](AUDIT.md) for implementation details,
isolated tests and the hardware checklist.
