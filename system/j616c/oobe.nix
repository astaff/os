# Minimal Rust First-Boot OOBE TUI (Tokyo Night Storm) on tty1.
#
# Runs once after os-firstboot.service and before greetd.service:
#   - Displays harvested macOS timezone / locale / keyboard summary
#   - Prompts for Machine Name (RFC-1123), Username (POSIX), and Password + Confirm
#   - Merges into /etc/nixos/host.json (preserving all existing hardware keys)
#   - Writes /var/lib/m4max/secrets/user-password.hash (0600)
#   - Runs `nixos-rebuild switch --offline --flake /etc/nixos#j616c` + `chpasswd`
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
    before = [ "m4max-first-boot.service" "greetd.service" "display-manager.service" ];
    conflicts = [ "getty@tty1.service" ];
    unitConfig.ConditionPathExists = "!/var/lib/os/.oobe-done";
    path = with pkgs; [ coreutils openssl shadow nixos-rebuild nix git bash util-linux systemd kbd ];
    environment.TERM = "xterm-256color";
    serviceConfig = {
      Type = "oneshot";
      ExecCondition = "${pkgs.bash}/bin/bash -c 'case $(cat /run/m4max/wdt-mode 2>/dev/null) in loop|product) exit 1;; esac; exit 0'";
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
        "-${pkgs.coreutils}/bin/kill -RTMIN+20 1"
        "-${pkgs.util-linux}/bin/dmesg -n 4"
      ];
      StandardInput = "tty";
      StandardOutput = "tty";
      StandardError = "tty";
      TTYPath = "/dev/tty8";
      TTYReset = true;
      TTYVHangup = true;
    };
  };
}
