#!/usr/bin/env bash
# Standalone single-blob ext4 rootfs image builder for `os` (LABEL=os).
#
# Builds a clean, generic, open-source-ready ext4 image directly from a NixOS
# system toplevel (no Alpine dump, no root privileges, no loop mounts):
#   - /nix/store (full closure + optional offline devShell & sources)
#   - /nix/var/nix/profiles/system + m4max-registration DB
#   - /sbin/init -> /nix/var/nix/profiles/system/init
#   - /var/lib/m4max/commit (native NixOS boot, no Alpine trial tmpfs)
#   - /var/lib/os/firmware (populated on target Mac by the macOS installer)
#   - /var/lib/models/inkling (populated with --with-weights or by the installer)
#   - /etc/nixos (clean scrubbed flake copy for local self-improvement via pi + Inkling)
#
# Usage:
#   ./system/build-image.sh [options]
#
# Options:
#   --system <path>          NixOS system toplevel (default: /run/current-system or builds flake)
#   --out <dir>              Output directory (default: ./build/os-image)
#   --with-weights           Include Inkling-2-Mini GGUFs (~18.7 GB) inside /var/lib/models/inkling
#   --weights-dir <dir>      Copy weights from a local dir instead of building .#inkling-models
#   --with-sources           Stage ~/os workspace (AGENTS.md, README.md, real upstream git clones: linux/mesa/aura/llama.cpp)
#   --sources-cache <dir>    Cache dir for upstream git clones (default: ./build/src-cache)
#   --with-offline-sources   Pin devShell + Mesa Rust cache in /nix/store (implies --with-sources)
#   --keep-raw               Keep uncompressed os-rootfs.img alongside os-rootfs.img.zst
#   --bundle                 Also pack a single self-extracting macOS installer bundle (os-installer-j616c.run)
#   --stage1 <path>          Embed stage-1 bootloader (aura.bin / m1n1.macho) into the .run bundle
#   --boot-bin <path>        Embed stage-2 boot.bin into the .run bundle
#   --repack-bundle <run>    Fast-repack stub + installer + stage1 + boot-bin onto an existing .run bundle
#   --dry-run                Build a tiny smoke-test ext4 image (metadata only, skips /nix/store)
set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
OS_ROOT=$(cd -- "$SCRIPT_DIR/.." && pwd)
ORIG_ARGS=("$@")

SYSTEM=""
OUT_DIR="$OS_ROOT/build/os-image"
WITH_WEIGHTS=0
WEIGHTS_DIR=""
WITH_SOURCES=0
SOURCES_CACHE="$OS_ROOT/build/src-cache"
WITH_OFFLINE=0
KEEP_RAW=0
MAKE_BUNDLE=0
STAGE1_PATH=""
BOOT_BIN_PATH=""
REPACK_FROM=""
DRY_RUN=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --system) SYSTEM="$2"; shift 2 ;;
    --out) OUT_DIR="$2"; shift 2 ;;
    --with-weights) WITH_WEIGHTS=1; shift ;;
    --weights-dir) WITH_WEIGHTS=1; WEIGHTS_DIR="$2"; shift 2 ;;
    --with-sources) WITH_SOURCES=1; shift ;;
    --sources-cache) WITH_SOURCES=1; SOURCES_CACHE="$2"; shift 2 ;;
    --with-offline-sources) WITH_OFFLINE=1; WITH_SOURCES=1; shift ;;
    --keep-raw) KEEP_RAW=1; shift ;;
    --bundle) MAKE_BUNDLE=1; shift ;;
    --stage1) STAGE1_PATH="$2"; shift 2 ;;
    --boot-bin) BOOT_BIN_PATH="$2"; shift 2 ;;
    --repack-bundle) MAKE_BUNDLE=1; REPACK_FROM="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help)
      sed -n '2,25p' "$0"
      exit 0
      ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

need_tools() {
  local missing=0
  for t in mke2fs e2fsck debugfs bsdtar zstd python3; do
    if ! command -v "$t" >/dev/null 2>&1; then
      missing=1
      break
    fi
  done
  if [[ "$missing" == "1" ]]; then
    exec nix shell --inputs-from "$SCRIPT_DIR" \
      nixpkgs#e2fsprogs nixpkgs#libarchive nixpkgs#zstd nixpkgs#python3 \
      -c "$0" "${ORIG_ARGS[@]}"
  fi
}

