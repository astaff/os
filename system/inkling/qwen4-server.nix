# Standalone wrapper derivation for the Qwen4-35B-A3B Q8_0 local llama-server (ggml-agx).
# Uses lazy-mmap CPU tensors (--load-mode auto --lazy-mode auto), AGX0 vision offload,
# Q8_0 KV cache (128K context), and MTP-Q8_0 dmax=1 speculative decoding.
{ lib, pkgs, modelsDir ? "/var/lib/models/qwen4-35b-a3b", useNixBuild ? true }:
let
  llamaAgx = pkgs.callPackage ./llama-agx.nix { };
in
pkgs.writeShellScriptBin "qwen4-server" ''
  set -euo pipefail
  if [[ -n "''${QWEN4_MODELS_DIR:-}" ]]; then
    models_dir="$QWEN4_MODELS_DIR"
  elif [[ -f "${modelsDir}/Qwen4-35B-A3B-Q8_0-00001-of-00003.gguf" ]]; then
    models_dir="${modelsDir}"
  else
    models_dir="$HOME/models/qwen4-35b-a3b"
  fi

  model="''${QWEN4_MODEL:-$models_dir/Qwen4-35B-A3B-Q8_0-00001-of-00003.gguf}"
  draft_model="''${QWEN4_MTP_MODEL:-$models_dir/mtp-Qwen4-35B-A3B-Q8_0.gguf}"
  mmproj="''${QWEN4_MMPROJ:-$models_dir/mmproj-Qwen4-35B-A3B-Q8_0.gguf}"

  default_bin="${if useNixBuild then "${llamaAgx}/bin/llama-server" else "$HOME/os/src/llama.cpp/build-agx/bin/llama-server"}"
  server_bin="''${QWEN4_SERVER_BIN:-$default_bin}"
  bin_lib_dir="$(dirname -- "$server_bin")"
  ld_path="''${bin_lib_dir}''${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"

  export PATH="${lib.makeBinPath [ pkgs.glslang pkgs.util-linux pkgs.python3 ]}:$PATH"

  use_vision="''${QWEN4_VISION:-1}"
  use_mtp="''${QWEN4_MTP:-1}"
  n_parallel="''${QWEN4_NP:-1}"
  ctx_size="''${QWEN4_CTX:-131072}"
  cache_ram="''${QWEN4_CACHE_RAM:-0}"
  draft_max="''${QWEN4_DRAFT_MAX:-1}"
  ctk="''${QWEN4_CTK:-q8_0}"
  ctv="''${QWEN4_CTV:-q8_0}"
  port="''${QWEN4_PORT:-8080}"
  host="''${QWEN4_HOST:-127.0.0.1}"

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --no-vision) use_vision=0; shift ;;
      --vision)    use_vision=1; shift ;;
      --no-mtp)    use_mtp=0; shift ;;
      --mtp)       use_mtp=1; shift ;;
      --q8-kv)     ctk=q8_0; ctv=q8_0; shift ;;
      --f16-kv)    ctk=f16;  ctv=f16;  shift ;;
      *)           break ;;
    esac
  done

  vision_args=()
  if [[ "$use_vision" == "1" && -f "$mmproj" ]]; then
    vision_args=(--mmproj "$mmproj")
  fi

  spec_args=()
  if [[ "$use_mtp" == "1" && -f "$draft_model" && "$draft_max" -gt 0 ]]; then
    spec_args=(
      --spec-type draft-mtp
      --spec-draft-model "$draft_model"
      --spec-draft-n-max "$draft_max"
      --spec-draft-n-min 0
      -ngld 99
      -ctkd "$ctk"
      -ctvd "$ctv"
    )
  else
    spec_args=(--spec-type none)
  fi

  export LD_LIBRARY_PATH="$ld_path"
  export GOMP_SPINCOUNT=0
  export GGML_AGX_MTP_ADAPTIVE="''${GGML_AGX_MTP_ADAPTIVE:-0}"
  if [[ -z "''${GGML_AGX_KERNEL_DIR:-}" && -d "${llamaAgx}/share/ggml-agx/kernels" ]]; then
    export GGML_AGX_KERNEL_DIR="${llamaAgx}/share/ggml-agx/kernels"
  fi

  exec ${pkgs.python3}/bin/python3 -I ${./guarded-run.py} --timeout 0 --max-temp-c 112 server -- \
    env PATH="$PATH" LD_LIBRARY_PATH="$ld_path" \
        GOMP_SPINCOUNT=0 GGML_AGX_MTP_ADAPTIVE="$GGML_AGX_MTP_ADAPTIVE" \
        ''${GGML_AGX_KERNEL_DIR:+GGML_AGX_KERNEL_DIR="$GGML_AGX_KERNEL_DIR"} \
    taskset --cpu-list 0,5-15 "$server_bin" \
    -m "$model" "''${vision_args[@]}" "''${spec_args[@]}" --alias qwen4-35b-a3b-q8 \
    -ngl 99 --fit off -fa on -c "$ctx_size" -ctk "$ctk" -ctv "$ctv" \
    --load-mode auto --lazy-mode auto --cache-ram "$cache_ram" \
    -b 2048 -ub 512 -np "$n_parallel" -t 11 \
    --jinja --reasoning-format deepseek \
    --host "$host" --port "$port" "$@"
''
