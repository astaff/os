# Apple Silicon MacBook audio audit and verification

[User guide](README.md) · [PipeWire configuration](routing/pipewire.conf) ·
[WirePlumber policy](routing/os-audio.lua) · [Hex audio settings](tools/hex-settings.json)

## Findings and design

| Layer | Failure to guard against | Implementation |
| --- | --- | --- |
| Kernel | A generic config fragment or `olddefconfig` drops a required driver. Blacklisting a built-in card has no effect. | Keep required Apple audio drivers loaded across M1–M4. Verify positive options after configuration and when packaging the image. Match M4 split-jack speaker cards separately from M1–M3 unified cards while disabling raw speaker/sense PCMs across all boards. |
| Speaker safety | A file on the installer was enough to replace provisioning state and claim a successful upgrade before hardware checks. | First boot stages firmware only. The small [Aurora patch](../patches/aurora-speaker-upgrade-installer.patch) adds a validated boot acquisition path and ignores the legacy marker. Aurora still makes the migration decision. |
| Service ownership | A seat change or wake could start protection despite an explicit manual startup choice. | The supervisor, migration and seat watcher follow `audioAopAutoProtect`. In manual mode the sleep helper only runs for an active supervisor. Keep the upstream gated session and cleanup hooks. |
| Client compatibility | Native, Pulse and ALSA applications can disagree about the default mic. Some apps pin a physical node. | One user PipeWire graph, ALSA default PCM, Pulse compatibility and `pactl`. Keep client-visible `os.microphone` alive when the physical peer changes. Report bypasses. |
| Device selection | An empty jack, raw microphone, monitor, speaker sensor or stale saved device can win routing. Aurora also writes a new default on a jack plug. | Accept a paired Bluetooth mic in headset mode, a USB ALSA source, or a processed built-in mic. Keep jack detection and priorities. Suppress the plug's automatic preference write so it cannot release a private hold or override a working mic. |
| Bluetooth | The profile switch replaces output nodes. A public Bluetooth loopback can outlive a failed transport. Two independent profile managers can race. | WirePlumber alone requests duplex and restores stereo. Match address across profile suffixes. Remember an established transport until loss or error. During initial negotiation a missing transport is normal. |
| Mute and continuity | Hotplug can silently change the active mic. Device mute can disappear with it. | Hold the live peer until loss, error or explicit selection. Preserve virtual mute and carry a physical peer's observed mute to the stable source. Never unmute automatically. |
| Private playback | Ordinary fallback or a manager restart can send even a short burst to a speaker. | Override both default selection and actual stream linking. A null sink clocks playback. Consult WirePlumber's saved first choice before restoration. PipeWire remembers the held output across manager restarts and the per-stream headset for the lifetime of each stream. |
| Hex | A fixed mic or Bluetooth avoidance can diverge from the call. An output monitor can end with its sink. A recording can contain silent buffers. | Seed new profiles once. Let the user choose application capture. Diagnose both graph links and actual stored samples separately, without triggering recording. |

