# Aurora-Style Minimal macOS 27.2.1 (`26B131`) APFS Stub & IPSW Range Spec

**Target Hardware:** MacBook Pro 16" Apple M4 Max (`j616cap` / `Mac16,5` / `T6041`)  
**Target Stub Firmware:** macOS `27.2.1` (`26B131`)  
**Stub Volume Name & Icon:** **`NixOS`** with NixOS snowflake (`.VolumeIcon.icns`, built from `assets/nixos-icon.png`)  
**References Audited:** `aurora-silicon/aurora-installer` (`NativeAPFSPreparation.swift`, `NativeStubVolumes.swift`, `NativeStubFilePlan.swift`, `NativeStubFiles.swift`, `NativeHandoffFiles.swift`, `NativeRecoveryHandoffPlatform.swift`, `AuroraFirmware/Crypto.swift`) and `AsahiLinux/asahi-installer` (`stub.py`, `step2.sh`, `IAPhysicalMedia.plist`).

---

## 1. Verified Official Apple CDN IPSW (`26B131`)

- **URL:**
  ```text
  https://updates.cdn-apple.com/2026FallFCS/c202a724-db7e-4d56-917b-110aa0226507/UniversalMac_27.2.1_26B131_Restore.ipsw
  ```
- **Live HTTP Range Verification (2026-12-02):**
  - `Range: bytes=0-63` → **`HTTP/1.1 206 Partial Content`**
  - `Content-Range: bytes 0-63/25595954706` (`25,595,954,706` bytes, `1,602` ZIP entries)
  - Magic bytes: `50 4b 03 04` (`PK\x03\x04`)
  - `x-amz-meta-digest-sha256: 233e85a09887579d47d0b195e7db72be7f204261059c6946f719acf6b300814f`
- **Matched `BuildManifest.plist` Identity (`j616cap`):**
  - `ApBoardID`: `"0x06"`
  - `ApChipID`: `"0x6041"`
  - `Info.DeviceClass`: `"j616cap"`
  - `Info.BuildNumber`: `"26B131"`
  - `Info.Variant`: `"macOS Customer"`
  - `Info.RestoreBehavior`: `"Erase"`
- **Total Range-Streamed Download Size:** **~1.30 GB** (71.3 MiB firmware/boot files + 1.22 GiB `BaseSystem` `.dmg.aea`) instead of the full 23.84 GiB IPSW.

---

## 2. Minimal APFS Stub Container & Volume Layout

### 2.1 Container Size (macOS 26/27 Requirement)
> **Important:** Aurora's `NativeFirmwareSelection.swift` uses **`5_999_951_872` bytes (~6.0 GB)** for macOS `>= 26.0` (vs `2_499_805_184` = 2.5 GB on macOS `< 26.0`). On macOS 27.2.1, `arm64eBaseSystem.dmg` + Preboot firmware + Bootability + local policy requires >2.5 GB uncompressed; use **`5_999_951_872` bytes** (or `6000m`) for the stub container, followed immediately by the 500 MiB FAT32 ESP and fit-to-fill Linux ext4 partition.

### 2.2 SIP-Safe Partition & APFS Volume Group Creation
Given `prev_slice` (e.g. `disk0s2`, the partition immediately preceding free space) and `label = "NixOS"`:

1. **Create APFS container in free space:**
   ```sh
   diskutil addPartition <prev_slice> apfs NixOS 5999951872
   ```
   Snapshot `diskutil list -plist` before/after to identify the new physical store slice (e.g. `disk0s3`) and synthesized container reference (e.g. `disk4`).
   - **macOS 27.2 quirk (`NativeStubVolumes.swift:49`):** macOS 27.2 may automatically create an `Update` volume (or `VM`/`Preboot`/`Recovery`) inside a newly created APFS container. Validation MUST allow initial volumes with roles in `[[], ["Preboot"], ["Recovery"], ["VM"], ["Update"]]`.

2. **Convert the initial unroled volume (`roles == []`, name `"NixOS"`) into the `Data` volume:**
   ```sh
   diskutil apfs changeVolumeRole <init_vol> D
   diskutil rename <init_vol> "NixOS - Data"
   ```

