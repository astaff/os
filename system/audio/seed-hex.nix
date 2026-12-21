{ lib, hex, writeShellScript, writeText }:
let
  initial = writeText "hex-new-profile.json" (builtins.toJSON (
    lib.importJSON ./tools/hex-settings.json // {
      "transcription.model" = "parakeet_v3";
      "transcription.language" = "auto";
      paste_with_shift = true;
    }
  ));
in
# Upstream programs.hex.settings enforces values on every activation.
# Seed once so later choices in the GUI, including consent, are preserved.
writeShellScript "seed-hex" ''
  export HEX_APPLICATION_SUPPORT_DIR="$1"
  if [ ! -e "$1/settings.json" ]; then
    exec ${lib.getExe hex} settings apply ${initial}
  fi
''
