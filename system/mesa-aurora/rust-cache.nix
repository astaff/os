# Meson package cache for the fork's Rust subprojects (rusticl and friends), generated
# from the fork's own subprojects/*-rs.wrap (./wraps.json: url, file name and the sha256
# each .wrap declares). Same 30 crates as mesa-apple9's cache plus mach2 0.7.0 (only used
# by the macOS magma-gpu-rs path, fetched so meson never has to download).
{ lib, fetchurl, runCommand }:
let
  wraps = lib.importJSON ./wraps.json;
  fetch = w: fetchurl {
    inherit (w) url sha256;
    name = w.filename;
  };
in
runCommand "mesa-aurora-rust-package-cache" { } ''
  mkdir -p $out
  ${lib.concatMapStringsSep "\n" (w: "ln -s ${fetch w} $out/${w.filename}") wraps}
''
