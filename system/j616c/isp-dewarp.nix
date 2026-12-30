# Built-in Apple ISP camera: kernel hardware denoising + zero-copy Vulkan factory lens dewarp.
# External USB UVC webcams are left untouched so PipeWire/WirePlumber exposes them natively.
{ config, lib, pkgs, ... }:
let
  cfg = config.services.ispDewarp;
  defaultPackage = pkgs.callPackage ./isp-dewarp/package.nix { };
in
{
  options.services.ispDewarp = {
    enable = lib.mkEnableOption "Zero-copy Vulkan factory lens dewarp for built-in Apple ISP camera";

    package = lib.mkOption {
      type = lib.types.package;
      default = defaultPackage;
      defaultText = lib.literalExpression "pkgs.callPackage ./isp-dewarp/package.nix { }";
      description = "Package providing pw-isp-dewarp.";
    };

    hideRawIspNode = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Hide the raw uncropped Apple ISP V4L2 node in WirePlumber so apps see one clean MacBook Pro Camera.";
    };
  };

  config = lib.mkIf cfg.enable {
    environment.systemPackages = [ cfg.package ];

    services.pipewire.wireplumber.extraConfig."50-isp-dewarp-hide-raw" = lib.mkIf cfg.hideRawIspNode {
      "monitor.v4l2.rules" = [
        {
          matches = [
            { "node.name" = "~v4l2_input\\.platform-580000000\\.isp.*"; }
          ];
          actions.update-props."node.disabled" = true;
        }
      ];
    };

    systemd.user.services.pw-isp-dewarp = {
      description = "Zero-copy Vulkan factory lens dewarp for Apple ISP";
      wantedBy = [ "pipewire.service" ];
      after = [ "pipewire.service" ];
      partOf = [ "pipewire.service" ];
      unitConfig.ConditionUser = "!@system";
      serviceConfig = {
        Type = "simple";
        ExecStart = "${cfg.package}/bin/pw-isp-dewarp";
        Restart = "on-failure";
        RestartSec = "2s";
      };
    };
  };
}
