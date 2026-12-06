# Remote access and the panel/Bluetooth bits of the daily driver
# (DECISIONS "NixOS daily driver", 2026-10-02).
{ lib, pkgs, host, config, ... }:
let
  isOem = (host.user or "") == "" || (host.user or "") == "user";
  # The Host's public key (~/.ssh/id_ed25519_mac.pub, the key the Host already uses
  # for this Mac). Public only; stage.sh copies nothing else from ~/.ssh.
  hostKeys = lib.optional (builtins.pathExists ../authorized_keys.pub) (lib.fileContents ../authorized_keys.pub);
in
{
  # ── sshd: key only, port 22 open on the LAN ───────────────────────────────
  services.openssh = {
    enable = true;
    openFirewall = true;
    ports = [ 22 ];
    settings = {
      PasswordAuthentication = false;
      KbdInteractiveAuthentication = false;
      # Root by key only (the Host's key): the Host updates the system over the wired
      # link (nixos/update.sh: nix copy to root, switch-to-configuration boot), and a
      # Mac whose internal keyboard fails natively stays reachable. No passwords.
      PermitRootLogin = "prohibit-password";
    };
  };
  users.users = (lib.optionalAttrs (!isOem) {
    ${host.user} = {
      openssh.authorizedKeys.keys = hostKeys;
      # Per-install secret that survives trial mode: the Host keeps its hash in
      # /etc/forge; here /etc is a tmpfs until the commit (safety.nix), so the hash
      # lives on the root's /var (0700 dir, 0600 file, never in the store) and every
      # trial boot recreates the account from it.
      hashedPasswordFile = lib.mkForce "/var/lib/m4max/secrets/user-password.hash";
    };
  }) // {
    root.openssh.authorizedKeys.keys = hostKeys;
  };
  # Host keys on the persistent root: in trial mode /etc is a tmpfs (safety.nix).
  services.openssh.hostKeys = [
    { type = "ed25519"; path = "/var/lib/m4max/ssh/ssh_host_ed25519_key"; }
  ];

  # ── Wired USB Ethernet (the j616c link to the Host, or any LAN) ─────────────
  # Matched by type and driver, not by name. DHCP under the MAC client identifier,
  # as the loop initramfs's udhcpc asks: the Host's j616c-direct has a single
  # address and gives it to that identity even while the initramfs's lease is held
  # (networkd's DUID was refused: mx-nixos-update-native-01). Not required for
  # "online". Wi-Fi stays with iwd (configuration.nix).
  systemd.network.networks."40-usb-ether" = {
    matchConfig = {
      Type = "ether";
      Driver = [ "r8152" "cdc_ether" "cdc_ncm" "ax88179_178a" ];
    };
    networkConfig.DHCP = "ipv4";
    dhcpV4Config.ClientIdentifier = "mac";
    linkConfig.RequiredForOnline = "no";
  };

  # ── Wi-Fi (BCM4388, brcmfmac) ─────────────────────────────────────────────
  # Measured 2026-10-02 on the J616c: iwd stayed on a crowded 2.4 GHz AP (802.11n,
  # ~47 Mbit/s) although the same network was on 5 GHz; preferring 5 GHz and turning
  # brcmfmac's power save off gave 802.11ac 2x2 and ~186 Mbit/s, ping 4.6 -> 2.4 ms.
  # (The chip manages its own regulatory domain; 5/6 GHz are already allowed.)
  networking.wireless.iwd.settings = {
    Rank = {
      BandModifier2_4GHz = 0.5;
      BandModifier5GHz = 1.5;
    };
    DriverQuirks.PowerSaveDisable = "brcmfmac";
  };

  # ── Lid close & deep sleep (T6041 S2R via t6041-sleep + aura S2R mailbox) ──
  # Suspend to RAM (deep) on lid close (battery and AC) unless docked to an
  # external display; ignore power-key taps (macsmc-input exposes Touch ID as
  # KEY_POWER). Hibernation stays disabled (unsupported on Apple Silicon).
  services.logind.settings.Login = {
    HandleLidSwitch = "suspend";
    HandleLidSwitchExternalPower = "suspend";
    HandleLidSwitchDocked = "ignore";
    HandleSuspendKey = "suspend";
    HandleHibernateKey = "ignore";
    HandlePowerKey = "ignore";
    # Give async brcmfmac (~2s) + hci_bcm4377 (~1.2s) resume reprobe and
    # userspace resume hooks plenty of headroom before logind can re-suspend
    # on a closed lid (2s caused 1s rapid-resuspend thrashing).
    HoldoffTimeoutSec = "15s";
    IdleAction = "ignore";
  };
  systemd.targets.hibernate.enable = false;
  systemd.targets.hybrid-sleep.enable = false;
  systemd.services.m4max-no-blank = {
    description = "m4-max: never blank the console";
    wantedBy = [ "multi-user.target" ];
    serviceConfig.Type = "oneshot";
    script = "echo 0 > /sys/module/kernel/parameters/consoleblank || true";
  };

  # ── Panel & keyboard backlight (apple-panel-bl, apple::kbd_backlight) ──────
  # niri's brightness keys run `brightnessctl` as the user; brightnessctl's udev
  # rules let video write backlight/* and input write leds/* (both groups are
  # assigned in configuration.nix / mac-keys.nix / oobe).
  services.udev.packages = [ pkgs.brightnessctl ];
  environment.systemPackages = [ pkgs.brightnessctl ];

  # Fresh installs have no saved systemd-backlight state yet and boot with the
  # keyboard backlight at 0; default to 50% until the user saves a level.
  systemd.services.m4max-kbd-backlight-default = {
    description = "m4-max: default keyboard backlight to 50% on first boot";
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

  # cfg80211's regulatory database (regulatory.db was missing in mx-nixos-handoff-hv-01).
  hardware.wirelessRegulatoryDatabase = true;

  # ── Bluetooth: BCM4388 via hci_bcm4377 (lkg-bt-03), BlueZ ──────────────────
  # The firmware (brcm/brcmbt4388c2-apple,hostomel-{a,u}.{bin,ptb}) comes with the
  # rest of the bundle's firmware (firmware.nix). desktop.nix already enables
  # hardware.bluetooth on the daily driver.
}
