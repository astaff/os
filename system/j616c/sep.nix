# Optional Apple SEP / Touch ID support (disabled by default).
# Enable in host.json with:
#   "sepTouchId": true,
#   "sepXartStartSector": <your Mac's gigalocker start sector>
# Factory Touch ID sensor firmware stays outside git in /var/lib/os/firmware/apple/.
{ lib, pkgs, host, ... }:
let
  enabled = host.sepTouchId or false;
  xartSector = host.sepXartStartSector or null;
  sepBio = pkgs.stdenv.mkDerivation {
    pname = "sep-bio";
    version = "1";
    src = ./sep-src;
    buildPhase = "$CC -O2 -Wall -Wextra -I. -o sep-bio sep-bio.c";
    installPhase = "install -Dm755 sep-bio $out/bin/sep-bio";
  };
in
{
  # Always prevent automatic early loading of apple_sep when Touch ID is enabled
  # (j616c-sep.service loads it explicitly with xart_start_sector). When Touch ID
  # is disabled, load apple_sep in read-only keystore_only=1 mode so t6041-sleep
  # has the SEP enclave registered for deep sleep without any xART writes.
  boot.blacklistedKernelModules = lib.optionals enabled [ "apple_sep" ];
  boot.extraModprobeConfig = lib.mkIf (!enabled) ''
    options apple_sep keystore_only=1
  '';

  environment.systemPackages = lib.optionals enabled [ sepBio pkgs.keyutils ];

  systemd.services.j616c-sep-sleep = lib.mkIf (!enabled) {
    description = "Apple SEP: read-only attach for T6041 deep sleep (apple_sep)";
    wantedBy = [ "multi-user.target" ];
    after = [ "local-fs.target" "systemd-udev-settle.service" ];
    unitConfig = {
      ConditionPathExists = "/dev/disk/by-partlabel/iBootSystemContainer";
    };
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = "${pkgs.kmod}/bin/modprobe apple_sep keystore_only=1";
    };
  };

  systemd.services.j616c-sep = lib.mkIf (enabled && xartSector != null) {
    description = "Apple SEP: trusted keys and Touch ID (apple_sep)";
    wantedBy = [ "multi-user.target" ];
    after = [ "local-fs.target" "systemd-udev-settle.service" ];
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
      ExecStart = "${pkgs.kmod}/bin/modprobe apple_sep xart_writes=1 provision_keybag=0 xart_start_sector=${toString xartSector}";
    };
  };
}
