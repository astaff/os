# External displays on Apple Silicon MacBooks.
#
# fbdev probes the connectors after every hotplug clamped to its own
# framebuffer, which is the internal panel's size, and that probe is what
# the connector's cached mode list keeps: 3840x2160 timings can drop out as
# VIRTUAL_X and a compositor that reads the cached list runs it at half width.
# A "detect" write probes at the device's maximum width without a new uevent.
{ pkgs, ... }:
let
  fullProbe = pkgs.writeShellScript "drm-full-probe" ''
    for s in /sys/class/drm/card*-DP-*/status /sys/class/drm/card*-HDMI-A-*/status \
             /sys/class/drm/card*-USB-*/status; do
      test -e "$s" && echo detect > "$s"
    done
    exit 0
  '';
in
{
  services.udev.extraRules = ''
    ACTION=="change", SUBSYSTEM=="drm", KERNEL=="card[0-9]*", ENV{HOTPLUG}=="1", RUN+="${fullProbe}"
  '';
  systemd.services.drm-full-probe = {
    description = "Probe the external display connectors at full width";
    wantedBy = [ "display-manager.service" ];
    before = [ "display-manager.service" "greetd.service" ];
    after = [ "systemd-udev-trigger.service" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = fullProbe;
    };
  };
}
