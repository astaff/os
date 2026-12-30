# M4 Max NixOS Orientation

- **System flake:** `~/os/system` (symlinked at `/etc/nixos`), per-host settings in gitignored `~/os/system/host.json`.
- **Rebuild system:** `sudo nixos-rebuild switch --flake 'path:/home/astaff/os/system#j616c'`
  - Use `path:` so gitignored `system/host.json` is included in the flake copy.
- **Stage 2 ESP bootloader (`boot.bin`):** `nix build 'path:/home/astaff/os/system#boot-bin'`
  - Bundles cached `aurora-silicon` Stage 2 `aura`, `chosen.bootargs`, `t6041-j616c.dtb`, `linux-aurora` `Image.gz`, and the NixOS systemd stage-1 `aura_initramfs`.
- **OEM rootfs & release image scripts:** `~/os/system/build-image.sh` / `~/os/system/build-all.sh`
- **Dev shell (kernel/Mesa/Rust/C toolchains):** `nix develop 'path:/home/astaff/os/system'`
- **Upstream reference checkouts:** `~/os/src/{linux,mesa,aura,llama.cpp}`
- **Hardware stack (`nixos-aurora` binary cache):** `linux-aurora`, `aura`, `mesa` (`asahi` + `hk` + `rusticl` + `lavapipe`), `avd-fw`, `libva-v4l2-request-avd`, `sep`, `pipewire`, `speakerguardd-v2`.
- **Local LLM plumbing (`ggml-agx`):**
  - `llama-server` / `llama-cli` / `llama-bench` (`llama-cpp-agx`) are installed system-wide.
  - Declare one or more local model services under `services.localLlm.instances.<name>` in `system/llm/default.nix`.
- **Audio & dictation:** PipeWire + WirePlumber (`os-audio` routing, six-speaker `speakerguardd v2`, opt-in Hex via `"hex": true` in `host.json`).
- **Camera:** Upstream `apple-isp` hardware denoising + zero-copy Vulkan factory lens dewarp & temporal denoiser (`pw-isp-dewarp`).
- **Desktop:** `niri` + Dux Shell (`programs.dux-shell`, `~/.config/niri/config.kdl`, `~/.config/DankMaterialShell/`), Ghostty (`~/.config/ghostty/config`), Chrome (with M4 SME dispatch shim), Zoom Web App (`zoom`).
