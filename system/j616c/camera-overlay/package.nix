# Idiomatic Nix package for the J616c camera overlay suite:
#   - pw-isp-dewarp  : Zero-copy Vulkan Apple ISP lens dewarp + lazy NEON overlay
#   - pw-uvc-overlay : Generalized hotplug PipeWire wrapper for ANY USB UVC webcam
#   - cam-overlay    : CLI controller (`cam-overlay [status|list|none|reindeer|santa|stars|pelican]`)
#   - share/cam-overlay/{*.svg, yolo26n_pose_320.aneb, yolo26n_pose_weights.fp16}
#
# Model weights are fetched purely from upstream Ultralytics and AOT-compiled
# inside the Nix sandbox; both unit tests (`doCheck`) and full NEON inference
# integration checks (`doInstallCheck`) execute automatically at build time.
{ lib
, stdenv
, fetchurl
, meson
, ninja
, pkg-config
, glslang
, makeWrapper
, pipewire
, vulkan-headers
, vulkan-loader
, cairo
, librsvg
, libjpeg_turbo
, python3
}:
let
  yolo26PosePt = fetchurl {
    url = "https://github.com/ultralytics/assets/releases/download/v8.4.0/yolo26n-pose.pt";
    hash = "sha256-6zu4Jogorq9RXOwjpL+v15OUSob+mvlLp4I2CcFFIqk=";
  };

  compilerPython = python3.withPackages (ps: [ ps.numpy ps.pillow ]);
  ispRuntimeLibs = lib.makeLibraryPath [ cairo librsvg ];
  uvcRuntimeLibs = lib.makeLibraryPath [ pipewire cairo librsvg libjpeg_turbo ];
in
stdenv.mkDerivation {
  pname = "camera-overlay";
  version = "0.5.0";
  src = ./.;

  nativeBuildInputs = [
    meson
    ninja
    pkg-config
    glslang
    makeWrapper
    compilerPython
  ];

  buildInputs = [
    pipewire
    vulkan-headers
    vulkan-loader
  ];

  doCheck = true;
  preCheck = ''
    export LD_LIBRARY_PATH="${ispRuntimeLibs}''${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
  '';

  postInstall = ''
    mkdir -p "$out/share/cam-overlay"
    ${compilerPython}/bin/python3 "$src/compiler/compile_pose_bundle.py" \
      --weights ${yolo26PosePt} \
      --size 320 \
      --output "$out/share/cam-overlay/yolo26n_pose_320.aneb"
    ${compilerPython}/bin/python3 "$src/compiler/export_fp16_weights.py" \
      --weights ${yolo26PosePt} \
      --output "$out/share/cam-overlay/yolo26n_pose_weights.fp16"

    cat > "$out/bin/cam-overlay" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
rt="''${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
mode_file="$rt/cam-overlay.mode"

case "''${1:-status}" in
  status)
    printf 'mode: %s\n' "$(cat "$mode_file" 2>/dev/null || echo none)"
    for f in "$rt"/cam-overlay-*.status; do
      [ -f "$f" ] || continue
      printf '%s: %s\n' "$(basename "$f")" "$(cat "$f")"
    done
    ;;
  list)
    exec "$(dirname "$0")/pw-uvc-overlay" --list
    ;;
  none|off|reindeer|santa|stars|pelican)
    val="$1"
    [ "$val" = "off" ] && val="none"
    printf '%s\n' "$val" > "$mode_file.tmp"
    mv "$mode_file.tmp" "$mode_file"
    printf 'cam-overlay: mode -> %s\n' "$val"
    ;;
  -h|--help|help)
    echo "Usage: cam-overlay [status|list|none|reindeer|santa|stars|pelican]"
    ;;
  *)
    echo "Unknown mode '$1'. Expected: status | list | none | reindeer | santa | stars | pelican" >&2
    exit 2
    ;;
esac
EOF
    chmod 755 "$out/bin/cam-overlay"
  '';

  postFixup = ''
    wrapProgram "$out/bin/pw-isp-dewarp" \
      --prefix LD_LIBRARY_PATH : "${ispRuntimeLibs}"
    wrapProgram "$out/bin/pw-uvc-overlay" \
      --prefix LD_LIBRARY_PATH : "${uvcRuntimeLibs}"
  '';

  doInstallCheck = true;
  installCheckPhase = ''
    runHook preInstallCheck
    export LD_LIBRARY_PATH="${ispRuntimeLibs}''${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
    ./test-camera-overlay "$out/share/cam-overlay" --with-model
    "$out/bin/pw-uvc-overlay" --help >/dev/null
    "$out/bin/cam-overlay" --help >/dev/null
    runHook postInstallCheck
  '';

  meta = {
    description = "Zero-copy Vulkan Apple ISP dewarp + generalized USB UVC camera overlay suite";
    license = lib.licenses.mit;
    mainProgram = "cam-overlay";
    platforms = [ "aarch64-linux" ];
  };
}
