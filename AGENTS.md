# Apple Silicon MacBook (M1–M4) NixOS Orientation

- **System flake:** `~/os/system` (symlinked at `/etc/nixos`), per-host settings in gitignored `~/os/system/host.json`.
- **Rebuild system:** `sudo nixos-rebuild switch --flake "path:$HOME/os/system#macbook"` (`#j616c` remains a supported alias).
  - Use `path:` so gitignored `system/host.json` is included in the flake copy.
- **Stage 2 ESP bootloader (`boot.bin`):** `nix build "path:$HOME/os/system#boot-bin"` (or `#oem-boot-bin` for all 34 M1–M4 MacBook DTBs).
  - Bundles cached `aurora-silicon` Stage 2 `aura`, `chosen.bootargs`, Apple Silicon MacBook DTBs, `linux-aurora` `Image.gz`, and the NixOS systemd stage-1 `aura_initramfs`.
- **OEM rootfs & release image scripts:** `~/os/system/build-image.sh` / `~/os/system/build-all.sh` (supports `--with-qwen4` / `--qwen4-dir <dir>`, `--stage1 <m1n1.macho>`, and `--out <bundle-dir>`).
- **Dev shell (kernel/Mesa/Rust/C toolchains):** `nix develop "path:$HOME/os/system"`
- **Upstream reference checkouts:** `~/os/src/{linux,mesa,aura,llama.cpp}`
- **Hardware stack (`nixos-aurora` binary cache):** `linux-aurora`, `aura`, `mesa` (`asahi` + `hk` Honeykrisp + `rusticl` + `lavapipe`), `avd-fw`, `libva-v4l2-request-avd`, `sep`, `pipewire`, `speakerguardd-v2`.
- **Local LLM plumbing (`llama-cpp-agx` — bare-metal AGX3 + Honeykrisp Vulkan + ARMv8.5-A CPU fallback):**
  - `llama-server` (with embedded Llama Chat Web UI) / `llama-cli` / `llama-bench` (`llama-cpp-agx`: bare-metal AGX3 + Blood `0.0.26` on M4, automatic Mesa Honeykrisp Vulkan UMA + cooperative matrix on M1–M3, and ARMv8.5-A `+fp16+dotprod` CPU fallback), native Quickshell `os-qwen` (`Local AI` GPU loader, control panel, & consent downloader for `Qwen4-35B-A3B` at `128K` default context), and pre-wired `pi` (`127.0.0.1:8080/v1`) are installed system-wide.
  - Declare additional local model services under `services.localLlm.instances.<name>` in `system/llm/default.nix`.
- **Touch ID & lock screen:** Enabled by default (`sepTouchId = true`, `touchIdSudo = true`): password after boot (`tuigreet`), native Quickshell `os-touch-id` (`Set up Touch ID`) guided enrollment & finger manager, Dux Shell built-in `WlSessionLock` (`os-lock`) with parallel Touch ID + password, and 15-minute TTY `sudo` cleared on lock/sleep.
- **Audio & dictation:** PipeWire + WirePlumber (`os-audio` routing, `speakerguardd v2` speaker protection, system-wide `Hex` voice dictation enabled by default with pre-baked Parakeet TDT v3 + Silero VAD GGUFs).
- **Camera:** Upstream `apple-isp` hardware denoising + runtime-gated zero-copy Vulkan factory lens dewarp & temporal denoiser (`pw-isp-dewarp` on M4 Center Stage; raw V4L2 camera preserved on M1–M3).
- **Desktop:** `niri` + Dux Shell (`programs.dux-shell`, `~/.config/niri/config.kdl`, `~/.config/dms/`), external SSD automounting (`udisks2` + `gvfs` + `udiskie`), Ghostty (`~/.config/ghostty/config`), Chrome (with M4 SME dispatch shim, inert no-op on M1–M3), Zoom Web App (`zoom`).
