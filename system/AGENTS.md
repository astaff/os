# M4 Max NixOS Orientation

- **System flake:** `~/os/system` (symlinked at `/etc/nixos`), host settings in `~/os/system/host.json`.
- **Rebuild system:** `sudo nixos-rebuild switch --flake 'path:/home/astaff/os/system#j616c'`
  - Trap: a bare `~/os/system` ref resolves to the *git tree*, and nix's copy of a dirty
    git tree excludes gitignored files — `system/host.json` and
    `system/j616c/kernel-prebuilt/`. That gives an empty hostname (`unnamed`) plus the
    `linux-j616c-unbuilt` placeholder kernel, which fails the build by design. The `path:`
    prefix forces a plain directory copy that includes those files, and evaluates the
    working tree as-is (no commit needed, though committing keeps the repo clean).
- **Dev shell (kernel/Mesa/Rust/C toolchains):** `nix develop 'path:/home/astaff/os/system'`
- **Upstream sources:** `~/os/src/{linux,mesa,aura,llama.cpp}`
- **Kernel & boot image scripts:**
  - `~/os/system/build-kernel.sh --linux-src ~/os/src/linux`
  - `~/os/system/build-boot-bin.py`
  - `~/os/system/build-image.sh` / `~/os/system/build-all.sh`
- **Local LLM (`Inkling-2-Mini` via `ggml-agx`):**
  - OpenAI-compatible API at `http://127.0.0.1:8080/v1` (model `inkling-2-mini`, 128K context/slot, `-np 2`).
  - User service: `systemctl --user status qwen-server` (weights in `/var/lib/models/inkling`).
  - `pi` coding agent is pre-configured to use `inkling-2-mini` in `~/.pi/agent/{models,settings}.json`.
- **Desktop:** `niri` + DankMaterialShell (`~/.config/niri/config.kdl`, `~/.config/DankMaterialShell/`), Ghostty (`~/.config/ghostty/config`).
