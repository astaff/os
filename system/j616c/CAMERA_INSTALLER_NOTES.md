# J616c (MacBook Pro 16" M4 Max / T6041) Camera & ISP Installer Handoff Notes

This document specifies **everything the macOS-phase installer needs to collect and stage** so that a fresh NixOS installation on J616c (and sibling H16/H17 IMX958 Macs) boots with **macOS-parity integrated camera quality** on first boot — with zero Apple blobs in git or the Nix store.

---

## 1. Architecture Summary (Why Only Two Files Need to Be Extracted)

On J616c (`T6041`, IMX958 12MP ultra-wide `sensor 0x958`, ISP firmware `6.105`):

1. **All live camera denoising, HDR/LTM, and 3A run in hardware (ISP + ISP↔ANE link):**
   - `apple-isp` kernel patch `0006-media-apple-isp-h17-macos-26b131-parity.patch` replicates the exact macOS `27.2.1` (`26B131`) ISP command sequence: Highlight Recovery (`0x1005=1`) + SIFR (`0x1008=1`), LTM Mode 1 (`0x2004=1`), Semantic Video/AWB (`0x0b17/0x0b18=1`), AWB Temporal Stabilizer (`0x8327=1`), Display-P3-matched AWB CCM (`0x831d=1`), CPP Mode 1 (`0x0a4b=1`), LSC Strength `-1.0f` (`0x0a4c`), MBNR (`0x0a3a/0x0a3b`), neutral RNF/Sharpness/LCE (`0x80`), H17 Body/Face Detection + FD Scene Metering (`0x820e`), Band0 TNR high-strength (`0xc100/0xc120`), and ISP↔ANE MLVNR (`0xc11f`, `enter_gain=3584` / `14×`, `exit_gain=2816` / `11×`, `ramp=30`, `sharpness=0x80`).
   - Standalone AVE2 hardware MCTF (`/dev/video13`, `/dev/video22`) is qualified via `0007-media-apple-ave-qualify-t6041-mctf.patch` (`79.3 fps`, `11.1 ms` median, `0.44` noise ratio) — NOT used in the live camera path, matching macOS (`Default VNR enabled F`).
