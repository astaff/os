# Fixed-output Nix derivations for Qwen4-35B-A3B Q8_0 GGUF weights (~51.6 GB total).
#
# 100% public upstream HuggingFace URLs — zero weights in git, zero custom hosting:
# - Qwen4-35B-A3B-Q8_0-0000{1..3}-of-00003.gguf -> ggml-org/Qwen4-35B-A3B-GGUF (49.00 GB, Q8_0)
# - mtp-Qwen4-35B-A3B-Q8_0.gguf                 -> ggml-org/Qwen4-35B-A3B-GGUF (2.01 GB, MTP drafter)
# - mmproj-Qwen4-35B-A3B-Q8_0.gguf              -> ggml-org/Qwen4-35B-A3B-GGUF (614 MB, Q8_0 vision)
{ fetchurl
, linkFarm
}:
let
  baseUrl = "https://huggingface.co/ggml-org/Qwen4-35B-A3B-GGUF/resolve/main";
  files = {
    "Qwen4-35B-A3B-Q8_0-00001-of-00003.gguf" = {
      url = "${baseUrl}/Qwen4-35B-A3B-Q8_0-00001-of-00003.gguf";
      hash = "sha256-sD30rPnBUAX2RvD+WADgj2YS2OkVQgN8Xv7HQHUq/pc=";
    };
    "Qwen4-35B-A3B-Q8_0-00002-of-00003.gguf" = {
      url = "${baseUrl}/Qwen4-35B-A3B-Q8_0-00002-of-00003.gguf";
      hash = "sha256-PEQJAV88OTQvQXlwlLpdB4nEAByM9a0BYikvlzcUb/c=";
    };
    "Qwen4-35B-A3B-Q8_0-00003-of-00003.gguf" = {
      url = "${baseUrl}/Qwen4-35B-A3B-Q8_0-00003-of-00003.gguf";
      hash = "sha256-FxEEDi8zbDdyoCjCXv0YQycnjuB0Ya5PLpE9qIPxWo0=";
    };
    "mtp-Qwen4-35B-A3B-Q8_0.gguf" = {
      url = "${baseUrl}/mtp-Qwen4-35B-A3B-Q8_0.gguf";
      hash = "sha256-Zlor3/M1DD/s4ybLJ8k9GB7xok7q90kMwHuRJ3FKsOQ=";
    };
    "mmproj-Qwen4-35B-A3B-Q8_0.gguf" = {
      url = "${baseUrl}/mmproj-Qwen4-35B-A3B-Q8_0.gguf";
      hash = "sha256-qaep94Knhlv33wY4FNDHkU1Mcml5w5f5vK172KecxJE=";
    };
  };

  fetched = builtins.mapAttrs (name: spec: fetchurl {
    inherit name;
    inherit (spec) url hash;
  }) files;
in
linkFarm "qwen4-35b-a3b-q8-models" (
  builtins.attrValues (builtins.mapAttrs (name: path: { inherit name path; }) fetched)
)
