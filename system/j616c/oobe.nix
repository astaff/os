# Minimal Rust First-Boot OOBE TUI (Tokyo Night Storm) on tty1.
#
# Runs once after os-firstboot.service and before greetd.service:
#   - Displays harvested macOS timezone / locale / keyboard summary
#   - Prompts for Machine Name (RFC-1123), Username (POSIX), and Password + Confirm
#   - Merges into /etc/nixos/host.json (preserving all existing hardware keys)
#   - Writes /var/lib/m4max/secrets/user-password.hash (0600)
#   - Seeds /home/<username> from /etc/os, creates the account + password (`chpasswd`),
#     and relocates /etc/nixos into /home/<username>/os/system
#   - Marks /var/lib/os/.oobe-done and exits 0 so greetd -> Niri + DMS starts immediately
{ config, lib, pkgs, ... }:
let
  osOobe = pkgs.callPackage ../oobe { };
in
{
  environment.systemPackages = [ osOobe ];

  systemd.services.os-oobe = {
    description = "J616c NixOS First-Boot Setup (OOBE TUI)";
    wantedBy = [ "multi-user.target" ];
    after = [ "os-firstboot.service" "systemd-user-sessions.service" "m4max-load-db.service" ];
    before = [ "greetd.service" "display-manager.service" "bluetooth.service" "tailscaled.service" ];
    conflicts = [ "getty@tty1.service" ];
    unitConfig.ConditionPathExists = "!/var/lib/os/.oobe-done";
    path = with pkgs; [ coreutils openssl shadow nixos-rebuild nix git bash util-linux systemd kbd tailscale ];
    environment.TERM = "xterm-256color";
    serviceConfig = {
      Type = "oneshot";
      # Switch to tty8, silence kernel printk (dmesg -n 1), AND send SIGRTMIN+21 to PID 1
      # (the official systemd/Plymouth signal that suppresses all `[  OK  ]` console status lines).
      ExecStartPre = [
        "${pkgs.util-linux}/bin/dmesg -n 1"
        "-${pkgs.coreutils}/bin/kill -RTMIN+21 1"
        "${pkgs.kbd}/bin/chvt 8"
      ];
      ExecStart = "${lib.getExe osOobe}";
      ExecStopPost = [
        "-${pkgs.kbd}/bin/chvt 1"
      ];
      StandardInput = "tty";
      StandardOutput = "tty";
      StandardError = "tty";
      TTYPath = "/dev/tty8";
      TTYReset = true;
      TTYVHangup = true;
    };
  };

  systemd.services.os-oobe-tailscale-operator = {
    description = "J616c Post-OOBE Tailscale Operator Setup";
    wantedBy = [ "multi-user.target" ];
    wants = [ "tailscaled.service" ];
    after = [ "os-oobe.service" "tailscaled.service" ];
    before = [ "greetd.service" ];
    unitConfig.ConditionPathExists = [
      "/var/lib/os/.oobe-done"
      "!/var/lib/os/.tailscale-operator-done"
    ];
    serviceConfig = {
      Type = "oneshot";
      ExecStart = pkgs.writeShellScript "os-oobe-tailscale-operator" ''
        set -euo pipefail
        ${pkgs.coreutils}/bin/mkdir -p /var/lib/os
        user=""
        if [ -r /etc/nixos/host.json ]; then
          user="$(${pkgs.python3}/bin/python3 -c '
import json
try:
    with open("/etc/nixos/host.json") as fh:
        data = json.load(fh)
    u = data.get("user", "")
    if isinstance(u, str):
        print(u.strip(), end="")
except Exception:
    pass
' || true)"
        fi
        if [ -z "$user" ] || [ "$user" = "user" ]; then
          exit 0
        fi
        for _ in $(${pkgs.coreutils}/bin/seq 1 20); do
          if [ -S /run/tailscale/tailscaled.sock ] \
            && ${pkgs.tailscale}/bin/tailscale set --operator="$user" >/dev/null 2>&1; then
            ${pkgs.coreutils}/bin/touch /var/lib/os/.tailscale-operator-done
            exit 0
          fi
          ${pkgs.coreutils}/bin/sleep 0.1
        done
        exit 0
      '';
    };
  };
}
