# Option A first-boot service for J616c NixOS fresh installs.
#
# Runs once before network-pre.target and greetd.service:
#   1. Online-expands ext4 root filesystem (resize2fs)
#   2. Sets GPT PARTLABEL=os on the root partition (sgdisk)
#   3. Mounts the ESP, extracts <ESP>/os-firstboot/firmware{,.tar} (or all_firmware.tar.gz)
#      into /var/lib/os/firmware/, moves <ESP>/os-firstboot/install-meta.json to
#      /var/lib/os/install-meta.json (never clobbering /etc/nixos/host.json), and
#      moves any bundled <ESP>/os-firstboot/weights/*.gguf into /var/lib/models/inkling/
#   4. Applies harvested timezone/locale/keyboard from install-meta.json (preserving all
#      existing /etc/nixos/host.json keys)
#   5. Unmounts the ESP
#   6. Re-triggers udev / loads brcmfmac and hci_bcm4377 so Wi-Fi & BT come up cleanly
#   7. Marks /var/lib/os/.firstboot-done so the unit never runs again
{ config, lib, pkgs, ... }:
let
  firstbootScript = pkgs.writeShellScript "os-firstboot" ''
    set -euo pipefail
    export PATH="${lib.makeBinPath (with pkgs; [
      coreutils e2fsprogs gptfdisk util-linux systemd kmod gnugrep gawk findutils gnutar gzip python3
    ])}"

    log() { echo "<6>os-firstboot: $*" > /dev/kmsg 2>/dev/null || true; echo "os-firstboot: $*"; }

    mkdir -p /var/lib/os/firmware

    # Ensure wireless-regdb is linked into /var/lib/os/firmware
    for f in ${pkgs.wireless-regdb}/lib/firmware/regulatory.db*; do
      base="$(basename "$f")"
      if [ ! -e "/var/lib/os/firmware/$base" ]; then
        ln -sf "$f" "/var/lib/os/firmware/$base"
      fi
    done

    # Ensure firmware_class.path is /var/lib/os/firmware
    if [ -e /sys/module/firmware_class/parameters/path ]; then
      printf '%s' "/var/lib/os/firmware" > /sys/module/firmware_class/parameters/path || true
    fi

    # 1 & 2. Online-expand ext4 root and set GPT PARTLABEL=os
    ROOT_DEV="$(findmnt -n -o SOURCE / || true)"
    if [ -n "$ROOT_DEV" ] && [ -b "$ROOT_DEV" ]; then
      log "expanding ext4 on $ROOT_DEV"
      resize2fs "$ROOT_DEV" || log "WARNING: resize2fs returned non-zero"

      ROOT_BASE="$(basename "$(readlink -f "$ROOT_DEV")")"
      DISK="$(lsblk -no PKNAME "$ROOT_DEV" | head -n1 || true)"
      PARTNUM=""
      if [ -r "/sys/class/block/$ROOT_BASE/partition" ]; then
        PARTNUM="$(cat "/sys/class/block/$ROOT_BASE/partition")"
      fi
      if [ -n "$DISK" ] && [ -n "$PARTNUM" ] && [ -b "/dev/$DISK" ]; then
        log "setting GPT PARTLABEL=os on /dev/$DISK partition $PARTNUM"
        sgdisk -c "''${PARTNUM}:os" "/dev/$DISK" || log "WARNING: sgdisk returned non-zero"
      fi
    fi

    # 3. Locate ESP (prefer DT chosen/asahi,efi-system-partition, else FAT32/ESP on same disk)
    ESP_DEV=""
    if [ -r /proc/device-tree/chosen/asahi,efi-system-partition ]; then
      ESP_UUID="$(tr -d '\0\n' < /proc/device-tree/chosen/asahi,efi-system-partition | tr '[:upper:]' '[:lower:]')"
      if [ -n "$ESP_UUID" ] && [ -b "/dev/disk/by-partuuid/$ESP_UUID" ]; then
        ESP_DEV="/dev/disk/by-partuuid/$ESP_UUID"
      fi
    fi
    if [ -z "$ESP_DEV" ] && [ -n "''${DISK:-}" ]; then
      for p in /dev/"$DISK"p*; do
        [ -b "$p" ] || continue
        fstype="$(blkid -o value -s TYPE "$p" 2>/dev/null || true)"
        if [ "$fstype" = "vfat" ]; then
          ESP_DEV="$p"
          break
        fi
      done
    fi

    if [ -n "$ESP_DEV" ] && [ -b "$ESP_DEV" ]; then
      MNT="/run/os-firstboot-esp"
      mkdir -p "$MNT"
      if mount -t vfat "$ESP_DEV" "$MNT"; then
        log "mounted ESP $ESP_DEV at $MNT"
        if [ -d "$MNT/os-firstboot/firmware" ]; then
          log "moving firmware dir from ESP/os-firstboot/firmware -> /var/lib/os/firmware"
          cp -a "$MNT/os-firstboot/firmware/." /var/lib/os/firmware/
          rm -rf "$MNT/os-firstboot/firmware"
        fi
        if [ -f "$MNT/os-firstboot/firmware.tar" ]; then
          log "extracting ESP/os-firstboot/firmware.tar -> /var/lib/os/firmware"
          tar -xf "$MNT/os-firstboot/firmware.tar" -C /var/lib/os/firmware
          rm -f "$MNT/os-firstboot/firmware.tar"
        fi
        if [ -f "$MNT/os-firstboot/all_firmware.tar.gz" ]; then
          log "extracting ESP/os-firstboot/all_firmware.tar.gz -> /var/lib/os/firmware"
          tar -xzf "$MNT/os-firstboot/all_firmware.tar.gz" -C /var/lib/os/firmware
          rm -f "$MNT/os-firstboot/all_firmware.tar.gz"
        fi
        if [ ! -d /var/lib/os/firmware/brcm ] && [ -f "$MNT/vendorfw/firmware.tar" ]; then
          log "extracting fallback ESP/vendorfw/firmware.tar -> /var/lib/os/firmware (preserving source)"
          tar -xf "$MNT/vendorfw/firmware.tar" -C /var/lib/os/firmware
        fi
        if [ -d /var/lib/os/firmware/lib/firmware ]; then
          cp -a /var/lib/os/firmware/lib/firmware/. /var/lib/os/firmware/
        fi
        if [ ! -f /var/lib/os/firmware/apple/audio-tuning/manifest.json ] && [ -f /var/lib/os/firmware/audio-tuning/manifest.json ]; then
          mkdir -p /var/lib/os/firmware/apple
          cp -a /var/lib/os/firmware/audio-tuning /var/lib/os/firmware/apple/audio-tuning
        fi
        # If the macOS installer pre-collected this unit's 27.2 speaker tuning bundle,
        # wire speakerguardd v2 to use it directly so speakers come up offline on first boot.
        # speakerguardd-v2-provision and speakerguardd-v2-selfcheck still verify board,
        # unit_id, speaker_id, and every SHA-256 before granting speaker playback.
        if [ -f /var/lib/os/firmware/apple/audio-tuning/manifest.json ]; then
          log "configuring pre-installed speakerguardd v2 tuning bundle from /var/lib/os/firmware/apple/audio-tuning"
          mkdir -p /etc/speakerguardd
          chmod 0755 /etc/speakerguardd
          printf '%s\n' \
            "# Pre-installed during macOS phase by os-firstboot" \
            "SGV2_BUNDLE=/var/lib/os/firmware/apple/audio-tuning" \
            > /etc/speakerguardd/provision.conf
          chmod 0644 /etc/speakerguardd/provision.conf

          mkdir -p /var/lib/aurora-speaker-upgrade
          chmod 0700 /var/lib/aurora-speaker-upgrade
          rm -rf /var/lib/aurora-speaker-upgrade/bundle
          cp -a /var/lib/os/firmware/apple/audio-tuning /var/lib/aurora-speaker-upgrade/bundle
          chmod 0700 /var/lib/aurora-speaker-upgrade/bundle
          printf 'v2\n' > /var/lib/aurora-speaker-upgrade/interface
          chmod 0600 /var/lib/aurora-speaker-upgrade/interface
          printf '{"source": "macos-installer", "switched": true}\n' > /var/lib/aurora-speaker-upgrade/state.json
          chmod 0600 /var/lib/aurora-speaker-upgrade/state.json
        fi
        if [ -f "$MNT/os-firstboot/install-meta.json" ]; then
          log "moving ESP/os-firstboot/install-meta.json -> /var/lib/os/install-meta.json"
          cp -a "$MNT/os-firstboot/install-meta.json" /var/lib/os/install-meta.json
          rm -f "$MNT/os-firstboot/install-meta.json"
        fi
        if [ -d "$MNT/os-firstboot/weights" ]; then
          log "moving bundled weights from ESP/os-firstboot/weights -> /var/lib/models/inkling"
          mkdir -p /var/lib/models/inkling
          cp -a "$MNT/os-firstboot/weights/." /var/lib/models/inkling/
          rm -rf "$MNT/os-firstboot/weights"
        fi
        rmdir "$MNT/os-firstboot" 2>/dev/null || true
        sync
        umount "$MNT" || log "WARNING: umount $MNT failed"
      else
        log "WARNING: failed to mount ESP $ESP_DEV"
      fi
      rmdir "$MNT" 2>/dev/null || true
    else
      log "no ESP device found; skipping ESP firmware/install-meta import"
    fi

    # 3b. Apply harvested macOS timezone/locale/language/keyboard from /var/lib/os/install-meta.json
    #     (idempotent; preserves every existing key in /etc/nixos/host.json)
    if [ -f /var/lib/os/install-meta.json ]; then
      python3 - <<'PY' || log "WARNING: failed to apply install-meta.json"
