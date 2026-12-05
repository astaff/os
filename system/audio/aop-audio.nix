# Protected J616 AOP speakers, qualified with six-slot V/I and lease-loss tests.
{ lib, pkgs, host, ... }:
let
  profile = ./j616.conf;
  profiles = pkgs.runCommand "j616-speaker-profiles" {} ''
    install -Dm0644 ${profile} $out/apple/j616.conf
  '';
  protectedDaemon = pkgs.speakersafetyd.overrideAttrs (old: {
    patches = (old.patches or []) ++ [ ./speakersafetyd-j616-commissioning-ceiling.patch ]
      ++ lib.optional (host.audioAopSenseDump or false) ./speakersafetyd-bounded-sense-dump.patch;
  });
in {
  environment.systemPackages = [ pkgs.alsa-utils protectedDaemon ];
  services.udev.extraRules = ''
    SUBSYSTEM=="sound", KERNEL=="pcmC*D2c", ATTRS{id}=="AppleJ616", ENV{ACP_IGNORE}="1"
  '';
  systemd.services.j616-speakersafetyd = {
    description = "J616 six speaker protection (AOP sense, commissioning ceiling)";
    wantedBy = lib.optionals (host.audioAopAutoProtect or false) [ "multi-user.target" ];
    after = [ "sound.target" ];
    unitConfig = { StartLimitIntervalSec = 60; StartLimitBurst = 10; };
    serviceConfig = {
      Type = "simple";
      ExecStartPre = [
        ("+${pkgs.writeShellScript "unlock-j616-speaker-protection" ''
          for attempt in $(${pkgs.coreutils}/bin/seq 1 60); do
            if test -e /proc/asound/AppleJ616/pcm2c/info; then
              ${pkgs.alsa-utils}/bin/amixer -q -c AppleJ616 cset 'name=Speaker Protection Interface' 'Speaker Volume Unlock' || exit 1
              exit 0
            fi
            ${pkgs.coreutils}/bin/sleep 1
          done
          echo "J616 speaker sense PCM did not appear" >&2
          exit 1
        ''}")
        (pkgs.writeShellScript "wait-j616-sense" ''
          for attempt in $(${pkgs.coreutils}/bin/seq 1 60); do
            if test -e /proc/asound/AppleJ616/pcm2c/info; then
              # PCM1 is the protected six-slot speaker stream; the virtual mux
              # otherwise defaults to Primary (PCM0). These change routing only.
              ${pkgs.alsa-utils}/bin/amixer -q -c AppleJ616 cset 'name=Speaker Playback Mux' Secondary || exit 1
              ${pkgs.alsa-utils}/bin/amixer -q -c AppleJ616 cset 'name=Speaker Switch' on || exit 1
              exit 0
            fi
            ${pkgs.coreutils}/bin/sleep 1
          done
          echo "J616 speaker sense PCM did not appear" >&2
          exit 1
        '')
      ];
      ExecStart = "${protectedDaemon}/bin/speakersafetyd -c ${profiles}";
      DynamicUser = true;
      SupplementaryGroups = [ "audio" ];
      RuntimeDirectory = "speakersafetyd";
      RuntimeDirectoryPreserve = "yes";
      UMask = "0066";
      AmbientCapabilities = [ "CAP_SYS_NICE" ];
      CapabilityBoundingSet = [ "CAP_SYS_NICE" ];
      Restart = "on-failure";
      RestartSec = 1;
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      # SOUND nodes must stay available; PrivateDevices=true breaks protection.
      TimeoutStopSec = 2;
    };
  };
  # Use only the protected speaker playback PCM. The generic ALSA card probe
  # requires unrelated capture devices and would also compete for sense PCM2.
  services.pipewire.wireplumber.extraConfig."61-j616-aop" = {
    "monitor.alsa.rules" = [{
      matches = [{ "device.name" = "alsa_card.platform-sound"; }];
      actions.update-props."device.disabled" = true;
    }];
  };
  services.pipewire.extraConfig.pipewire."71-j616-speaker-pcm" = {
    "context.objects" = [{
      factory = "adapter";
      # Keep other audio available if this kernel has no speaker card.
      flags = [ "nofail" ];
      args = {
        "factory.name" = "api.alsa.pcm.sink";
        "node.name" = "alsa_output.platform-sound.pro-output-1";
        "node.description" = "J616 protected speaker PCM";
        "media.class" = "Audio/Sink";
        "api.alsa.path" = "hw:AppleJ616,1";
        "audio.rate" = 48000;
        "audio.channels" = 6;
        "audio.format" = "S24_32LE";
        # Native slots: LW1 RW1 LW2 RW2 LT RT. The stereo filter owns routing.
        "audio.position" = [ "AUX0" "AUX1" "AUX2" "AUX3" "AUX4" "AUX5" ];
        "node.hidden" = true;
      };
    }];
  };
}
