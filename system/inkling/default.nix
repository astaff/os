# Home Manager module: writable `pi` default configuration for local Inkling-2-Mini (:8080).
#
# `inkling-server` and `qwen-server.service` live system-wide in system/desktop.nix
# so every user (including OOBE-created accounts) has them immediately on first boot.
# This module seeds writable `~/.pi/agent/{models,settings}.json` when missing (and
# replaces any legacy read-only `/nix/store` symlink) so `pi` can edit settings freely
# and user changes survive `nixos-rebuild switch`.
{ lib, pkgs, config, host, ... }:
let
  cfg = config.services.inkling;
  osDefaults = import ../os-defaults.nix { inherit lib pkgs host; };
in
{
  options.services.inkling = {
    enable = lib.mkEnableOption "Inkling-2-Mini local llama-server (ggml-agx, -np 2) and pi config";
    modelsDir = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/models/inkling";
      description = "Directory containing Inkling-2-Mini GGUF weights (model, mmproj, dspark); falls back to ~/llama/models if absent.";
    };
    useNixBuild = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Use the Nix-built llama-cpp-agx llama-server instead of ~/llama/llama-ggml-agx/build/bin/llama-server.";
    };
  };

  config = lib.mkIf cfg.enable {
    home.activation.seedPiDefaults = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
      pi_dir="$HOME/.pi/agent"
      mkdir -p "$pi_dir"
      if [ ! -e "$pi_dir/models.json" ] || [ -L "$pi_dir/models.json" ]; then
        rm -f "$pi_dir/models.json"
        install -m 644 ${osDefaults.piModelsJson} "$pi_dir/models.json"
      fi
      if [ ! -e "$pi_dir/settings.json" ] || [ -L "$pi_dir/settings.json" ]; then
        rm -f "$pi_dir/settings.json"
        install -m 644 ${osDefaults.piSettingsJson} "$pi_dir/settings.json"
      fi
    '';
  };
}
