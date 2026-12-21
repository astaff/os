# Optional Home Manager integration. The upstream service installs the user's
# chosen model asynchronously. It sees the initial choice before first start.
{ config, lib, pkgs, inputs, ... }:
let
  seed = pkgs.callPackage ./seed-hex.nix { hex = config.programs.hex.package; };
in {
  imports = [ inputs.hex.homeManagerModules.hex ];
  programs.hex = {
    enable = true;
    autostart = true;
    installModel = true;
  };
  home.activation.hexAudio = lib.hm.dag.entryBetween [ "reloadSystemd" ] [ "writeBoundary" ] ''
    run ${seed} ${lib.escapeShellArg "${config.xdg.dataHome}/hex"}
  '';
}
