# A loop-build kernel as a NixOS kernel package (the coordinator's preference:
# consume the loop-built kernel and modules instead of building one in Nix).
# prebuiltDir (nixos/stage.sh --kernel-out var/build/out/<bundle>):
#   Image.gz  modules.tar (lib/modules/<release>/...)  kernel.config  kernel.release
#   t6041-j616c.dtb
# The m1n1 bundle boots exactly this Image, so /lib/modules matches it.
# Extra arguments from NixOS's kernel.override are accepted and ignored.
{ lib, runCommand, gzip, gnutar, kmod, prebuiltDir, ... }:
let
  release = lib.fileContents (prebuiltDir + "/kernel.release");
  configfile = prebuiltDir + "/kernel.config";
  # The same interface as nixpkgs' kernel.config (generic.nix / manual-config.nix).
  raw = lib.listToAttrs (lib.concatMap
    (l:
      let m = builtins.match "(CONFIG_[A-Za-z0-9_]+)=(.*)" l; in
      lib.optional (m != null) (lib.nameValuePair (lib.elemAt m 0) (lib.removePrefix "\"" (lib.removeSuffix "\"" (lib.elemAt m 1)))))
    (lib.splitString "\n" (builtins.readFile configfile)));
  config = raw // rec {
    isSet = attr: raw ? "CONFIG_${attr}";
    getValue = attr: raw."CONFIG_${attr}" or null;
    isYes = attr: getValue attr == "y";
    isNo = attr: getValue attr == "n";
    isModule = attr: getValue attr == "m";
    isEnabled = attr: isModule attr || isYes attr;
    isDisabled = attr: !(isSet attr) || isNo attr;
  };
  version = lib.head (lib.splitString "-" release);
in
runCommand "linux-j616c-loopbuild-${release}"
{
  nativeBuildInputs = [ gzip gnutar kmod ];
  passthru = {
    inherit version config configfile;
    modDirVersion = release;
    features = { };
    # m1n1 hands the kernel its device tree; NixOS installs none.
    buildDTBs = false;
    target = "Image"; # system.boot.loader.kernelFile
    isHardened = false;
    isLibre = false;
    isZen = false;
    dtbName = "apple/t6041-j616c.dtb";
    kernelOlder = lib.versionOlder version;
    kernelAtLeast = lib.versionAtLeast version;
  };

}
  ''
    mkdir -p $out/dtbs/apple
    gzip -dc ${prebuiltDir}/Image.gz > $out/Image
    tar -xf ${prebuiltDir}/modules.tar -C $out
    test -d $out/lib/modules/${release} || { echo "modules.tar has no lib/modules/${release}"; exit 1; }
    rm -f $out/lib/modules/${release}/build $out/lib/modules/${release}/source
    # The archive may contain supplemental modules added after modules_install.
    # Rebuild the indexes so modprobe and systemd-modules-load can find them.
    depmod -b "$out" ${release}
    cp ${prebuiltDir}/t6041-j616c.dtb $out/dtbs/apple/
    cp ${configfile} $out/config
  ''