import json, os, subprocess
from pathlib import Path

meta_path = Path("/var/lib/os/install-meta.json")
host_path = Path("/etc/nixos/host.json")
meta = json.loads(meta_path.read_text())

tz = meta.get("timezone") or meta.get("timeZone")
locale = meta.get("locale")
language = meta.get("language") or locale
keyboard = meta.get("keyboard") or meta.get("keymap")

if tz and Path("${pkgs.tzdata}/share/zoneinfo", tz).exists():
    tz_target = Path("/etc/zoneinfo", tz)
    if not tz_target.exists():
        tz_target = Path("${pkgs.tzdata}/share/zoneinfo", tz)
    tmp_lt = Path("/etc/localtime.tmp")
    if tmp_lt.is_symlink() or tmp_lt.exists():
        tmp_lt.unlink()
    os.symlink(str(tz_target), tmp_lt)
    os.replace(tmp_lt, "/etc/localtime")

if host_path.is_file():
    host = json.loads(host_path.read_text())
    changed = False
    for dst_key, val in (("timeZone", tz), ("locale", locale), ("language", language), ("keyboard", keyboard)):
        if isinstance(val, str) and val.strip():
            if host.get(dst_key) in (None, "", "UTC", "en_US.UTF-8", "us") or not Path("/var/lib/os/.oobe-done").exists():
                host[dst_key] = val.strip()
                changed = True
    if changed:
        tmp = host_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(host, indent=2) + "\n")
        os.replace(tmp, host_path)
