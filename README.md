# `os` — Declarative NixOS for MacBook Pro 16" M4 Max (J616c)

A declarative, pure-flake NixOS system for the **MacBook Pro 16" (M4 Max, J616c / T6041)** built on `aurora-silicon/nixos-aurora`'s binary-cached hardware stack (`linux-aurora`, `mesa`, `aura`, `avd-fw`, `libva-v4l2-request-avd`, `speakerguardd-v2`) with bare-metal AGX3 `llama.cpp` (`ggml-agx`) plumbing ready for local models.

---

## Hardware & Software Stack

| Layer | Source | Notes |
| --- | --- | --- |
| **Kernel, Bootloader & Mesa** | `aurora-silicon/nixos-aurora` (`aurora.hardware.{substituter,kernel,graphics}`) | Binary-cached `linux-aurora` `7.4.0`, Stage 2 `aura`, `mesa` `27.0` (`asahi` / Honeykrisp / RustiCL / Lavapipe), `avd-fw`, `libva-v4l2-request-avd`, `sep` |
| **Local LLM engine** | `astaff/llama.cpp` (`system/llama-cpp-source.nix`) | Bare-metal AGX3 `ggml-agx` (`llama-server`, `llama-cli`, `llama-bench`) + `services.localLlm.instances.<name>` |
| **Desktop** | `niri` + `dux-shell` (`sysDash`) | Wayland compositor + Dux Shell bar/quick-settings, Ghostty, VS Code, Chrome (with M4 SME dispatch shim), Zoom Web App (`zoommtg://` / `zoomus://`), `xremap` macOS keybindings, `screen-record` |
| **[Audio & dictation](system/audio/README.md)** | `os-audio` + `speakerguardd-v2` + `hex` | Demand-driven desk/headset mic routing + private playback hold, six-speaker protection, BlueZ 5.87 A2DP + WirePlumber off-profile fixes, opt-in Hex voice dictation (`"hex": true` in `host.json`) |
| **Camera** | `apple-isp` + `pw-isp-dewarp` | Hardware ISP/ANE denoising + zero-copy AGX3 Vulkan factory lens dewarp & temporal IIR denoiser exposing `"MacBook Pro Camera"` |
| **M4 Max Tunings** | `system/j616c/daily.nix` | Native systemd hardware watchdog (`/dev/watchdog0`), `85%` unified-memory GPU cap, SMC `performance` profile, P-core (`0,5-9`) GPU mailbox IRQ affinity, 16K mTHP (`2 MiB` always / `32 MiB` madvise), 80% battery charge limit, SMC fan curve |

### Vendor Firmware Hygiene

Zero proprietary Apple blobs live in git or `/nix/store`. Runtime vendor firmware lives in `/var/lib/os/firmware` (`firmware_class.path=/var/lib/os/firmware`), populated automatically by `os-firstboot.service` from `<ESP>/os-firstboot/firmware/` on fresh installs:
- **Wi-Fi / Bluetooth:** `brcm/brcmfmac4388*`, `brcm/brcmbt4388*`
- **Built-in Trackpad (MTP):** `apple/tpmtfw-j616c.bin`
- **Built-in Camera (IMX958 / H16 ANE):** `apple/isp_2224_01XX.dat` and `apple/ispane-j616c.afpp` (per-unit LSC and 8-term radial distortion calibration are read directly from sensor NVM by `apple-isp` at probe)
- **Six-Speaker Protection:** `apple/audio-tuning/` (acquired/verified by `aurora-speaker-upgrade` + `speakerguardd-v2`)

---

## Building & Updating (Native ARM64 on M4 Max)

```bash
# 1. Verify flake evaluation (100% pure, zero IFD)
nix flake check --no-build "path:$HOME/os/system"

# 2. Build Stage 2 ESP payload (Aura Stage 2 + DTB + Image.gz + NixOS systemd initrd)
nix build "path:$HOME/os/system#boot-bin" -o ./build/boot.bin-link
install -m644 ./build/boot.bin-link ./build/boot.bin && rm ./build/boot.bin-link

# 3. Apply NixOS + Home Manager configuration
sudo nixos-rebuild switch --flake "path:$HOME/os/system#j616c"
```

*(Note: `path:` is used locally so gitignored `system/host.json` is included in the flake copy without ever committing personal username/hostname settings to git; template is `system/host.example.json`. Personal git identity lives in `~/.config/git/local.config`.)*
