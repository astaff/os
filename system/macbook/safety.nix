# Partition isolation, legacy state migration, and first-boot Nix store DB registration.
{ config, lib, pkgs, ... }:
{
  # Migrate persistent state from legacy /var/lib/m4max/* -> /var/lib/os/* before
  # users/openssh activation so existing j616c installs keep passwords, SSH host
  # keys, and commit markers seamlessly across upgrades.
  system.activationScripts.migrateOsState = {
    deps = [ "specialfs" ];
    text = ''
      mkdir -p /var/lib/os/secrets /var/lib/os/ssh
      chmod 700 /var/lib/os/secrets /var/lib/os/ssh
      if [ -d /var/lib/m4max ]; then
        if [ -f /var/lib/m4max/secrets/user-password.hash ] && [ ! -e /var/lib/os/secrets/user-password.hash ]; then
          cp -a /var/lib/m4max/secrets/user-password.hash /var/lib/os/secrets/user-password.hash
          chmod 600 /var/lib/os/secrets/user-password.hash
        fi
        if [ -d /var/lib/m4max/ssh ]; then
          for f in /var/lib/m4max/ssh/*; do
            [ -e "$f" ] || continue
            base="''${f##*/}"
            if [ ! -e "/var/lib/os/ssh/$base" ]; then
              cp -a "$f" "/var/lib/os/ssh/$base"
            fi
          done
        fi
        if [ -e /var/lib/m4max/commit ] && [ ! -e /var/lib/os/commit ]; then
          cp -a /var/lib/m4max/commit /var/lib/os/commit
        fi
      fi
    '';
  };
  system.activationScripts.users.deps = [ "migrateOsState" ];

  # Ensure /sbin/init always execs the active NixOS generation (for m1n1/aura boot).
  system.activationScripts.os-init-handoff = {
    deps = [ "specialfs" ];
    text = ''
      if ! test -e /sbin/init; then
        mkdir -p /sbin
        printf '#!/nix/var/nix/profiles/system/sw/bin/sh\nexec /nix/var/nix/profiles/system/init "$@"\n' > /sbin/init.tmp
        chmod 755 /sbin/init.tmp && mv /sbin/init.tmp /sbin/init
      fi
    '';
  };

  # Register the pre-packed Nix closure in the Nix database on first boot.
  # Ordered after os-firstboot (rootfs resize2fs) and before nix-daemon.socket with
  # DefaultDependencies = false to avoid cycles. Accepts both /nix/var/nix/os-registration
  # and legacy /nix/var/nix/m4max-registration.
  systemd.services.os-load-db = {
    description = "Register the installed NixOS closure in the Nix database";
    wantedBy = [ "sysinit.target" ];
    after = [ "local-fs.target" "systemd-remount-fs.service" "os-firstboot.service" ];
    before = [ "sysinit.target" "sockets.target" "nix-daemon.socket" "nix-daemon.service" "shutdown.target" ];
    conflicts = [ "shutdown.target" ];
    unitConfig.DefaultDependencies = false;
    unitConfig.ConditionPathExists = [
      "|/nix/var/nix/os-registration"
      "|/nix/var/nix/m4max-registration"
    ];
    serviceConfig.Type = "oneshot";
    path = [ pkgs.coreutils ];
    script = ''
      for reg in /nix/var/nix/os-registration /nix/var/nix/m4max-registration; do
        if [ -f "$reg" ]; then
          ${config.nix.package.out}/bin/nix-store --load-db < "$reg"
          mv "$reg" "$reg.loaded"
        fi
      done
    '';
  };

  # Never automount the internal ESP or any built-in Apple NVMe partition
  # (APFS/ISC/Recovery/Boot), while keeping external USB and Thunderbolt/USB4
  # PCIe NVMe SSDs (transport=="pcie") visible to udisks2 for desktop automounting.
  systemd.generators."systemd-gpt-auto-generator" = "/dev/null";
  services.udev.extraRules = ''
    SUBSYSTEM=="block", SUBSYSTEMS=="nvme", ATTRS{transport}=="apple-nvme", ENV{ID_FS_LABEL}!="os", ENV{UDISKS_IGNORE}="1"
  '';
}
