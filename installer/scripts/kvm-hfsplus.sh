#!/usr/bin/env bash
set -euo pipefail
umask 022

# Unprivileged hardware-accelerated KVM HFS+ block-device helper for Linux hosts
# without root / interactive sudo. Boots the pinned `system/flake.lock` Linux
# kernel (`hfsplus.ko` + `nls_utf8.ko`) in ~0.3s over `/dev/kvm`, attaches the
# raw `.dmg` as `/dev/vda`, and runs real `mount -t hfsplus` + `fsck.hfsplus -n`.

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
FLAKE_DIR="$(cd "$ROOT_DIR/../system" && pwd)"

MODE="${1:-}"
shift || true

DMG_PATH=""
STAGE_DIR=""
OUT_META_DIR=""
OS_INSTALL_BIN=""
EDITION="full"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dmg) DMG_PATH="$(realpath "$2")"; shift 2 ;;
        --stage-dir) STAGE_DIR="$(realpath "$2")"; shift 2 ;;
        --out-meta-dir) OUT_META_DIR="$(realpath -m "$2")"; shift 2 ;;
        --os-install-bin) OS_INSTALL_BIN="$(realpath "$2")"; shift 2 ;;
        --edition) EDITION="$2"; shift 2 ;;
        *) echo "kvm-hfsplus.sh: unknown arg: $1" >&2; exit 2 ;;
    esac
done

[[ -n "$DMG_PATH" && -f "$DMG_PATH" ]] || { echo "kvm-hfsplus.sh: missing --dmg" >&2; exit 2; }
[[ -r /dev/kvm && -w /dev/kvm ]] || { echo "kvm-hfsplus.sh: /dev/kvm is not accessible" >&2; exit 1; }

NIX_PKGS='let fl = builtins.getFlake "path:'"$FLAKE_DIR"'"; in import fl.inputs.nixpkgs { system = "aarch64-linux"; }'
STATIC_BB="$(nix build --no-link --print-out-paths --impure --expr "($NIX_PKGS).pkgsStatic.busybox")"
VM_TOOLS="$(nix build --no-link --print-out-paths --impure --expr "let pkgs = $NIX_PKGS; in pkgs.symlinkJoin { name = \"kvm-hfsplus-tools\"; paths = [ pkgs.qemu_kvm pkgs.hfsprogs pkgs.kmod pkgs.cpio pkgs.coreutils pkgs.diffutils pkgs.findutils pkgs.gnutar pkgs.python3 ]; }")"
KERNEL_PKG="$(nix build --no-link --print-out-paths --impure --expr "($NIX_PKGS).linux")"
MODS_PKG="$(nix build --no-link --print-out-paths --impure --expr "($NIX_PKGS).linux.modules")"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

mkdir -p "$WORK/initrd/bin" "$WORK/initrd/proc" "$WORK/initrd/sys" "$WORK/initrd/dev" \
         "$WORK/initrd/nix/store" "$WORK/initrd/host" "$WORK/initrd/mnt" \
         "$WORK/initrd/stage" "$WORK/initrd/hostbin" "$WORK/initrd/repo" "$WORK/share"

cp "$STATIC_BB/bin/busybox" "$WORK/initrd/bin/busybox"
ln -s busybox "$WORK/initrd/bin/sh"

cat > "$WORK/initrd/init" <<EOF
#!/bin/busybox sh
set -eu
/bin/busybox mount -t proc proc /proc
/bin/busybox mount -t sysfs sysfs /sys
/bin/busybox mount -t devtmpfs devtmpfs /dev
/bin/busybox mount -t 9p -o trans=virtio,version=9p2000.L,ro,msize=1048576 nixstore /nix/store
/bin/busybox mount -t 9p -o trans=virtio,version=9p2000.L,rw,msize=1048576 hostdir /host
export PATH="$VM_TOOLS/bin:/bin"
"$VM_TOOLS/bin/modprobe" -d "$MODS_PKG" virtio_pci 2>/dev/null || true
"$VM_TOOLS/bin/modprobe" -d "$MODS_PKG" virtio_blk 2>/dev/null || true
"$VM_TOOLS/bin/modprobe" -d "$MODS_PKG" nls_utf8
"$VM_TOOLS/bin/modprobe" -d "$MODS_PKG" hfsplus
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
    [ -b /dev/vda ] && break
    /bin/busybox sleep 0.1
done
/bin/busybox sh /host/guest-cmd.sh && echo 0 > /host/rc || echo \$? > /host/rc
/bin/busybox sync
/bin/busybox poweroff -f
EOF
chmod +x "$WORK/initrd/init"
(cd "$WORK/initrd" && find . | "$VM_TOOLS/bin/cpio" -o -H newc --quiet > "$WORK/initrd.cpio")

QEMU_EXTRA_ARGS=()

case "$MODE" in
    populate)
        [[ -n "$STAGE_DIR" && -d "$STAGE_DIR" ]] || { echo "missing --stage-dir" >&2; exit 2; }
        [[ -n "$OS_INSTALL_BIN" && -x "$OS_INSTALL_BIN" ]] || { echo "missing --os-install-bin" >&2; exit 2; }
        HOSTBIN_DIR="$(dirname "$OS_INSTALL_BIN")"
        HOSTBIN_NAME="$(basename "$OS_INSTALL_BIN")"
        QEMU_EXTRA_ARGS+=(
            -virtfs "local,path=$STAGE_DIR,security_model=none,mount_tag=stagedir,readonly=on"
            -virtfs "local,path=$HOSTBIN_DIR,security_model=none,mount_tag=hostbindir,readonly=on"
            -drive "file=$DMG_PATH,format=raw,if=virtio,cache=unsafe"
        )
        cat > "$WORK/share/guest-cmd.sh" <<EOF
