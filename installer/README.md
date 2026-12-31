# `installer/` — J616c macOS Installer & 1TR Recovery App (`os-installer-rs`)

Rust macOS installer (`Install OS.app`) and native 1TR Recovery enrollment app (`Finish OS Install.app`) for J616c (MacBook Pro 16" M4 Max, macOS 27.2.1 stub).

## Security (CNSA 2.0)

- **Bundle Manifest:** `SHA512SUMS` (FIPS 180-4 SHA-512, computed on the fly during streaming).
- **Bundle Signature:** Pure **ML-DSA-87** (FIPS 204, NIST Category 5, domain context `j616c-os-release-v4-mldsa87`, no HashML-DSA) stored in `SHA512SUMS.sig`, verified fail-closed against the embedded release verifying key in `crates/os-core/src/release-mldsa87.pub`.
- Private signing keys (`release-mldsa87.key`, mode `0600`) are **never** committed to git.

## Crates

- `os-core`:
  - `verify.rs`: CNSA 2.0 SHA-512 + pure FIPS 204 ML-DSA-87 keygen, signing, and fail-closed verification.
  - `gpt.rs`: parses `gpt -r show disk0` and verifies dynamic contiguous free space derived from `os-rootfs.json` (`>= 40 GiB` standard, `>= 69 GiB` full).
  - `apfs.rs`: parses `diskutil apfs listVolumeGroups`, hard-refuses `Macintosh HD`, and enforces stub macOS `>= 27.2`.
  - `esp.rs`: `fskit`-safe ESP mount/unmount via `diskutil`.
  - `patch.rs`: Stage 1 `m1n1.macho` (`AURORA-S1-CFG01` + IEEE CRC-32 / legacy `STACKBOT + 8`) and Stage 2 `boot.bin` (`root=PARTUUID=...`, 4-byte FDT alignment, `aurora,aura-stage2-version` / `FDT: GPU`, 27.2.1 DCP UUID, 0-padding `Image.gz`) patchers.
  - `enroll.rs`: safe `bputil -nkcas -v <VGID>` + `kmutil configure-boot --compress -c <stage1> -v <stub_mount>` wrapper.
- `os-install`:
  - The optional speaker tuning collector uses Python 3 and the pinned Aurora tooling on the destination Mac.
  - Streams `os-rootfs.img.zst` to `/dev/rdisk0sN` in 4 MiB aligned chunks with on-the-fly SHA-512 verification.
  - Natively extracts device-local J616c vendor firmware from live macOS into `<ESP>/os-firstboot/firmware.tar` (zero Apple blobs in git or the DMG):
    - Wi-Fi & Bluetooth (`brcm/brcmfmac4388c2-*`, `brcm/brcmbt4388c2-*`)
    - Trackpad MTP (`apple/tpmtfw-j616c.bin` from Preboot `J616c_Multitouch.im4p`)
    - Camera ISP tuning (`apple/isp_2224_01XX.dat` from `/usr/sbin/appleh16camerad`)
    - Camera ANE MLVNR (`apple/ispane-j616c.afpp` from `/System/Library/Isp/afpp/j616c/ispane.afpp`)
  - Supports `--inspect`, `--dry-run`, `--keygen`, `--sign-manifest`, `--verify-manifest`, and `--extract-firmware`.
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

### Producing Future `.dmg` Releases From NixOS (`aarch64-linux`)

See the [J616c v4.1 rebuild and acceptance checklist](docs/j616c-v4.1-rebuild.md). The Linux path packages fresh OEM bundles with the checked macOS app template. Keep signing separate from the build and run the wrapper as the release user.

```sh
./installer/scripts/rebuild-j616c.sh check
./installer/scripts/rebuild-j616c.sh build
./installer/scripts/rebuild-j616c.sh package
```
