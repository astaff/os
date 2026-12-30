# M4 Max NixOS Orientation

- **System flake:** `~/os/system` (symlinked at `/etc/nixos`), host settings in `~/os/system/host.json`.
- **Rebuild system:** `sudo nixos-rebuild switch --flake 'path:/home/astaff/os/system#j616c'`
  - Use `path:` locally so gitignored `system/host.json` and `system/j616c/kernel-prebuilt/` are included in the flake copy.
- **Dev shell (kernel/Mesa/Rust/C toolchains):** `nix develop 'path:/home/astaff/os/system'`
- **Upstream sources:** `~/os/src/{linux,mesa,aura,llama.cpp}`
- **Kernel & boot image scripts:**
  - `~/os/system/build-kernel.sh --linux-src ~/os/src/linux`
  - `~/os/system/build-boot-bin.py`
  - `~/os/system/build-image.sh` / `~/os/system/build-all.sh`
- **Local LLM plumbing (`ggml-agx`):**
  - `llama-server` / `llama-cli` / `llama-bench` (`llama-cpp-agx`) are installed system-wide.
  - Declare one or more local model services under `services.localLlm.instances.<name>` in `system/llm/default.nix`.
- **Audio & dictation:** PipeWire + WirePlumber (`os-audio` routing, six-speaker `speakerguardd v2`, opt-in Hex via `"hex": true` in `host.json`).
- **Camera:** Upstream `apple-isp` hardware denoising + zero-copy Vulkan factory lens dewarp (`pw-isp-dewarp`).
- **Desktop:** `niri` + DankMaterialShell (`~/.config/niri/config.kdl`, `~/.config/DankMaterialShell/`), Ghostty (`~/.config/ghostty/config`), Zoom Web App (`zoom`).
