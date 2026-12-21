{ lib, host, ... }:
let
  aop = host.audioAop or false;
in {
  imports = lib.optional aop ./aop-audio.nix;

  security.rtkit.enable = true;
  services.pipewire = {
    enable = true;
    alsa.enable = true;
    pulse.enable = true;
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
    };
  };
}