log() { printf '[build-image] %s\n' "$*" >&2; }
die() { printf '[build-image] ERROR: %s\n' "$*" >&2; exit 1; }

need_tools

pack_bundle() {
  local man_file="$1"
  local img_src="$2"
  local img_src_offset="$3"
  local out_bundle="$4"
  local tmp_bundle="${out_bundle}.tmp"

  log "packing single-file self-extracting macOS bundle -> $out_bundle"
  python3 - "$OS_ROOT/installer/macos-install.py" "$man_file" "$img_src" "$img_src_offset" "$tmp_bundle" "$STAGE1_PATH" "$BOOT_BIN_PATH" <<'PY'
import os, sys, shutil
from pathlib import Path

inst_path, man_path, img_path = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
img_src_off = int(sys.argv[4])
out_path = Path(sys.argv[5])
stage1_arg, boot_arg = sys.argv[6], sys.argv[7]

inst_bytes = inst_path.read_bytes()
man_bytes = man_path.read_bytes()
s1_bytes = Path(stage1_arg).read_bytes() if stage1_arg else b""
bb_bytes = Path(boot_arg).read_bytes() if boot_arg else b""

def make_stub(
    inst_off: int, inst_len: int,
    man_off: int, man_len: int,
    s1_off: int, s1_len: int,
    bb_off: int, bb_len: int,
    img_off: int,
) -> bytes:
    stub = f"""#!/bin/sh
# Self-extracting single-file macOS installer bundle for `os` (M4 Max / J616c).
# Zero-argument macOS install (into free space after shrunken APFS):
#   sudo sh os-installer-j616c.run
# Inspect embedded manifest:
#   sh os-installer-j616c.run --info
set -eu
SELF="$0"
case "$SELF" in
  /*) ;;
  *) SELF="$(pwd)/$SELF" ;;
esac

INST_OFF={inst_off:012d}
INST_LEN={inst_len:012d}
MAN_OFF={man_off:012d}
MAN_LEN={man_len:012d}
S1_OFF={s1_off:012d}
S1_LEN={s1_len:012d}
BB_OFF={bb_off:012d}
BB_LEN={bb_len:012d}
IMG_OFF={img_off:012d}

TMPDIR_OS="$(mktemp -d /tmp/os-bundle.XXXXXX)"
trap 'rm -rf "$TMPDIR_OS"' EXIT INT TERM

python3 - "$SELF" "$TMPDIR_OS" \
  "$INST_OFF" "$INST_LEN" "$MAN_OFF" "$MAN_LEN" \
  "$S1_OFF" "$S1_LEN" "$BB_OFF" "$BB_LEN" <<'EXTRACT_PY'
import os, sys
self_path, out_dir = sys.argv[1], sys.argv[2]
ioff, ilen, moff, mlen, s1off, s1len, bboff, bblen = map(int, sys.argv[3:11])
with open(self_path, "rb") as f:
    f.seek(ioff); open(os.path.join(out_dir, "macos-install.py"), "wb").write(f.read(ilen))
    f.seek(moff); open(os.path.join(out_dir, "os-rootfs.json"), "wb").write(f.read(mlen))
    if s1len > 0:
        f.seek(s1off); open(os.path.join(out_dir, "m1n1.macho"), "wb").write(f.read(s1len))
    if bblen > 0:
        f.seek(bboff); open(os.path.join(out_dir, "boot.bin"), "wb").write(f.read(bblen))
EXTRACT_PY

if [ "${{1:-}}" = "--info" ]; then
  cat "$TMPDIR_OS/os-rootfs.json"
  echo ""
  exit 0
fi

EXTRA_ARGS=""
if [ "$S1_LEN" -gt 0 ]; then
  set -- --stage1 "$TMPDIR_OS/m1n1.macho" "$@"
fi
if [ "$BB_LEN" -gt 0 ]; then
  set -- --boot-bin "$TMPDIR_OS/boot.bin" "$@"
fi

exec python3 "$TMPDIR_OS/macos-install.py" \
  --image "$SELF" \
  --image-offset "$IMG_OFF" \
  --manifest "$TMPDIR_OS/os-rootfs.json" \
  "$@"
exit 0
# === BINARY PAYLOAD FOLLOWS ===
"""
    return stub.encode("utf-8")

stub_len = len(make_stub(0, 0, 0, 0, 0, 0, 0, 0, 0))
inst_off = stub_len
man_off = inst_off + len(inst_bytes)
s1_off = man_off + len(man_bytes)
bb_off = s1_off + len(s1_bytes)
img_off = bb_off + len(bb_bytes)
stub_bytes = make_stub(
    inst_off, len(inst_bytes),
    man_off, len(man_bytes),
    s1_off, len(s1_bytes),
    bb_off, len(bb_bytes),
    img_off,
)
assert len(stub_bytes) == stub_len

with out_path.open("wb") as out:
    out.write(stub_bytes)
    out.write(inst_bytes)
    out.write(man_bytes)
    if s1_bytes:
        out.write(s1_bytes)
    if bb_bytes:
        out.write(bb_bytes)
    with img_path.open("rb") as img:
        if img_src_off:
            img.seek(img_src_off)
        shutil.copyfileobj(img, out, length=8 * 1024 * 1024)

os.chmod(out_path, 0o755)
print(
    f"[build-image] bundle written: {out_path} ({out_path.stat().st_size / 1048576:.1f} MiB, "
    f"stage1={len(s1_bytes)}B, boot_bin={len(bb_bytes)}B, img_off={img_off})"
)
PY
  mv -f "$tmp_bundle" "$out_bundle"
  BUNDLE_SHA=$(sha256sum "$out_bundle" | cut -d' ' -f1)
  printf '%s  %s\n' "$BUNDLE_SHA" "$(basename "$out_bundle")" > "${out_bundle}.sha256"
  log "SINGLE-FILE BUNDLE READY: $out_bundle (sha256=$BUNDLE_SHA)"
}