3. **Create the grouped `System` volume (`-role S -groupWith <data_vol>`):**
   ```sh
   diskutil apfs addVolume <container_ref> apfs "NixOS" -role S -groupWith <data_vol>
   ```
   This creates the APFS Volume Group and assigns `APFSVolumeGroupID` (`<VGID>`).

4. **Create `Preboot` (`-role B`) and `Recovery` (`-role R`) if not already present:**
   ```sh
   diskutil apfs addVolume <container_ref> apfs Preboot -role B
   diskutil apfs addVolume <container_ref> apfs Recovery -role R
   ```

5. **Mount all 4 volumes** via `diskutil mount` (`System`, `Data`, `Preboot`, `Recovery`).

---

## 3. Exact Files Streamed from the `26B131` IPSW via HTTP Range

Open the remote IPSW as a ZIP64 archive using HTTP `Range` requests (fetch tail 64 KiB for EOCD/ZIP64 EOCD locator, then fetch the Central Directory).

### 3.1 `System` Volume (`<System>`)
1. `usr/standalone/bootcaches.plist` ← IPSW `usr/standalone/bootcaches.plist`
2. `System/Library/CoreServices/PlatformSupport.plist` ← IPSW `PlatformSupport.plist`
3. `System/Library/CoreServices/SystemVersion.plist` ← IPSW `SystemVersion.plist` with `ProductUserVisibleVersion` updated to `"27.2.1 (stub)"`
4. `.VolumeIcon.icns` ← NixOS snowflake ICNS (see Section 6)
5. **Enable Startup Options custom icon** (set `kHasCustomIcon = 0x0400` in FinderInfo on `<System>` root):
   ```sh
   xattr -wx com.apple.FinderInfo 0000000000000000040000000000000000000000000000000000000000000000 <System>
   ```
6. **Mark APFS `System` volume bootable** via Darwin `fsctl(2)`:
   ```rust
   // APFSIOC_VOL_BOOTABLE = _IOWR('J', 'W', i32) = 0xc004_4a57
   let mut cmd: i32 = 1; // 1 = set bootable, 0 = query, -1 = clear
   unsafe { fsctl(system_mount_cstr, 0xc004_4a57, &mut cmd as *mut i32 as *mut c_void, 0) };
   ```
7. Symlink `<System>/Restore` → `<Preboot>/<VGID>/Restore` (compatibility with macOS bootability).

### 3.2 `Data` Volume (`<Data>`)
1. Create `<Data>/private/var/db/dslocal` (`mkdir -p`).
2. Stage `m1n1.macho` at `<Data>/m1n1.macho` (writable backup copy).

