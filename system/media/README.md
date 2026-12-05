# Aurora AVD media integration

This module installs open AVD v5 tier-1 firmware and a VA-API to V4L2
stateless bridge for Aurora on the M4 Max J616c/T6041. The Aurora module
enables H.264, VP9, AV1 and HEVC. The standalone bridge derivation retains
`hevcSupport = false` by default; Aurora opts in explicitly after native
qualification. Kernel HEVC promotion is restricted to the qualified T6041
configuration described below.

## Pinned sources and local fixes

* Firmware: AsahiLinux/avd-fw at
  `220b1e70c9d7dcccbf66d5194e372300aa3c5a32` (MIT).
  `build-firmware.py` uses unwrapped Clang, LLD, and an explicit vectors-first
  linker script. The resulting 73728-byte `apple/avd-fw-v5-t1.bin` has SHA256
  `047ef7b2071ff2cc56e6e77b98a639b2089ff8d51346aec651e20ea68a0d1332`.
* Bridge: omacom/libva-v4l2_request at
  `4f60c51f7841dd74bb61c94a4ad31e630bbdab01` (GPL-3.0-or-later).
  This fork already includes Chrome's early DMA-buf export handling.
* `av1-unbound-drain.patch` flushes the completed, deferred final AV1 target
  even when no capture buffer has been bound yet. Surface-table iteration
  takes the driver mutex; it releases that mutex before codec I/O.
* `av1-chrome-buffer-order.patch` accepts both slice-data-before-parameters
  and parameters-before-data. It validates spans before forming tile controls.
* `av1-uniform-tile-layout.patch` derives uniform tile sizes from frame
  geometry instead of reading fields that VA-API says to ignore. It also
  derives an omitted final nonuniform tile and rejects impossible layouts.
  Each patch includes its ioctl-mocked regression tests.

## Qualification on 2026-10-27

Configured x86_64 host suites passed 230 tests with HEVC disabled and 244
with HEVC enabled, including actual TSan schedules. The native AArch64
race-free TSan startup probe reports an unsupported 47-bit address layout.
`tsan-aarch64-vma47.patch` classifies only that exact two-line startup failure
as SKIP (77). Native TSan execution remains unavailable; this is not a native
sanitizer pass. Every other configured native check remains required.
The complete stack was also exercised on the native M4 Max, with request
and completion evidence from Apple AVD rather than codec advertisement:

* H.264 and VP9: 30 frames each at 640x384, all decoded NV12 bytes identical
  to the software reference; Chrome selected `VaapiVideoDecoder`.
* AV1 Main 8-bit without film grain: 30 frames at 640x384, all decoded NV12
  bytes identical to the software reference. The same AV1 clip reached its
  end in Chrome with `VaapiVideoDecoder` and platform decoding enabled.
* Actual YouTube AV1: the 320x240 test reached its 19.021-second end with
  284 total frames, 8 display drops and zero reported corrupted frames.
  A second 854x480 stream advanced to 22.85 seconds with 690 total frames,
  16 display drops and zero reported corrupted frames. These are bounded
  playback observations, not long-run performance or pixel comparisons.
* HEVC Main 8-bit: separate first-frame and 30-frame I/P/B clips at both
  640x384 and 1920x1080 decoded with every NV12 byte equal to the software
  reference. The HD 30-frame comparison covered 93312000 decoded bytes.
* HEVC Main10 4:2:0: separate first-frame and 30-frame I/P/B clips at
  640x384 decoded with every P010 byte equal to the software reference.
  The 30-frame comparison covered 22118400 bytes, exercised lower 10-bit
  sample precision, and verified the six P010 padding bits were zero.
* Both broader HEVC 30-frame clips had 30 OUTPUT submissions, 30 CAPTURE
  submissions and 30 CAPTURE completions. Whole-boot guards were clean;
  no AVD/DART faults, timeouts, wedges or foreign holders were observed.
  H.264, VP9 and AV1 regression clips also passed 30 exact frames each on
  that boot with the HEVC-enabled module.

Chrome playback additionally requires the separately packaged, exact-version
Chrome SME workaround: this Chrome build selects a libyuv SME routine whose
prologue uses SVE while Linux exposes SME without SVE. The workaround scopes
its auxiliary-vector change to that Chrome executable. This media module
must not set a global `LD_PRELOAD`.

Evidence is retained in the workspace under `audio-video-20261027/`, including
`decode-evidence-02/av1-combined-01/`, `chrome-av1-tiles-01.json`,
`chrome-youtube-sme-01.json`, `chrome-youtube-sme-hd-01.json`,
`hevc-main8-1080-ipb-01-launch.log`, and `hevc-main10-ipb-01-launch.log`.

## T6041 HEVC kernel scope and completion evidence

The production kernel patch adds HEVC only to a per-device clone of the
variant after firmware load. Eligibility requires the exact DT compatible
`apple,t6041-avd`, the original T6040 variant, revision 4, 15 FIFO slots,
four HEVC VP slots, the v5 HEVC header quirk, the v5-tier1 firmware name,
and 73728 firmware bytes. The shared T6040 variant stays unchanged, as do
other SoCs. The firmware CODECS intersection remains intact. This promotes
capability advertisement for the same decoder/header path that passed the
native tests; it adds no experimental module parameter or header logging.

Qualification covers HEVC Main8 through 1920x1080 and Main10 at 640x384 in
these bounded clips. HDR, 4K, other chroma formats, resolution changes,
protected content and long-running HEVC playback have not been qualified.

The bridge dequeues encoded OUTPUT buffers lazily when reserving a later
ring slot. Synchronizing decoded surfaces drains CAPTURE; DestroyContext
then STREAMOFFs OUTPUT without a final OUTPUT-DQ sweep. Therefore OUTPUT
DQ count is informational and bounded by submissions, rather than required
to equal frame count. Both HEVC 30-frame gates had 26 OUTPUT DQ events and
30 completed CAPTURE frames. The acceptance gate requires exact OUTPUT
and CAPTURE submissions, every CAPTURE completion, AVD attribution, full
expected byte length and all pixels equal. Missing CAPTURE submission or
completion still fails; an encoded buffer reclaimed at teardown cannot
replace a decoded-frame completion.

Use whole-boot hardware guards for these tests. An observed NTP clock step
made wall-clock `--journal-since` cutoffs unreliable; omitting that cutoff
retains the complete boot's AVD/DART fault evidence. A failed guard stops
progression and must not be converted into a codec pass.

## Remaining AV1 limitations

Native qualification covers Main 8-bit non-film-grain streams. The Aurora
AV1 driver reads the film-grain control but does not implement film-grain
synthesis. Playback of a grain-bearing stream can therefore differ from the
reference even when decode completes; such streams are not qualified.
10-bit profiles, protected content, arbitrary resolution changes, concurrent
clients and long-running playback have not passed this qualification.
Enabling AV1 here does not claim those capabilities are working.
