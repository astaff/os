# workspaces/disp: external displays on the installed NixOS (profile "disp").
# Staged into the main system's own flake source by stage.sh.
#
# fbdev probes the connectors after every hotplug clamped to its own
# framebuffer, which is the internal panel's size (3456 wide), and that probe
# is what the connector's cached mode list keeps: the Philips 279P's
# 3840x2160 timings drop out as VIRTUAL_X (rg-disp-06-4k-prune) and a
# compositor that reads the cached list runs it at 1920x2160. A "detect"
# write probes at the device's maximum width without a new uevent. udev runs
# it for each hotplug before listeners (niri) get the event, and once before
# the display manager starts (rg-disp-07-daily-4k: then 3840x2160@60).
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
