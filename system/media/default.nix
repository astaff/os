# Apple AVD/AVE hardware video decode/encode on the Aurora desktop (H.264, HEVC, VP9, AV1, ProRes).
# Firmware (`aurora-avd-fw`) and VA-API bridge (`libva-v4l2-request-avd`) come
# from `nixos-aurora` via `j616c/default.nix` and `aurora.hardware.graphics`.
{ lib, pkgs, inputs, host, ... }:
let
  auroraPkgs = inputs.nixos-aurora.packages.${pkgs.stdenv.hostPlatform.system};
  # Prepend only Aurora's patched libgstvideo4linux2.so (ProRes, V4L2 capture format
  # negotiation, B-frame timestamps, 1080p AVE encoder fix) without rebuilding GStreamer apps.
  gstVideo4linux2 = pkgs.runCommandLocal "aurora-gst-video4linux2" { } ''
    plugin=${auroraPkgs.gst-plugins-good}/lib/gstreamer-1.0/libgstvideo4linux2.so
    test -f "$plugin"
    mkdir -p "$out/lib/gstreamer-1.0"
    ln -s "$plugin" "$out/lib/gstreamer-1.0/"
  '';
in
lib.mkIf ((host.graphics or "aurora") == "aurora") {
  environment.systemPackages = [ pkgs.v4l-utils pkgs.libva-utils ];
  environment.sessionVariables = {
    LIBVA_DRIVER_NAME = "v4l2_request";
    GST_VA_ALL_DRIVERS = "1";
    GST_PLUGIN_PATH_1_0 = [ "${gstVideo4linux2}/lib/gstreamer-1.0" ];
  };
  systemd.user.services.niri.environment = {
    LIBVA_DRIVER_NAME = "v4l2_request";
    GST_VA_ALL_DRIVERS = "1";
    GST_PLUGIN_PATH_1_0 = "${gstVideo4linux2}/lib/gstreamer-1.0";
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
