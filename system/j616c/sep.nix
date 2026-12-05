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
  # Always prevent automatic early loading of apple_sep.
  boot.blacklistedKernelModules = [ "apple_sep" ];

  environment.systemPackages = lib.optionals enabled [ sepBio pkgs.keyutils ];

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
