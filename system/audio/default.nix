# Protected six-speaker AOP audio, selected by the matching kernel profile.
{ lib, host, ... }: {
  imports = lib.optionals (host.audioAop or false) [
    ./aop-audio.nix
    ./stereo-six-speakers.nix
  ];
}
