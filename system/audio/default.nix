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
      # On M4 split-jack MacBooks (J604/J614/J616/J713/J715), the primary card
      # carries only the speaker amps and sense PCMs while the jack and array are
      # separate cards; hide it from desktop pickers while keeping its UCM verb.
      # On M1-M3 unified cards, Headphones/Headset share PCM 0 on the same card,
      # so never hide/disable the card itself — only disable raw speaker/sense
      # PCMs (1 and 2) across M1-M4.
      extraConfig."51-macbook-speakers"."monitor.alsa.rules" = [
        {
          matches = [
            {
              "api.alsa.card.name" = "~^MacBook (Air|Pro) J(604|614|616|713|715)$";
              "device.name" = "~alsa_card.*";
            }
          ];
          actions.update-props = if aop then {
            "api.acp.disable-pro-audio" = true;
            "asahi.hide-device" = true;
          } else {
            "device.disabled" = true;
          };
        }
        {
          matches = [
            { "api.alsa.path" = "~^hw:AppleJ[0-9]+[a-z]?,[12]$"; }
          ] ++ map (n: {
            "alsa.id" = "~^AppleJ[0-9]+[a-z]?$";
            "alsa.device" = n;
          }) [ 1 2 ];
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
