{ config, lib, pkgs, host, ... }:
let
  aop = host.audioAop or false;
  routing = aop && (host.audioRouting or true);
  pw = config.services.pipewire;

  # Fix WirePlumber autoswitch-bluetooth-profile.lua treating the initial "off"
  # profile (index 0) as a valid non-headset playback profile to restore to when
  # leaving HSP/HFP (e.g. after default-profile restores headset-head-unit).
  wireplumberBluezFix = pkgs.runCommand "wireplumber-bluez-autoswitch-fix" {
    src = "${pw.wireplumber.package}/share/wireplumber/scripts/device/autoswitch-bluetooth-profile.lua";
    nativeBuildInputs = [ pkgs.gnupatch ];
  } ''
    install -Dm644 "$src" "$out/share/wireplumber/scripts/device/autoswitch-bluetooth-profile.lua"
    patch -p1 -d "$out/share/wireplumber/scripts/device" < ${../patches/wireplumber-bluez-autoswitch-no-off.patch}
  '';
in {
  imports =
    lib.optional aop ./aop-audio.nix
    ++ lib.optional (host.hex or true) ./hex.nix;

  security.rtkit.enable = true;
  # Prevent libpulse clients from autospawning pkgs.pulseaudio when pipewire-pulse
  # is starting/restarting; wait for pipewire-pulse's D-Bus name instead.
  environment.etc."pulse/client.conf".text = lib.mkDefault "autospawn = no\n";
  services.pipewire = {
    enable = true;
    alsa.enable = true;
    pulse.enable = true;
    configPackages = lib.optional routing (pkgs.writeTextDir
      "share/pipewire/pipewire.conf.d/85-os-audio.conf"
      (builtins.readFile ./routing/pipewire.conf));
    wireplumber = {
      enable = true;
      # The J616 speaker card has only the amps and sense PCMs. The jack
      # and array are separate cards. Keep raw PCMs out of the desktop even
      # before provisioning. v2 still needs the card's UCM verb for its mux.
      extraConfig."51-j616-speakers"."monitor.alsa.rules" = [
        {
          matches = [ { "api.alsa.card.name" = "MacBook Pro J616"; "device.name" = "~alsa_card.*"; } ];
          actions.update-props = if aop then {
            "api.acp.disable-pro-audio" = true;
            "asahi.hide-device" = true;
          } else {
            "device.disabled" = true;
          };
        }
        {
          matches = lib.concatMap (n: [
            { "api.alsa.path" = "hw:AppleJ616,${toString n}"; }
            { "alsa.id" = "AppleJ616"; "alsa.device" = n; }
          ]) [ 1 2 ];
          actions.update-props."node.disabled" = true;
        }
      ];
      extraConfig."51-bluez-dont-restore-off"."monitor.bluez.rules" = [
        {
          matches = [ { "device.name" = "~bluez_card\\..*"; } ];
          actions.update-props."session.dont-restore-off-profile" = true;
        }
      ];
      configPackages = [ wireplumberBluezFix ]
        ++ lib.optional routing (pkgs.writeTextDir
          "share/wireplumber/wireplumber.conf.d/99-os-audio.conf"
          (builtins.readFile ./routing/wireplumber.conf));
      extraScripts = lib.optionalAttrs routing {
        "os-audio.lua" = builtins.readFile ./routing/os-audio.lua;
      };
    };
  };

  environment.systemPackages = [
    pkgs.pulseaudio # pactl for Pulse clients and Hex meeting capture
    (pkgs.callPackage ./package.nix {
      pipewire = pw.package;
      wireplumber = pw.wireplumber.package;
    })
  ];
}
