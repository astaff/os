# Fixed-output Nix derivations for Inkling-2-Mini GGUF weights (~18.7 GB total).
#
# 100% public upstream HuggingFace URLs — zero weights in git, zero custom hosting:
# - Inkling-2-Mini-NVFP4.gguf         -> ggml-org/Inkling-2-Mini-GGUF (17.63 GB, native NVFP4)
# - mmproj-Inkling-2-Mini-F16.gguf    -> unsloth/Inkling-2-Mini-GGUF  (640 MB, F16 vision)
# - dspark-Inkling-2-Mini-Q8_0.gguf   -> unsloth/Inkling-2-Mini-GGUF  (504 MB, DSpark drafter)
{ fetchurl
, linkFarm
}:
let
  files = {
    "Inkling-2-Mini-NVFP4.gguf" = {
      url = "https://huggingface.co/ggml-org/Inkling-2-Mini-GGUF/resolve/main/Inkling-2-Mini-NVFP4.gguf";
      hash = "sha256-1PyvR8fz77vgV7zy5RYHa3pRcBcwgoSyAyyShR7fvTc=";
    };
    "mmproj-Inkling-2-Mini-F16.gguf" = {
      url = "https://huggingface.co/unsloth/Inkling-2-Mini-GGUF/resolve/main/mmproj-F16.gguf";
      hash = "sha256-O/91/+stbgNxunvULjDSan2YrqaB+kSwO1ogiRz6LF8=";
    };
    "dspark-Inkling-2-Mini-Q8_0.gguf" = {
      url = "https://huggingface.co/unsloth/Inkling-2-Mini-GGUF/resolve/main/dspark-Inkling-2-Mini-Q8_0.gguf";
      hash = "sha256-PaAM98MbvlZis8DTc+z3gtdNMu9DmQrMFYzmDCrdcuA=";
    };
  };

  fetched = builtins.mapAttrs (name: spec: fetchurl {
    inherit name;
    inherit (spec) url hash;
  }) files;
in
linkFarm "inkling-2-mini-models" (
  builtins.attrValues (builtins.mapAttrs (name: path: { inherit name path; }) fetched)
)
