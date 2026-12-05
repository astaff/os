{ lib, runCommand, fetchFromGitHub, llvmPackages, python3 }:
let
  source = fetchFromGitHub {
    owner = "AsahiLinux";
    repo = "avd-fw";
    rev = "220b1e70c9d7dcccbf66d5194e372300aa3c5a32";
    hash = "sha256-LBXXC2cTjInbSqrul/fKkJ6C2GnQWRGGbE/FVBVYmlE=";
  };
in runCommand "avd-fw-v5-t1-220b1e7" {
  nativeBuildInputs = [ python3 llvmPackages.clang-unwrapped llvmPackages.lld llvmPackages.llvm ];
  meta = { description = "Open Apple AVD v5 tier-1 Cortex-M3 firmware"; license = lib.licenses.mit; };
} ''
  python3 ${./build-firmware.py} --source ${source} --out build \
    --clang ${llvmPackages.clang-unwrapped}/bin/clang \
    --lld ${llvmPackages.lld}/bin/ld.lld \
    --objcopy ${llvmPackages.llvm}/bin/llvm-objcopy
  mkdir -p $out/lib/firmware/apple $out/share/avd-fw
  cp build/avd-fw-v5-t1.bin $out/lib/firmware/apple/
  cp build/manifest.json build/avd-fw-v5-t1.elf build/avd-cm3-vectors-first.ld $out/share/avd-fw/
  cp ${source}/LICENSE $out/share/avd-fw/LICENSE
''
