{ lib, stdenv, callPackage, buildPackages, runtimeShell, chrome }:
assert stdenv.hostPlatform.isAarch64 && stdenv.hostPlatform.isLinux;
let
  shim = callPackage ./chrome-sme-auxv.nix { inherit chrome; };
  launcher = buildPackages.writeText "google-chrome-sme-launcher" ''
    #!${runtimeShell}
    export LD_PRELOAD="${shim}/lib/libchrome-sme-auxv.so''${LD_PRELOAD:+:$LD_PRELOAD}"
    exec ${lib.escapeShellArg "${chrome}/bin/google-chrome-stable"} "$@"
  '';
in buildPackages.symlinkJoin {
  name = "${chrome.name}-sme-compat";
  paths = [ chrome ];
  postBuild = ''
    # Keep Nixpkgs' complete launcher and its configured flags underneath this.
    rm "$out/bin/google-chrome" "$out/bin/google-chrome-stable"
    install -m755 ${launcher} "$out/bin/google-chrome-stable"
    ln -s google-chrome-stable "$out/bin/google-chrome"

    # Preserve both desktop IDs, translated names, icons and every action/flag.
    # Copy each launcher resource before changing its executable reference.
    for relative in \
      share/applications/google-chrome.desktop \
      share/applications/com.google.Chrome.desktop \
      share/gnome-control-center/default-apps/google-chrome.xml; do
      rm "$out/$relative"
      substitute "${chrome}/$relative" "$out/$relative" \
        --replace-fail "${chrome}/bin/google-chrome-stable" "$out/bin/google-chrome-stable"
    done
  '';
  passthru = { unwrapped = chrome; inherit shim; };
  meta = chrome.meta // {
    description = "${chrome.meta.description} (SME-only CPU compatibility)";
  };
}
