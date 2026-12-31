# Core NixOS system configuration for J616c (MacBook Pro 16" M4 Max).
{ lib, pkgs, host, ... }:
let
  isOem = (host.user or "") == "" || (host.user or "") == "user";
in
{
  imports = [ ./waydroid.nix ];

  # ── Nix ─────────────────────────────────────────────────────────────────
  nixpkgs.config.allowUnfree = true; # google-chrome, claude-code

  # Aurora's binary cache is added by `aurora.hardware.substituter` in j616c/default.nix.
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

  zramSwap.enable = true;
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
      extraGroups = [ "wheel" ] ++ lib.optionals (!host.installMedia) [ "video" "audio" "render" "input" "uinput" ];
      hashedPasswordFile = lib.mkIf (!host.installMedia) "/var/lib/m4max/secrets/user-password.hash";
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
  networking.useDHCP = true;
  networking.wireless.iwd = {
    enable = true;
    settings.Settings.AutoConnect = true;
  };
  systemd.network.wait-online.enable = false;
  services.resolved.enable = true;

  # T6041 S2R deep sleep drops the PCIe link, so the BCM4388 reprobes
  # asynchronously (~1.7s after wake) as a new wiphy/ifindex (phy0 -> phy1 -> ...).
  # iwd handles the new wiphy and auto-connects on its own, while DMS caches the
  # pre-sleep iwd D-Bus object path until restarted. Wait for brcmfmac + iwd to
  # register the new Station object and restart DMS for any active user session
  # (works on both OEM OOBE accounts and Home Manager accounts) when the path changed.
  systemd.services.m4max-dms-wifi-resume = {
    description = "m4-max: refresh DMS after S2R Wi-Fi wiphy reprobe";
    wantedBy = [ "suspend.target" ];
    after = [ "suspend.target" ];
    serviceConfig.Type = "simple";
    path = [ pkgs.coreutils pkgs.systemd pkgs.util-linux ];
    script = ''
      set -u
      state_file=/run/m4max-dms-wifi-path
      prev=$(cat "$state_file" 2>/dev/null || true)

      cur=""
      phy_idx=""
      i=0
      while [ "$i" -lt 60 ]; do
        if [ -e /sys/class/net/wlan0/phy80211 ] && [ -r /sys/class/net/wlan0/ifindex ]; then
          phy=$(basename "$(readlink -f /sys/class/net/wlan0/phy80211)" 2>/dev/null || true)
          phy_idx=''${phy#phy}
          ifidx=$(cat /sys/class/net/wlan0/ifindex 2>/dev/null || true)
          if [ -n "$phy_idx" ] && [ -n "$ifidx" ]; then
            obj="/net/connman/iwd/$phy_idx/$ifidx"
            if busctl --no-pager get-property net.connman.iwd "$obj" net.connman.iwd.Station State >/dev/null 2>&1; then
              cur="$obj"
              break
            fi
          fi
        fi
        sleep 0.25
        i=$((i + 1))
      done

      [ -n "$cur" ] || exit 0
      printf '%s\n' "$cur" > "$state_file"

      if [ "$cur" = "$prev" ] || { [ -z "$prev" ] && [ "$phy_idx" = "0" ]; }; then
        exit 0
      fi

      for rdir in /run/user/[0-9]*; do
        [ -S "$rdir/bus" ] || continue
        uid=''${rdir##*/}
        case "$uid" in
          *[!0-9]*|"") continue ;;
        esac
        [ "$uid" -ge 1000 ] || continue
        user=$(id -nu "$uid" 2>/dev/null) || continue
        if runuser -u "$user" -- env \
          XDG_RUNTIME_DIR="$rdir" \
          DBUS_SESSION_BUS_ADDRESS="unix:path=$rdir/bus" \
          systemctl --user is-active --quiet dms.service; then
          runuser -u "$user" -- env \
            XDG_RUNTIME_DIR="$rdir" \
            DBUS_SESSION_BUS_ADDRESS="unix:path=$rdir/bus" \
            systemctl --user restart dms.service || true
        fi
      done
    '';
  };

  services.udev.extraRules = ''
    ACTION=="add", SUBSYSTEM=="net", KERNEL=="wlan0", TAG+="systemd", ENV{SYSTEMD_WANTS}+="m4max-dms-wifi-resume.service"
  '';

  environment.systemPackages = with pkgs; [ git curl vim python3 ];
}
