# Apple AVD hardware video decode on the Aurora desktop (H.264, HEVC, VP9, AV1).
# Firmware (`aurora-avd-fw`) and VA-API bridge (`libva-v4l2-request-avd`) come
# from `nixos-aurora` via `j616c/default.nix` and `aurora.hardware.graphics`.
{ lib, pkgs, host, ... }:
lib.mkIf ((host.graphics or "aurora") == "aurora") {
  environment.systemPackages = [ pkgs.v4l-utils pkgs.libva-utils ];
  environment.sessionVariables = {
    LIBVA_DRIVER_NAME = "v4l2_request";
    GST_VA_ALL_DRIVERS = "1";
  };
  systemd.user.services.niri.environment = {
    LIBVA_DRIVER_NAME = "v4l2_request";
    GST_VA_ALL_DRIVERS = "1";
  };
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
