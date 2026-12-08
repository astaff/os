# Protected six-speaker AOP audio via upstream aurora-silicon/speakerguardd v2.
{ lib, host, ... }: {
  imports = lib.optionals (host.audioAop or false) [
    ./aop-audio.nix
  ];
}
