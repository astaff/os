# Apple Silicon llama.cpp: bare-metal AGX3 + agx-blood (M4) with Honeykrisp Vulkan (M1-M3) & ARMv8.5-A CPU fallback.
{ lib
, stdenv
, callPackage
, cmake
, ninja
, pkg-config
, makeWrapper
, patchelf
, python3
, glslang
, shaderc
, spirv-headers
, vulkan-headers
, fetchFromGitHub
, fetchNpmDeps
, nodejs_latest
, npmHooks
, libdrm
, curl
, vulkan-loader
, blood ? callPackage ./blood.nix { }
, llamaSrc ? (let pin = import ../llama-cpp-source.nix; in fetchFromGitHub { inherit (pin) owner repo rev hash; })
}:

let
  agxBloodSrc = lib.cleanSourceWith {
    src = ./agx-blood;
    filter = name: _type:
      let b = baseNameOf (toString name);
      in !(lib.elem b [ "__pycache__" ".direnv" ] || lib.hasSuffix ".pyc" b);
  };
in
stdenv.mkDerivation {
  pname = "llama-cpp-agx";
  version = "agx-blood-e46a94b1";
  src = llamaSrc;

  nativeBuildInputs = [
    cmake
    ninja
    nodejs_latest
    npmHooks.npmConfigHook
    pkg-config
    makeWrapper
    patchelf
    python3
    blood
    glslang
    shaderc
  ];

  npmRoot = "ui/apps/chat";
  npmDepsHash = "sha256-7xZK5hFUsVuhStLH+LHDaJWPwanbfkTY6pPrvuYLyLs=";
  npmDeps = fetchNpmDeps {
    name = "llama-cpp-agx-e46a94b1-npm-deps";
    src = llamaSrc;
    preBuild = ''
      pushd ui/apps/chat
    '';
    hash = "sha256-7xZK5hFUsVuhStLH+LHDaJWPwanbfkTY6pPrvuYLyLs=";
  };

  buildInputs = [
    glslang
    shaderc
    spirv-headers
    vulkan-headers
    libdrm
    curl
    vulkan-loader
  ];

  patches = [
    ../patches/llama-agx-mesa-aurora-27.patch
    ./agx-blood/qsa-order.patch
    ./agx-blood/mtp-k2-cache.patch
  ];

  postPatch = ''
    substituteInPlace ggml/src/ggml-agx/agx-compiler.cpp \
      --replace-fail '@VULKAN_LOADER_LIB@' '${vulkan-loader}/lib/libvulkan.so.1'
    patch -d ggml/src/ggml-agx --fuzz=0 -p1 -i ${agxBloodSrc}/backend.patch
    for f in bridge.h dispatch.h driver.inc recorder.inc shared-gate.inc pair.inc route_check.h; do
      cp ${agxBloodSrc}/$f ggml/src/ggml-agx/$f
    done
    substituteInPlace ggml/src/ggml-agx/CMakeLists.txt \
      --replace-fail 'GGML_AGX_KERNEL_DIR="''${CMAKE_CURRENT_SOURCE_DIR}/kernels"' \
                     'GGML_AGX_KERNEL_DIR="'"$out"'/share/ggml-agx/kernels"'
    patch --fuzz=0 -p1 -i ${../patches/llama-agx-cross-gen.patch}
  '';

  preConfigure = ''
    echo "=== Building embedded Llama Chat Web UI (ui/apps/chat/dist) ==="
    pushd ui/apps/chat
    LLAMA_BUILD_NUMBER=9800 npm run build
    test -f dist/index.html
    popd

    export XDG_CACHE_HOME="$TMPDIR/blood-cache"
    export AGB_STAGE="$TMPDIR/agx-blood-stage"
    mkdir -p "$AGB_STAGE"
    cp -r ${agxBloodSrc}/policy "$AGB_STAGE/policy"
    cp -r ${agxBloodSrc}/runtime "$AGB_STAGE/runtime"
    chmod -R u+w "$AGB_STAGE"

    echo "=== Verifying & building agx-blood policy (libagx_policy.so) ==="
    (
      cd "$AGB_STAGE/policy"
      blood check --offline
      blood lint
      blood test
      blood build agx_policy --offline --emit cdylib \
        --emit-header "$AGB_STAGE/agx_policy.h" \
        -o "$AGB_STAGE/libagx_policy.so"
    )
    python3 -B ${agxBloodSrc}/verify_shaders.py "$AGB_STAGE/libagx_policy.so" "$PWD/ggml/src/ggml-agx/kernels"

    echo "=== Verifying & building agx-blood runtime (libagx_runtime.a) ==="
    python3 -B ${agxBloodSrc}/linearity.py
    (
      cd "$AGB_STAGE/runtime"
      blood check --offline
      blood lint
      blood test
      blood build agx_runtime --offline --emit staticlib --rt-prefix agbrt \
        --emit-header "$AGB_STAGE/agx_runtime.h" \
        -o "$AGB_STAGE/libagx_runtime.a"
    )

    cp "$AGB_STAGE/agx_policy.h" "$AGB_STAGE/agx_runtime.h" ggml/src/ggml-agx/

    echo "=== Running agx-blood host & fault-injection unit tests ==="
    $CXX -O2 -std=c++17 -I"$AGB_STAGE" -Iggml/src/ggml-agx -Iggml/src -Iggml/include \
      ${agxBloodSrc}/test_runtime.cpp "$AGB_STAGE/libagx_runtime.a" -pthread -ldl \
      -o "$AGB_STAGE/test_runtime"
    "$AGB_STAGE/test_runtime"

    $CXX -O1 -std=gnu++17 -UNDEBUG -I"$AGB_STAGE" -Iggml/src/ggml-agx -Iggml/src -Iggml/include \
      ${agxBloodSrc}/test_retire.cpp "$AGB_STAGE/libagx_runtime.a" -pthread -ldl -Wl,--wrap=ioctl \
      -o "$AGB_STAGE/test_retire"
    retire_err=$(AGB_RUNTIME=1 "$AGB_STAGE/test_retire" 2>&1)
    echo "$retire_err" | grep -q "DRM_IOCTL_ASAHI_VM_BIND failed"

    cat >> ggml/src/ggml-agx/CMakeLists.txt <<EOF
    target_link_libraries(ggml-agx PRIVATE
        "$AGB_STAGE/libagx_runtime.a"
        "$AGB_STAGE/libagx_policy.so"
    )
    set_property(TARGET ggml-agx APPEND PROPERTY BUILD_RPATH "$AGB_STAGE")
    set_property(TARGET ggml-agx APPEND PROPERTY INSTALL_RPATH "\$ORIGIN")
    EOF
  '';

  cmakeFlags = [
    "-DGGML_AGX=ON"
    "-DGGML_VULKAN=ON"
    "-DGGML_CPU_ARM_ARCH=armv8.5-a+fp16"
    "-DLLAMA_BUILD_TESTS=OFF"
    "-DLLAMA_BUILD_EXAMPLES=OFF"
    "-DLLAMA_BUILD_SERVER=ON"
    "-DLLAMA_BUILD_NUMBER=9800"
    "-DLLAMA_BUILD_COMMIT=e46a94b1"
    "-DGGML_NATIVE=OFF"
  ];

  postInstall = ''
    mkdir -p "$out/share/ggml-agx" "$out/lib"
    cp -r ../ggml/src/ggml-agx/kernels "$out/share/ggml-agx/kernels"
    install -m755 "$AGB_STAGE/libagx_policy.so" "$out/lib/libagx_policy.so"
    patchelf --remove-rpath "$out/lib/libagx_policy.so" || true
    for so in "$out/lib/libggml-agx.so"*; do
      if [ -f "$so" ] && [ ! -L "$so" ]; then
        old_rp=$(patchelf --print-rpath "$so" || true)
        clean_rp=$(printf '%s' "$old_rp" | tr ':' '\n' | grep -v "^$TMPDIR" | paste -sd: -)
        case ":$clean_rp:" in
          *':$ORIGIN:'*) ;;
          *) clean_rp="\$ORIGIN''${clean_rp:+:$clean_rp}" ;;
        esac
        patchelf --set-rpath "$clean_rp" "$so"
      fi
    done

    for bin in llama-server llama-cli llama-bench; do
      if [ -x "$out/bin/$bin" ]; then
        wrapProgram "$out/bin/$bin" \
          --prefix PATH : "${lib.makeBinPath [ glslang ]}" \
          --run 'if [ -z "''${VK_DRIVER_FILES:-}" ] && [ -z "''${VK_ICD_FILENAMES:-}" ] && [ -f /run/opengl-driver/share/vulkan/icd.d/aurora_icd.aarch64.json ]; then export VK_DRIVER_FILES=/run/opengl-driver/share/vulkan/icd.d/aurora_icd.aarch64.json; fi' \
          --set-default GGML_AGX_KERNEL_DIR "$out/share/ggml-agx/kernels" \
          --set-default HK_TIER0_REOPT "0" \
          --set-default GGML_AGX_AURORA27 "1" \
          --set-default AGB_RUNTIME "1" \
          --set-default AGB_KERNELS "1" \
          --set-default GGML_AGX_STABLE_TOPK "1" \
          --set-default GGML_AGX_W4_FUSE "63" \
          --set-default GGML_AGX_LIMIT_HC "1" \
          --set-default GGML_AGX_JOIN_SHARED_GATE "1" \
          --set-default GGML_AGX_PAIR_Q5 "1" \
          --set-default GGML_AGX_GROUP_EXPERTS "1" \
          --set-default GGML_AGX_Q4_OVERLAP "1" \
          --set-default GGML_AGX_PRE_SUMS "7" \
          --set-default GOMP_SPINCOUNT "0"
      fi
    done
  '';

  doInstallCheck = true;
  installCheckPhase = ''
    runHook preInstallCheck
    "$out/bin/llama-cli" --version >/dev/null
    "$out/bin/llama-server" --version >/dev/null
    test -x "$out/bin/llama-bench"
    test -f "$out/lib/libagx_policy.so"
    ls "$out/lib"/libggml-vulkan.so* >/dev/null
    GGML_DISABLE_AGX=1 GGML_DISABLE_VULKAN=1 "$out/bin/llama-cli" --list-devices >/dev/null
    ldd "$out/lib/libggml-agx.so" | grep -F "$out/lib/libagx_policy.so" >/dev/null
    ! grep -qa '/home/' "$out/lib/libggml-agx.so"* "$out/lib/libggml-vulkan.so"* "$out/lib/libagx_policy.so"
    ! grep -qa "$TMPDIR" "$out/lib/libggml-agx.so"* "$out/lib/libggml-vulkan.so"* "$out/lib/libagx_policy.so"
    # Verify M1 ARMv8.5-A+FP16+DotProd SIMD is active in libggml-cpu.so with zero post-ARMv8.5 opcodes
    objdump_bin="''${OBJDUMP:-objdump}"
    "$objdump_bin" -d "$out/lib"/libggml-cpu.so* | grep -qE '[[:space:]](sdot|udot)[[:space:]]'
    ! "$objdump_bin" -d "$out/lib"/libggml-cpu.so* "$out/lib"/libggml-agx.so* "$out/lib"/libggml-vulkan.so* "$out/lib/libagx_policy.so" \
      | grep -qE '[[:space:]](smstart|smstop|fmopa|bfdot|bfmmla|smmla|ummla|usmmla|ptrue|whilelo)[[:space:]]'
    grep -qa 'aurora_icd.aarch64.json' "$out/lib/libggml-agx.so"*
    grep -qa 'libvulkan_aurora.so' "$out/lib/libggml-agx.so"*
    grep -q '^#define LLAMA_UI_HAS_ASSETS 1$' ui/apps/chat/ui.h
    grep -q '"index.html"' ui/apps/chat/ui.cpp
    runHook postInstallCheck
  '';

  meta = with lib; {
    description = "llama.cpp with bare-metal Apple Silicon AGX3 + Blood (agx-blood) backend";
    homepage = "https://github.com/astaff/llama.cpp/pull/3";
    license = licenses.mit;
    platforms = [ "aarch64-linux" ];
  };
}
