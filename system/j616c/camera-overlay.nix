# Idiomatic NixOS module for J616c built-in Apple ISP lens dewarp +
# generalized external USB UVC camera overlays (zero Logitech hardcoding).
{ config, lib, pkgs, ... }:
let
  cfg = config.services.cameraOverlay;
  defaultPackage = pkgs.callPackage ./camera-overlay/package.nix { };
in
{
  options.services.cameraOverlay = {
    enable = lib.mkEnableOption "Apple ISP dewarp and generalized USB UVC camera overlay suite";

    package = lib.mkOption {
      type = lib.types.package;
      default = defaultPackage;
      defaultText = lib.literalExpression "pkgs.callPackage ./camera-overlay/package.nix { }";
      description = "Package providing pw-isp-dewarp, pw-uvc-overlay, cam-overlay, and overlay assets.";
    };

    isp.enable = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Enable the zero-copy Vulkan Apple ISP factory dewarp + lazy overlay user service.";
    };

    uvc = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Enable the generalized hotplug PipeWire wrapper for external USB UVC cameras.";
      };

      width = lib.mkOption {
        type = lib.types.ints.positive;
        default = 1280;
        description = "Preferred capture width for external USB UVC cameras.";
      };

      height = lib.mkOption {
        type = lib.types.ints.positive;
        default = 720;
        description = "Preferred capture height for external USB UVC cameras.";
      };

      threads = lib.mkOption {
        type = lib.types.ints.between 1 12;
        default = 4;
        description = "ARMv8.2-FP16 NEON worker threads for lazy pose inference when an overlay is active.";
      };
    };

    hideRawNodes = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Hide raw Apple ISP and raw external USB UVC WirePlumber nodes so apps see one clean camera per device.";
    };
  };

  config = lib.mkIf cfg.enable {
    environment.systemPackages = [ cfg.package ];

    services.pipewire.wireplumber.extraConfig."50-camera-overlay-hide-raw" = lib.mkIf cfg.hideRawNodes {
      "monitor.v4l2.rules" =
        lib.optionals cfg.isp.enable [
          {
            matches = [
              { "node.name" = "~v4l2_input\\.platform-580000000\\.isp.*"; }
            ];
            actions = {
              update-props = {
                "node.disabled" = true;
              };
            };
          }
        ]
        ++ lib.optionals cfg.uvc.enable [
          {
            matches = [
              {
                "node.name" = "~v4l2_input\\..*";
                "api.v4l2.cap.driver" = "uvcvideo";
              }
            ];
            actions = {
              update-props = {
                "node.disabled" = true;
              };
            };
          }
        ];
      "monitor.libcamera.rules" = lib.optionals cfg.uvc.enable [
        {
          matches = [
            { "node.name" = "~libcamera_input\\./base/usb@.*"; }
          ];
          actions = {
            update-props = {
              "node.disabled" = true;
            };
          };
        }
      ];
    };

    systemd.user.services.pw-isp-dewarp = lib.mkIf cfg.isp.enable {
      description = "Zero-copy Vulkan factory lens dewarp + lazy camera overlay for Apple ISP";
      wantedBy = [ "pipewire.service" ];
      after = [ "pipewire.service" ];
      partOf = [ "pipewire.service" ];
      unitConfig = {
        ConditionUser = "!@system";
      };
      serviceConfig = {
        Type = "simple";
        ExecStart = "${cfg.package}/bin/pw-isp-dewarp";
        Restart = "on-failure";
        RestartSec = "2s";
      };
    };

    systemd.user.services.pw-uvc-overlay = lib.mkIf cfg.uvc.enable {
      description = "Generalized hotplug PipeWire camera overlay wrapper for external USB UVC webcams";
      wantedBy = [ "pipewire.service" ];
      after = [ "pipewire.service" ];
      partOf = [ "pipewire.service" ];
      unitConfig = {
        ConditionUser = "!@system";
      };
      serviceConfig = {
        Type = "simple";
        ExecStart = "${cfg.package}/bin/pw-uvc-overlay --width ${toString cfg.uvc.width} --height ${toString cfg.uvc.height} --threads ${toString cfg.uvc.threads}";
        Restart = "on-failure";
        RestartSec = "2s";
      };
    };
  };
}