The policy targets the pinned WirePlumber 0.5 scripts. It uses their
[linking hooks](https://pipewire.pages.freedesktop.org/wireplumber/policies/linking.html),
route availability and Bluetooth loopback conventions. Recheck hook order,
node names, device classes and transport properties when updating WirePlumber
or Aurora. The session's **mic mode** starts at desk when PipeWire starts
and survives a WirePlumber restart.
Saved desktop input and output choices belong to WirePlumber. The CLI
resolves connected devices from a current graph snapshot and writes named
preferences. No stable hardware number or personal device address is built in.

The speaker collector uses the same revision as `nixos-aurora`. Keep the
shell pin synchronized on updates. The installer path only accepts complete
collections for the local unit and a pinned build. It leaves additional
short-preset derivation to Linux's restore image path. `--force`, manual
upgrade and explicit restore-image runs keep Aurora's original acquisition
behavior. Keep installer media trusted and private. Do not commit a per-unit
bundle or include one in a release image.

## Reproducible checks

Run from the repository root on aarch64 Linux. These commands do not
activate a system or need a real microphone, headset, display or call.

```sh
nix flake check --no-build --all-systems --no-write-lock-file "path:$PWD/system"
nix flake check --no-write-lock-file "path:$PWD/system"
nix build --no-link -L "path:$PWD/system#checks.aarch64-linux.audio"
```

- `audio` runs the command and WAV tests plus [a real private graph](tests/graph.py)
  with hardware monitors and the session bus disabled. It loads the audio
  module's combined PipeWire, Pulse and WirePlumber drop-ins and tests
  [merged rules](tests/check-rules.lua) for the speaker card, raw PCM
  devices and wired jack with WirePlumber's matcher. It exercises native,
  Pulse and ALSA capture, mute at the sample level, hotplug, two consecutive
  headset profile requests, transport loss, real per-app capture, desktop
  and app-specific playback holds, wired jack loss, and manager restarts. It traces link
  events to catch transient speaker routes that snapshots would miss.
- `audio-hex` uses the release CLI in a temporary profile. It verifies
  the initial Ask policy and automatic-stop default, preserves an edited
  file byte for byte and checks that changing capture sources preserves
  the user's recording decisions.
- `speaker-upgrade` runs the pinned upstream suite and tests the macOS
  staging and Linux acquisition paths with synthetic hardware, DSP and
  restore-image data. A damaged file, identity mismatch or malformed
  manifest must never qualify as a successful offline collection.

The optional end-to-end check downloads about 741 MB of public model files
on a cold cache. Run it in the normal Nix build sandbox.

```sh
nix build --no-link -L "path:$PWD/system#audio-hex-recording-test"
```

This starts the pinned Hex on Xvfb with Parakeet v3 and Silero. Four
synthesized phrases distinguish Bluetooth, USB, internal and remote audio.
The test dictates on USB, verifies idle release, and starts a headset
meeting. It checks the duplex request, removes the headset transport,
then USB, and restores the headset during internal capture. It checks the
same recording ID after each change, stops only that ID and verifies a
single manifest. It follows both WAV tracks live and transcribes each
separately. Only a success marker enters the test output. This test starts
the meeting explicitly. A stable ID cannot establish gapless audio or
correct automatic call detection.

To verify a complete system, use an absolute `path:` reference so Nix can see
the local gitignored `host.json`. Use separate staging directories for OEM,
Hex, manual protection, and AOP-off variants.

```sh
nix build --no-link --print-out-paths \
  "path:$PWD/system#nixosConfigurations.j616c.config.system.build.toplevel"
```

## Hardware acceptance after an authorized deployment

Use a consenting test call with different spoken phrases at each endpoint.
Keep a graph watch and a separate meeting watch open. Listen at a safe
level through the protected output only.

1. Confirm the speaker supervisor and its self-check pass for this unit.
   Check that the processed mic is present and raw amp or sense PCMs are
   absent from desktop choices. Check the jack separately.
2. Dictate twice with USB, then with the built-in array. Confirm the active
   link, first and last words, mute, and release while idle. Unplug USB
   during speech, reconnect it, then end the recording. Check the next
   recording returns to USB. Repeat with mute already on.
3. Select Bluetooth playback in desk mode. Confirm stereo during playback
   and desk recording. Select headset mode, make two calls, and inspect the
   actual duplex codec and transport each time. Verify stereo returns after
   all recorders release the mic.
4. During an app-captured meeting, disconnect the headset next to speakers,
   a display and a second headset. Check for any audible leak. Reconnect the
   original headset, then repeat with an explicit choice of another output.
   Include a wired output change and a call app that recreates its streams.
5. Compare `os-audio --meeting latest` with both spoken timelines. Record
   missing words, silence offsets, track skew, drops, profile negotiation
   and recovery time. A gap report of zero cannot establish lossless speech.
   A real radio, Apple calibration, amp lease and macOS collection require
   hardware verification beyond the isolated checks.