set -eu
/bin/busybox mount -t 9p -o trans=virtio,version=9p2000.L,ro,msize=1048576 stagedir /stage
/bin/busybox mount -t 9p -o trans=virtio,version=9p2000.L,ro,msize=1048576 hostbindir /hostbin
/bin/busybox mount -t hfsplus -o rw,nosuid,nodev,noexec /dev/vda /mnt
cp -R --preserve=mode,timestamps /stage/. /mnt/
sync
/bin/busybox umount /mnt
fsck.hfsplus -n /dev/vda
/bin/busybox mount -t hfsplus -o ro,nosuid,nodev,noexec /dev/vda /mnt
"/hostbin/$HOSTBIN_NAME" --verify-manifest /mnt/.bundle
diff -qr "/stage/Install OS.app" "/mnt/Install OS.app"
/bin/busybox umount /mnt
EOF
        ;;
    validate)
        [[ -n "$OUT_META_DIR" ]] || { echo "missing --out-meta-dir" >&2; exit 2; }
        [[ -n "$OS_INSTALL_BIN" && -x "$OS_INSTALL_BIN" ]] || { echo "missing --os-install-bin" >&2; exit 2; }
        mkdir -p "$OUT_META_DIR"
        HOSTBIN_DIR="$(dirname "$OS_INSTALL_BIN")"
        HOSTBIN_NAME="$(basename "$OS_INSTALL_BIN")"
        REPO_ROOT="$(cd "$ROOT_DIR/.." && pwd)"
        QEMU_EXTRA_ARGS+=(
            -virtfs "local,path=$OUT_META_DIR,security_model=none,mount_tag=outmetadir"
            -virtfs "local,path=$HOSTBIN_DIR,security_model=none,mount_tag=hostbindir,readonly=on"
            -virtfs "local,path=$REPO_ROOT,security_model=none,mount_tag=repodir,readonly=on"
            -drive "file=$DMG_PATH,format=raw,if=virtio,readonly=on"
        )
        mkdir -p "$WORK/initrd/outmeta"
        (cd "$WORK/initrd" && find . | "$VM_TOOLS/bin/cpio" -o -H newc --quiet > "$WORK/initrd.cpio")
        cat > "$WORK/share/guest-cmd.sh" <<EOF
set -eu
/bin/busybox mount -t 9p -o trans=virtio,version=9p2000.L,rw,msize=1048576 outmetadir /outmeta
/bin/busybox mount -t 9p -o trans=virtio,version=9p2000.L,ro,msize=1048576 hostbindir /hostbin
/bin/busybox mount -t 9p -o trans=virtio,version=9p2000.L,ro,msize=1048576 repodir /repo
fsck.hfsplus -n /dev/vda > /outmeta/fsck.txt 2>&1
cat /outmeta/fsck.txt
/bin/busybox mount -t hfsplus -o ro,nosuid,nodev,noexec /dev/vda /mnt
find /mnt -maxdepth 6 -printf '%P\t%y\t%m\t%s\n' > /outmeta/tree.tsv
"/hostbin/$HOSTBIN_NAME" --verify-manifest /mnt/.bundle
python3 -I -B /repo/installer/scripts/check-image.py /mnt/.bundle "$EDITION" > /outmeta/min_free_gib.txt
for b in j293 j314s j316s j314c j316c j616c; do
    "/hostbin/$HOSTBIN_NAME" --inspect --bundle-dir /mnt/.bundle --board "\$b" > "/outmeta/inspect-\$b.txt"
done
mkdir -p /outmeta/mounted
tar -C /mnt -cf - \
    "Install OS.app" \
    README.txt \
    .bundle/m1n1.macho \
    .bundle/boot.bin \
    .bundle/os-rootfs.json \
    .bundle/SHA512SUMS \
    .bundle/SHA512SUMS.sig | tar -C /outmeta/mounted --no-same-owner -xf -
/bin/busybox umount /mnt
EOF
        ;;
    *)
        echo "Usage: $0 <populate|validate> --dmg <path> [...]" >&2
        exit 2
        ;;
esac

"$VM_TOOLS/bin/qemu-system-aarch64" \
    -M virt -accel kvm -cpu host -smp 8 -m 4096 -nographic -no-reboot \
    -kernel "$KERNEL_PKG/Image" \
    -initrd "$WORK/initrd.cpio" \
    -append "console=ttyAMA0 quiet panic=-1" \
    -virtfs "local,path=/nix/store,security_model=none,mount_tag=nixstore,readonly=on" \
    -virtfs "local,path=$WORK/share,security_model=none,mount_tag=hostdir" \
    "${QEMU_EXTRA_ARGS[@]}"

RC="$(cat "$WORK/share/rc" 2>/dev/null || echo 1)"
if [[ "$RC" != "0" ]]; then
    echo "kvm-hfsplus.sh ($MODE) failed with guest exit code $RC" >&2
    exit "$RC"
fi
