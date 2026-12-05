# Mirrored verbatim from the Host's /etc/nixos/rust-default.nix (2026-10-18).
# rustup starts without a default toolchain, so cargo/rustc fail on a fresh
# install. At each login this selects stable when no default is set yet and
# keeps stable at the newest release. It retries until the network is up.
# A default chosen later (e.g. `rustup default nightly`) is left alone.
{ lib, pkgs, ... }:
let
  rustup = lib.getExe' pkgs.rustup "rustup";
in
{
  systemd.user.services.rustup-default-stable = {
    description = "Default rustup to the latest stable Rust";
    wantedBy = [ "default.target" ];
    serviceConfig = {
      Type = "oneshot";
      ExecStart = toString (pkgs.writeShellScript "rustup-default-stable" ''
        set -eu
        ${rustup} default >/dev/null 2>&1 || ${rustup} default stable
        ${rustup} update stable --no-self-update
      '');
      Restart = "on-failure";
      RestartSec = "5min";
    };
  };
}
