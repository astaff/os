# Chrome on the M4's SME-only CPU

The Aurora Home Manager package keeps the Nixpkgs Chrome launcher, desktop IDs,
actions and Wayland/ANGLE/video flags, and adds a process-local auxv shim.
It leaves the kernel's SME capabilities and other applications unchanged.

The shim clears only HWCAP2_SME when HWCAP_SVE is absent and /proc/self/exe
matches the configured Chrome ELF exactly. Every other getauxval query, bit
and errno delegates unchanged to glibc's __getauxval implementation. Helper programs with a different executable image and unrelated executables
fail the identity check; Chrome subprocesses using the same ELF retain the fix. Identity is cached
before the browser sandbox. No global LD_PRELOAD variable is configured.

The expected ELF path comes from the flag-overridden Chrome package and is
canonicalized with readlink -f during the shim build. It is recorded at
`share/chrome-sme-auxv/expected-executable` in the shim output. This handles a
different package output or an ELF symlink; no Chrome version/store path is
hardcoded in the source. The wrapper prepends the shim for its own process and
preserves any existing preload list. All three launcher resource files retain
their original contents except the command prefix pointing to the new wrapper.

The underlying issue is in the shipped Chrome 154.0.8037.57 binary: the renderer
faulted at module offset 0xbaa1094, a non-streaming CNTD before SMSTART at 0xbaa10b8.
The function body and neighboring conversion routine strongly match libyuv's
[CopyRow_SME](https://chromium.googlesource.com/libyuv/libyuv/+/refs/heads/main/source/row_sme.cc).
The symbol name is inferred because Chrome is stripped. Upstream
[libyuv CPU detection](https://chromium.googlesource.com/libyuv/libyuv/+/refs/heads/main/source/cpu_id.cc)
accepts SME without SVE; the generated function prologue still executes SVE
before switching modes. Clearing the SME dispatch flag avoids that path within
this Chrome process. The kernel's SME report is not changed.

Native qualification on 2026-10-27, Chrome10 with the temporary scoped shim:

- Real YouTube "Me at the zoo" reached its 19.021-second end: 284 frames,
  8 startup drops, 0 corrupt; VaapiVideoDecoder selected AV1 and actual AVD jobs ran.
- Big Buck Bunny at 854x480 continued through 22.85 seconds / 690 frames with 0 corrupt.
- Kernel checks were clean. The separately saved screenshot focused another
  test browser and is not evidence for this target's displayed pixels.

Private source records are `chrome-youtube-sme-01.json`,
`chrome-youtube-sme-hd-01.json`, `chrome-10-full.log` and the kernel collection in
the 2026-10-27 audio/video investigation. No raw crash dump was copied or used.
The work used only minimal fault metadata and the public Chrome ELF.

The initial temporary shim passed five host interposition tests and an ARM64
cross build before native qualification. The integrated wrapper additionally
passed canonical-ELF identity, desktop-resource, alias, argument and flag checks.
Its new package/gate still requires the normal post-deployment Chrome smoke test.
This remains a browser compatibility workaround; remove it when a qualified
Chrome/libyuv/compiler update no longer executes SVE before streaming mode on
an SME-only CPU. The shim's source is MIT-licensed (LICENSE-chrome-sme-auxv).