if [[ -n "$REPACK_FROM" ]]; then
  [[ -f "$REPACK_FROM" ]] || die "Bundle not found for --repack-bundle: $REPACK_FROM"
  mkdir -p "$OUT_DIR"
  OLD_IMG_OFF=$(head -n 60 "$REPACK_FROM" | grep -m1 '^IMG_OFF=' | cut -d= -f2 | sed 's/^0*//')
  sh "$REPACK_FROM" --info > "$OUT_DIR/os-rootfs.json"
  pack_bundle "$OUT_DIR/os-rootfs.json" "$REPACK_FROM" "$OLD_IMG_OFF" "$OUT_DIR/os-installer-j616c.run"
  exit 0
fi

t0=$(date +%s)

if [[ -z "$SYSTEM" ]]; then
  if [[ -L /run/current-system ]]; then
    SYSTEM=$(readlink -f /run/current-system)
    log "using running system toplevel: $SYSTEM"
  else
    log "building NixOS system toplevel from $SCRIPT_DIR#nixosConfigurations.j616c"
    SYSTEM=$(nix build --no-link --print-out-paths "path:$SCRIPT_DIR#nixosConfigurations.j616c.config.system.build.toplevel")
  fi
else
  SYSTEM=$(readlink -f "$SYSTEM")
fi

