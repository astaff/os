# Option A first-boot service for J616c NixOS fresh installs.
#
# Runs once before network-pre.target and greetd.service:
#   1. Online-expands ext4 root filesystem (resize2fs)
#   2. Sets GPT PARTLABEL=os on the root partition (sgdisk)
#   3. Mounts the ESP, extracts <ESP>/os-firstboot/firmware{,.tar} (or all_firmware.tar.gz)
#      into /var/lib/os/firmware/, moves <ESP>/os-firstboot/install-meta.json to
#      /var/lib/os/install-meta.json (never clobbering /etc/nixos/host.json), and
#      moves any bundled <ESP>/os-firstboot/weights/*.gguf into /var/lib/models/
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
      coreutils e2fsprogs gptfdisk util-linux systemd kmod gnugrep gawk findutils gnutar gzip python3 ckbcomp kbd
    ])}"

    log() { echo "<6>os-firstboot: $*" > /dev/kmsg 2>/dev/null || true; echo "os-firstboot: $*"; }

    # Ensure root directory is world-traversable (0755) for non-root services (dbus-broker, greeter, users)
    chmod 0755 /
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
    expanded=false
    imported=false
    ROOT_DEV="$(findmnt -n -o SOURCE / || true)"
    if [ -n "$ROOT_DEV" ] && [ -b "$ROOT_DEV" ]; then
      log "expanding ext4 on $ROOT_DEV"
      if resize2fs "$ROOT_DEV"; then
        expanded=true
      else
        log "WARNING: resize2fs returned non-zero"
      fi

      ROOT_BASE="$(basename "$(readlink -f "$ROOT_DEV")")"
      DISK="$(lsblk -no PKNAME "$ROOT_DEV" | head -n1 || true)"
      PARTNUM=""
      if [ -r "/sys/class/block/$ROOT_BASE/partition" ]; then
        PARTNUM="$(cat "/sys/class/block/$ROOT_BASE/partition")"
      fi
      if [ -n "$DISK" ] && [ -n "$PARTNUM" ] && [ -b "/dev/$DISK" ] \
        && [ "$(lsblk -ndo PARTLABEL "$ROOT_DEV")" != os ]; then
        log "setting GPT PARTLABEL=os on /dev/$DISK partition $PARTNUM"
        sgdisk -c "''${PARTNUM}:os" "/dev/$DISK" || log "WARNING: sgdisk returned non-zero"
      fi
    fi

    # 3. Locate ESP (prefer DT chosen/{aurora,asahi},efi-system-partition, else FAT32/ESP on same disk)
    ESP_DEV=""
    for prop in /proc/device-tree/chosen/aurora,efi-system-partition /proc/device-tree/chosen/asahi,efi-system-partition; do
      if [ -r "$prop" ]; then
        ESP_UUID="$(tr -d '\0\n' < "$prop" | tr '[:upper:]' '[:lower:]')"
        if [ -n "$ESP_UUID" ]; then
          if [ -b "/dev/disk/by-partuuid/$ESP_UUID" ]; then
            ESP_DEV="/dev/disk/by-partuuid/$ESP_UUID"
            break
          fi
          PROBE_DEV="$(blkid -t PARTUUID="$ESP_UUID" -o device 2>/dev/null | head -n1 || true)"
          if [ -n "$PROBE_DEV" ] && [ -b "$PROBE_DEV" ]; then
            ESP_DEV="$PROBE_DEV"
            break
          fi
        fi
      fi
    done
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
      modprobe nls_iso8859_1 2>/dev/null || true
      modprobe vfat 2>/dev/null || true
      MNT="/run/os-firstboot-esp"
      mkdir -p "$MNT"
      if mount -t vfat "$ESP_DEV" "$MNT"; then
        trap 'umount "$MNT" || true' EXIT
        consumed=()
        log "mounted ESP $ESP_DEV at $MNT"
        if [ -d "$MNT/os-firstboot/firmware" ]; then
          log "moving firmware dir from ESP/os-firstboot/firmware -> /var/lib/os/firmware"
          cp -a "$MNT/os-firstboot/firmware/." /var/lib/os/firmware/
          consumed+=("$MNT/os-firstboot/firmware")
        fi
        if [ -f "$MNT/os-firstboot/firmware.tar" ]; then
          log "extracting ESP/os-firstboot/firmware.tar -> /var/lib/os/firmware"
          tar --no-same-owner --no-same-permissions -xf "$MNT/os-firstboot/firmware.tar" -C /var/lib/os/firmware
          consumed+=("$MNT/os-firstboot/firmware.tar")
        fi
        if [ -f "$MNT/os-firstboot/all_firmware.tar.gz" ]; then
          log "extracting ESP/os-firstboot/all_firmware.tar.gz -> /var/lib/os/firmware"
          tar --no-same-owner --no-same-permissions -xzf "$MNT/os-firstboot/all_firmware.tar.gz" -C /var/lib/os/firmware
          consumed+=("$MNT/os-firstboot/all_firmware.tar.gz")
        fi
        if [ ! -d /var/lib/os/firmware/brcm ] && [ -f "$MNT/vendorfw/firmware.tar" ]; then
          log "extracting fallback ESP/vendorfw/firmware.tar -> /var/lib/os/firmware (preserving source)"
          tar --no-same-owner --no-same-permissions -xf "$MNT/vendorfw/firmware.tar" -C /var/lib/os/firmware
        fi
        if [ -d /var/lib/os/firmware/lib/firmware ]; then
          cp -a /var/lib/os/firmware/lib/firmware/. /var/lib/os/firmware/
          rm -rf /var/lib/os/firmware/lib
        fi
        # Stage firmware only. Aurora owns the bundle, provisioning, hardware
        # checks, interface selection and persistent success or refusal record.
        if [ ! -e /var/lib/os/firmware/apple/audio-tuning ] && [ -f /var/lib/os/firmware/audio-tuning/manifest.json ]; then
          mkdir -p /var/lib/os/firmware/apple
          mv /var/lib/os/firmware/audio-tuning /var/lib/os/firmware/apple/
        fi
        if [ -f "$MNT/os-firstboot/install-meta.json" ]; then
          log "moving ESP/os-firstboot/install-meta.json -> /var/lib/os/install-meta.json"
          install -m 0644 -o 0 -g 0 "$MNT/os-firstboot/install-meta.json" /var/lib/os/install-meta.json
          consumed+=("$MNT/os-firstboot/install-meta.json")
        fi
        if [ -d "$MNT/os-firstboot/weights" ]; then
          log "moving bundled weights from ESP/os-firstboot/weights -> /var/lib/models"
          mkdir -p /var/lib/models
          cp -a "$MNT/os-firstboot/weights/." /var/lib/models/
          chown -hR 0:0 /var/lib/models
          find /var/lib/models -type d -exec chmod 0755 {} +
          find /var/lib/models -type f -exec chmod 0644 {} +
          consumed+=("$MNT/os-firstboot/weights")
        fi
        # A power loss must not consume the only copy before ext4 has it.
        sync -f /var/lib/os
        rm -rf -- "''${consumed[@]}"
        rmdir "$MNT/os-firstboot" 2>/dev/null || true
        sync
        umount "$MNT"
        trap - EXIT
        imported=true
      else
        log "WARNING: failed to mount ESP $ESP_DEV"
      fi
      rmdir "$MNT" 2>/dev/null || true
    else
      log "no ESP device found; skipping ESP firmware/install-meta import"
    fi

    # Normalize firmware tree ownership and mode bits (FAT32 copies carry 0755 on files;
    # root tar archives without --no-same-owner could otherwise leak foreign UIDs/0700).
    chown -hR 0:0 /var/lib/os/firmware
    find /var/lib/os/firmware -type d -exec chmod 0755 {} +
    find /var/lib/os/firmware -type f -exec chmod 0644 {} +
    [ -f /var/lib/os/install-meta.json ] && chmod 0644 /var/lib/os/install-meta.json || true

    # 3b. Apply harvested macOS timezone/locale/language/keyboard from /var/lib/os/install-meta.json
    #     (idempotent; preserves every existing key in /etc/nixos/host.json)
    if [ -f /var/lib/os/install-meta.json ]; then
      KB_LAYOUT="$(python3 - <<'PY' || true
