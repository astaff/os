# M4 Max (T6041 / AGX3) graphics & GPU session guard:
#   - Mesa / RustiCL / Lavapipe / AVD VA-API: configured via `aurora.hardware.graphics`
#     from `nixos-aurora`'s binary cache (see j616c/default.nix).
#   - LLM: bare-metal AGX3 llama.cpp (`ggml-agx`).
#   - Optional fallback: set `"softwareEgl": true` in host.json to allow llvmpipe in niri.
{ lib, pkgs, host, ... }:
let
  softwareEgl = host.softwareEgl or false;
  sessionEnv =
    lib.optionalAttrs softwareEgl { NIRI_ALLOW_SOFTWARE_EGL = "1"; }
    // lib.optionalAttrs (host.gbmSoftware or false) { GBM_ALWAYS_SOFTWARE = "1"; };

  # Keep the packaged login-shell and shutdown logic. Import only desktop
  # variables into the user manager instead of the deprecated blanket import.
  loginVariables = lib.concatStringsSep " " [
    "PATH" "LANG" "SSH_AUTH_SOCK" "XDG_DATA_DIRS" "XDG_CONFIG_DIRS"
    "XDG_SESSION_ID" "XDG_SEAT" "XDG_VTNR" "XDG_SESSION_CLASS"
    "XDG_SESSION_DESKTOP" "XDG_SESSION_TYPE" "XDG_CURRENT_DESKTOP"
    "QT_QPA_PLATFORM" "QT_QPA_PLATFORMTHEME" "QT_QPA_PLATFORMTHEME_QT6"
    "NIXOS_OZONE_WL" "XCURSOR_THEME" "XCURSOR_SIZE"
  ];
  niriSession = pkgs.runCommandLocal "niri-login-session" { } ''
    substitute ${pkgs.niri}/bin/niri-session "$out" \
      --replace-fail 'systemctl --user import-environment' \
        'systemctl --user import-environment ${loginVariables}'
    chmod +x "$out"
  '';

  niriSessionGuarded = pkgs.writeShellScriptBin "niri-session-guarded" ''
    set -u
    ${lib.optionalString (!softwareEgl) ''
      has_render=0
      for _ in 1 2 3 4 5 6; do
        if ls /dev/dri/renderD* >/dev/null 2>&1; then
          has_render=1
          break
        fi
        sleep 0.5
      done
      if [ "$has_render" != "1" ]; then
        msg="ERROR: No hardware GPU render node (/dev/dri/renderD*) found; refusing to start niri without software EGL (would wedge VT1)."
        echo "$msg" >&2
        logger -t niri-session-guarded "$msg" 2>/dev/null || true
        echo "" >&2
        echo "=== /dev/dri ===" >&2
        ls -la /dev/dri 2>&1 >&2 || true
        echo "" >&2
        echo "Dropping to diagnostic shell. Check 'dmesg | grep -iE \"asahi|aurora|apple-drm|dcp\"'." >&2
        exec ${pkgs.bashInteractive}/bin/bash -l
      fi
    ''}
    # Keep session diagnostics in the journal until Niri acquires KMS.
    if [ -t 1 ]; then
      printf '\033[2J\033[H\033[?25l'
    fi
    exec ${pkgs.systemd}/bin/systemd-cat -t niri-session ${niriSession} "$@"
  '';
in
{
  environment.sessionVariables = sessionEnv;
  systemd.user.services.niri.environment = sessionEnv;

  nixpkgs.overlays = lib.optional softwareEgl (final: prev: {
    niri = prev.niri.overrideAttrs (old: {
      patches = (old.patches or [ ]) ++ [ ./patches/niri-software-egl.patch ];
    });
  });

  environment.systemPackages = [
    niriSessionGuarded
    pkgs.vulkan-tools
    pkgs.mesa-demos
    pkgs.glmark2
    pkgs.kmscube
  ];
}
