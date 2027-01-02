#!/usr/bin/env bash
# Standalone single-blob ext4 rootfs image builder for `os` (LABEL=os).
#
# Builds a clean, generic, open-source-ready ext4 image directly from a NixOS
# system toplevel (no Alpine dump, no root privileges, no loop mounts):
#   - /nix/store (full closure + optional offline devShell & sources)
#   - /nix/var/nix/profiles/system + os-registration DB
#   - /sbin/init -> /nix/var/nix/profiles/system/init
#   - /var/lib/os/commit
#   - /var/lib/os/firmware (populated on target Mac by the macOS installer)
#   - /etc/nixos (clean scrubbed flake copy for local self-improvement)
#
# Usage:
#   ./system/build-image.sh [options]
#
# Options:
#   --system <path>          NixOS system toplevel (default: builds scrubbed nixosConfigurations.oem)
#   --out <dir>              Output directory (default: ./build/os-image)
#   --with-sources           Stage ~/os/src/{linux,mesa,aura,llama.cpp} upstream source trees (without nested .git)
#   --sources-cache <dir>    Cache dir for pinned upstream source checkouts (default: ./build/src-cache)
#   --with-offline-sources   Pin devShell + offline-sources in /nix/store (implies --with-sources)
#   --with-qwen4             Pre-bake verified 38.3 GB Qwen4-35B-A3B-UD-Q4_K_XL weights into /var/lib/models/qwen4-35b-a3b
#   --qwen4-dir <dir>        Local directory containing Qwen4-35B-A3B-UD-Q4_K_XL GGUFs (implies --with-qwen4)
#   --keep-raw               Keep uncompressed os-rootfs.img alongside os-rootfs.img.zst
#   --stage1 <path>          Verify stage-1 bootloader (aura.bin / m1n1.macho)
#   --boot-bin <path>        Verify stage-2 boot.bin
#   --dry-run                Build a tiny smoke-test ext4 image (metadata only, skips /nix/store)
set -euo pipefail
# Directories created beneath the image root must also be traversable,
# even when the release operator runs with a private umask.
umask 022
unset PYTHONOPTIMIZE

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
OS_ROOT=$(cd -- "$SCRIPT_DIR/.." && pwd)
ORIG_ARGS=("$@")

SYSTEM=""
OUT_DIR="$OS_ROOT/build/os-image"
WITH_SOURCES=0
SOURCES_CACHE="$OS_ROOT/build/src-cache"
WITH_OFFLINE=0
WITH_QWEN4=0
QWEN4_DIR=""
KEEP_RAW=0
STAGE1_PATH=""
BOOT_BIN_PATH=""
DRY_RUN=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --system) SYSTEM="$2"; shift 2 ;;
    --out) OUT_DIR="$2"; shift 2 ;;
    --with-sources) WITH_SOURCES=1; shift ;;
    --sources-cache) WITH_SOURCES=1; SOURCES_CACHE="$2"; shift 2 ;;
    --with-offline-sources) WITH_OFFLINE=1; WITH_SOURCES=1; shift ;;
    --with-qwen4) WITH_QWEN4=1; shift ;;
    --qwen4-dir) WITH_QWEN4=1; QWEN4_DIR="$2"; shift 2 ;;
    --keep-raw) KEEP_RAW=1; shift ;;
    --stage1) STAGE1_PATH="$2"; shift 2 ;;
    --boot-bin) BOOT_BIN_PATH="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help)
      sed -n '2,27p' "$0"
      exit 0
      ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

need_tools() {
  local missing=0
  local tools=(mke2fs e2fsck debugfs tar zstd python3)
  [[ "$WITH_SOURCES" == "1" || -d "$OS_ROOT/.git" ]] && tools+=(git)
  for t in "${tools[@]}"; do
    if ! command -v "$t" >/dev/null 2>&1; then
      missing=1
      break
    fi
  done
  if [[ "$missing" == "1" ]]; then
    exec nix shell --inputs-from "$SCRIPT_DIR" \
      nixpkgs#e2fsprogs nixpkgs#gnutar nixpkgs#libarchive nixpkgs#zstd nixpkgs#python3 nixpkgs#git \
      -c "$0" "${ORIG_ARGS[@]}"
  fi
}

log() { printf '[build-image] %s\n' "$*" >&2; }
die() { printf '[build-image] ERROR: %s\n' "$*" >&2; exit 1; }

need_tools