PY
    fi

    # 4. Enforce firmware_class.path, then unload & reload Wi-Fi / Bluetooth modules
    #    individually and explicitly probe PCI 0000:01:00.{0,1} if already enumerated.
    if [ -w /sys/module/firmware_class/parameters/path ]; then
      printf '%s' /var/lib/os/firmware > /sys/module/firmware_class/parameters/path || true
    fi
    log "reloading brcmfmac, hci_bcm4377, and apple_isp with /var/lib/os/firmware"
    for m in brcmfmac_wcc brcmfmac hci_bcm4377 apple_isp; do
      modprobe -r "$m" 2>/dev/null || true
    done
    modprobe brcmfmac || true
    modprobe hci_bcm4377 || true
    modprobe apple_isp || true
    for addr in 0000:01:00.0 0000:01:00.1; do
      if [ -d "/sys/bus/pci/devices/$addr" ] && [ ! -e "/sys/bus/pci/devices/$addr/driver" ]; then
        printf '%s' "$addr" > /sys/bus/pci/drivers_probe 2>/dev/null || true
      fi
    done

    # 5. Disable self
    touch /var/lib/os/.firstboot-done
    log "complete"
  '';
in
{
  systemd.services.os-firstboot = {
    description = "J616c OS First-Boot (expand rootfs, PARTLABEL=os, import ESP firmware, trigger Wi-Fi/BT)";
    wantedBy = [ "sysinit.target" "multi-user.target" ];
    after = [ "systemd-remount-fs.service" ];
    before = [ "systemd-udev-trigger.service" "network-pre.target" "iwd.service" "bluetooth.service" "greetd.service" "display-manager.service" ];
    unitConfig = {
      DefaultDependencies = false;
      ConditionPathExists = "!/var/lib/os/.firstboot-done";
    };
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = firstbootScript;
    };
  };
}
