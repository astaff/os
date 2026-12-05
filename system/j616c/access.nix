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

  # ── The panel is never powered off ───────────────────────────────────────
  # Powering the DCP panel down (DPMS off, CRTC disable, compositor exit) crashes the
  # DCP firmware: the panel stays black until a reboot (2026-10-02, niri stopped by a
  # unit time limit: "apple-dcp: RTKit: co-processor has crashed" right after the
  # power on -> off sequence). So: no suspend (it powers the display down and is not
  # supported here anyway), lid and sleep keys ignored, console blanking off; niri's
  # idle power-off and quit binds are gone (home.nix, niri.kdl).
  services.logind.settings.Login = {
    HandleLidSwitch = "ignore";
    HandleLidSwitchExternalPower = "ignore";
    HandleLidSwitchDocked = "ignore";
    HandleSuspendKey = "ignore";
    HandleHibernateKey = "ignore";
    IdleAction = "ignore";
  };
  systemd.targets.sleep.enable = false;
  systemd.targets.suspend.enable = false;
  systemd.targets.hibernate.enable = false;
  systemd.targets.hybrid-sleep.enable = false;
  systemd.services.m4max-no-blank = {
    description = "m4-max: never blank the console";
    wantedBy = [ "multi-user.target" ];
    serviceConfig.Type = "oneshot";
    script = "echo 0 > /sys/module/kernel/parameters/consoleblank || true";
  };

  # ── Panel backlight (DCP: /sys/class/backlight/apple-panel-bl) ─────────────
  # niri's brightness keys run `brightnessctl --class=backlight` as the user;
  # brightnessctl's udev rule lets the video group write the backlight, and
  # the user is in video (configuration.nix).
  services.udev.packages = [ pkgs.brightnessctl ];
  environment.systemPackages = [ pkgs.brightnessctl ];

  # cfg80211's regulatory database (regulatory.db was missing in mx-nixos-handoff-hv-01).
  hardware.wirelessRegulatoryDatabase = true;

  # ── Bluetooth: BCM4388 via hci_bcm4377 (lkg-bt-03), BlueZ ──────────────────
  # The firmware (brcm/brcmbt4388c2-apple,hostomel-{a,u}.{bin,ptb}) comes with the
  # rest of the bundle's firmware (firmware.nix). desktop.nix already enables
  # hardware.bluetooth on the daily driver.
}
