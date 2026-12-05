# Overlay: Mesa from the aurora-silicon fork (AGX3 compiler, native G17P/HAL200 path),
# patched to admit the T6041 (M4 Max) on the asahi_m4 kernel.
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
# Patches (./patches, each small; the fork checkout is never modified):
#   t6041-admission.patch       chip 0x6041 gen 16 variant X/C, 4 clusters -> G17P class,
#                               "Apple M4 Max" name, zink device id, admission test
#   params-compat.patch         upstream-UAPI kernel params: mask features, imply USC 3 /
#                               HAL200 for T6041, reserve the asahi_m4 0x71..0x73 VA range
#   usc-4-clusters.patch        USC base page returns in every slot for clusters 2/3
#                               (hypothesis to be tested on hardware)
#   drm-shim-t6041.patch        noop shim identities (aurora-UAPI t6041/t6041x, t6041-gravity); tests
#   g17p-linear-pbe-stride.patch  AGX3 linear PBE row pitch encoded as pitch - 4 (AGX2's
#                               proven encoding at the same bits), not pitch - 16;
#                               ASAHI_G17P_LINEAR_PBE_STRIDE_BIAS=16 restores the old one
#   rusticl-local-preflight.patch  carried over from mesa-apple9 unchanged
#
# Source: ./source.nix (local fork, pinned commit), overridable by `mesa-aurora-src`.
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
      galliumDrivers = [ "asahi" "llvmpipe" "softpipe" "zink" ];
      vulkanDrivers = [ "swrast" "asahi" ];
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

      mesonFlags = dropFlags [ "tools" "intel-rt" "teflon" "gallium-rusticl-enable-drivers" ]
        old.mesonFlags ++ [
        "-Dgallium-rusticl-enable-drivers=asahi"
        "-Dintel-rt=disabled"
        "-Dteflon=false"
        # VA needs r600/radeonsi/nouveau/d3d12/virgl, none of which is built.
        "-Dgallium-va=disabled"
      ] ++ lib.optionals (prev.stdenv.buildPlatform.canExecute prev.stdenv.hostPlatform) [
        # Native build: build and install asahi_clc/mesa_clc (moved to cross_tools).
        "-Dtools=asahi"
      ];

      passthru = old.passthru // {
        aurora = { inherit (pin) rev; patches = auroraPatches; };
      };
    });

  mesa-aurora-tools = final.callPackage ./host-tools.nix { };
}
