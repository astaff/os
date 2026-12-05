# target/loop-wdt.c, built exactly as loop-build builds it for the rootfs
# (crates/loop-build/src/steps.rs target_cc, freestanding): static, no libc.
{ stdenv, src }:
stdenv.mkDerivation {
  pname = "m4max-loop-wdt";
  version = "1";
  inherit src;
  dontUnpack = true;
  hardeningDisable = [ "all" ];
  buildPhase = ''
    $CC -ffreestanding -fno-stack-protector -fno-builtin -fno-pic -O2 -Wall -Wextra \
      -nostdlib -static -Wl,-e,_start -Wl,-z,max-page-size=16384 -o loop-wdt $src
  '';
  installPhase = "install -Dm755 loop-wdt $out/bin/loop-wdt";
  dontStrip = false;
}
