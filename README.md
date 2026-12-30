# `os` — Declarative NixOS for MacBook Pro 16" M4 Max (J616c)

A declarative, pure-flake NixOS system for the **MacBook Pro 16" (M4 Max, J616c / T6041)** built on upstream `aurora-silicon` (`linux`, `mesa`, `aura`, `nixos-aurora`) with bare-metal AGX3 `llama.cpp` (`ggml-agx`) plumbing ready for local models.

---

## Hardware & Software Stack

All 4 upstream components are pinned by exact commit SHA and NAR hash via pure `fetchFromGitHub`:

| Component | Source | Pin File |
| --- | --- | --- |
| **Linux kernel** | `aurora-silicon/linux` (`main`, `7.4.0`, Rust `DRM_ASAHI_G16` + `APPLE_CLPC` + `DRM_APPLE`) | `system/j616c/kernel/kernel.json` |
| **Mesa** | `aurora-silicon/mesa` (`aurora-wip`, AGX3 Gallium/Honeykrisp/Rusticl) | `system/mesa-aurora/source.nix` |
| **Bootloader** | `aurora-silicon/aura` (`main`, 27.2.1 `26B131` DCP handoff) | `system/aura-source.nix` |
| **Local LLM engine** | `astaff/llama.cpp` (`agx/qwen4-m4-max`, bare-metal AGX3 `ggml-agx`) | `system/llama-cpp-source.nix` |

- **Desktop:** `niri` (Wayland) + `DankMaterialShell` (`sysDash`) + `ghostty` + `vscode` + `google-chrome` + `zoom` Web App (`zoommtg://` / `zoomus://`) + `xremap` macOS keybindings + interactive `screen-record`.
- **[Audio & dictation](system/audio/README.md):** PipeWire + WirePlumber (`os-audio` demand-driven desk/headset mic routing + private playback hold on headset/jack loss), Aurora six-speaker `speakerguardd v2` protection, BlueZ 5.87 A2DP + WirePlumber off-profile fixes, and opt-in Hex voice dictation (`"hex": true` in `host.json`).
- **Camera:** Upstream `apple-isp` hardware denoising (Band0 TNR + MBNR + RNF + ISP↔ANE MLVNR) + zero-copy Vulkan factory lens dewarp (`pw-isp-dewarp`) exposing `"MacBook Pro Camera"`; external USB webcams pass through natively.
- **M4 Max AGX3 Tunings** (`system/j616c/daily.nix`): `85%` GPU memory ceiling (`~54.4 GiB` on 64 GiB M4 Max), SMC `performance` platform profile, P-core (`0,5-9`) affinity for `28a600000.mailbox-recv`, 80% battery longevity charge limit, and SMC thermal fan curve.
- **Local LLM Plumbing** (`system/llm/default.nix`): `llama-cpp-agx` is installed system-wide; declare one or multiple models under `services.localLlm.instances.<name>` whenever you want local `:8080+` serving.
- **Apple firmware stays outside git:** Wi-Fi/BT/ISP/audio firmware lives in `/var/lib/os/firmware` (`firmware_class.path=/var/lib/os/firmware`).

---

## Building from Source (Native ARM64 on M4 Max)

```bash
# 1. Verify flake evaluation (100% pure, zero IFD)
nix flake check --no-build "git+file://$PWD?dir=system"

# 2. Rebuild stripped kernel into system/j616c/kernel-prebuilt/
./system/build-kernel.sh --linux-src ./src/linux

# 3. Assemble Stage 2 boot.bin
python3 ./system/build-boot-bin.py \
  --aura ./build/aura_stage2.bin \
  --dtb ./system/j616c/kernel-prebuilt/t6041-j616c.dtb \
  --image-gz ./system/j616c/kernel-prebuilt/Image.gz \
  --bootargs-json ./system/j616c/kernel-bootargs.json \
  --out ./build/boot.bin

# 4. Apply NixOS / Home Manager changes locally
sudo nixos-rebuild switch --flake "path:$HOME/os/system#j616c"
```

Per-machine settings live in `~/os/system/host.json` (gitignored; template is `system/host.example.json`). Personal git identity stays outside this repo in `~/.config/git/local.config` (included automatically by Home Manager).
