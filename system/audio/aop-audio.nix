# Protected Apple Silicon MacBook audio using upstream aurora-silicon speakerguardd v2
# and aurora-speaker-upgrade (sourced from aurora-silicon/nixos-aurora).
{ lib, pkgs, inputs, host, ... }:
let
  auroraPkgs = inputs.nixos-aurora.packages.${pkgs.stdenv.hostPlatform.system};
  sgv2 = auroraPkgs.speakerguardd-v2;
  speakerUpgrade = import ./speaker-upgrade.nix auroraPkgs;
  automatic = host.audioAopAutoProtect or false;
  speakerStack = auroraPkgs.speaker-stack;
  auroraPipewire = auroraPkgs.pipewire;
  auroraAlsaUtils = auroraPkgs.alsa-utils;
  auroraAudio = auroraPkgs.audio;
  auroraUcm = auroraPkgs.ucm;
  tools = [ auroraAlsaUtils auroraPipewire pkgs.systemd pkgs.util-linux sgv2 ];
  ucmDir = "${auroraUcm}/share/alsa/ucm2";
  # Prevent speakerguardd-v2-seat.service from restarting aurora-speaker-upgrade.service
  # while only the greeter is on seat0 (which would SIGTERM an in-flight run on user login).
  sgv2SeatWrapped = pkgs.runCommand "speakerguardd-v2-seat-wrapped" { } ''
    dir="$out/libexec/speakerguardd-v2"
    mkdir -p "$dir"
    for f in ${sgv2}/libexec/speakerguardd-v2/*; do
      base="$(basename "$f")"
      if [ "$base" = "speakerguardd-provision" ]; then
        cp "$f" "$dir/$base"
        chmod 0755 "$dir/$base"
      else
        ln -s "$f" "$dir/$base"
      fi
    done
    ${pkgs.python3}/bin/python3 -c '
    import pathlib, sys
    p = pathlib.Path(sys.argv[1])
    src = p.read_text()
    old = "    if upgrade_seat_pending(getattr(args, \"seat_pending\", None)):\n"
    new = "    if user and upgrade_seat_pending(getattr(args, \"seat_pending\", None)):\n"
    assert src.count(old) == 1, f"expected 1 match, found {src.count(old)}"
    p.write_text(src.replace(old, new, 1))
    ' "$dir/speakerguardd-provision"
  '';
in {
  assertions = [
    {
      assertion = sgv2.passthru.dualInterface or false;
      message = "Protected Apple Silicon MacBook audio needs speakerguardd v2 with dual-interface kernel support.";
    }
    {
      assertion = auroraAudio.noSpeakerGraphs or false;
      message = "The v2 speaker graph must be the only speaker graph in asahi-audio.";
    }
  ];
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
    wireplumber.configPackages = [ auroraAudio ];
  };

  environment.variables.ALSA_CONFIG_UCM2 = ucmDir;
  systemd.user.services.pipewire.environment.ALSA_CONFIG_UCM2 = ucmDir;
  systemd.user.services.wireplumber.environment.ALSA_CONFIG_UCM2 = ucmDir;

  # Expose /var/lib/os/firmware at the standard Aurora installer vendorfw path
  # so speakerguardd-v2 and aurora-speaker-upgrade find pre-installed
  # apple/audio-tuning bundles unpacked by os-firstboot.
  systemd.tmpfiles.rules = [
    "L+ /run/aurora-firmware/vendorfw - - - - /var/lib/os/firmware"
  ];

  # speakersafetyd is replaced by speakerguardd v2.
  systemd.services.speakersafetyd.enable = false;

  systemd.packages = [ sgv2 speakerUpgrade ];

  systemd.services.speakerguardd-v2 = {
    wantedBy = lib.optional automatic "multi-user.target";
    path = tools;
  };
  systemd.services.speakerguardd-v2-provision = {
    after = [ "os-firstboot.service" ];
    path = tools;
  };
  systemd.services.speakerguardd-v2-selfcheck.path = tools;
  systemd.services.speakerguardd-v2-switchtest.path = tools;
  systemd.services.speakerguardd-v2-seat = {
    path = tools;
    serviceConfig.ExecStart = lib.mkForce [
      ""
      "${sgv2SeatWrapped}/libexec/speakerguardd-v2/speakerguardd-provision seat --unit speakerguardd-v2.service"
    ];
  };
  systemd.services.speakerguardd-v2-sleep = {
    wantedBy = [ "sleep.target" ];
    # The wake helper restarts the supervisor. In manual mode run the
    # sleep/wake pair only if the user had actually started protection.
    serviceConfig.ExecCondition = lib.mkIf (!automatic)
      "${pkgs.systemd}/bin/systemctl --quiet is-active speakerguardd-v2.service";
    path = tools;
  };
  systemd.paths.speakerguardd-v2-seat.wantedBy = lib.optional automatic "multi-user.target";
  # Keep the per-user hooks even in manual mode. They also remove stale
  # graphs and gate the session helper on a successfully provisioned seat.
  systemd.user.services.speakerguardd-v2-graph = {
    wantedBy = [ "pipewire.service" ];
    path = tools;
  };
  systemd.user.services.speakerguardd-v2-session = {
    wantedBy = [ "pipewire.service" ];
    path = tools;
  };
  # Start audio in parallel with Niri. The optional wait-ready job only
  # delays desktop presentation. Keep graph-user before PipeWire and the
  # supervisor, kernel limits and seat checks in charge of speaker safety.
  systemd.user.services.speakerguardd-v2-ready.wantedBy = lib.mkForce [ ];
  systemd.user.services.niri.wants = [ "pipewire.service" ];

  systemd.services.aurora-speaker-upgrade = {
    after = [ "os-firstboot.service" ];
    wantedBy = lib.optional automatic "multi-user.target";
    path = tools;
  };
}