case "$SYSTEM" in
  /nix/store/*-nixos-system-*) [[ -x "$SYSTEM/init" ]] || die "$SYSTEM has no init" ;;
  *) die "$SYSTEM is not a NixOS system toplevel" ;;
esac

# Part 4 build-time verification gates (bootloader, kernel config, AI stack, firmware hygiene)
log "running Part 4 build-time verification gates"
python3 - "$SYSTEM" "$STAGE1_PATH" "$BOOT_BIN_PATH" \
  "$SCRIPT_DIR/j616c/kernel/recipe-aurora-j616c-aop-audio.config" <<'VERIFY_PY'
import gzip, os, struct, subprocess, sys
from pathlib import Path

system_dir = Path(sys.argv[1])
stage1_path = Path(sys.argv[2]) if sys.argv[2] else None
boot_bin_path = Path(sys.argv[3]) if sys.argv[3] else None

# 1. Stage 1 m1n1.macho assertions (when supplied)
if stage1_path:
    s1 = stage1_path.read_bytes()
    assert b"chosen.aurora,stage1-flavour=dev" in s1, "stage1 missing chosen.aurora,stage1-flavour=dev!"
    assert b"STACKBOT" in s1, "stage1 missing STACKBOT sentinel!"

# 2. Stage 2 boot.bin assertions (when supplied)
if boot_bin_path:
    bb = boot_bin_path.read_bytes()
    fdt_off = -1
    fdt_size = 0
    pos = 0
    while True:
        off = bb.find(b"\xd0\x0d\xfe\xed", pos)
        assert off >= 0, "FDT magic missing in boot.bin!"
        if off % 4 == 0 and off + 40 <= len(bb):
            ts, od, _, _, ver = struct.unpack_from(">IIIII", bb, off + 4)
            if 40 <= od < ts and 16 <= ver <= 17 and off + ts <= len(bb):
                fdt_off, fdt_size = off, ts
                break
        pos = off + 1
    assert b"FDT: GPU: T6041" in bb[:fdt_off], "aura built without ESP_STAGE2=1!"
    assert b"71F140DC-F18D-31B3-9772-537A5CC8400D" in bb[:fdt_off], "aura missing 27.2.1 DCP UUID!"
    assert bb[fdt_off + fdt_size : fdt_off + fdt_size + 3] == b"\x1f\x8b\x08", "Padding between FDT and Image.gz!"
    kraw = gzip.decompress(bb[fdt_off + fdt_size :])
    assert b"71F140DC-F18D-31B3-9772-537A5CC8400D" in kraw, "kernel in boot.bin missing 27.2.1 DCP UUID!"

# 3. Kernel config & 27.2.1 DCP UUID assertions (from toplevel kernel)
kcfg = None
if (system_dir / "kernel").exists():
    kpath = (system_dir / "kernel").resolve()
    kdir = kpath.parent
    if (kdir / "config").is_file():
        kcfg = (kdir / "config").read_text(errors="ignore")
    kbytes = kpath.read_bytes()
    kraw = gzip.decompress(kbytes) if kbytes[:2] == b"\x1f\x8b" else kbytes
    assert b"71F140DC-F18D-31B3-9772-537A5CC8400D" in kraw, "toplevel kernel Image missing 27.2.1 DCP UUID!"
if kcfg is not None:
    audio = Path(sys.argv[4]).read_text().splitlines()
    settings = set(kcfg.splitlines())
    for req in (
        *(line for line in audio if line.startswith("CONFIG_")),
        "CONFIG_ARM64_CTXR_EXECMEM=y",
        "CONFIG_BRCMFMAC=m",
        "CONFIG_BT_HCIBCM4377=m",
        "CONFIG_BT_RFCOMM=y",
        "CONFIG_BT_RFCOMM_TTY=y",
        "CONFIG_EXFAT_FS=m",
        "CONFIG_APPLE_CLPC=y",
        "CONFIG_DRM_ASAHI=y",
        "CONFIG_DRM_ASAHI_G16=y",
        "CONFIG_DRM_APPLE=y",
        "CONFIG_DRM_APPLE_AUDIO=y",
        "CONFIG_TYPEC_DP_ALTMODE=y",
        "CONFIG_DRM_AUX_HPD_BRIDGE=y",
        "CONFIG_MUX_APPLE_DPXBAR=y",
        "CONFIG_ZRAM=m",
        "CONFIG_ZRAM_BACKEND_ZSTD=y",
    ):
        assert req in settings, f"kernel config missing {req}!"

# 4. Firmware hygiene assertions (no proprietary Apple blobs in NixOS firmware tree; firmware_class.path intact)
fw_conf = system_dir / "etc/modprobe.d/firmware.conf"
if fw_conf.exists():
    assert "path=/var/lib/os/firmware" in fw_conf.read_text(), "modprobe.d/firmware.conf clobbers /var/lib/os/firmware!"
fw_dir = system_dir / "firmware"
if fw_dir.exists():
    for root, dirs, files in os.walk(fw_dir):
        assert "audio-tuning" not in dirs, f"Per-unit speaker tuning in store firmware: {root}"
        for fn in files:
            assert not fn.startswith(("brcmfmac4388", "brcmbt4388", "isp_2224", "mesacal-", "msrk-")), f"Proprietary Apple blob in store firmware: {fn}"

# 5. AI stack assertions
llama_srv = system_dir / "sw/bin/llama-server"
assert llama_srv.exists(), f"missing {llama_srv}!"
print("[build-image] Part 4 verification gates PASSED")
VERIFY_PY

rm -rf "$OUT_DIR"
mkdir -p "$OUT_DIR/stage"
ST="$OUT_DIR/stage"

# Standard NixOS + `os` directory layout
mkdir -p \
  "$ST/bin" "$ST/sbin" "$ST/etc/nixos" "$ST/dev" "$ST/proc" "$ST/sys" "$ST/run" "$ST/tmp" \
  "$ST/var/lib/m4max/secrets" "$ST/var/lib/m4max/ssh" \
  "$ST/var/lib/os/firmware" "$ST/var/lib/models/inkling" \
  "$ST/nix/store" "$ST/nix/var/nix/profiles" "$ST/nix/var/nix/gcroots"

chmod 1777 "$ST/tmp"
chmod 1775 "$ST/nix/store"
chmod 700 "$ST/var/lib/m4max/secrets" "$ST/var/lib/m4max/ssh"

# Profile links, init handoff, NixOS marker, committed mode (no Alpine trial tmpfs)
ln -s "$SYSTEM" "$ST/nix/var/nix/profiles/system-1-link"
ln -s system-1-link "$ST/nix/var/nix/profiles/system"
ln -s /nix/var/nix/profiles "$ST/nix/var/nix/gcroots/profiles"
ln -s /nix/var/nix/profiles/system/init "$ST/sbin/init"
: > "$ST/etc/NIXOS"
: > "$ST/var/lib/m4max/commit"

# Copy clean scrubbed flake into /etc/nixos (excluding personal/Apple-proprietary files)
log "staging clean /etc/nixos flake copy"
tar -C "$SCRIPT_DIR" \
  --exclude='./host.json' \
  --exclude='./authorized_keys.pub' \
  --exclude='./user-profile.json' \
  --exclude='./j616c/ids.nix' \
  --exclude='./j616c/firmware' \
  --exclude='./j616c/sep-firmware' \
  --exclude='./j616c/isp_2224_01XX.dat' \
  --exclude='audio-tuning' \
  --exclude='./oobe/target' \
  --exclude='*/__pycache__' \
  -cf - . | tar -C "$ST/etc/nixos" -xf -
