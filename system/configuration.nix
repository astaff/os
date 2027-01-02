# Core NixOS system configuration for Apple Silicon MacBooks (M1-M4).
{ config, lib, pkgs, host, ... }:
let
  isOem = (host.user or "") == "" || (host.user or "") == "user";
in
{
  imports = [ ./waydroid.nix ];

  # ── Nix ─────────────────────────────────────────────────────────────────
  nixpkgs.config.allowUnfree = true; # google-chrome, claude-code

  # Aurora's binary cache is added by `aurora.hardware.substituter` in macbook/default.nix.
  nix.settings = {
    experimental-features = [ "nix-command" "flakes" ];
    trusted-users = [ "root" ];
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

  # ── Base system, shell & power ──────────────────────────────────────────
  # Leave /etc/localtime writable on the default OEM image ("UTC"/"") so os-firstboot
  # can apply the harvested macOS timezone immediately; once host.json sets a custom
  # timeZone, NixOS manages it declaratively on later nixos-rebuild switch.
  time.timeZone = if host.timeZone == "" || host.timeZone == "UTC" then null else host.timeZone;
  i18n.defaultLocale = host.locale;
  i18n.extraLocaleSettings.LC_MESSAGES = host.language;
  i18n.supportedLocales = [ "all" ];
  console.useXkbConfig = true;
  services.xserver.xkb.layout = host.keyboard;

  zramSwap = {
    enable = true;
    memoryPercent = lib.mkDefault 50;
    memoryMax = lib.mkDefault null;
  };
  services.power-profiles-daemon.enable = true;

  # System-wide zsh + oh-my-zsh + direnv defaults so OOBE-created users get them
  # immediately without waiting for Home Manager activation.
  programs.zsh = {
    enable = true;
    ohMyZsh = {
      enable = true;
      theme = "robbyrussell";
      plugins = [ "git" ];
    };
    shellAliases.ls = "lsd";
    interactiveShellInit = ''
      export PATH="$HOME/.cargo/bin:$HOME/.bun/bin:$HOME/.local/bin:$PATH"
    '';
  };
  programs.direnv = {
    enable = true;
    nix-direnv.enable = true;
  };
  users.defaultUserShell = pkgs.zsh;

  users.users = lib.optionalAttrs (!isOem) {
    ${host.user} = {
      isNormalUser = true;
      shell = pkgs.zsh;
      extraGroups = [ "wheel" ]
        ++ lib.optionals (!host.installMedia) ([ "video" "audio" "render" "input" "uinput" ]
          ++ lib.optional (host.sepTouchId or true) "sep-key");
      hashedPasswordFile = lib.mkIf (!host.installMedia) "/var/lib/os/secrets/user-password.hash";
    };
  };

  # ── Network: iwd (wifi) + systemd-networkd (DHCP) + resolved (DNS) ──────
  # Leave /etc/hostname writable on the pre-built OEM image (isOem) so os-oobe
  # can persist the user's chosen hostname via `hostnamectl hostname`; once OOBE
  # writes a real user + hostname into host.json, NixOS manages it declaratively
  # (falling back to "macbook" only when non-OEM and hostname is unset/null).
  networking.hostName = lib.mkForce (
    if isOem || (host.installMedia or false) || (host.hostname or "") == "oem" then ""
    else if (host.hostname or null) == null || (host.hostname or "") == "" then "macbook"
    else host.hostname
  );
  # In OEM / imperative-hostname mode (networking.hostName == ""), point systemd-hostnamed
  # at writable /etc paths so `hostnamectl hostname` persists StaticHostname without hitting
  # EROFS on the read-only /etc/static/* NixOS symlinks.
  systemd.services."systemd-hostnamed".environment = lib.mkIf (config.networking.hostName == "") {
    SYSTEMD_ETC_HOSTNAME = lib.mkForce "/etc/hostname";
    SYSTEMD_ETC_MACHINE_INFO = lib.mkForce "/etc/machine-info";
  };
  networking.useNetworkd = true;
  networking.useDHCP = true;
  networking.wireless.iwd = {
    enable = true;
    settings.Settings.AutoConnect = true;
  };
  systemd.network.wait-online.enable = false;
  services.resolved.enable = true;

  environment.systemPackages = with pkgs; [ git curl vim python3 ];
}