OUT_DIR="$(realpath -m -- "$OUT_DIR")"
case "$OUT_DIR/" in
  "$SCRIPT_DIR/"*) die "--out ($OUT_DIR) must not reside inside flake directory $SCRIPT_DIR" ;;
esac
if [[ "$WITH_SOURCES" == "1" ]]; then
  SOURCES_CACHE="$(realpath -m -- "$SOURCES_CACHE")"
  case "$SOURCES_CACHE/" in
    "$SCRIPT_DIR/"*) die "--sources-cache ($SOURCES_CACHE) must not reside inside flake directory $SCRIPT_DIR" ;;
  esac
fi

t0=$(date +%s)

if [[ -z "$SYSTEM" ]]; then
  log "building scrubbed OEM NixOS system toplevel from $SCRIPT_DIR#nixosConfigurations.oem"
  SYSTEM=$(nix build --no-link --print-out-paths "path:$SCRIPT_DIR#nixosConfigurations.oem.config.system.build.toplevel")
else
  SYSTEM=$(readlink -f "$SYSTEM")
fi

case "$SYSTEM" in
  /nix/store/*-nixos-system-*) [[ -x "$SYSTEM/init" ]] || die "$SYSTEM has no init" ;;
  *) die "$SYSTEM is not a NixOS system toplevel" ;;
esac

# Build-time verification gates (bootloader, kernel, initrd, AI stack, firmware hygiene)
log "running build-time verification gates"
if [[ -n "$BOOT_BIN_PATH" ]]; then
  python3 "$SCRIPT_DIR/build-boot-bin.py" --installer --system "$SYSTEM" --verify "$BOOT_BIN_PATH"
fi

python3 - "$SYSTEM" "$STAGE1_PATH" <<'VERIFY_PY'
import gzip, os, re, sys
from pathlib import Path

system_dir = Path(sys.argv[1])
stage1_path = Path(sys.argv[2]) if sys.argv[2] else None

# 1. Stage 1 m1n1.macho assertions (when supplied)
if stage1_path:
    s1 = stage1_path.read_bytes()
    assert b"chosen.aurora,stage1-flavour=" in s1 or b"AURORA-S1-CFG01\x00" in s1, (
        "stage1 missing chosen.aurora,stage1-flavour or AURORA-S1-CFG01!"
    )
    assert b"STACKBOT" in s1, "stage1 missing STACKBOT sentinel!"

# 2. Toplevel kernel & initrd assertions
assert (system_dir / "kernel").exists(), f"missing {system_dir / 'kernel'}!"
assert (system_dir / "initrd").exists(), f"missing {system_dir / 'initrd'}!"
kpath = (system_dir / "kernel").resolve()
kbytes = kpath.read_bytes()
kraw = gzip.decompress(kbytes) if kbytes[:2] == b"\x1f\x8b" else kbytes
assert kraw[0x38:0x3C] == b"ARM\x64", "toplevel kernel Image is not an ARM64 Linux kernel!"
ibytes = (system_dir / "initrd").resolve().read_bytes()
if ibytes[:4] == b"\x28\xb5\x2f\xfd":
    from compression import zstd
    icpio = zstd.decompress(ibytes)
elif ibytes[:2] == b"\x1f\x8b":
    icpio = gzip.decompress(ibytes)
else:
    raise AssertionError("toplevel initrd is neither zstd nor gzip compressed!")
assert b"nvme-apple.ko" in icpio or b"nvme_apple.ko" in icpio, "toplevel initrd missing nvme-apple.ko!"
assert (
    b"appledrm.ko" in icpio
    or b"apple-drm.ko" in icpio
    or b"apple,dcp" in icpio
    or b"apple,dcp" in kraw
    or re.search(rb"apple,t[0-9]+-dcp", icpio)
    or re.search(rb"apple,t[0-9]+-dcp", kraw)
), "missing Apple DCP support in kernel/initrd!"

# 3. Firmware hygiene assertions (no proprietary Apple blobs in NixOS firmware tree; firmware_class.path intact)
fw_conf = system_dir / "etc/modprobe.d/firmware.conf"
if fw_conf.exists():
    assert "path=/var/lib/os/firmware" in fw_conf.read_text(), "modprobe.d/firmware.conf clobbers /var/lib/os/firmware!"
fw_dir = system_dir / "firmware"
if fw_dir.exists():
    for root, dirs, files in os.walk(fw_dir):
        assert "audio-tuning" not in dirs, f"Per-unit speaker tuning in store firmware: {root}"
        for fn in files:
            assert not fn.startswith((
                "brcmfmac4378", "brcmfmac4387", "brcmfmac4388",
                "brcmbt4378", "brcmbt4387", "brcmbt4388",
                "tpmtfw-", "dfrmtfw-", "ispane-", "isp_", "mesacal-", "msrk-",
            )), f"Proprietary Apple blob in store firmware: {fn}"

# 4. OEM scrubbing & AI stack assertions (never ship personal host.json users/hostname/localtime)
assert not (system_dir / "etc/hostname").exists(), (
    f"{system_dir} has a static etc/hostname! Build nixosConfigurations.oem, not a personal host.json closure."
)
assert not (system_dir / "etc/localtime").exists(), (
    f"{system_dir} has a static etc/localtime! Build nixosConfigurations.oem so os-firstboot can set timezone."
)
hm_units = list((system_dir / "etc/systemd/system").glob("home-manager-*.service"))
assert not hm_units, f"{system_dir} embeds personal Home Manager unit(s): {hm_units}"
for req_bin in ("llama-server", "llama-cli", "hex", "os-qwen", "os-touch-id", "os-lock", "pi"):
    assert (system_dir / "sw/bin" / req_bin).exists(), f"missing {system_dir / 'sw/bin' / req_bin}!"
assert (system_dir / "etc/systemd/system/aurora-sep.service").exists(), "missing aurora-sep.service in OEM system!"
assert (system_dir / "etc/os/.pi/agent/models.json").is_file(), "missing /etc/os/.pi/agent/models.json seed!"
assert (system_dir / "etc/os/.pi/agent/settings.json").is_file(), "missing /etc/os/.pi/agent/settings.json seed!"
for launcher, qml_name in (("os-qwen", "LocalAi.qml"), ("os-touch-id", "TouchIdSetup.qml")):
    txt = (system_dir / "sw/bin" / launcher).read_text()
    assert qml_name in txt, f"{launcher} missing Quickshell {qml_name} wiring!"
llama_srv = system_dir / "sw/bin/llama-server"
llama_srv_real = llama_srv.resolve()
llama_pkg = llama_srv_real.parent.parent
# Assert embedded Llama Chat UI assets exist in libllama-server-impl.so (or monolithic binary)
srv_impl_so = llama_pkg / "lib/libllama-server-impl.so"
wrapped_srv = llama_pkg / "bin/.llama-server-wrapped"
srv_ui_target = srv_impl_so if srv_impl_so.is_file() else (wrapped_srv if wrapped_srv.is_file() else llama_srv_real)
srv_bin_bytes = srv_ui_target.read_bytes()
assert b"manifest.webmanifest" in srv_bin_bytes and b"index.html" in srv_bin_bytes, (
    f"{srv_ui_target} is missing embedded Llama Chat Web UI assets (GET / would return 404)!"
)
agx_policy_so = llama_pkg / "lib/libagx_policy.so"
assert agx_policy_so.is_file(), f"missing agx-blood policy library {agx_policy_so}!"
assert b"/home/" not in agx_policy_so.read_bytes(), f"{agx_policy_so} leaks build-host /home/ path!"
for agx_so in (llama_pkg / "lib").glob("libggml-agx.so*"):
    if agx_so.is_file() and not agx_so.is_symlink():
        so_bytes = agx_so.read_bytes()
        assert b"/home/" not in so_bytes, f"{agx_so} leaks build-host /home/ path!"
        assert b"aurora_icd.aarch64.json" in so_bytes, f"{agx_so} missing mesa-aurora ICD path!"
vk_sos = [p for p in (llama_pkg / "lib").glob("libggml-vulkan.so*") if p.is_file() and not p.is_symlink()]
assert vk_sos, f"missing Honeykrisp M1-M3 fallback libggml-vulkan.so in {llama_pkg / 'lib'}!"
for vk_so in vk_sos:
    assert b"/home/" not in vk_so.read_bytes(), f"{vk_so} leaks build-host /home/ path!"
print("[build-image] verification gates PASSED")
VERIFY_PY

mkdir -p "$OUT_DIR"
[[ -z "$(find "$OUT_DIR" -mindepth 1 -print -quit)" ]] || die "choose an empty --out directory: $OUT_DIR"
# Keep the POSIX metadata stage tree on local ext4 so `--out` works seamlessly
# on external exFAT SSDs (which lack POSIX symlinks and permission bits).
WORK="$(mktemp -d "${TMPDIR:-/var/tmp}/os-image-stage.XXXXXX")"
ST="$WORK/root"
mkdir -m 0755 "$ST"
QWEN_STAGE=""
QWEN_SRC=""
cleanup_stage() {
  local rc=$?
  if [[ -n "$WORK" && -d "$WORK" ]]; then
    rm -rf "$WORK"
  fi
  if [[ -n "$QWEN_STAGE" && -d "$QWEN_STAGE" ]]; then
    rm -rf "$QWEN_STAGE"
  fi
  return "$rc"
}
trap cleanup_stage EXIT

# Standard NixOS + `os` directory layout
mkdir -p \
  "$ST/bin" "$ST/sbin" "$ST/etc/nixos" "$ST/dev" "$ST/proc" "$ST/sys" "$ST/run" "$ST/tmp" \
  "$ST/var/lib/os/secrets" "$ST/var/lib/os/ssh" \
  "$ST/var/lib/os/firmware" "$ST/var/lib/models" \
  "$ST/nix/store" "$ST/nix/var/nix/profiles" "$ST/nix/var/nix/gcroots"

chmod 1777 "$ST/tmp"
chmod 1775 "$ST/nix/store"
chmod 700 "$ST/var/lib/os/secrets" "$ST/var/lib/os/ssh"

# Profile links, init handoff, NixOS marker, committed mode
ln -s "$SYSTEM" "$ST/nix/var/nix/profiles/system-1-link"
ln -s system-1-link "$ST/nix/var/nix/profiles/system"
ln -s /nix/var/nix/profiles "$ST/nix/var/nix/gcroots/profiles"
ln -s /nix/var/nix/profiles/system/init "$ST/sbin/init"
: > "$ST/etc/NIXOS"
: > "$ST/var/lib/os/commit"

# Copy clean scrubbed flake into /etc/nixos (excluding personal/Apple-proprietary files)
log "staging clean /etc/nixos flake copy"
tar -C "$SCRIPT_DIR" \
  --exclude='./host.json' \
  --exclude='./result*' \
  --exclude='./.direnv' \
  --exclude='./macbook/firmware' \
  --exclude='./macbook/sep-firmware' \
  --exclude='./macbook/isp-dewarp/build' \
  --exclude='./j616c/firmware' \
  --exclude='./j616c/sep-firmware' \
  --exclude='./j616c/isp-dewarp/build' \
  --exclude='audio-tuning' \
  --exclude='./oobe/target' \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  -cf - . | tar -C "$ST/etc/nixos" -xf -
cp "$SCRIPT_DIR/host.example.json" "$ST/etc/nixos/host.json"

# Collect Nix closure paths
EXTRA_ROOTS=()
if [[ "$WITH_OFFLINE" == "1" ]]; then
  log "building offline devShell + source archives to include in /nix/store"
  DEV_OUT=$(nix build --no-link --print-out-paths "path:$SCRIPT_DIR#devShells.aarch64-linux.default")
  SRC_OUT=$(nix build --no-link --print-out-paths "path:$SCRIPT_DIR#packages.aarch64-linux.offline-sources")
  EXTRA_ROOTS+=("$DEV_OUT" "$SRC_OUT")
  ln -s "$DEV_OUT" "$ST/nix/var/nix/gcroots/os-devshell"
  ln -s "$SRC_OUT" "$ST/nix/var/nix/gcroots/os-offline-sources"
fi

# Stage ~/os workspace (moved into /home/<user>/os by os-oobe on first boot, with
# /etc/nixos relocated into ~/os/system):
#   - Scrubbed .git at the exact commit this image was built from (no personal config/reflogs/paths)
#   - .gitignore, AGENTS.md, README.md, experiments/, installer/ (source inputs only), and optional patches/
#   - src/{linux,mesa,aura,llama.cpp}: clean upstream source trees at pinned commits (no nested .git)
mkdir -p "$ST/var/lib/os/workspace"
[[ -f "$OS_ROOT/.gitignore" ]] && cp "$OS_ROOT/.gitignore" "$ST/var/lib/os/workspace/.gitignore"
[[ -f "$OS_ROOT/AGENTS.md" ]] && cp "$OS_ROOT/AGENTS.md" "$ST/var/lib/os/workspace/AGENTS.md"
[[ -f "$OS_ROOT/README.md" ]] && cp "$OS_ROOT/README.md" "$ST/var/lib/os/workspace/README.md"

if [[ -d "$OS_ROOT/experiments" ]]; then
  tar -C "$OS_ROOT" \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='result' \
    --exclude='result-*' \
    --exclude='*.gguf' \
    --exclude='*.key' \
    --exclude='*.ed25519' \
    -cf - experiments | tar -C "$ST/var/lib/os/workspace" -xf -
fi

if [[ -d "$OS_ROOT/patches" ]]; then
  tar -C "$OS_ROOT" \
    --exclude='*.key' \
    --exclude='*.ed25519' \
    -cf - patches | tar -C "$ST/var/lib/os/workspace" -xf -
fi

# A fresh install should be able to prepare the next installer and have a complete
# tracked working tree. Copy only source inputs, never signing keys, build dirs, or releases.
if [[ -d "$OS_ROOT/installer" ]]; then
  (
    cd "$OS_ROOT"
    tar -cf - installer/{Cargo.toml,Cargo.lock,README.md} installer/docs/*.md \
      installer/assets/*.{icns,png,svg} installer/scripts/*.{sh,py} \
      installer/crates/*/Cargo.toml installer/crates/*/src/*.rs \
      installer/crates/os-core/src/release-mldsa87.pub
  ) | tar -C "$ST/var/lib/os/workspace" -xf -
fi

if [[ -d "$OS_ROOT/.git" ]] && OS_HEAD=$(git -C "$OS_ROOT" rev-parse --verify HEAD 2>/dev/null); then
  log "staging scrubbed ~/os/.git at build commit ${OS_HEAD:0:12}"
  OS_ORIGIN=$(git -C "$OS_ROOT" config --get remote.origin.url 2>/dev/null || true)
  case "$OS_ORIGIN" in
    git@github.com:*) OS_ORIGIN="https://github.com/${OS_ORIGIN#git@github.com:}" ;;
  esac
  if [[ -z "$OS_ORIGIN" || "$OS_ORIGIN" == file://* || "$OS_ORIGIN" == */home/* || "$OS_ORIGIN" == */Users/* || "$OS_ORIGIN" == *@* ]]; then
    OS_ORIGIN="https://github.com/astaff/os.git"
  fi
  WS_GIT="$WORK/ws-git"
  git init -q -b main "$WS_GIT"
  git -C "$WS_GIT" remote add origin "$OS_ORIGIN"
  git -C "$WS_GIT" fetch -q --update-shallow "file://$OS_ROOT" "$OS_HEAD"
  git -C "$WS_GIT" update-ref refs/heads/main FETCH_HEAD
  git -C "$WS_GIT" update-ref refs/remotes/origin/main FETCH_HEAD
  git -C "$WS_GIT" symbolic-ref HEAD refs/heads/main
  git -C "$WS_GIT" read-tree HEAD
  rm -f "$WS_GIT/.git/FETCH_HEAD"
  rm -rf "$WS_GIT/.git/logs" "$WS_GIT/.git/hooks"
  mkdir -p "$WS_GIT/.git/hooks"
  mv "$WS_GIT/.git" "$ST/var/lib/os/workspace/.git"
  rm -rf "$WS_GIT"
fi

if [[ "$WITH_SOURCES" == "1" ]]; then
  mkdir -p "$ST/var/lib/os/workspace/src" "$SOURCES_CACHE"

  AURORA_SOURCES=$(nix eval --raw "path:$SCRIPT_DIR#nixosConfigurations.oem.config.system.extraDependencies" --apply 'deps: builtins.head ( builtins.filter (p: builtins.pathExists (p + "/sources.json")) deps )')

  python3 - "$SCRIPT_DIR" "$OS_ROOT" "$AURORA_SOURCES/sources.json" "$SOURCES_CACHE" "$ST/var/lib/os/workspace/src" <<'CLONE_PY'
import json, pathlib, re, shutil, subprocess, sys

script_dir = pathlib.Path(sys.argv[1])
os_root = pathlib.Path(sys.argv[2])
aurora_sources = json.loads(pathlib.Path(sys.argv[3]).read_text())
cache_dir = pathlib.Path(sys.argv[4])
dst_root = pathlib.Path(sys.argv[5])

txt = (script_dir / "llama-cpp-source.nix").read_text()
llama_owner = re.search(r'owner\s*=\s*"([^"]+)"', txt).group(1)
llama_repo = re.search(r'repo\s*=\s*"([^"]+)"', txt).group(1)
llama_rev = re.search(r'rev\s*=\s*"([^"]+)"', txt).group(1)

specs = [
    ("linux", aurora_sources["kernel-aurora"]["repository"] + ".git", aurora_sources["kernel-aurora"]["commit"]),
    ("mesa", aurora_sources["mesa-aurora"]["repository"] + ".git", aurora_sources["mesa-aurora"]["commit"]),
    ("aura", aurora_sources["aura"]["repository"] + ".git", aurora_sources["aura"]["commit"]),
    ("llama.cpp", f"https://github.com/{llama_owner}/{llama_repo}.git", llama_rev),
]

for name, url, rev in specs:
    cpath = cache_dir / name
    marker = cpath / ".pinned-rev"
    if not (cpath / ".git").is_dir() or not marker.is_file() or marker.read_text().strip() != rev:
        if cpath.exists():
            shutil.rmtree(cpath)
        cpath.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=cpath, check=True)
        subprocess.run(["git", "remote", "add", "origin", url], cwd=cpath, check=True)
        local_repo = os_root / "src" / name
        fetched_local = False
        if (local_repo / ".git").exists():
            has_rev = subprocess.run(
                ["git", "-C", str(local_repo), "cat-file", "-e", f"{rev}^{{commit}}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ).returncode == 0
            if has_rev:
                print(f"[build-image] staging {name} @ {rev[:12]} from local {local_repo} (origin -> {url})", file=sys.stderr, flush=True)
                subprocess.run(["git", "fetch", "-q", "--depth", "1", f"file://{local_repo.resolve()}", rev], cwd=cpath, check=True)
                fetched_local = True
        if not fetched_local:
            print(f"[build-image] cloning {name} ({url} @ {rev[:12]})", file=sys.stderr, flush=True)
            subprocess.run(["git", "fetch", "--depth", "1", "origin", rev], cwd=cpath, check=True)
        subprocess.run(["git", "checkout", "-q", "-B", "main", "FETCH_HEAD"], cwd=cpath, check=True)
        (cpath / ".git" / "FETCH_HEAD").unlink(missing_ok=True)
        marker.write_text(rev + "\n")
    else:
        (cpath / ".git" / "FETCH_HEAD").unlink(missing_ok=True)
        print(f"[build-image] reusing cached source checkout {name} @ {rev[:12]}", file=sys.stderr, flush=True)
    dst = dst_root / name
    shutil.copytree(cpath, dst, symlinks=True, ignore=shutil.ignore_patterns(".git", ".pinned-rev", "FETCH_HEAD"))
    assert not (dst / ".git").exists(), f"{dst} must not carry nested .git metadata!"
CLONE_PY
fi

if [[ "$WITH_QWEN4" == "1" && "$DRY_RUN" != "1" ]]; then
  log "verifying Qwen4-35B-A3B-UD-Q4_K_XL weights for /var/lib/models/qwen4-35b-a3b"
  mkdir -p "$ST/var/lib/models/qwen4-35b-a3b"
  : > "$ST/var/lib/models/qwen4-35b-a3b/verified"
  chmod 755 "$ST/var/lib/models" "$ST/var/lib/models/qwen4-35b-a3b"
  chmod 644 "$ST/var/lib/models/qwen4-35b-a3b/verified"
  QWEN4_DIR="${QWEN4_DIR:-${OS_QWEN4_DIR:-}}"
  if [[ -n "$QWEN4_DIR" ]]; then
    QWEN4_DIR="$(realpath -m -- "$QWEN4_DIR")"
  fi
  if [[ -n "$QWEN4_DIR" ]] && python3 -I -B "$SCRIPT_DIR/llm/os-qwen.py" verify --from-dir "$QWEN4_DIR"; then
    QWEN_SRC="$QWEN4_DIR"
  else
    QWEN_STAGE="$OUT_DIR/.qwen-stage"
    mkdir -p "$QWEN_STAGE"
    STAGE_ARGS=(stage --models-dir "$QWEN_STAGE")
    [[ -n "$QWEN4_DIR" ]] && STAGE_ARGS+=(--from-dir "$QWEN4_DIR")
    python3 -I -B "$SCRIPT_DIR/llm/os-qwen.py" "${STAGE_ARGS[@]}"
    QWEN_SRC="$QWEN_STAGE/qwen4-35b-a3b"
  fi
fi

if [[ "$DRY_RUN" == "1" ]]; then
  log "dry-run mode: skipping /nix/store paths (building metadata-only ext4 smoke image)"
  : > "$OUT_DIR/paths"
  : > "$ST/nix/var/nix/os-registration"
else
  log "computing Nix closure paths"
  nix-store -qR "$SYSTEM" "${EXTRA_ROOTS[@]}" | sort -u > "$OUT_DIR/paths"
  mapfile -t CLOSURE_PATHS < "$OUT_DIR/paths"
  nix-store --dump-db "${CLOSURE_PATHS[@]}" > "$ST/nix/var/nix/os-registration"
  chmod 644 "$ST/nix/var/nix/os-registration"
  log "closure has ${#CLOSURE_PATHS[@]} store paths"
fi

# Final stage-tree secret/identity hygiene gate before packing ext4 image
[[ ! -e "$ST/etc/machine-id" ]] || die "stage tree must not contain /etc/machine-id"
[[ ! -e "$ST/var/lib/iwd" ]] || die "stage tree must not contain /var/lib/iwd"
[[ ! -e "$ST/var/lib/os/secrets/user-password.hash" && ! -e "$ST/var/lib/m4max/secrets/user-password.hash" ]] || die "stage tree must not contain user-password.hash"
[[ -z "$(find "$ST/var/lib/os/ssh" "$ST/var/lib/m4max/ssh" -mindepth 1 -print -quit 2>/dev/null)" ]] || die "stage tree must not contain pre-generated SSH host keys"
[[ -z "$(find "$ST/etc/nixos" \( -name '__pycache__' -o -name '*.pyc' \) -print -quit 2>/dev/null)" ]] || die "stage tree /etc/nixos must not contain __pycache__ or .pyc files"
if [[ -d "$ST/var/lib/os/workspace/src" ]]; then
  [[ -z "$(find "$ST/var/lib/os/workspace/src" -name '.git' -print -quit 2>/dev/null)" ]] || die "stage tree workspace/src must not contain nested .git metadata"
fi
if [[ -d "$ST/var/lib/os/workspace/.git" ]]; then
  python3 - "$ST/var/lib/os/workspace/.git" <<'GIT_HYGIENE_PY'
import pathlib, sys
git_dir = pathlib.Path(sys.argv[1])
for p in git_dir.rglob("*"):
    if p.is_file() and not p.is_symlink() and "objects" not in p.parts:
        b = p.read_bytes()
        for pat in (b"file://", b"/home/", b"/Users/"):
            assert pat not in b, f"{p} leaked local path ({pat.decode()})!"
GIT_HYGIENE_PY
fi

# Build combined pax tar for mke2fs -d in-place (avoids doubling 11+ GiB on disk)
log "packing rootfs archive"
(
  cd "$ST"
  tar --numeric-owner --owner=0 --group=0 --format=pax --exclude='./nix/store' -cf "$OUT_DIR/rootfs.tar" .
  tar --numeric-owner --owner=0 --group=30000 --format=pax --no-recursion -rf "$OUT_DIR/rootfs.tar" ./nix/store
)
rm -rf "$WORK"
WORK=""

if [[ -n "$QWEN_SRC" ]]; then
  mapfile -t QWEN_FILES < <(python3 -I -B "$SCRIPT_DIR/llm/os-qwen.py" files)
  tar -C "$QWEN_SRC" --numeric-owner --owner=0 --group=0 --mode=0644 --format=pax \
    --transform='s|^|./var/lib/models/qwen4-35b-a3b/|' \
    -rf "$OUT_DIR/rootfs.tar" "${QWEN_FILES[@]}"
  if [[ -n "$QWEN_STAGE" ]]; then
    rm -rf "$QWEN_STAGE"
    QWEN_STAGE=""
  fi
fi

if [[ -s "$OUT_DIR/paths" ]]; then
  sed 's|^/|./|' "$OUT_DIR/paths" > "$OUT_DIR/paths.rel"
  tar -C / --numeric-owner --owner=0 --group=0 --format=pax -rf "$OUT_DIR/rootfs.tar" -T "$OUT_DIR/paths.rel"
  rm -f "$OUT_DIR/paths.rel"
fi

# Size ext4 image tightly (18% metadata headroom for standard closures, capped to
# 5% + 2 GiB when bundling 51.6 GB of flat GGUF shards, plus 256 MiB rounded to 4 MiB)
TAR_BYTES=$(stat -c '%s' "$OUT_DIR/rootfs.tar")
IMG_BYTES=$(python3 -c "import math; t = $TAR_BYTES; slack = min(int(t * 0.18), int(t * 0.05) + 2147483648); b = t + slack + 268435456; print(math.ceil(b / 4194304) * 4194304)")
log "creating ext4 image LABEL=os ($((IMG_BYTES / 1048576)) MiB)"

truncate -s "$IMG_BYTES" "$OUT_DIR/os-rootfs.img"
mke2fs -q -F -t ext4 -L os -b 4096 -E root_owner=0:0 -d "$OUT_DIR/rootfs.tar" "$OUT_DIR/os-rootfs.img"
rm -f "$OUT_DIR/rootfs.tar"

log "running e2fsck -fn"
e2fsck -fn "$OUT_DIR/os-rootfs.img" > "$OUT_DIR/e2fsck.txt" 2>&1 || { cat "$OUT_DIR/e2fsck.txt"; die "e2fsck failed"; }

# Sanity-check critical symlinks inside the image (system-1-link is a slow symlink; /sbin/init is a fast symlink)
[[ "$(debugfs -R 'cat /nix/var/nix/profiles/system-1-link' "$OUT_DIR/os-rootfs.img" 2>/dev/null)" == "$SYSTEM" ]] \
  || die "system-1-link mismatch inside image"
debugfs -R 'stat /sbin/init' "$OUT_DIR/os-rootfs.img" 2>/dev/null | grep -q 'Fast link dest: "/nix/var/nix/profiles/system/init"' \
  || die "/sbin/init mismatch inside image"
for dir in / /etc /var /var/lib /nix /nix/var /nix/var/nix /nix/var/nix/profiles /sbin; do
  info=$(LC_ALL=C debugfs -R "stat $dir" "$OUT_DIR/os-rootfs.img" 2>/dev/null)
  grep -Eq 'Type: directory +Mode: +0755 ' <<<"$info" &&
    grep -Eq 'User: +0 +Group: +0 ' <<<"$info" || die "expected root:root 0755 on $dir in image"
done

RAW_SHA=$(sha256sum "$OUT_DIR/os-rootfs.img" | cut -d' ' -f1)

log "compressing with zstd -T0 -3 -> os-rootfs.img.zst"
zstd -T0 -3 -f "$OUT_DIR/os-rootfs.img" -o "$OUT_DIR/os-rootfs.img.zst"
ZST_SHA=$(sha256sum "$OUT_DIR/os-rootfs.img.zst" | cut -d' ' -f1)
ZST_BYTES=$(stat -c '%s' "$OUT_DIR/os-rootfs.img.zst")

if [[ "$KEEP_RAW" != "1" ]]; then
  rm -f "$OUT_DIR/os-rootfs.img"
fi

SECS=$(( $(date +%s) - t0 ))
python3 - "$OUT_DIR/os-rootfs.json" "$BOOT_BIN_PATH" "$STAGE1_PATH" <<PY
import hashlib, json, sys

def digest(path):
    if path:
        with open(path, "rb") as f:
            return hashlib.file_digest(f, "sha256").hexdigest()

with_qwen = $([[ "$WITH_QWEN4" == "1" ]] && echo "True" || echo "False")
meta = {
  "label": "os",
  "toplevel": "$SYSTEM",
  "boot_sha256": digest(sys.argv[2]),
  "stage1_sha256": digest(sys.argv[3]),
  "raw_bytes": $IMG_BYTES,
  "raw_sha256": "$RAW_SHA",
  "zst_file": "os-rootfs.img.zst",
  "zst_bytes": $ZST_BYTES,
  "zst_sha256": "$ZST_SHA",
  "weights_included": with_qwen,
  "qwen4_bundled": with_qwen,
  "hex_bundled": True,
  "touchid_enabled": True,
  "offline_sources_included": $([[ "$WITH_OFFLINE" == "1" ]] && echo "True" || echo "False"),
  "dry_run": $([[ "$DRY_RUN" == "1" ]] && echo "True" || echo "False"),
  "build_seconds": $SECS,
}
if with_qwen:
    meta["weights_model"] = "qwen4-35b-a3b-ud-q4_k_xl"
json.dump(meta, open(sys.argv[1], "w"), indent=2)
open(sys.argv[1], "a").write("\n")
PY

log "DONE in ${SECS}s: $OUT_DIR/os-rootfs.img.zst ($((ZST_BYTES / 1048576)) MiB, sha256=$ZST_SHA)"