cp "$SCRIPT_DIR/host.example.json" "$ST/etc/nixos/host.json"

# Collect Nix closure paths
EXTRA_ROOTS=()
if [[ "$WITH_OFFLINE" == "1" ]]; then
  log "building offline devShell + Mesa Rust cache to include in /nix/store"
  DEV_OUT=$(nix build --no-link --print-out-paths "path:$SCRIPT_DIR#devShells.aarch64-linux.default")
  RUST_CACHE_OUT=$(nix build --no-link --print-out-paths "path:$SCRIPT_DIR#packages.aarch64-linux.mesa-rust-cache")
  EXTRA_ROOTS+=("$DEV_OUT" "$RUST_CACHE_OUT")
  ln -s "$DEV_OUT" "$ST/nix/var/nix/gcroots/os-devshell"
  ln -s "$RUST_CACHE_OUT" "$ST/nix/var/nix/gcroots/os-mesa-rust-cache"
fi

# Stage ~/os workspace (moved into /home/<user>/os by os-oobe on first boot):
#   - AGENTS.md & README.md
#   - src/{linux,mesa,aura,llama.cpp}: real shallow upstream git clones at exact pinned commits
if [[ "$WITH_SOURCES" == "1" ]]; then
  mkdir -p "$ST/var/lib/os/workspace/src" "$SOURCES_CACHE"
  [[ -f "$OS_ROOT/AGENTS.md" ]] && cp "$OS_ROOT/AGENTS.md" "$ST/var/lib/os/workspace/AGENTS.md"
  [[ -f "$OS_ROOT/README.md" ]] && cp "$OS_ROOT/README.md" "$ST/var/lib/os/workspace/README.md"

  python3 - "$SCRIPT_DIR" "$SOURCES_CACHE" "$ST/var/lib/os/workspace/src" <<'CLONE_PY'
import json, pathlib, re, shutil, subprocess, sys

script_dir = pathlib.Path(sys.argv[1])
cache_dir = pathlib.Path(sys.argv[2])
dst_root = pathlib.Path(sys.argv[3])

