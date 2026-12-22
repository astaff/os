{ callPackage, runCommand, hex, os-audio, jq }:
let
  seed = callPackage ../seed-hex.nix { inherit hex; };
in
runCommand "os-hex-settings-test" {
  nativeBuildInputs = [ hex os-audio jq ];
} ''
  export HOME="$TMPDIR" XDG_RUNTIME_DIR="$TMPDIR" HEX_APPLICATION_SUPPORT_DIR="$TMPDIR/hex"
  settings="$HEX_APPLICATION_SUPPORT_DIR/settings.json"
  ${seed} "$HEX_APPLICATION_SUPPORT_DIR"
  jq -e '.microphone == null and .release_microphone_while_idle and
         .avoid_bluetooth_microphone == false and .meetings.enabled and
         .meetings.default_policy == "ask" and .meetings.stop_when_call_ends == false and
         .labs.meeting_audio_source and
         .transcription.model == "parakeet_v3"' "$settings"

  cat > choice.json <<'JSON'
  {
    "meetings.enabled": false,
    "meetings.default_policy": "never_offer",
    "meetings.stop_when_call_ends": true,
    "labs.meeting_audio_source_choice": {"app": {"id": "example", "name": "Example"}}
  }
  JSON
  hex settings apply choice.json
  cp "$settings" existing.json
  ${seed} "$HEX_APPLICATION_SUPPORT_DIR"
  cmp "$settings" existing.json
  os-audio hex
  jq -e '.meetings.enabled and .meetings.default_policy == "never_offer" and
         .meetings.stop_when_call_ends and
         .labs.meeting_audio_source_choice.app.id == "example"' "$settings"
  os-audio hex all
  jq -e '.labs.meeting_audio_source_choice == "all" and
         .meetings.default_policy == "never_offer" and .meetings.stop_when_call_ends' "$settings"
  touch "$out"
''
