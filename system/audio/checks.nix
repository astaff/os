{ lib, runCommand, python3, pipewire, wireplumber, pulseaudio, alsa-utils, os-audio
, shellcheck, auroraSources, audioTestEnv }:
let
  pin = auroraSources.aurora-speaker-upgrade;
  audioSrc = lib.cleanSourceWith {
    src = ./.;
    filter = name: _type:
      let b = baseNameOf (toString name);
      in !(lib.elem b [ "__pycache__" "audio-tuning" ".direnv" ] || lib.hasSuffix ".pyc" b);
  };
in
runCommand "os-audio-tests" (audioTestEnv // {
  nativeBuildInputs = [ python3 pipewire wireplumber pulseaudio alsa-utils os-audio shellcheck ];
}) ''
  export PYTHONDONTWRITEBYTECODE=1
  export OS_AUDIO=$(command -v os-audio)
  cd ${audioSrc}
  shellcheck collect-macos-speaker-tuning.sh
  grep -Fx 'REV=${pin.commit}' collect-macos-speaker-tuning.sh
  grep -Fx 'SHA256=${pin.sha256}' collect-macos-speaker-tuning.sh
  os-audio --help > /dev/null
  python3 -m unittest discover -s tests -v
  python3 tests/graph.py
  touch "$out"
''
