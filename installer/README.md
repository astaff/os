# `installer/` — Apple Silicon MacBook (M1–M4) macOS Installer & 1TR Recovery App (`os-installer-rs`)

Rust macOS installer (`Install OS.app`, `org.nixos.apple-silicon.os-installer`, `LSMinimumSystemVersion = 27.2`) and native 1TR Recovery enrollment app (`Finish OS Install.app`, `org.nixos.apple-silicon.os-recovery`) for M1–M4 MacBook Air and MacBook Pro models (**requires macOS 27.2+ installed on the host Mac**; creates a macOS 27.2.1 stub).

## Security (CNSA 2.0)

- **Bundle Manifest:** `SHA512SUMS` (FIPS 180-4 SHA-512, computed on the fly during streaming).
- **Bundle Signature:** Pure **ML-DSA-87** (FIPS 204, NIST Category 5, domain context `j616c-os-release-v4-mldsa87`, no HashML-DSA) stored in `SHA512SUMS.sig`, verified fail-closed against the embedded release verifying key in `crates/os-core/src/release-mldsa87.pub`.
- Private signing keys (`release-mldsa87.key`, mode `0600`) are **never** committed to git.

## Crates

- `os-core`:
  - `hardware.rs`: detects host Mac hardware via `sysctl` (`hw.target`, `hw.model`) and `ioreg -l -p IODeviceTree -d 2` (`board-id`, `chip-id`, `compatible`) against the 29-board M1–M4 MacBook catalog.
  - `verify.rs`: CNSA 2.0 SHA-512 + pure FIPS 204 ML-DSA-87 keygen, signing, and fail-closed verification.
  - `gpt.rs`: parses `gpt -r show disk0` and verifies dynamic contiguous free space derived from `os-rootfs.json` (`>= 40 GiB` standard, `>= 69 GiB` full).
  - `apfs.rs`: parses `diskutil apfs listVolumeGroups`, hard-refuses `Macintosh HD`, and enforces host & stub macOS `>= 27.2` (no pre-27.2 backwards compatibility).
  - `esp.rs`: `fskit`-safe ESP mount/unmount via `diskutil`.
  - `ipsw.rs`: dynamic `BuildManifest.plist` identity matching (`ApBoardID`, `ApChipID`, `Info.DeviceClass`, `"macOS Customer"`, `"Erase"`) + HPKE AEA1 BaseSystem streaming.
  - `patch.rs`: Stage 1 `m1n1.macho` (`AURORA-S1-CFG01` + IEEE CRC-32 / legacy `STACKBOT + 8`), install-time CTXR execute-window padding for M4 (`0x8130..=0x8FFF`, `0x6040..=0x6FFF`, fail-closed on padded Stage 1 for M1–M3), and multi-DTB Stage 2 `boot.bin` (`root=PARTUUID=...`, 4-byte FDT alignment, `1..N` contiguous FDTs, `aurora,aura-stage2-version` / `FDT: GPU`, 0-padding `Image.gz`) patchers.
  - `enroll.rs`: safe `bputil -nc -v <VGID>` + `kmutil configure-boot --compress -c <stage1> -v <stub_mount>` wrapper.
- `os-install`:
  - The optional speaker tuning collector uses Python 3 and the pinned Aurora tooling on the destination Mac.
  - Streams `os-rootfs.img.zst` to `/dev/rdisk0sN` in 4 MiB aligned chunks with on-the-fly SHA-512 verification.
  - Natively extracts board-specific vendor firmware from live macOS into `<ESP>/os-firstboot/firmware.tar` (zero Apple blobs in git or the DMG):
    - Wi-Fi & Bluetooth (`brcm/brcmfmac43{78,87,88}*`, `brcm/brcmbt43{78,87,88}*`) mapped by `brcm,board-type` and antenna SKUs (`X0`, `X2`, `X3`, `ID`, `XX`)
    - Trackpad MTP (`apple/tpmtfw-<board>.bin` from Preboot `<Board>_Multitouch.im4p`, M2–M4)
    - Touch Bar (`apple/dfrmtfw-<board>.bin` for `j293` / `j493`)
    - Camera ISP tuning (`apple/isp_2224_01XX.dat` on M4 IMX958 Center Stage)
    - Camera ANE MLVNR (`apple/ispane-<board>.afpp` from `/System/Library/Isp/afpp/<board>/ispane.afpp`)
  - Supports `--inspect`, `--dry-run`, `--keygen`, `--sign-manifest`, `--verify-manifest`, `--extract-firmware` (with optional `--board`), and `--extract-speaker-tuning`.
- `os-gui`: Native macOS AppKit `Install OS.app`.
- `os-recovery`: Native macOS AppKit `Finish OS Install.app` for 1TR enrollment.

## Building & Packaging

### On macOS (`aarch64-apple-darwin`)

```sh
cargo test --manifest-path installer/Cargo.toml --workspace
./installer/scripts/make-dmg.sh \
  --bundle-dir /path/to/os-bundle-standard \
  --signing-key ~/.config/os-release/release-mldsa87.key \
  --export-app-template ./Install-OS-app-template.zip

./installer/scripts/make-dmg.sh \
  --bundle-dir /path/to/os-bundle-full \
  --full \
  --signing-key ~/.config/os-release/release-mldsa87.key
```

Output disk images are named `NixOS-MacBook-standard.dmg` and `NixOS-MacBook-full.dmg`.

### Producing Future `.dmg` Releases From NixOS (`aarch64-linux`)

See the [v4.1 rebuild and acceptance checklist](docs/j616c-v4.1-rebuild.md). The Linux path packages fresh OEM bundles with the checked macOS app template and unpadded `aura-boot.macho` (padded at install time on M4 Macs). Keep signing separate from the build and run the wrapper as the release user.

```sh
./installer/scripts/rebuild-j616c.sh check
./installer/scripts/rebuild-j616c.sh build
./installer/scripts/rebuild-j616c.sh package
```
