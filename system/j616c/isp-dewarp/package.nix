# Zero-copy Vulkan factory lens dewarp daemon for the J616c built-in Apple ISP camera.
# All live camera denoising (Band0 TNR + MBNR + RNF + ISP<->ANE MLVNR) runs in kernel
# apple-isp + ANE hardware; pw-isp-dewarp applies the per-unit 0x7002 radial polynomial
# in a single zero-copy Vulkan compute pass and publishes "MacBook Pro Camera" via PipeWire.
{ lib
, stdenv
, meson
, ninja
, pkg-config
, glslang
, pipewire
, vulkan-headers
, vulkan-loader
}:
stdenv.mkDerivation {
  pname = "pw-isp-dewarp";
  version = "1.0.0";
  src = lib.cleanSourceWith {
    src = ./.;
    filter = name: _type:
      let b = baseNameOf (toString name);
      in !(lib.elem b [ "build" ".direnv" ] || lib.hasPrefix "result" b);
  };

  nativeBuildInputs = [
    meson
    ninja
    pkg-config
    glslang
  ];

  buildInputs = [
    pipewire
    vulkan-headers
    vulkan-loader
  ];

  doInstallCheck = true;
  installCheckPhase = ''
    runHook preInstallCheck
    "$out/bin/pw-isp-dewarp" --help >/dev/null
    test -x "$out/bin/pw-isp-dewarp"
    runHook postInstallCheck
  '';

  meta = {
    description = "Zero-copy Vulkan factory lens dewarp PipeWire source for Apple ISP";
    license = lib.licenses.mit;
    mainProgram = "pw-isp-dewarp";
    platforms = [ "aarch64-linux" ];
  };
}
