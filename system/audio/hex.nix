# System-wide Hex local voice dictation & meeting capture (enabled by default).
#
# Pre-bakes Parakeet TDT 0.6B v3 (Q8_0) + Silero VAD v6.2 in /nix/store and seeds
# each user's `~/.local/share/hex` before `hex service` starts, so offline dictation
# (`Ctrl+Shift+Space`) works immediately on first login after OOBE without network
# access or Home Manager activation.
{ lib, pkgs, inputs, ... }:
let
  hexPkg = inputs.hex.packages.${pkgs.stdenv.hostPlatform.system}.hex;
  models = pkgs.callPackage ./hex-models.nix { };
  seed = pkgs.callPackage ./seed-hex.nix { hex = hexPkg; };

  hexLaunch = pkgs.writeShellScript "os-hex-service" ''
    set -eu
    support_dir="''${XDG_DATA_HOME:-$HOME/.local/share}/hex"
    mkdir -p -m 700 "$support_dir/models"
    link_model() {
      local src="$1"
      local name="$2"
      local dst="$support_dir/models/$name"
      if [ ! -e "$dst" ] || [ -L "$dst" ]; then
        ln -sfn "$src" "$dst"
      fi
    }
    link_model "${models.parakeet}" "${models.parakeet.name}"
    link_model "${models.vad}" "${models.vad.name}"
    ${seed} "$support_dir"
    if [ -f "$support_dir/session.env" ]; then
      set -a
      # shellcheck disable=SC1090
      . "$support_dir/session.env"
      set +a
    fi

    i=0
    while [ "$i" -lt 30 ]; do
      if [ -n "''${WAYLAND_DISPLAY:-}" ]; then
        case "$WAYLAND_DISPLAY" in
          /*) sock="$WAYLAND_DISPLAY" ;;
          *) sock="''${XDG_RUNTIME_DIR:-/nonexistent}/$WAYLAND_DISPLAY" ;;
        esac
        [ -S "$sock" ] && break
      elif [ -n "''${DISPLAY:-}" ]; then
        ${pkgs.xprop}/bin/xprop -root _NET_SUPPORTING_WM_CHECK 2>/dev/null \
          | ${pkgs.gnugrep}/bin/grep -Eq 'window id # 0x0*[1-9a-fA-F][0-9a-fA-F]*' && break
      fi
      sleep 1
      i=$((i + 1))
    done

    export HEX_APPLICATION_SUPPORT_DIR="$support_dir"
    exec ${lib.getExe hexPkg} service
  '';
in
{
  # Make the tray mark available before the shell caches icon lookups on
  # first login. Hex otherwise writes it into the user's data dir at runtime.
  environment.systemPackages = [
    hexPkg
    (pkgs.runCommandLocal "hex-tray-icon" { } ''
      install -Dm644 ${inputs.hex}/resources/linux/tray-symbolic.svg \
        "$out/share/icons/hicolor/scalable/apps/anomaly.hex-symbolic.svg"
    '')
  ];

  systemd.user.services.hex = {
    description = "Hex local voice dictation";
    path = [
      pkgs.pipewire
      pkgs.xdg-utils
      "/run/current-system/sw"
    ];
    after = [ "graphical-session.target" ];
    partOf = [ "graphical-session.target" ];
    wantedBy = [ "graphical-session.target" ];
    unitConfig.ConditionUser = "!@system";
    serviceConfig = {
      Type = "notify";
      NotifyAccess = "main";
      ExecStart = toString hexLaunch;
      TimeoutStartSec = 35;
      TimeoutStopSec = 30;
      Restart = "on-failure";
      RestartSec = 5;
      UMask = "0077";
    };
  };
}