import json, os, re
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

if isinstance(keyboard, str):
    kb = keyboard.strip()
    if kb and kb != "us" and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", kb):
        print(kb)
PY
      )"
      if [ -n "$KB_LAYOUT" ]; then
        log "applying harvested console keymap $KB_LAYOUT"
        ckbcomp "$KB_LAYOUT" 2>/dev/null | loadkeys - >/dev/null 2>&1 || log "WARNING: loadkeys failed for $KB_LAYOUT"
      fi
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
    if [ -d /sys/module/dockchannel_hid ] \
      && [ -f /var/lib/os/firmware/apple/tpmtfw-j616c.bin ] \
      && ! grep -qs 'Apple MTP multi-touch' /sys/class/input/input*/name 2>/dev/null; then
      log "reloading dockchannel_hid to attach newly imported MTP trackpad firmware"
      modprobe -r dockchannel_hid 2>/dev/null || true
      modprobe dockchannel_hid || true
    fi
    for addr in 0000:01:00.0 0000:01:00.1; do
      if [ -d "/sys/bus/pci/devices/$addr" ] && [ ! -e "/sys/bus/pci/devices/$addr/driver" ]; then
        printf '%s' "$addr" > /sys/bus/pci/drivers_probe 2>/dev/null || true
      fi
    done

    # Keep login available and retry incomplete work on the next boot.
    if [ "$expanded" != true ] || [ "$imported" != true ]; then
      log "WARNING: incomplete first boot (expanded=$expanded imported=$imported), retrying next boot"
      exit 1
    fi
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
