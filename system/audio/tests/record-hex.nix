# Optional integration with the pinned Linux release, on a virtual X server.
# The two public GGUFs use Hex's exact revision, name and hash.
{ lib, callPackage, runCommand, fetchurl, hex, os-audio, python3, pipewire
, wireplumber, pulseaudio, xvfb-run, espeak-ng, mesa, audioTestEnv }:
let
  seed = callPackage ../seed-hex.nix { inherit hex; };
  audioSrc = lib.cleanSourceWith {
    src = ../.;
    filter = name: _type:
      let b = baseNameOf (toString name);
      in !(lib.elem b [ "__pycache__" "audio-tuning" ".direnv" ] || lib.hasSuffix ".pyc" b);
  };
  model = fetchurl {
    url = "https://huggingface.co/handy-computer/parakeet-tdt-0.6b-v3-gguf/resolve/85ac09ea12fc4b1112fa76810059364bc6adc9de/parakeet-tdt-0.6b-v3-Q8_0.gguf";
    sha256 = "5859f77944efcd8eafa23a6350731960b2b55b2203df51f319665c807d802cc7";
  };
  vad = fetchurl {
    url = "https://huggingface.co/handy-computer/silero-vad-v6.2-gguf/resolve/a9b2d61c20ae4ddf3644edb34969e8185a485448/silero-vad-v6.2-F32.gguf";
    sha256 = "0d871a800c420fdd5d1b17a3aea4296d1c39608f0ff4a9295eb76457eb1c88e6";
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
  ln -s ${model} "$HEX_APPLICATION_SUPPORT_DIR/models/${model.name}"
  ln -s ${vad} "$HEX_APPLICATION_SUPPORT_DIR/models/${vad.name}"
  ${seed} "$HEX_APPLICATION_SUPPORT_DIR"
  export OS_AUDIO=$(command -v os-audio)
  export GGML_VK_VISIBLE_DEVICES="" GDK_BACKEND=x11
  export VK_DRIVER_FILES=$(echo ${mesa}/share/vulkan/icd.d/lvp_icd*.json)
  cd ${audioSrc}
  timeout 180 xvfb-run -a python3 -B tests/record_hex.py
  touch "$out"
''
