{ lib, stdenv, chrome }:
assert stdenv.hostPlatform.isAarch64 && stdenv.hostPlatform.isLinux;
stdenv.mkDerivation {
  pname = "chrome-sme-auxv";
  version = "0.1";
  src = ./chrome-sme-auxv.c;
  dontUnpack = true;
  strictDeps = true;
  buildPhase = ''
    runHook preBuild
    # Match /proc/self/exe, including when a future package uses an ELF symlink.
    chromeElf=$(readlink -f ${lib.escapeShellArg "${chrome}/share/google/chrome/chrome"})
    test -f "$chromeElf"
    printf '%s\n' "$chromeElf" > expected-executable
    $CC -O2 -Wall -Wextra -Werror -fPIC -fvisibility=hidden -shared \
      -DCHROME_SME_EXECUTABLE="\"$chromeElf\"" \
      -Wl,-z,relro,-z,now "$src" -o libchrome-sme-auxv.so
    runHook postBuild
  '';
  installPhase = ''
    runHook preInstall
    install -Dm755 libchrome-sme-auxv.so "$out/lib/libchrome-sme-auxv.so"
    install -Dm644 expected-executable "$out/share/chrome-sme-auxv/expected-executable"
    install -Dm644 ${./LICENSE-chrome-sme-auxv} "$out/share/licenses/chrome-sme-auxv/MIT"
    runHook postInstall
  '';
  passthru = { inherit chrome; };
  meta = {
    description = "Pinned-Chrome SME-only CPU dispatch compatibility";
    license = lib.licenses.mit;
    platforms = [ "aarch64-linux" ];
  };
}
