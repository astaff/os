# Mirrored from the Host's /etc/nixos/quick-settings.nix (2026-10-18). Changes are
# marked "m4-max:".
#
# DankMaterialShell: niri-native bar and GNOME-style quick settings (Wi-Fi,
# Bluetooth, volume and brightness sliders, power profiles, night light, dark
# mode, battery, power menu), system tray and notifications. It drives iwd +
# systemd-networkd directly; NetworkManager is not needed.
#
# It replaces waybar (bar and tray) and mako (DMS owns the notification
# service). swayidle/swaylock stay: they keep the declarative lock and
# screen-off timeouts. impala, bluetui and wiremix remain installed.
#
# m4-max: DMS comes from the flake's nixpkgs (7a0f122: dms-shell 1.6.2, quickshell
# 0.3.1); the Host's nixpkgs (55bfb4d) has 1.6.3 / 0.3.2, the same module.
{ lib, pkgs, host, ... }:
{
  # dms.service, started by niri-session through graphical-session.target.
  programs.dms-shell = {
    enable = true;
    # Fix Quickshell 0.3.1 dropping PipeWire route volume writes when a device
    # route doesn't report volumeStep (e.g. Bluetooth speakers without AVRCP
    # absolute volume; upstream commit 25da30db02d7, included in 0.3.2).
    quickshell.package = pkgs.quickshell.overrideAttrs (old: {
      patches = (old.patches or [ ]) ++ lib.optionals (old.version == "0.3.1") [
        ./patches/quickshell-pipewire-route-volume-without-step.patch
      ];
    });
  };

  # m4-max: the module turns on hardware.i2c (i2c-dev + group i2c) for DDC/CI
  # brightness of external monitors. The Mac's I2C buses carry the USB-PD
  # controllers the loop keeps away from (tps6598x is refused, j616c/default.nix),
  # and the panel's brightness is DCP's, not DDC.
  hardware.i2c.enable = lib.mkForce false;

  # m4-max: T6041 deep sleep (s2idle [deep] via t6041-sleep + aura S2R mailbox);
  # hibernation stays disabled (coprocessor firmware state is not restored from an image).
  systemd.sleep.settings.Sleep = {
    AllowSuspend = "yes";
    AllowHibernation = "no";
    AllowHybridSleep = "no";
    AllowSuspendThenHibernate = "no";
    MemorySleepMode = "deep";
  };

  home-manager.users = lib.optionalAttrs ((host.user or "") != "" && (host.user or "") != "user") {
    ${host.user} = {
      programs.waybar.enable = lib.mkForce false;
      services.mako.enable = lib.mkForce false;
    };
  };
}
