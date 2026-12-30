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
    nativeBuildInputs = [ pkgs.python3 ];
  } ''
    install -d "$out/share/wireplumber/scripts/device"
    python3 - "$src" "$out/share/wireplumber/scripts/device/autoswitch-bluetooth-profile.lua" <<'PY'
    import sys

    src_path, dst_path = sys.argv[1], sys.argv[2]
    text = open(src_path, "r", encoding="utf-8").read()

    replacements = [
      (
        '    if profile ~= nil and isHeadsetProfile (device, profile) then',
        '    if profile ~= nil and (isHeadsetProfile (device, profile) or profile.index == 0 or profile.name == "off") then',
      ),
      (
        '      else\n        log:info (device, "Saving non-headset profile " .. cur_profile.name)\n        saveNonHeadsetProfile (device, cur_profile.name)\n      end',
        '      elseif cur_profile.index ~= 0 and cur_profile.name ~= "off" then\n        log:info (device, "Saving non-headset profile " .. cur_profile.name)\n        saveNonHeadsetProfile (device, cur_profile.name)\n      end',
      ),
    ]
    for old, new in replacements:
      assert old in text, f"Expected snippet not found in {src_path}:\n{old}"
      assert text.count(old) == 1, f"Snippet matched multiple times in {src_path}:\n{old}"
      text = text.replace(old, new, 1)

    open(dst_path, "w", encoding="utf-8").write(text)
    PY
  '';
in {
  imports = lib.optional aop ./aop-audio.nix;

  security.rtkit.enable = true;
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
