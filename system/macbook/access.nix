# Remote access, Wi-Fi 5 GHz preference, sleep policy, and backlight defaults for Apple Silicon MacBooks.
{ lib, pkgs, ... }:
{
  # ── sshd: key + user password auth, port 22 open on the LAN ──────────────
  # 15-minute per-terminal sudo ticket cache, revoked automatically on screen
  # lock and before entering sleep.
  security.sudo.extraConfig = ''
    Defaults timestamp_timeout=15
    Defaults timestamp_type=tty
  '';

  systemd.services.os-clear-sudo-on-sleep = {
    description = "Revoke cached sudo tickets before sleep";
    wantedBy = [ "sleep.target" ];
    before = [ "sleep.target" ];
    serviceConfig.Type = "oneshot";
    script = ''
      if [ -d /run/sudo/ts ]; then
        ${pkgs.findutils}/bin/find /run/sudo/ts -mindepth 1 -maxdepth 1 -exec ${pkgs.coreutils}/bin/rm -rf -- {} +
      fi
    '';
  };

  systemd.user.services.os-clear-sudo-on-lock = {
    description = "Revoke cached sudo tickets whenever the session locks";
    after = [ "graphical-session.target" ];
    partOf = [ "graphical-session.target" ];
    wantedBy = [ "graphical-session.target" ];
    unitConfig.ConditionEnvironment = "WAYLAND_DISPLAY";
    serviceConfig = {
      ExecStart = toString (pkgs.writeShellScript "os-clear-sudo-on-lock" ''
        set -u
        ${pkgs.glib}/bin/gdbus monitor --system --dest org.freedesktop.login1 2>/dev/null | \
        while IFS= read -r line; do
          case "$line" in
            *"'LockedHint': <true>"*)
              /run/wrappers/bin/sudo -K 2>/dev/null || true
              ;;
          esac
        done
      '');
      Restart = "on-failure";
      RestartSec = 3;
    };
  };

  services.openssh = {
    enable = true;
    openFirewall = true;
    ports = [ 22 ];
    settings = {
      PasswordAuthentication = true;
      KbdInteractiveAuthentication = true;
      # Root stays key-only; user accounts may log in by key or password.
      PermitRootLogin = "prohibit-password";
    };
  };
  # Host keys on the persistent root (migrated from /var/lib/m4max/ssh if present).
  services.openssh.hostKeys = [
    { type = "ed25519"; path = "/var/lib/os/ssh/ssh_host_ed25519_key"; }
  ];

  # ── Wired USB Ethernet (matched by type and driver, MAC DHCP client ID) ──
  systemd.network.networks."40-usb-ether" = {
    matchConfig = {
      Type = "ether";
      Driver = [ "r8152" "cdc_ether" "cdc_ncm" "ax88179_178a" ];
    };
    networkConfig.DHCP = "ipv4";
    dhcpV4Config.ClientIdentifier = "mac";
    linkConfig.RequiredForOnline = "no";
  };

  # ── Wi-Fi (Broadcom BCM4378/BCM4387/BCM4388, brcmfmac) ────────────────────
  networking.wireless.iwd.settings = {
    Rank = {
      BandModifier2_4GHz = 0.5;
      BandModifier5GHz = 1.5;
    };
    DriverQuirks.PowerSaveDisable = "brcmfmac";
  };

  # ── Lid close & sleep (kernel selects deep on sleep-tested, s2idle otherwise) ──
  # Suspend on lid close (battery and AC) unless docked to an external display;
  # ignore power-key taps (macsmc-input exposes Touch ID as KEY_POWER).
  # Hibernation stays disabled (unsupported on Apple Silicon).
  services.logind.settings.Login = {
    HandleLidSwitch = "suspend";
    HandleLidSwitchExternalPower = "suspend";
    HandleLidSwitchDocked = "ignore";
    HandleSuspendKey = "suspend";
    HandleHibernateKey = "ignore";
    HandlePowerKey = "ignore";
    # Give async brcmfmac + hci_bcm4377 resume reprobe and userspace resume
    # hooks plenty of headroom before logind can re-suspend on a closed lid.
    HoldoffTimeoutSec = "15s";
    IdleAction = "ignore";
  };
  systemd.targets.hibernate.enable = false;
  systemd.targets.hybrid-sleep.enable = false;

  # ── Panel & keyboard backlight (apple-panel-bl, apple::kbd_backlight) ──────
  # niri's brightness keys run `brightnessctl` as the user; let video write
  # backlight/* and input write leds/* (both groups are assigned in
  # configuration.nix / mac-keys.nix / oobe). Guarded against transient
  # hid-generic -> hid-apple device removals between udev match and RUN+=.
  services.udev.extraRules = ''
    ACTION=="add", SUBSYSTEM=="backlight", TEST=="brightness", RUN+="${pkgs.runtimeShell} -c 'test -e \"$$1\" && ${pkgs.coreutils}/bin/chgrp video \"$$1\" && ${pkgs.coreutils}/bin/chmod g+w \"$$1\" || true' -- /sys/class/backlight/%k/brightness"
    ACTION=="add", SUBSYSTEM=="leds", TEST=="brightness", RUN+="${pkgs.runtimeShell} -c 'test -e \"$$1\" && ${pkgs.coreutils}/bin/chgrp input \"$$1\" && ${pkgs.coreutils}/bin/chmod g+w \"$$1\" || true' -- /sys/class/leds/%k/brightness"
  '';
  environment.systemPackages = [ pkgs.brightnessctl ];

  # Fresh installs have no saved systemd-backlight state yet and boot with the
  # keyboard backlight at 0; default to 50% until the user saves a level.
  systemd.services.os-kbd-backlight-default = {
    description = "Default MacBook keyboard backlight to 50% on first boot";
    wantedBy = [ "multi-user.target" ];
    after = [ "systemd-backlight@leds:apple::kbd_backlight.service" ];
    unitConfig = {
      ConditionPathExists = [
        "/sys/class/leds/apple::kbd_backlight/brightness"
        "!/var/lib/systemd/backlight/platform-led-controller:leds:apple::kbd_backlight"
      ];
    };
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    script = ''
      ${lib.getExe pkgs.brightnessctl} --device=apple::kbd_backlight set 50%
    '';
  };

  # cfg80211's regulatory database.
  hardware.wirelessRegulatoryDatabase = true;
}