def parse_nix_pin(path: pathlib.Path):
    txt = path.read_text()
    owner = re.search(r'owner\s*=\s*"([^"]+)"', txt).group(1)
    repo = re.search(r'repo\s*=\s*"([^"]+)"', txt).group(1)
    rev = re.search(r'rev\s*=\s*"([^"]+)"', txt).group(1)
    return owner, repo, rev

k = json.loads((script_dir / "j616c/kernel/kernel.json").read_text())
specs = [
    ("linux", k["owner"], k["repo"], k["base"], None),
    ("mesa", *parse_nix_pin(script_dir / "mesa-aurora/source.nix"), None),
    ("aura", *parse_nix_pin(script_dir / "aura-source.nix"), None),
    ("llama.cpp", *parse_nix_pin(script_dir / "llama-cpp-source.nix"), None),
]

for name, owner, repo, rev, patch in specs:
    url = f"https://github.com/{owner}/{repo}.git"
    cpath = cache_dir / name
    marker = cpath / ".pinned-rev"
    want_marker = f"{rev}:{patch.name if patch else ''}"
    if not (cpath / ".git").is_dir() or not marker.is_file() or marker.read_text().strip() != want_marker:
        if cpath.exists():
            shutil.rmtree(cpath)
        cpath.mkdir(parents=True)
        print(f"[build-image] cloning {name} ({url} @ {rev[:12]})", file=sys.stderr, flush=True)
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=cpath, check=True)
        subprocess.run(["git", "remote", "add", "origin", url], cwd=cpath, check=True)
        subprocess.run(["git", "fetch", "--depth", "1", "origin", rev], cwd=cpath, check=True)
        subprocess.run(["git", "checkout", "-q", "-B", "main", "FETCH_HEAD"], cwd=cpath, check=True)
        if patch and patch.is_file():
            subprocess.run(
                ["git", "-c", "user.name=os", "-c", "user.email=os@localhost", "am", "-q", str(patch)],
                cwd=cpath, check=True,
            )
        marker.write_text(want_marker + "\n")
    else:
        print(f"[build-image] reusing cached git clone {name} @ {rev[:12]}", file=sys.stderr, flush=True)
    dst = dst_root / name
    shutil.copytree(cpath, dst, symlinks=True, ignore=shutil.ignore_patterns(".pinned-rev"))
CLONE_PY
fi

if [[ "$DRY_RUN" == "1" ]]; then
  log "dry-run mode: skipping /nix/store paths (building metadata-only ext4 smoke image)"
  : > "$OUT_DIR/paths"
  : > "$ST/nix/var/nix/m4max-registration"
else
  log "computing Nix closure paths"
  nix-store -qR "$SYSTEM" "${EXTRA_ROOTS[@]}" | sort -u > "$OUT_DIR/paths"
  nix-store --dump-db $(cat "$OUT_DIR/paths") > "$ST/nix/var/nix/m4max-registration"
  chmod 644 "$ST/nix/var/nix/m4max-registration"
  log "closure has $(wc -l < "$OUT_DIR/paths") store paths"
fi

