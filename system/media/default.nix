# Apple AVD decode on the Aurora desktop: native H.264, HEVC, VP9 and AV1.
# HEVC promotion in the kernel is restricted to the qualified T6041 layout.
{ lib, pkgs, host, ... }:
let
  firmware = pkgs.buildPackages.callPackage ./avd-fw.nix {};
  bridge = pkgs.callPackage ./libva-v4l2-request.nix {
    av1Support = true;
    hevcSupport = true;
  };
in lib.mkIf ((host.graphics or "apple9") == "aurora") {
  hardware.firmware = [ firmware ];
  hardware.graphics.extraPackages = [ bridge ];
  environment.systemPackages = [ pkgs.v4l-utils pkgs.libva-utils ];
  environment.sessionVariables.LIBVA_DRIVER_NAME = "v4l2_request";
  systemd.user.services.niri.environment.LIBVA_DRIVER_NAME = "v4l2_request";
  services.udev.extraRules = ''
    SUBSYSTEM=="video4linux", ATTR{name}=="avd", GROUP="video", MODE="0660"
    SUBSYSTEM=="media", ATTR{model}=="avd", GROUP="video", MODE="0660"
  '';
  home-manager.users = lib.optionalAttrs ((host.user or "") != "" && (host.user or "") != "user") {
    ${host.user}.programs.mpv.config = {
      vo = lib.mkForce "gpu-next";
      gpu-api = "opengl";
      gpu-context = "wayland";
      hwdec = lib.mkForce "vaapi-copy";
    };
  };
}
