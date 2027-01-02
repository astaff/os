# Complete offline build toolchain for hacking on linux, mesa, aura (m1n1), and llama.cpp (ggml-agx).
# Enter with `nix develop "path:$HOME/os/system"` (or `--offline` when pinned in an image closure).
{ pkgs }:
pkgs.mkShell {
  name = "os-apple-silicon-dev";
  packages = with pkgs; [
    # Canonical user-space toolchains
    uv
    python3
    bun
    nodejs_24
    rustup
    jq

    # Core C/C++/Rust build tools
    gcc
    binutils
    pkg-config
    gnumake
    cmake
    ninja
    meson
    bison
    flex
    bc
    perl
    git

    # llama.cpp (ggml-agx) & Mesa shader/DRM deps
    glslang
    spirv-tools
    libdrm
    curl
    python3Packages.mako
    python3Packages.pyyaml
    rust-cbindgen

    # Linux (with Rust/Asahi GPU) & Aura (m1n1) deps
    dtc
    openssl
    elfutils
    llvmPackages_21.clang-unwrapped
    llvmPackages_21.lld
    llvmPackages_21.llvm
    rustc
    cargo
    rust-bindgen
  ];

  LIBCLANG_PATH = "${pkgs.llvmPackages_21.libclang.lib}/lib";
  RUST_LIB_SRC = "${pkgs.rustPlatform.rustLibSrc}";
  NIX_RUST_BIN = "${pkgs.rustc}/bin:${pkgs.cargo}/bin";
}