# Optionally bundle Inkling-2-Mini weights into /var/lib/models/inkling/
WEIGHTS_INCLUDED="False"
if [[ "$WITH_WEIGHTS" == "1" ]]; then
  if [[ -z "$WEIGHTS_DIR" ]]; then
    log "fetching/building Inkling-2-Mini weights via $SCRIPT_DIR#packages.aarch64-linux.inkling-models"
    WEIGHTS_DIR=$(nix build --no-link --print-out-paths "$SCRIPT_DIR#packages.aarch64-linux.inkling-models")
  fi
  log "staging Inkling weights from $WEIGHTS_DIR -> /var/lib/models/inkling/"
  cp -L "$WEIGHTS_DIR"/*.gguf "$ST/var/lib/models/inkling/"
  WEIGHTS_INCLUDED="True"
fi

# Build combined pax tar for mke2fs -d in-place (avoids doubling 11+ GiB on disk)
log "packing rootfs archive"
(
  cd "$ST"
  tar --numeric-owner --owner=0 --group=0 --format=pax --exclude='./nix/store' -cf "$OUT_DIR/rootfs.tar" .
  tar --numeric-owner --owner=0 --group=30000 --format=pax --no-recursion -rf "$OUT_DIR/rootfs.tar" ./nix/store
)

if [[ -s "$OUT_DIR/paths" ]]; then
  sed 's|^/|./|' "$OUT_DIR/paths" > "$OUT_DIR/paths.rel"
  tar -C / --numeric-owner --owner=0 --group=0 --format=pax -rf "$OUT_DIR/rootfs.tar" -T "$OUT_DIR/paths.rel"
  rm -f "$OUT_DIR/paths.rel"
fi

# Size ext4 image tightly (tar size * 1.18 + 256 MiB headroom, rounded up to 4 MiB)
TAR_BYTES=$(stat -c '%s' "$OUT_DIR/rootfs.tar")
IMG_BYTES=$(python3 -c "import math; b = int($TAR_BYTES * 1.18) + 268435456; print(math.ceil(b / 4194304) * 4194304)")
log "creating ext4 image LABEL=os ($((IMG_BYTES / 1048576)) MiB)"

truncate -s "$IMG_BYTES" "$OUT_DIR/os-rootfs.img"
mke2fs -q -F -t ext4 -L os -b 4096 -E root_owner=0:0 -d "$OUT_DIR/rootfs.tar" "$OUT_DIR/os-rootfs.img"
rm -f "$OUT_DIR/rootfs.tar" "$ST/nix/var/nix/m4max-registration"
rm -rf "$ST"

log "running e2fsck -fn"
e2fsck -fn "$OUT_DIR/os-rootfs.img" > "$OUT_DIR/e2fsck.txt" 2>&1 || { cat "$OUT_DIR/e2fsck.txt"; die "e2fsck failed"; }

# Sanity-check critical symlinks inside the image (system-1-link is a slow symlink; /sbin/init is a fast symlink)
[[ "$(debugfs -R 'cat /nix/var/nix/profiles/system-1-link' "$OUT_DIR/os-rootfs.img" 2>/dev/null)" == "$SYSTEM" ]] \
  || die "system-1-link mismatch inside image"
debugfs -R 'stat /sbin/init' "$OUT_DIR/os-rootfs.img" 2>/dev/null | grep -q 'Fast link dest: "/nix/var/nix/profiles/system/init"' \
  || die "/sbin/init mismatch inside image"

RAW_SHA=$(sha256sum "$OUT_DIR/os-rootfs.img" | cut -d' ' -f1)

log "compressing with zstd -T0 -3 -> os-rootfs.img.zst"
zstd -T0 -3 -f "$OUT_DIR/os-rootfs.img" -o "$OUT_DIR/os-rootfs.img.zst"
ZST_SHA=$(sha256sum "$OUT_DIR/os-rootfs.img.zst" | cut -d' ' -f1)
ZST_BYTES=$(stat -c '%s' "$OUT_DIR/os-rootfs.img.zst")

if [[ "$KEEP_RAW" != "1" ]]; then
  rm -f "$OUT_DIR/os-rootfs.img"
fi

SECS=$(( $(date +%s) - t0 ))
python3 - "$OUT_DIR/os-rootfs.json" <<PY
import json, sys
json.dump({
  "label": "os",
  "toplevel": "$SYSTEM",
  "raw_bytes": $IMG_BYTES,
  "raw_sha256": "$RAW_SHA",
  "zst_file": "os-rootfs.img.zst",
  "zst_bytes": $ZST_BYTES,
  "zst_sha256": "$ZST_SHA",
  "weights_included": $WEIGHTS_INCLUDED,
  "offline_sources_included": $([[ "$WITH_OFFLINE" == "1" ]] && echo "True" || echo "False"),
  "dry_run": $([[ "$DRY_RUN" == "1" ]] && echo "True" || echo "False"),
  "build_seconds": $SECS,
}, open(sys.argv[1], "w"), indent=2)
PY

log "DONE in ${SECS}s: $OUT_DIR/os-rootfs.img.zst ($((ZST_BYTES / 1048576)) MiB, sha256=$ZST_SHA)"

if [[ "$MAKE_BUNDLE" == "1" ]]; then
  pack_bundle "$OUT_DIR/os-rootfs.json" "$OUT_DIR/os-rootfs.img.zst" 0 "$OUT_DIR/os-installer-j616c.run"
  rm -f "$OUT_DIR/os-rootfs.img.zst"
fi
