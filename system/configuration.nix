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

  # m4-max: T6041 S2R deep sleep drops the PCIe link, so the BCM4388 reprobes
  # asynchronously (~1.7s after wake) as a new wiphy/ifindex (phy0 -> phy1 -> ...).
  # iwd handles the new wiphy and auto-connects on its own, but DMS 1.6.2 caches
  # the pre-sleep iwd D-Bus object path and fails Wi-Fi operations with
  # "No matching method found" until restarted. Run after suspend.target (once
  # user.slice is thawed), wait for brcmfmac + iwd to register the new Station
  # object, and restart DMS only when the iwd object path actually changed.
  systemd.services.m4max-dms-wifi-resume = lib.mkIf (!isOem) {
    description = "m4-max: refresh DMS after S2R Wi-Fi wiphy reprobe";
    wantedBy = [ "suspend.target" ];
    after = [ "suspend.target" ];
    serviceConfig = {
      Type = "simple";
    };
    path = [ pkgs.coreutils pkgs.systemd pkgs.util-linux ];
    script = ''
      set -u
      state_file=/run/m4max-dms-wifi-path
      prev=$(cat "$state_file" 2>/dev/null || true)

      # Wait for brcmfmac's async firmware reprobe (~1.7s) and iwd's D-Bus
      # registration of the new wiphy/device object (up to 15s).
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

      # Skip restart if the wiphy/ifindex did not change (e.g. aborted suspend
      # or hot resume where phy0 stayed intact).
      if [ "$cur" = "$prev" ] || { [ -z "$prev" ] && [ "$phy_idx" = "0" ]; }; then
        exit 0
      fi

      uid=$(id -u ${lib.escapeShellArg host.user} 2>/dev/null) || exit 0
      [ -d "/run/user/$uid" ] || exit 0
      if runuser -u ${lib.escapeShellArg host.user} -- env \
        XDG_RUNTIME_DIR="/run/user/$uid" \
        DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" \
        systemctl --user is-active --quiet dms.service; then
        runuser -u ${lib.escapeShellArg host.user} -- env \
          XDG_RUNTIME_DIR="/run/user/$uid" \
          DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" \
          systemctl --user restart dms.service
      fi
    '';
  };

  # Also trigger the refresh on net/wlan0 add so raw rtcwake -m mem /
  # /sys/power/state sleeps (which bypass suspend.target) refresh DMS too.
  services.udev.extraRules = lib.mkIf (!isOem) ''
    ACTION=="add", SUBSYSTEM=="net", KERNEL=="wlan0", TAG+="systemd", ENV{SYSTEMD_WANTS}+="m4max-dms-wifi-resume.service"
  '';

  environment.systemPackages = with pkgs; [ git curl vim ];

  # m4-max: system.stateVersion is set in j616c/default.nix (a new install: 26.11).
}
