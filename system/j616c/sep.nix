# Optional Apple SEP / Touch ID support (disabled by default).
# Enable in host.json with:
#   "sepTouchId": true
#   (and optional "sepXartStartSector": <your Mac's gigalocker start sector>)
# Factory Touch ID sensor firmware stays outside git in /var/lib/os/firmware/apple/.
{ lib, pkgs, inputs, host, ... }:
let
  enabled = host.sepTouchId or false;
  xartSector = host.sepXartStartSector or null;
  auroraSep = inputs.nixos-aurora.packages.${pkgs.stdenv.hostPlatform.system}.sep;
in
{
  # Prevent automatic early loading of apple_sep when Touch ID is enabled
  # (j616c-sep.service loads it explicitly via aurora-sep-load once /var/lib is up).
  # When Touch ID is disabled, load apple_sep in read-only keystore_only=1 mode so
  # T6041 deep sleep has the SEP enclave registered without persistent xART state.
  boot.blacklistedKernelModules = lib.optionals enabled [ "apple_sep" ];
  boot.extraModprobeConfig =
    lib.optionalString (!enabled) "options apple_sep keystore_only=1\n"
    + lib.optionalString (enabled && xartSector != null) "options apple_sep xart_start_sector=${toString xartSector}\n";

  environment.systemPackages = lib.optionals enabled [ auroraSep pkgs.keyutils ];

  systemd.services.j616c-sep-sleep = lib.mkIf (!enabled) {
    description = "Apple SEP: read-only attach for T6041 deep sleep (apple_sep)";
    wantedBy = [ "multi-user.target" ];
    after = [ "local-fs.target" "systemd-udev-trigger.service" ];
    unitConfig.ConditionPathExists = "/dev/disk/by-partlabel/iBootSystemContainer";
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = "${pkgs.kmod}/bin/modprobe apple_sep keystore_only=1";
    };
  };

  systemd.services.j616c-sep = lib.mkIf enabled {
    description = "Apple SEP: trusted keys and Touch ID (aurora-sep-load)";
    wantedBy = [ "multi-user.target" ];
    after = [ "local-fs.target" "systemd-udev-trigger.service" ];
    path = [ pkgs.kmod pkgs.keyutils pkgs.gnugrep ];
    unitConfig = {
      RequiresMountsFor = "/var/lib";
      ConditionPathExists = "/dev/disk/by-partlabel/iBootSystemContainer";
    };
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStartPre = [
        "${pkgs.util-linux}/bin/blockdev --setrw /dev/disk/by-partlabel/iBootSystemContainer"
        "${pkgs.kmod}/bin/modprobe --ignore-install spi_apple"
      ];
      ExecStart = "${auroraSep}/libexec/aurora-sep-load";
      TimeoutStartSec = 180;
    };
  };
}
