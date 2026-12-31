# Source from /home/astaff/os or from experiments/agx-blood in bash or zsh.
# These defaults select the exact compiler stack used by the experiment.
_agb_source=${BASH_SOURCE:-$0}
_agb_project=$(cd "$(dirname "$_agb_source")" && pwd)
_agb_repo=$(cd "$_agb_project/../.." && pwd)
export PROJECT="$_agb_project"
export LAB="$_agb_repo/build/agx-blood"
export AGX="$_agb_repo/src/llama.cpp/ggml/src/ggml-agx"
export BLOOD_CC="${BLOOD_CC:-/nix/store/7v2w6x6h13zzswz6agxxcrx73vqdd0px-clang-wrapper-21.1.8/bin/clang}"
export PATH="${BLOOD_BIN:-$HOME/race/agy/.toolchain/blood-0.0.26}:${BLOOD_CC%/*}:${GLSLANG_BIN:-/nix/store/cwkb42py8d6wj2xp1ciz8psf0blpvslk-glslang-16.6.0-bin/bin}:$PATH"
# Keep the original PR #3 baseline across an unrelated system switch.
_agb_bin="${AGX_LLAMA_BIN:-/nix/store/cddi9m9ismwpd0h525xgyyd59paxmgck-llama-cpp-agx-agx-pr3-e46a94b1/bin}"
if [ -x "$_agb_bin/llama-bench" ]; then export PATH="$_agb_bin:$PATH"; fi
unset _agb_bin
export AGX_VULKAN_ICD_LIB="${AGX_VULKAN_ICD_LIB:-/nix/store/0pgjzh61dydp7hx7i9c10r8flqdsr5na-vulkan-loader-1.4.363.0/lib/libvulkan.so.1}"
export VK_DRIVER_FILES="${AGX_TEST_ICD:-/nix/store/77z3kgkaqzfymkd7gqm3hyiazrxgr2a4-mesa-26.3.0-devel-aurora-4997963/share/vulkan/icd.d/asahi_icd.aarch64.json}"
# The fork's cache key omits the driver revision. Isolate each ICD.
_agb_version=$(printf '%s' "$(readlink -f "$VK_DRIVER_FILES")" | cksum | cut -d' ' -f1)
export GGML_AGX_CACHE_DIR="$LAB/cache-$_agb_version"
unset GGML_AGX_AURORA27
if [ "${VK_DRIVER_FILES##*/}" = aurora_icd.aarch64.json ]; then
    export GGML_AGX_AURORA27=1
    export GGML_AGX_CACHE_DIR="$GGML_AGX_CACHE_DIR-opt-v2"
    export HK_TIER0_REOPT=0
    export MESA_SHADER_CACHE_DIR="$LAB/mesa-cache-$_agb_version-opt"
fi
export XDG_CACHE_HOME="$LAB/xdg-cache"
export GGML_AGX_KERNEL_DIR="$AGX/kernels"
export GOMP_SPINCOUNT=0
_agb_muse=Muse-Glimmer-1.5-30B-UD-Q4_K_XL.gguf
if [ -f "$HOME/models/$_agb_muse" ]; then
    export MUSE="${MUSE:-$HOME/models/$_agb_muse}"
else
    export MUSE="${MUSE:-/mnt/t7/artyom/$_agb_muse}"
fi
unset _agb_muse
_agb_ud=Qwen4-35B-A3B-UD-Q4_K_XL
_agb_dir=/mnt/t7/artyom
if [ -f "$HOME/models/$_agb_ud-00001-of-00002.gguf" ] && [ -f "$HOME/models/$_agb_ud-00002-of-00002.gguf" ]; then
    _agb_dir="$HOME/models"
fi
export QWEN="${QWEN:-$_agb_dir/$_agb_ud-00001-of-00002.gguf}"
export PR_DIR="${PR_DIR:-/mnt/t7/artyom/M4Max-Weights-2026-12-11/qwen4-35b-a3b}"
export Q8="${Q8:-$PR_DIR/Qwen4-35B-A3B-Q8_0-00001-of-00003.gguf}"
export Q4="${Q4:-$PR_DIR/Qwen4-35B-A3B-Q4_K_M-00001-of-00003.gguf}"
unset _agb_ud _agb_dir
unset _agb_source _agb_project _agb_repo _agb_version
