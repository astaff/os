# Mirrored from the Host's /etc/nixos/configuration.nix (forge, 2026-09-29). Changes
# are marked "m4-max:"; everything else is the Host's text.
{ lib, pkgs, host, ... }:
let
  isOem = (host.user or "") == "" || (host.user or "") == "user";
in
{
  imports = [ ./waydroid.nix ];
  # ── Nix ─────────────────────────────────────────────────────────────────
  nixpkgs.config.allowUnfree = true; # chrome, claude-code, nvidia, cuda

  nix.settings = {
    experimental-features = [ "nix-command" "flakes" ];
    trusted-users = [ "root" "@wheel" ];
    auto-optimise-store = true;
    extra-substituters = [ "https://cache.numtide.com" ];
    extra-trusted-public-keys = [
      "niks3.numtide.com-1:DTx8wZduET09hRmMtKdQDxNNthLQETkc/yaX7M4qK0g="
    ];
  };
  nix.gc = {
    automatic = true;
    dates = "weekly";
    persistent = false;
    options = "--delete-older-than 14d";
  };
  services.fstrim.enable = lib.mkDefault false;

  # ── Base system ─────────────────────────────────────────────────────────
  # m4-max: no bootloader (systemd-boot/GRUB on the Host). m1n1 and the loop
  # initramfs boot this root; see j616c/default.nix.

  # Leave /etc/localtime writable on the default OEM image ("UTC"/"") so os-firstboot
  # can apply the harvested macOS timezone immediately; once host.json sets a custom
  # timeZone, NixOS manages it declaratively on later nixos-rebuild switch.
  time.timeZone = if host.timeZone == "" || host.timeZone == "UTC" then null else host.timeZone;
  i18n.defaultLocale = host.locale;
  i18n.extraLocaleSettings.LC_MESSAGES = host.language;
  # Include every locale in the prebuilt archive; changing locale stays cheap.
  i18n.supportedLocales = [ "all" ];
  console.useXkbConfig = true;
  services.xserver.xkb.layout = host.keyboard;

  users.users = lib.optionalAttrs (!isOem) {
    ${host.user} = {
      isNormalUser = true;
      # video/render: GPU compute for llama.cpp (ROCm needs /dev/kfd)
      extraGroups = [ "wheel" ] ++ lib.optionals (!host.installMedia) [ "video" "render" "input" ];
      # The installer writes the hash outside the world-readable Nix store.
      hashedPasswordFile = lib.mkIf (!host.installMedia) "/etc/forge/user-password.hash";
    };
  };

  # ── Network: iwd (wifi) + systemd-networkd (DHCP) + resolved (DNS) ──────
  # Leave /etc/hostname writable on the pre-built default image ("j616c"/"os") so
  # os-oobe can persist the user's chosen hostname via `hostnamectl set-hostname`;
  # once host.json sets a custom hostname, NixOS manages it declaratively.
  networking.hostName = lib.mkForce (
    if host.hostname == "j616c" || host.hostname == "os" then "" else host.hostname
  );
  networking.useNetworkd = true;
  networking.useDHCP = true; # networkd DHCP on every ethernet + wifi link
  networking.wireless.iwd = {
    enable = true;
    settings.Settings.AutoConnect = true;
  };
  systemd.network.wait-online.enable = false; # don't stall boot on wifi
  services.resolved.enable = true; # also gives Tailscale MagicDNS split DNS

  environment.systemPackages = with pkgs; [ git curl vim ];

  # m4-max: system.stateVersion is set in j616c/default.nix (a new install: 26.11).
}
