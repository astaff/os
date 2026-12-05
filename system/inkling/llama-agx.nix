# Bare-metal Apple Silicon AGX3 llama.cpp (astaff/llama.cpp PR #3, ggml-agx).
{ lib
, stdenv
, cmake
, ninja
, pkg-config
, makeWrapper
, glslang
, fetchFromGitHub
, libdrm
, curl
, llamaSrc ? (let pin = import ../llama-cpp-source.nix; in fetchFromGitHub { inherit (pin) owner repo rev hash; })
}:

stdenv.mkDerivation {
  pname = "llama-cpp-agx";
  version = "agx-pr3-e46a94b1";
  src = llamaSrc;

  nativeBuildInputs = [
    cmake
    ninja
    pkg-config
    makeWrapper
  ];

  buildInputs = [
    glslang
    libdrm
    curl
  ];

  cmakeFlags = [
    "-DGGML_AGX=ON"
    "-DLLAMA_BUILD_TESTS=OFF"
    "-DLLAMA_BUILD_EXAMPLES=OFF"
    "-DLLAMA_BUILD_SERVER=ON"
    "-DGGML_NATIVE=OFF"
  ];

  postInstall = ''
    mkdir -p "$out/share/ggml-agx"
    cp -r ../ggml/src/ggml-agx/kernels "$out/share/ggml-agx/kernels"
    for bin in llama-server llama-cli llama-bench; do
      if [ -x "$out/bin/$bin" ]; then
        wrapProgram "$out/bin/$bin" \
          --prefix PATH : "${lib.makeBinPath [ glslang ]}" \
          --set-default GGML_AGX_KERNEL_DIR "$out/share/ggml-agx/kernels"
      fi
    done
  '';

  meta = with lib; {
    description = "llama.cpp with bare-metal Apple Silicon AGX3 (ggml-agx) backend";
    homepage = "https://github.com/astaff/llama.cpp/pull/3";
    license = licenses.mit;
    platforms = [ "aarch64-linux" ];
  };
}
