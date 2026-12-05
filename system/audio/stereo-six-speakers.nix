# Pair with the explicit speaker PCM adapter in aop-audio.nix.
# This copies stereo to all native slots; the codec driver fixes tweeters'
# 800Hz HPF. Full acoustic EQ/crossover tuning is a later independent step.
{ ... }:
let
  slots = [ "lw1" "rw1" "lw2" "rw2" "lt" "rt" ];
  inputs = [ "left" "right" ];
  copyNode = name: { type = "builtin"; label = "copy"; inherit name; };
in {
  services.pipewire.extraConfig.pipewire."72-j616-six-speakers" = {
    "context.modules" = [{
      name = "libpipewire-module-filter-chain";
      args = {
        "node.description" = "MacBook Pro Speakers";
        "media.name" = "MacBook Pro Speakers";
        "filter.graph" = {
          nodes = map copyNode (inputs ++ slots);
          links = [
            { output = "left:Out"; input = "lw1:In"; }
            { output = "right:Out"; input = "rw1:In"; }
            { output = "left:Out"; input = "lw2:In"; }
            { output = "right:Out"; input = "rw2:In"; }
            { output = "left:Out"; input = "lt:In"; }
            { output = "right:Out"; input = "rt:In"; }
          ];
          inputs = [ "left:In" "right:In" ];
          outputs = map (name: "${name}:Out") slots;
        };
        "audio.rate" = 48000;
        "capture.props" = {
          "node.name" = "j616_speakers";
          "node.description" = "MacBook Pro Speakers";
          "media.class" = "Audio/Sink";
          "audio.channels" = 2;
          "audio.position" = [ "FL" "FR" ];
          "priority.session" = 2100;
        };
        "playback.props" = {
          "node.name" = "j616_speakers.six-channel-output";
          "node.passive" = true;
          "target.object" = "alsa_output.platform-sound.pro-output-1";
          "audio.channels" = 6;
          "audio.position" = [ "AUX0" "AUX1" "AUX2" "AUX3" "AUX4" "AUX5" ];
          "stream.dont-remix" = true;
        };
      };
    }];
  };
}