2. **All userspace camera processing is a single zero-copy Vulkan compute pass (`pw-isp-dewarp`):**
   - Captures uncropped `3040×2880` NV12 (Rec.709 limited, stride `3072`) from `/dev/video0` via `VIDIOC_EXPBUF` DMA-BUF.
   - Runs one 2×2 supersampled AGX3 Vulkan compute shader (`~0.18 ms`, 0 CPU copies, 0 YUV↔RGB conversions, 0 frames lag) using the sensor's exact 8-term factory radial polynomial + optical center + `1.35 mm` lens image-circle bound.
   - Publishes `1920×1080` NV12 over PipeWire (`SPA_DATA_DmaBuf` with `SPA_DATA_MemFd` fallback, full Rec.709 colorimetry) as `"MacBook Pro Camera"`; WirePlumber hides raw `v4l2_input.platform-580000000.isp` and raw external USB UVC nodes (the latter are dynamically wrapped by `pw-uvc-overlay` under each camera's hardware name).
   - Do **NOT** install/enable `aurora-camera-denoise` or any idle ANE daemon — stacking userspace temporal filtering smears fine detail, and holding `/dev/accel/accel0` programs loaded causes Apple ANE firmware `ASSERT: CANEController.cpp, 1167: !isProgramLoaded` (`ANE endpoint refused: -110`). Both `pw-isp-dewarp` and `pw-uvc-overlay` run lazy ARMv8.2-FP16 NEON pose overlays only when `$XDG_RUNTIME_DIR/cam-overlay.mode != none` and never open `/dev/accel/accel0`.

---

## 2. Files the macOS Installer MUST Stage into `<ESP>/os-firstboot/firmware/apple/`

`os-firstboot.service` (`system/j616c/firstboot.nix`) automatically moves everything in `<ESP>/os-firstboot/firmware/` into `/var/lib/os/firmware/` (which the kernel reads via `firmware_class.path=/var/lib/os/firmware`) and reloads `apple_isp` before desktop login.

Stage these **2 model-specific files** under `<ESP>/os-firstboot/firmware/apple/` during the macOS installer phase:

| # | Target Path on ESP | Final Path in NixOS | Size (macOS 27.2) | Reference SHA-256 (`26B123`) | Purpose |
|---|---|---|---|---|---|
| 1 | `os-firstboot/firmware/apple/isp_2224_01XX.dat` | `/var/lib/os/firmware/apple/isp_2224_01XX.dat` | `28,660 B` (`0x6ff4`) | `1e25d89b7acc3b62fcb64c5102503ba289c3cb000ca6abe812c3249ac6349f77` | IMX958 (`0x22240106`) sensor tuning setfile (demosaic, LSC base, SNF, MBNR, AWB, LTM, TNR tables) |
| 2 | `os-firstboot/firmware/apple/ispane-j616c.afpp` | `/var/lib/os/firmware/apple/ispane-j616c.afpp` | `9,480,576 B` (`0x90a980`) | `7a5d4f27e594b852c001b6a69b4447163491fdc74f5087117451307cb3ea63d3` | H16 ANE MLVNR + Face/Body Detection neural network bundle loaded by `apple-isp` into `ane_t6021` |

*(Verified SHA-256 checksums on J616c running macOS 27.2 `26B123`:*
- *`isp_2224_01XX.dat`: `1e25d89b7acc3b62fcb64c5102503ba289c3cb000ca6abe812c3249ac6349f77`*
- *`ispane-j616c.afpp`: `7a5d4f27e594b852c001b6a69b4447163491fdc74f5087117451307cb3ea63d3`)*

### Where to Copy Them From During the macOS Installer Phase (Zero Network Required!)

When the installer runs inside live macOS (root volume mounted at `/`, or mounted System volume at `$SYS`):

1. **`ispane-j616c.afpp`** (plain file on macOS System volume):
   - Primary path on macOS: `/usr/share/firmware/ispane/ispane-j616c.afpp` (or search `/usr/share/firmware/` and `/System/Library/Firmware/` for `ispane-j616c.afpp` / `ispane-${BOARD_LOWER}.afpp`, where `BOARD_LOWER` comes from `ioreg -l | grep target-type`, e.g. `j616c`).
   - Copy verbatim:
     ```bash
     cp -f /usr/share/firmware/ispane/ispane-j616c.afpp "$ESP/os-firstboot/firmware/apple/ispane-j616c.afpp"
     ```
   - *(Note: Some macOS builds store `ispane-*.afpp` inside the IPSW/Preboot `Firmware/ispane/` or `/usr/standalone/firmware/ispane/`. Search `find /usr/share/firmware /usr/standalone/firmware /System/Volumes/Preboot -name 'ispane-j616c.afpp' 2>/dev/null`.)*

2. **`isp_2224_01XX.dat`** (embedded inside `/usr/sbin/appleh16camerad` or standalone in `/usr/share/firmware/isp/`):
   - First check if present directly on disk (`find /usr/share/firmware /usr/standalone/firmware -name 'isp_2224_01XX.dat'`).
   - Otherwise extract directly from `/usr/sbin/appleh16camerad` (Mach-O binary on the macOS root volume):
     - Search for big-endian magic **`0x22240106`** (`22 24 01 06`) and exact expected length **`0x6ff4` (28,660 bytes)** (validated by checking the TLV section table inside the setfile, e.g. `0xc003` LSC section present).
     - **Important:** Do **NOT** extract `isp_2226_01XX.dat` (`0x22260101`) for J616c — J616c's IMX958 (`platform 0x5`) strictly requires `isp_2224_01XX.dat` (`0x22240106`); `isp_2226_01XX.dat` is rejected by firmware (`-62`).
   - Fallback (if running offline from an IPSW or inside Linux without APFS access):
     - Both files are present in Apple's official macOS `27.2` (`26B123`) IPSW (`AssetData/boot/Firmware/ispane/ispane-j616c.afpp` and inside the rootfs `usr/sbin/appleh16camerad` / `isp_2224_01XX.dat`) and can be stream-extracted via HTTP range reads using `aurora-speaker-upgrade`'s IPSW reader.

3. **Stub / Boot Firmware (Already Handled by Existing Asahi/Aurora Stage-1 Installer):**
   - The macOS `27.2` (`26B123`) stub OS partition provides iBoot-loaded ISP (`adc-nyx-bc6x`), AVE (`TEXT 0x154000 CRC 05baded1`), and ANE (`H16`) coprocessor firmware automatically before stage-1 `m1n1` hands off to Linux.
   - No extra stub changes are required as long as the stub OS is macOS `27.2` (`26B123` or `26B131`, which share the identical AVE `05baded1` binary and ISP `6.105` ABI).

---

## 3. Per-Unit Factory Calibration (Automatic — ZERO Installer Extraction Needed!)

Every MacBook Pro unit has unique factory-calibrated lens and sensor data burned into its camera module's NVM/EEPROM. **None of this needs to be copied by the installer or hardcoded per machine:**

| Calibration Data | ISP Opcode | How Linux Obtains It Automatically |
|---|---|---|
| **Per-module 19×17 Lens Shading Correction (LSC) grid** | `0x0507` / `0x0511` | Read from sensor NVM at `apple-isp` probe and patched dynamically into setfile section `0xc003` before `SET_FILE_LOAD` (with radial SNF optical center offset `snf_centre_dy = -156`). |
| **Per-module 8-term radial distortion polynomial + optical center `(cx, cy)` + focal length `(fx, fy)` + pixel pitch** | `0x7002` (`4,376 B` via `isp_cmd_send_data`) | Read from sensor NVM at `apple-isp` probe and exposed read-only at `/sys/bus/platform/devices/580000000.isp/distortion_data`. `pw-isp-dewarp` parses this file directly at startup for zero-hardcoding per-unit dewarp. |
| **Per-module 2800K/6500K AWB calibration matrices** | `0x831b` (internal) | Stored in sensor NVM and applied internally by ISP firmware. |

### Exact `0x7002` Binary Offsets (Verified on J616c `ver 0xc306`, 4,376 bytes)
- `+0x0010` (`u32 LE`): version (`0x0000c306`)
- `+0x0014` (`f64 LE`): `fx_mm` (this unit: `1.36194229126`)
- `+0x001c` (`f64 LE`): `fy_mm` (this unit: `1.36710000000`)
- `+0x0024` (`f64 LE`): `cx_mm` (this unit: `+0.00330978632`)
- `+0x002c` (`f64 LE`): `cy_mm` (this unit: `-0.137800216675`)
- `+0x0044..+0x0083` (`f64[8] LE`): forward even-power radial polynomial `fwd[0..7]` (`r_d = r_u * (1 + 0.01 * sum_{k=0..7} fwd[k] * r_u^(2k))`)
- `+0x00c4..+0x0103` (`f64[8] LE`): inverse polynomial `inv[0..7]`
- `+0x019c` (`f64 LE`): lens image-circle reference radius (`1.37442553043 mm` → dewarp clamps output corners to `<= 1.35 mm` so corners never vignette)
- `+0x06f0` (`f64 LE`): `pixel_pitch_mm` (`0.00089990234375 mm/px`)
- *(Note: `+0x0880` active `W×H` and `+0x0890` `cx_px, cy_px` are only filled by firmware after `CAMERA_CONFIG_SELECT(6)`; at probe time `pw-isp-dewarp` derives `cx_px = (W/2 - 1) + cx_mm / pitch_mm` and `cy_px = (H/2 + 71) + cy_mm / pitch_mm`, matching post-select firmware values to 4 decimal places: `1522.678, 1357.872`.)*

---

## 4. Fine-Tuned Production Defaults Baked into NixOS (`system/j616c/`)

1. **Kernel Patches (`system/j616c/kernel/kernel.json`):**
   - `0006-media-apple-isp-h17-macos-26b131-parity.patch`:
     - `mlvnr_enter_gain=3584` (`0x0e00`, `14×`), `mlvnr_exit_gain=2816` (`0x0b00`, `11×`), `mlvnr_ramp_frames=30` (exact macOS `26B131` thresholds: daylight uses Band0 TNR + MBNR + RNF with crisp motion; ANE MLVNR engages automatically in low light)
     - `sharpness=0x80` (neutral, zero gritty over-sharpening)
     - `awb_colorspace=1` (`0x831d=1`, wide-gamut / Display-P3-matched CCM matching macOS Photo Booth skin tones: `face R/G=1.374` vs macOS `1.377`, `wall R/G=1.173` vs `1.162`)
     - `ae_bias=0x100` (`0 EV`, tunable live via `/sys/module/apple_isp/parameters/ae_bias`, e.g. `320` for `+0.25 EV` brighter face)
     - Full uncropped `3040×2880` NV12 preset derived automatically from `isp_sensor_config_frame()`
     - Read-only `/sys/bus/platform/devices/580000000.isp/distortion_data` sysfs binary attribute
   - `0007-media-apple-ave-qualify-t6041-mctf.patch`:
     - Qualifies `AVE_FW_TEXT_CRC_T6041_26B123` (`0x05baded1`) on DART stream 12 (`true`).
2. **Runtime Services & Rules (`system/j616c/daily.nix` & `firstboot.nix`):**
   - `firmware_class.path=/var/lib/os/firmware` in kernel bootargs + `/etc/modprobe.d/firmware.conf`.
   - `os-firstboot` imports `<ESP>/os-firstboot/firmware/` → `/var/lib/os/firmware/` and reloads `apple_isp`.
   - udev rule sets `power_line_frequency=2` (`60 Hz`, anti-flicker) on `/dev/video*` (`apple-isp`) and grants `render`/`uaccess` on `/dev/accel/accel*`. *(Installer note: for 50 Hz mains regions, `isp-60hz.py` can check timezone/locale from `install-meta.json` and choose `1` (50 Hz) vs `2` (60 Hz)!)*
   - `pw-isp-dewarp` and `pw-uvc-overlay` systemd user services run on demand (never holding camera devices open while idle), sharing live overlay state at `$XDG_RUNTIME_DIR/cam-overlay.mode` controlled by the `camOverlay` DMS bar plugin (and live ISP framing config at `/run/user/$UID/pw-isp-dewarp.conf`, `zoom=1.0` default).
   - WirePlumber drop-in `50-camera-overlay-hide-raw` sets `node.disabled = true` on `v4l2_input.platform-580000000.isp*`, external UVC `v4l2_input.*` (`api.v4l2.cap.driver = "uvcvideo"`), and `libcamera_input./base/usb@*` so all apps see one clean overlay-capable node per camera with zero duplicates.

---

## 5. Post-Install Verification Checklist

```bash
# 1. Confirm firmware files were imported by os-firstboot
ls -la /var/lib/os/firmware/apple/isp_2224_01XX.dat /var/lib/os/firmware/apple/ispane-j616c.afpp

# 2. Confirm ISP + ANE MLVNR + per-module LSC + factory distortion data all came up cleanly
dmesg | grep -iE 'apple-isp|apple-ave|mctf|distortion'
# Expected:
#   apple-isp 580000000.isp: ANE endpoint set
#   apple-isp 580000000.isp: ch 0: sensor 0x958, 13 configs, platform 0x5, setfile apple/isp_2224_01XX.dat
#   apple-isp 580000000.isp: ch 0: per-module LSC 19x17 (8-bit)
#   apple-isp 580000000.isp: ch 0: factory distortion data cached (ver 0xc306, 4376 bytes)
#   apple-ave 283100000.video-codec: MCTF filter at video13

# 3. Confirm uncropped 3040x2880 NV12 preset & 60 Hz anti-flicker
v4l2-ctl -d /dev/video0 --list-framesizes=NV12 | grep 3040x2880
v4l2-ctl -d /dev/video0 --get-ctrl=power_line_frequency,face_detection

# 4. Confirm zero-copy Vulkan dewarp reads sysfs calibration & runs in <0.25 ms GPU
pw-isp-dewarp --bench --frames 20

# 5. Confirm PipeWire exposes only the clean "MacBook Pro Camera" node
systemctl --user status pw-isp-dewarp
pw-cli ls Node | grep -A3 'MacBook Pro Camera'
```
