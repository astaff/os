# Blood v0.0.26 Linux ARM64 compiler toolchain (linear systems language used by ggml-agx / agx-blood).
{ lib
, stdenv
, fetchurl
, autoPatchelfHook
, makeWrapper
, clang
}:

stdenv.mkDerivation rec {
  pname = "blood";
  version = "0.0.26";

  src = fetchurl {
    url = "https://github.com/anomalyco/blood/releases/download/v${version}/blood-${version}-linux-arm64.tar.gz";
    hash = "sha256-Xft1E8lRuAaqMsr2wr/t79B+UJVxY0Yk9fJwYq0hmHA=";
  };

  sourceRoot = ".";

  nativeBuildInputs = [
    autoPatchelfHook
    makeWrapper
  ];

  dontConfigure = true;
  dontBuild = true;

  installPhase = ''
    runHook preInstall
    dir="$out/libexec/blood-${version}"
    mkdir -p "$dir" "$out/bin"
    # Tarball unpacks either into top-level or blood-${version}* subdir
    root="."
    if [ ! -x "./blood" ]; then
      for cand in blood-*; do
        if [ -x "$cand/blood" ]; then
          root="$cand"
          break
        fi
      done
    fi
    cp -a "$root"/. "$dir/"
    chmod +x "$dir/blood"
    [ -f "$dir/blood-dev" ] && chmod +x "$dir/blood-dev"
    makeWrapper "$dir/blood" "$out/bin/blood" \
      --set-default BLOOD_CC "${clang}/bin/clang"
    runHook postInstall
  '';

  doInstallCheck = true;
  installCheckPhase = ''
    runHook preInstallCheck
    export XDG_CACHE_HOME="$TMPDIR/blood-check-cache"
    "$out/bin/blood" --version >/dev/null
    runHook postInstallCheck
  '';

  meta = with lib; {
    description = "Blood systems programming language compiler (v0.0.26)";
    homepage = "https://github.com/anomalyco/blood";
    license = licenses.mit;
    platforms = [ "aarch64-linux" ];
  };
}
