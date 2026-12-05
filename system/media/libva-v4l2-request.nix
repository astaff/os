{ lib, stdenv, fetchFromGitHub, meson, ninja, pkg-config, libva, libdrm, python3
, av1Support ? true, hevcSupport ? false }:
stdenv.mkDerivation {
  pname = "libva-v4l2-request-avd";
  version = "1.3.r11-4f60c51-aurora1";
  src = fetchFromGitHub {
    owner = "omacom";
    repo = "libva-v4l2_request";
    rev = "4f60c51f7841dd74bb61c94a4ad31e630bbdab01";
    hash = "sha256-+M2XnhPP/vdNZqBZcQ1nk/EXZFHdDGPAbvF67AK1J5A=";
  };
  # Keep these fixes together: complete the final deferred AV1 request,
  # accept Chrome's buffer order, and derive VA-API's implicit tile geometry.
  patches = [
    ./patches/av1-unbound-drain.patch
    ./patches/av1-chrome-buffer-order.patch
    ./patches/av1-uniform-tile-layout.patch
    # Recognize GCC AArch64's unsupported VMA47 startup; never skip races.
    ./patches/tsan-aarch64-vma47.patch
  ];
  nativeBuildInputs = [ meson ninja pkg-config python3 ];
  buildInputs = [ libva libdrm ];
  mesonFlags = [ "-Ddriverdir=${placeholder "out"}/lib/dri" ]
    ++ lib.optional (!av1Support) "-Dcodec_av1=disabled"
    ++ lib.optional (!hevcSupport) "-Dcodec_hevc=disabled";
  # Only ioctl-mocked offline tests run here. This is not Apple hardware proof.
  doCheck = stdenv.buildPlatform.canExecute stdenv.hostPlatform;
  mesonCheckFlags = [ "--num-processes" "1" "--print-errorlogs" ];
  meta = {
    description = "VA-API to V4L2 stateless bridge with Aurora AVD/Chrome fixes";
    homepage = "https://github.com/omacom/libva-v4l2_request";
    license = lib.licenses.gpl3Plus;
    platforms = lib.platforms.linux;
  };
}
