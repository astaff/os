# Partition isolation and first-boot Nix store DB registration for J616c.
{ config, lib, pkgs, ... }:
{
  # Ensure /sbin/init always execs the active NixOS generation (for m1n1/aura boot).
  system.activationScripts.j616c-init-handoff = {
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
  # DefaultDependencies = false to avoid cycles.
  systemd.services.m4max-load-db = {
    description = "Register the installed NixOS closure in the Nix database";
    wantedBy = [ "sysinit.target" ];
    after = [ "local-fs.target" "systemd-remount-fs.service" "os-firstboot.service" ];
    before = [ "sysinit.target" "sockets.target" "nix-daemon.socket" "nix-daemon.service" "shutdown.target" ];
    conflicts = [ "shutdown.target" ];
    unitConfig.DefaultDependencies = false;
    unitConfig.ConditionPathExists = "/nix/var/nix/m4max-registration";
    serviceConfig.Type = "oneshot";
    path = [ pkgs.coreutils ];
    script = ''
      ${config.nix.package.out}/bin/nix-store --load-db < /nix/var/nix/m4max-registration
      mv /nix/var/nix/m4max-registration /nix/var/nix/m4max-registration.loaded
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
