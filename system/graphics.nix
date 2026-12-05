# M4 Max (T6041 / AGX3) graphics & GPU compute stack:
#   - Mesa: aurora-silicon/mesa (kmsro on DCP + asahi Gallium/Honeykrisp/Rusticl)
#   - LLM:  bare-metal AGX3 llama.cpp (ggml-agx)
#   - Optional fallback: set `"softwareEgl": true` in host.json to allow llvmpipe in niri.
{ lib, pkgs, host, ... }:
let
  llama-cpp = pkgs.callPackage ./inkling/llama-agx.nix { };
  softwareEgl = host.softwareEgl or false;
  sessionEnv =
    lib.optionalAttrs softwareEgl { NIRI_ALLOW_SOFTWARE_EGL = "1"; }
    // lib.optionalAttrs (host.gbmSoftware or false) { GBM_ALWAYS_SOFTWARE = "1"; };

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
    exec niri-session "$@"
  '';
in
{
  hardware.graphics = {
    enable = true;
    package = pkgs.mesa-aurora;
    extraPackages = [ pkgs.mesa-aurora.opencl ];
  };

  environment.sessionVariables = sessionEnv;
  systemd.user.services.niri.environment = sessionEnv;

  nixpkgs.overlays = [
    (import ./mesa-aurora/overlay.nix)
  ] ++ lib.optional softwareEgl (final: prev: {
    niri = prev.niri.overrideAttrs (old: {
      patches = (old.patches or [ ]) ++ [ ./patches/niri-software-egl.patch ];
    });
  });

  environment.systemPackages = [
    niriSessionGuarded
    llama-cpp
    pkgs.vulkan-tools
    pkgs.mesa-demos
    pkgs.glmark2
    pkgs.kmscube
  ];
}
