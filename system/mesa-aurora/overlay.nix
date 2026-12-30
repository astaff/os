# Overlay: Mesa from the aurora-silicon fork (AGX3 compiler, native G17P/HAL200 path,
# with T6041 M4 Max support merged upstream in aurora-silicon/mesa).
#
#   nixpkgs.overlays = [ (import ./mesa-aurora/overlay.nix) ];
#   hardware.graphics.package = pkgs.mesa-aurora;
#   hardware.graphics.extraPackages = [ pkgs.mesa-aurora.opencl ]; # rusticl ICD (RUSTICL_ENABLE=asahi)
#
# Provided attributes:
#   mesa-aurora        the fork, built like nixpkgs' mesa (same derivation and outputs:
#                      out, opencl, spirv2dxil, cross_tools) with a reduced driver set.
#   mesa-aurora-tools  the same build with -Dtools=asahi,drm-shim and -Dbuild-tests=true,
#                      its asahi test suite run in checkPhase (logs in the output), plus
#                      asahi_clc/mesa_clc and the noop drm-shim (./host-tools.nix). Meant for
#                      the x86_64 Host.
# `mesa` itself is NOT replaced (its reverse dependencies would all rebuild).
#
# Driver set:
#   gallium: asahi, llvmpipe + softpipe (simpledrm/kms_swrast desktop), zink.
#   vulkan:  swrast (lavapipe) and asahi (Honeykrisp/"Borealis", aurora's native AGX3 path).
#   OpenCL:  rusticl, asahi enabled by default (gallium-rusticl-enable-drivers=asahi).
#
# Source: ./source.nix (pinned aurora-silicon/mesa commit), overridable by `mesa-aurora-src`.
final: prev:
let
  pin = import ./source.nix;
  src = final.mesa-aurora-src or (
    if builtins.pathExists ./source.tar.gz then ./source.tar.gz
    else prev.fetchFromGitHub { inherit (pin) owner repo rev hash; }
  );
  lib = prev.lib;
  dropFlags = names: flags:
    builtins.filter (f: !(lib.any (n: lib.hasPrefix "-D${n}=" f) names)) flags;
  auroraPatches = [ ];
in
{
  mesa-aurora =
    (prev.mesa.override {
      galliumDrivers = [ "aurora" "llvmpipe" "softpipe" "zink" ];
      vulkanDrivers = [ "swrast" "aurora" ];
      vulkanLayers = [ "device-select" "overlay" ];
      eglPlatforms = [ "x11" "wayland" ];
    }).overrideAttrs (old: {
      version = pin.version;
      inherit src;
      patches = (old.patches or [ ]) ++ auroraPatches;

      # nixpkgs' postPatch requires the GL headers to equal mesa-gl-headers (26.2.x);
      # the fork is 26.3.0-devel. postFixup still swaps in mesa-gl-headers.
      postPatch = ''
        patchShebangs .
      '';

      # d3d12 is not in the driver set, so nothing lands in the spirv2dxil output;
      # create it or Nix fails with "failed to produce output path" (track H).
      postInstall = (old.postInstall or "") + "\nmkdir -p $spirv2dxil\n";

      env = (old.env or { }) // {
        MESON_PACKAGE_CACHE_DIR = final.callPackage ./rust-cache.nix { };
      };

      mesonFlags = dropFlags [ "tools" "intel-rt" "teflon" "gallium-rusticl-enable-drivers" "amdgpu-virtio" "amd-options" ]
        old.mesonFlags ++ [
        "-Dgallium-rusticl-enable-drivers=aurora"
        "-Dintel-rt=disabled"
        "-Dteflon=false"
        "-Damd-options="
        # VA needs r600/radeonsi/nouveau/d3d12/virgl, none of which is built.
        "-Dgallium-va=disabled"
      ] ++ lib.optionals (prev.stdenv.buildPlatform.canExecute prev.stdenv.hostPlatform) [
        # Native build: build and install aurora_clc/mesa_clc (moved to cross_tools).
        "-Dtools=aurora"
      ];

      passthru = old.passthru // {
        aurora = { inherit (pin) rev; patches = auroraPatches; };
      };
    });

  mesa-aurora-tools = final.callPackage ./host-tools.nix { };
}
