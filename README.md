# `os` — Declarative NixOS for Apple Silicon MacBooks (M1–M4)

A declarative, pure-flake NixOS distribution and universal macOS installer (requiring **macOS 27.2+** on the host Mac) for **M1–M4 Apple Silicon MacBook Air and MacBook Pro laptops** (all 29 boards / 34 DTBs), built on `aurora-silicon/nixos-aurora`'s binary-cached hardware stack (`linux-aurora`, `mesa`, `aura`, `avd-fw`, `libva-v4l2-request-avd`, `speakerguardd-v2`) with cross-generation local AI (`llama-cpp-agx`: bare-metal AGX3 + Blood on M4, automatic Mesa Honeykrisp Vulkan UMA + cooperative matrix on M1–M3, and ARMv8.5-A NEON `FP16`/`DotProd` CPU fallback).

---

## Hardware & Software Stack

| Layer | Source | Notes |
| --- | --- | --- |
| **Kernel, Bootloader & Mesa** | `aurora-silicon/nixos-aurora` (`aurora.hardware.{substituter,kernel,graphics}`) | Binary-cached `linux-aurora` `7.4.0`, Stage 1 + Stage 2 `aura` (34 MacBook DTBs), `mesa` `27.0` (`asahi` / Honeykrisp / RustiCL / Lavapipe), `avd-fw`, `libva-v4l2-request-avd`, `sep` |
| **Touch ID & Security** | `system/macbook/{sep,access,safety}.nix`, `system/touchid/` | Password after boot (`tuigreet`), native Quickshell `os-touch-id` guided enrollment & finger manager, Dux Shell built-in `WlSessionLock` (`os-lock`) with Touch ID + password, Touch ID `sudo` & Polkit, 15-min TTY `sudo` cleared on lock/sleep |
| **Local LLM (`Local AI`)** | `astaff/llama.cpp` + `agx-blood` (`system/llm/`) | Bare-metal AGX3 `ggml-agx` + Blood `0.0.26` on M4 (~110–117 tok/s on `Qwen4-35B-A3B`, `128K` default context), automatic Honeykrisp `ggml-vulkan` GPU acceleration on M1–M3, ARMv8.5-A `+fp16+dotprod` CPU fallback, native Quickshell `os-qwen` launcher/downloader (`--with-qwen4` for offline Full bundles), pre-wired `pi` coding agent, `services.localLlm.instances.<name>` |
| **Desktop & Storage** | `niri` + `dux-shell` (`sysDash`) | Wayland compositor + Dux Shell bar/lock, external USB/Thunderbolt SSD automounting (`udisks2` + `gvfs` + `udiskie`), Ghostty, VS Code, Chrome (with M4 SME dispatch shim, no-op on M1–M3), Zoom Web App, `xremap`, `screen-record`, Touch Bar (`tiny-dfr` on 13" M1/M2 MBPs) |
| **[Audio & dictation](system/audio/README.md)** | `os-audio` + `speakerguardd-v2` + `hex` | Demand-driven desk/headset mic routing + private playback hold, speaker protection, BlueZ 5.87 A2DP + WirePlumber off-profile fixes, default offline `Hex` voice dictation (pre-baked Parakeet TDT v3 + Silero VAD GGUFs) |
| **Camera** | `apple-isp` + `pw-isp-dewarp` | Hardware ISP denoising across M1–M4 (`apple/isp_*.dat`) + runtime-gated zero-copy Vulkan factory lens dewarp & temporal IIR denoiser on M4 Center Stage (`pw-isp-dewarp`) |
| **Hardware Tunings** | `system/macbook/daily.nix` | Native systemd hardware watchdog (`/dev/watchdog0`), relative `85%` unified-memory GPU cap, `50%` zram swap, SMC `performance` profile, 16K mTHP (`2 MiB` always / `32 MiB` madvise), PCIe ASPM `powersupersave`, 80% battery charge limit, SMC fan curve (inert on fanless Airs) |

### Vendor Firmware Hygiene

Zero proprietary Apple blobs live in git, `/nix/store`, or the distributed DMG. Runtime vendor firmware lives in `/var/lib/os/firmware` (`firmware_class.path=/var/lib/os/firmware`), extracted natively from the target Mac during macOS installation into `<ESP>/os-firstboot/firmware.tar` and imported by `os-firstboot.service`:
- **Wi-Fi / Bluetooth:** `brcm/brcmfmac43{78,87,88}*`, `brcm/brcmbt43{78,87,88}*`
- **Built-in Trackpad (M2–M4 MTP) & Touch Bar (`j293` / `j493`):** `apple/tpmtfw-<board>.bin`, `apple/dfrmtfw-<board>.bin` (M1 & M1 Pro/Max trackpads/keyboards use SPI HID directly)
- **Built-in Camera (M1–M4 ISP + ANE):** `apple/isp_*.dat` (from `appleh13camerad` / `appleh16camerad`) and `apple/ispane-<board>.afpp` (when present)
- **Speaker Protection:** `apple/audio-tuning/` (acquired/verified by `aurora-speaker-upgrade` + `speakerguardd-v2`)

---

## Building & Updating (Native ARM64 on Apple Silicon)

```bash
# 1. Verify flake evaluation (100% pure, zero IFD)
nix flake check --no-build "path:$HOME/os/system"

# 2. Build universal 34-DTB OEM Stage 2 ESP payload (or host-specific #boot-bin)
nix build "path:$HOME/os/system#oem-boot-bin" -o ./build/boot.bin-link
install -m644 ./build/boot.bin-link ./build/boot.bin && rm ./build/boot.bin-link

# 3. Apply NixOS + Home Manager configuration
sudo nixos-rebuild switch --flake "path:$HOME/os/system#macbook"
```

*(Note: `path:` is used locally so gitignored `system/host.json` is included in the flake copy without ever committing personal username/hostname settings to git; template is `system/host.example.json`.)*
