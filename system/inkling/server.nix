# Standalone wrapper derivation for the Inkling-2-Mini local llama-server (ggml-agx).
# Shared by system/desktop.nix (environment.systemPackages) and system/inkling/default.nix
# (qwen-server.service) so every user has `inkling-server` in /run/current-system/sw/bin.
{ lib, pkgs, modelsDir ? "/var/lib/models/inkling", useNixBuild ? true }:
let
  llamaAgx = pkgs.callPackage ./llama-agx.nix { };
in
pkgs.writeShellScriptBin "inkling-server" ''
  set -euo pipefail
  if [[ -n "''${INKLING_MODELS_DIR:-}" ]]; then
    models_dir="$INKLING_MODELS_DIR"
  elif [[ -d "${modelsDir}" ]]; then
    models_dir="${modelsDir}"
  else
    models_dir="$HOME/llama/models"
  fi
  if [[ -n "''${INKLING_MODEL:-}" ]]; then
    model="$INKLING_MODEL"
  elif [[ -f "$models_dir/Inkling-2-Mini-NVFP4.gguf" ]]; then
    model="$models_dir/Inkling-2-Mini-NVFP4.gguf"
  elif [[ -f "$models_dir/Inkling-2-Mini-NVFP4-15G.gguf" ]]; then
    model="$models_dir/Inkling-2-Mini-NVFP4-15G.gguf"
  else
    model="$models_dir/Inkling-2-Mini-NVFP4.gguf"
  fi
  mmproj="''${INKLING_MMPROJ:-$models_dir/mmproj-Inkling-2-Mini-F16.gguf}"
  dspark="''${INKLING_DSPARK_MODEL:-$models_dir/dspark-Inkling-2-Mini-Q8_0.gguf}"

  default_bin="${if useNixBuild then "${llamaAgx}/bin/llama-server" else "$HOME/llama/llama-ggml-agx/build/bin/llama-server"}"
  server_bin="''${INKLING_SERVER_BIN:-$default_bin}"
  bin_lib_dir="$(dirname -- "$server_bin")"
  ld_path="''${bin_lib_dir}''${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"

  export PATH="${lib.makeBinPath [ pkgs.glslang pkgs.util-linux pkgs.python3 ]}:$PATH"

  use_vision="''${INKLING_VISION:-1}"
  use_dspark="''${INKLING_DSPARK:-1}"
  n_parallel="''${INKLING_NP:-2}"
  ctx_size="''${INKLING_CTX:-262144}"
  cache_ram="''${INKLING_CACHE_RAM:-8192}"
  n_draft_max="''${INKLING_N_MAX:-7}"
  ctk="''${INKLING_CTK:-q8_0}"
  ctv="''${INKLING_CTV:-q8_0}"
  port="''${INKLING_PORT:-8080}"

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --no-vision) use_vision=0; shift ;;
      --vision)    use_vision=1; shift ;;
      --no-dspark) use_dspark=0; shift ;;
      --dspark)    use_dspark=1; shift ;;
      --q8-kv)     ctk=q8_0; ctv=q8_0; shift ;;
      --f16-kv)    ctk=f16;  ctv=f16;  shift ;;
      *)           break ;;
    esac
  done

  evict_files=("$model")
  vision_args=()
  spec_args=()
  if [[ "$use_vision" == "1" && -f "$mmproj" ]]; then
    evict_files+=("$mmproj")
    vision_args=(--mmproj "$mmproj")
  fi
  if [[ "$use_dspark" == "1" && -f "$dspark" ]]; then
    evict_files+=("$dspark")
    spec_args=(-md "$dspark" --spec-type draft-dspark --spec-draft-n-max "$n_draft_max" --spec-draft-n-min 0 -ngld 99 -ctkd "$ctk" -ctvd "$ctv")
  else
    spec_args=(-bs)
  fi

  ${pkgs.python3}/bin/python3 -I ${./evict-file-cache.py} "''${evict_files[@]}" 2>/dev/null || true

  export LD_LIBRARY_PATH="$ld_path"
  export GOMP_SPINCOUNT=0
  export LLAMA_ARG_LOAD_MODE=dio
  if [[ -z "''${GGML_AGX_KERNEL_DIR:-}" && -d "${llamaAgx}/share/ggml-agx/kernels" ]]; then
    export GGML_AGX_KERNEL_DIR="${llamaAgx}/share/ggml-agx/kernels"
  fi

  exec ${pkgs.python3}/bin/python3 -I ${./guarded-run.py} --timeout 0 --max-temp-c 112 server -- \
    env PATH="$PATH" LD_LIBRARY_PATH="$ld_path" \
        GOMP_SPINCOUNT=0 LLAMA_ARG_LOAD_MODE=dio \
        ''${GGML_AGX_KERNEL_DIR:+GGML_AGX_KERNEL_DIR="$GGML_AGX_KERNEL_DIR"} \
    taskset --cpu-list 0,5-15 "$server_bin" \
    -m "$model" "''${vision_args[@]}" "''${spec_args[@]}" --alias inkling-2-mini \
    -ngl 99 --fit off -fa on -c "$ctx_size" -ctk "$ctk" -ctv "$ctv" --cache-ram "$cache_ram" -b 2048 -ub 2048 -np "$n_parallel" -t 11 \
    --jinja --reasoning-format deepseek \
    --temp 1.0 --top-p 1.0 --top-k 0 --min-p 0.0 \
    --host 127.0.0.1 --port "$port" "$@"
''
