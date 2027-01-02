# Built-in Apple ISP camera: kernel hardware denoising + zero-copy Vulkan factory lens dewarp.
# External USB UVC webcams are left untouched so PipeWire/WirePlumber exposes them natively.
# M1-M3 cameras (IMX248/IMX558) expose no distortion_data sysfs blob, so both pw-isp-dewarp
# and raw-ISP hiding stay inert at runtime and raw V4L2 nodes remain visible.
{ config, lib, pkgs, ... }:
let
  cfg = config.services.ispDewarp;
  defaultPackage = pkgs.callPackage ./isp-dewarp/package.nix { };

  wpRuleJson = builtins.toJSON [
    {
      matches = [
        { "node.name" = "~v4l2_input\\.platform-.*\\.isp.*"; }
      ];
      actions.update-props."node.disabled" = true;
    }
  ];

  updateWpRule = pkgs.writeShellScript "os-isp-dewarp-wp-config" ''
    set -euo pipefail
    conf_dir="/run/wireplumber/wireplumber.conf.d"
    conf_file="$conf_dir/50-isp-dewarp-hide-raw.conf"
    found=0
    for f in /sys/bus/platform/devices/*.isp/distortion_data; do
      if [ -r "$f" ]; then
        found=1
        break
      fi
    done
    if [ "$found" -eq 1 ]; then
      ${pkgs.coreutils}/bin/mkdir -p -m 0755 "$conf_dir"
      ${pkgs.coreutils}/bin/cat > "$conf_file.tmp" <<'EOF'
"monitor.v4l2.rules" = ${wpRuleJson}
EOF
      ${pkgs.coreutils}/bin/chmod 0644 "$conf_file.tmp"
      ${pkgs.coreutils}/bin/mv -f "$conf_file.tmp" "$conf_file"
    else
      ${pkgs.coreutils}/bin/rm -f "$conf_file"
    fi
  '';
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
      description = "Hide the raw uncropped Apple ISP V4L2 node in WirePlumber at runtime when ISP distortion_data is present.";
    };
  };

  config = lib.mkIf cfg.enable {
    environment.systemPackages = [ cfg.package ];

    systemd.user.services.wireplumber.environment = lib.mkIf cfg.hideRawIspNode {
      XDG_CONFIG_DIRS = lib.mkDefault "/run:/etc/xdg";
    };

    systemd.services.os-isp-dewarp-wp-config = lib.mkIf cfg.hideRawIspNode {
      description = "Generate runtime WirePlumber raw-ISP hide rule only when distortion_data exists";
      wantedBy = [ "multi-user.target" ];
      after = [ "os-firstboot.service" "systemd-udevd.service" "systemd-udev-trigger.service" ];
      before = [ "greetd.service" "display-manager.service" ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = updateWpRule;
      };
    };

    services.udev.extraRules = lib.mkIf cfg.hideRawIspNode ''
      ACTION=="add|change", SUBSYSTEM=="video4linux", ATTR{name}=="apple-isp", RUN+="${updateWpRule}"
    '';

    systemd.user.services.pw-isp-dewarp = {
      description = "Zero-copy Vulkan factory lens dewarp for Apple ISP";
      wantedBy = [ "pipewire.service" ];
      after = [ "pipewire.service" ];
      partOf = [ "pipewire.service" ];
      unitConfig = {
        ConditionUser = "!@system";
        ConditionPathExistsGlob = "/sys/bus/platform/devices/*.isp/distortion_data";
      };
      serviceConfig = {
        Type = "simple";
        ExecStart = "${cfg.package}/bin/pw-isp-dewarp";
        Restart = "on-failure";
        RestartSec = "2s";
      };
    };
  };
}
