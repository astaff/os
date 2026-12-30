# Aurora AVD Media & Chrome SME Compatibility

- **AVD Firmware & VA-API Bridge:** Sourced directly from `aurora-silicon/nixos-aurora` (`avd-fw` and `libva-v4l2-request-avd`), enabling hardware H.264, HEVC, VP9, and AV1 decode via `LIBVA_DRIVER_NAME=v4l2_request` in Chrome and `mpv` (`vaapi-copy`).
- **Chrome SME Dispatch Shim (`google-chrome-sme.nix` / `chrome-sme-auxv.c`):** Upstream aarch64 Chrome builds select a `libyuv` SME routine whose prologue executes SVE instructions on Apple M4 (`SME` without `SVE`). `libchrome-sme-auxv.so` clears `AT_HWCAP2` SME bits strictly for the wrapped Chrome ELF (checked against `/proc/self/exe`), never globally. See `chrome-sme-compat.md` for details.
