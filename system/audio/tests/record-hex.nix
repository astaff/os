# Optional integration with the pinned Linux release, on a virtual X server.
# The two public GGUFs use Hex's exact revision, name and hash.
{ lib, callPackage, runCommand, hex, os-audio, python3, pipewire
, wireplumber, pulseaudio, xvfb-run, espeak-ng, mesa, audioTestEnv }:
let
  seed = callPackage ../seed-hex.nix { inherit hex; };
  models = callPackage ../hex-models.nix { };
  audioSrc = lib.cleanSourceWith {
    src = ../.;
    filter = name: _type:
      let b = baseNameOf (toString name);
      in !(lib.elem b [ "__pycache__" "audio-tuning" ".direnv" ] || lib.hasSuffix ".pyc" b);
  };
in
runCommand "os-hex-recording-test" (audioTestEnv // {
  nativeBuildInputs = [
    python3 pipewire wireplumber pulseaudio os-audio hex xvfb-run espeak-ng
  ];
}) ''
  export HOME="$TMPDIR" XDG_RUNTIME_DIR="$TMPDIR"
  export HEX_APPLICATION_SUPPORT_DIR="$TMPDIR/hex-test"
  mkdir -p "$HEX_APPLICATION_SUPPORT_DIR/models"
  ln -s ${models.parakeet} "$HEX_APPLICATION_SUPPORT_DIR/models/${models.parakeet.name}"
  ln -s ${models.vad} "$HEX_APPLICATION_SUPPORT_DIR/models/${models.vad.name}"
  ${seed} "$HEX_APPLICATION_SUPPORT_DIR"
  export OS_AUDIO=$(command -v os-audio)
  export GGML_VK_VISIBLE_DEVICES="" GDK_BACKEND=x11
  export VK_DRIVER_FILES=$(echo ${mesa}/share/vulkan/icd.d/lvp_icd*.json)
  cd ${audioSrc}
  timeout 180 xvfb-run -a python3 -B tests/record_hex.py
  touch "$out"
''
