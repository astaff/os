# Protected J616 six-speaker audio using upstream aurora-silicon speakerguardd v2
# and aurora-speaker-upgrade (sourced from aurora-silicon/nixos-aurora).
{ config, lib, pkgs, inputs, host, ... }:
let
  auroraPkgs = inputs.nixos-aurora.packages.${pkgs.stdenv.hostPlatform.system};
  sgv2 = auroraPkgs.speakerguardd-v2;
  speakerUpgrade = auroraPkgs.speaker-upgrade;
  speakerStack = auroraPkgs.speaker-stack;
  auroraPipewire = auroraPkgs.pipewire;
  auroraAlsaUtils = auroraPkgs.alsa-utils;
  auroraAudio = auroraPkgs.audio;
  auroraUcm = auroraPkgs.ucm;
  tools = [ auroraAlsaUtils auroraPipewire pkgs.systemd pkgs.util-linux sgv2 ];
  ucmDir = "${auroraUcm}/share/alsa/ucm2";
in {
  environment.systemPackages = [
    auroraAlsaUtils
    sgv2
    speakerUpgrade
    speakerStack
  ];
  environment.pathsToLink = [ "/lib/lv2" ];

  # Aurora PipeWire + UCM2 + asahi-audio (without legacy Asahi speaker graphs).
  services.pipewire = {
    package = lib.mkDefault auroraPipewire;
    configPackages = [ auroraAudio ];
    extraLv2Packages = [ sgv2 ];
    wireplumber = {
      enable = true;
      configPackages = [ auroraAudio ];
    };
  };

  environment.variables.ALSA_CONFIG_UCM2 = ucmDir;
  systemd.user.services.pipewire.environment.ALSA_CONFIG_UCM2 = ucmDir;
  systemd.user.services.wireplumber.environment.ALSA_CONFIG_UCM2 = ucmDir;
  systemd.services.pipewire.environment.ALSA_CONFIG_UCM2 = ucmDir;
  systemd.services.wireplumber.environment.ALSA_CONFIG_UCM2 = ucmDir;

  # Expose /var/lib/os/firmware at the standard Aurora installer vendorfw path
  # so speakerguardd-v2 and aurora-speaker-upgrade find pre-installed
  # apple/audio-tuning bundles unpacked by os-firstboot.
  systemd.tmpfiles.rules = [
    "L+ /run/aurora-firmware/vendorfw - - - - /var/lib/os/firmware"
  ];

  boot.initrd.availableKernelModules = [ "snd-seq" ];

  # speakersafetyd is replaced by speakerguardd v2.
  systemd.services.speakersafetyd.enable = false;

  systemd.packages = [ sgv2 speakerUpgrade ];

  systemd.services.speakerguardd-v2 = {
    wantedBy = lib.optionals (host.audioAopAutoProtect or false) [ "multi-user.target" ];
    path = tools;
  };
  systemd.services.speakerguardd-v2-provision = {
    after = [ "os-firstboot.service" ];
    path = tools;
  };
  systemd.services.speakerguardd-v2-selfcheck.path = tools;
  systemd.services.speakerguardd-v2-switchtest.path = tools;
  systemd.services.speakerguardd-v2-seat.path = tools;
  systemd.services.speakerguardd-v2-sleep = {
    wantedBy = [ "sleep.target" ];
    path = tools;
  };
  systemd.paths.speakerguardd-v2-seat.wantedBy = [ "multi-user.target" ];
  systemd.user.services.speakerguardd-v2-graph = {
    wantedBy = [ "pipewire.service" ];
    path = tools;
  };
  systemd.user.services.speakerguardd-v2-session = {
    wantedBy = [ "pipewire.service" ];
    path = tools;
  };

  systemd.services.aurora-speaker-upgrade = {
    after = [ "os-firstboot.service" ];
    wantedBy = lib.optionals (host.audioAopAutoProtect or false) [ "multi-user.target" ];
    path = [ auroraAlsaUtils pkgs.util-linux pkgs.systemd ];
  };
}
