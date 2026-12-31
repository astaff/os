# M4 Max NixOS Orientation

- **System flake:** `~/os/system` (symlinked at `/etc/nixos`), per-host settings in gitignored `~/os/system/host.json`.
- **Rebuild system:** `sudo nixos-rebuild switch --flake "path:$HOME/os/system#j616c"`
  - Use `path:` so gitignored `system/host.json` is included in the flake copy.
- **Stage 2 ESP bootloader (`boot.bin`):** `nix build "path:$HOME/os/system#boot-bin"`
  - Bundles cached `aurora-silicon` Stage 2 `aura`, `chosen.bootargs`, `t6041-j616c.dtb`, `linux-aurora` `Image.gz`, and the NixOS systemd stage-1 `aura_initramfs`.
- **OEM rootfs & release image scripts:** `~/os/system/build-image.sh` / `~/os/system/build-all.sh` (supports `--with-qwen4` / `--qwen4-dir <dir>`, `--stage1 <m1n1.macho>`, and `--out <bundle-dir>`).
- **Dev shell (kernel/Mesa/Rust/C toolchains):** `nix develop "path:$HOME/os/system"`
- **Upstream reference checkouts:** `~/os/src/{linux,mesa,aura,llama.cpp}`
- **Hardware stack (`nixos-aurora` binary cache):** `linux-aurora`, `aura`, `mesa` (`asahi` + `hk` + `rusticl` + `lavapipe`), `avd-fw`, `libva-v4l2-request-avd`, `sep`, `pipewire`, `speakerguardd-v2`.
- **Local LLM plumbing (`ggml-agx` + `agx-blood`):**
  - `llama-server` (with embedded Llama Chat Web UI) / `llama-cli` / `llama-bench` (`llama-cpp-agx`, built with Blood `0.0.26` linear buffer/timeline runtime & mixed `Q4_K`/`Q5_K`/`Q6_K` AGX3 GPU kernels; see `experiments/agx-blood/RESULTS.md`), native Quickshell `os-qwen` (`Local AI` GPU loader, control panel, & consent downloader for `Qwen4-35B-A3B` at `128K` default context), and pre-wired `pi` (`127.0.0.1:8080/v1`) are installed system-wide.
  - Declare additional local model services under `services.localLlm.instances.<name>` in `system/llm/default.nix`.
- **Touch ID & lock screen:** Enabled by default (`sepTouchId = true`, `touchIdSudo = true`): password after boot (`tuigreet`), native Quickshell `os-touch-id` (`Set up Touch ID`) guided enrollment & finger manager, Dux Shell built-in `WlSessionLock` (`os-lock`) with parallel Touch ID + password, and 15-minute TTY `sudo` cleared on lock/sleep.
- **Audio & dictation:** PipeWire + WirePlumber (`os-audio` routing, six-speaker `speakerguardd v2`, system-wide `Hex` voice dictation enabled by default with pre-baked Parakeet TDT v3 + Silero VAD GGUFs).
- **Camera:** Upstream `apple-isp` hardware denoising + zero-copy Vulkan factory lens dewarp & temporal denoiser (`pw-isp-dewarp`).
- **Desktop:** `niri` + Dux Shell (`programs.dux-shell`, `~/.config/niri/config.kdl`, `~/.config/dms/`), external SSD automounting (`udisks2` + `gvfs` + `udiskie`), Ghostty (`~/.config/ghostty/config`), Chrome (with M4 SME dispatch shim), Zoom Web App (`zoom`).