### 3.3 `Preboot` Volume (`<Preboot>/<VGID>/`)
Read `RestoreBundlePath` from `bootcaches.plist["bless2"]["RestoreBundlePath"]`, **defaulting to `"Restore"`** (`26B131`'s `bootcaches.plist` omits `RestoreBundlePath`!). Let `<Restore> = <Preboot>/<VGID>/Restore`:

1. `<Restore>/BuildManifest.plist` — IPSW `BuildManifest.plist` rewritten so `BuildIdentities` contains **only** the single matched `j616cap` identity.
2. `<Restore>/SystemVersion.plist` ← IPSW `SystemVersion.plist` (unmodified)
3. `<Restore>/RestoreVersion.plist` ← IPSW `RestoreVersion.plist`
4. `<Restore>/usr/standalone/bootcaches.plist` ← IPSW `usr/standalone/bootcaches.plist`
5. `<Restore>/Bootability/...` ← all 8 files under IPSW `BootabilityBundle/Restore/Bootability/`
6. `<Restore>/Bootability/Bootability.trustcache` ← IPSW `BootabilityBundle/Restore/Firmware/Bootability.dmg.trustcache`
7. `<Restore>/...` ← all files under IPSW `Firmware/Manifests/restore/macOS Customer/` (contains `apticket.j616cap.im4m` and board tickets)
8. **All 25 unique `j616cap` manifest components (71.3 MiB total, all standard DEFLATE):**
   For every `(key, val)` in `identity["Manifest"]`, skip keys in:
   - `"BaseSystem"`, `"OS"`, `"Ap,SystemVolumeCanonicalMetadata"`, `"RestoreRamDisk"`, `"RestoreTrustCache"`, and any key starting with `"Cryptex"`
   Deduplicate `path = val["Info"]["Path"]` and extract each to `<Restore>/<path>`. (Includes `iBoot.j616c.RELEASE.im4p`, `DeviceTree.j616cap.im4p`, `sptm.t6041.release.im4p`, `txm.macosx.release.im4p`, `t604xdcp.im4p`, `armfw_g16c.im4p`, `kernelcache.release.mac16j`, `adc-nyx-bc6x.im4p`, etc.)
9. **Copy admin users from the running macOS Preboot** (required so 1TR recognizes the Mac's admin user for `bputil`/`kmutil`):
   - Source: `<CurMacPreboot>/<CurMacVGID>/var/db/AdminUserRecoveryInfo.plist`
   - Dest: `<Preboot>/<VGID>/var/db/AdminUserRecoveryInfo.plist`
   - Protect against clobbering: `chflags schg <Preboot>/<VGID>/var/db/AdminUserRecoveryInfo.plist`

### 3.4 `Recovery` Volume (`<Recovery>/<VGID>/usr/standalone/firmware/arm64eBaseSystem.dmg`)
In macOS `27.2.1 (26B131)`, `identity["Manifest"]["BaseSystem"]["Info"]["Path"]` is:
- **`022-22150-178.dmg.aea`** (`1,308,622,848` bytes, ZIP `STORE` method `0`, Apple Encrypted Archive `AEA1`, profile `1`).

**Decryption flow (zero external dependencies on macOS):**
1. Stream `022-22150-178.dmg.aea` via HTTP `Range` to a temporary file `input.aea`.
2. Parse the `AEA1` header (offset 0: `"AEA1"`, offset 4: u32 LE `profile == 1`, offset 8: u32 LE `auth_len`, offset 12..`12+auth_len`: sequence of `[u32 LE entry_len][key\0][value]`):
   - Extract `com.apple.wkms.fcs-key-url`:
     `https://wkms-public.apple.com/fcs-keys/3MmNdp5tHBJwkRNZ841E-UnAM-YzUnpm5hAK45rvMVM=`
   - Extract `com.apple.wkms.fcs-response` (JSON): `{"enc-request": "<base64 65B>", "wrapped-key": "<base64 48B>"}`.
3. HTTP GET `com.apple.wkms.fcs-key-url` (following 301 redirect to `fcs-keys-pub-prod.cdn-apple.com`) to obtain the PKCS#8 P-256 PEM private key (`-----BEGIN PRIVATE KEY-----...`).
4. Unwrap the 32-byte symmetric archive key using **HPKE Base mode** (`DHKEM(P-256, HKDF-SHA256)`, `HKDF-SHA256`, `AES-256-GCM`, `info = b""`, `enc = base64_decode(enc-request)`, `ct = base64_decode(wrapped-key)`).
5. Decrypt using macOS's built-in `/usr/bin/aea`:
   ```sh
   /usr/bin/aea decrypt -i input.aea -o output.dmg -key-value "base64:<base64_of_32B_key>"
   ```
6. Verify the UDIF trailer: 4 bytes at `output.dmg.len() - 512` MUST equal `b"koly"`.
7. Copy into Recovery with APFS/HFS compression so it fits cleanly inside the 6 GB container:
   ```sh
   ditto --hfsCompression output.dmg <Recovery>/<VGID>/usr/standalone/firmware/arm64eBaseSystem.dmg
   ```
8. Delete `input.aea` and `output.dmg` temp files immediately.

---

## 4. Triggering 1TR & Auto-Launching `Finish OS Install.app`

macOS 1TR automatically launches the app named in `<System>/.IAPhysicalMedia` **if and only if** `SystemVersion.plist` is hidden/disabled and `.IAPhysicalMedia` is present. However, `bless --setBoot` requires `SystemVersion.plist` to be present!

### 4.1 Files on `<System>`
- `<System>/Finish OS Install.app` (our native Rust AppKit 1TR bundle, with `m1n1.macho` + `manifest.json` inside `Contents/Resources/`).
- `<System>/IAPhysicalMedia-disabled.plist`:
  ```xml
  <?xml version="1.0" encoding="UTF-8"?>
  <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
  <plist version="1.0">
  <dict>
      <key>AppName</key>
      <string>Finish OS Install.app</string>
      <key>ProductBuildVersion</key>
      <string>00A191</string>
      <key>ProductVersion</key>
      <string>12.1</string>
  </dict>
  </plist>
  ```

### 4.2 Exact Handoff Sequence (in `os-install` / `os-gui`, at end of install)
1. **Prepare for `bless`:** Ensure `<System>/System/Library/CoreServices/SystemVersion.plist` exists (active) and `<System>/.IAPhysicalMedia` is NOT active.
2. **Select stub as Startup Disk** (creates/authorizes the stub's initial LocalPolicy in SEP):
   ```sh
   /usr/sbin/bless --setBoot --device /dev/<sys_disk_id> --user <admin_user> --stdinpass
   ```
   (Write `<password>\n` to stdin; verify via `/usr/sbin/bless --getBoot --plist`.)
3. **Flip to 1TR auto-launch mode** (immediately after `bless` succeeds):
   - `rename("<System>/System/Library/CoreServices/SystemVersion.plist", "<System>/System/Library/CoreServices/SystemVersion-disabled.plist")`
   - `rename("<System>/IAPhysicalMedia-disabled.plist", "<System>/.IAPhysicalMedia")`
4. Instruct user: shut down, hold power button continuously until `"Loading startup options..."`, click **NixOS** (snowflake icon) → 1TR boots and auto-launches **`Finish OS Install.app`**!

### 4.3 Post-Enrollment Cleanup (in `Finish OS Install.app`, after `bputil` + `kmutil` succeed)
**CRITICAL:** Before rebooting out of 1TR, flip the marker files back so the next boot enters the enrolled `m1n1.macho` instead of looping back into 1TR:
1. `mount -u -w <system_dir>`
2. `rename("<system_dir>/.IAPhysicalMedia", "<system_dir>/IAPhysicalMedia-disabled.plist")`
3. `rename("<system_dir>/System/Library/CoreServices/SystemVersion-disabled.plist", "<system_dir>/System/Library/CoreServices/SystemVersion.plist")`
4. Reboot!

---

## 5. Partition Order After Stub Creation

1. `disk0s1` — Apple_APFS_ISC (existing, untouched)
2. `disk0s2` — Apple_APFS (`Macintosh HD`, existing, untouched)
3. `disk0s3` — Apple_APFS (**`NixOS`** 27.2.1 stub, `5,999,951,872` B ≈ 6.0 GB)
4. `disk0s4` — EFI FAT32 (`500m`, holds `m1n1/boot.bin` + `os-firstboot/`)
5. `disk0s5` — Linux ext4 (fit-to-fill remaining free space, streamed from `os-rootfs.img.zst`)
6. `disk0sN` — Apple_APFS_Recovery (existing, untouched)

---

## 6. NixOS Snowflake `.VolumeIcon.icns` Build Recipe

High-res transparent source assets are staged at:
- `assets/nixos-icon.svg` (official `NixOS/nixos-artwork` `nix-snowflake-colours.svg`)
- `assets/nixos-icon.png` (`1024x1024`, 8-bit RGBA, Apple HIG padding)

On macOS (`make-dmg.sh` / `make-app-bundle.sh`), build `nixos.icns`:
```sh
ICONSET="$(mktemp -d)/nixos.iconset"
mkdir -p "$ICONSET"
for sz in 16 32 128 256 512; do
  sips -z $sz $sz assets/nixos-icon.png --out "$ICONSET/icon_${sz}x${sz}.png" >/dev/null
  sz2=$((sz * 2))
  sips -z $sz2 $sz2 assets/nixos-icon.png --out "$ICONSET/icon_${sz}x${sz}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o assets/nixos.icns
```
Copy `assets/nixos.icns` to `<System>/.VolumeIcon.icns` (and optionally also use it as the app icon for `Install OS.app` / `Finish OS Install.app`).
