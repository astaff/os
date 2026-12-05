# Host (x86_64) build of the patched aurora fork for offline work and host tests:
# mesa-aurora plus -Dtools=asahi,drm-shim and -Dbuild-tests=true.
#
# checkPhase runs meson's "asahi" suite (test-chip-admission, test-usc-base-page, the
# AGX3 compiler/packer tests, the drm-shim stream tests including the T6041 shim identity
# added by drm-shim-t6041.patch). Failures do NOT fail the build: the logs are the
# product and land in $out/share/mesa-aurora-tests/ (asahi-tests.out/.status, results.json).
# The noop shim (lib/libasahi_noop_drm_shim.so) is installed, so rusticl can be driven
# against `ASAHI_SHIM_CHIP=t6041` on the Host (no execution, compile/encode only).
{ lib, mesa-aurora, gtest }:
mesa-aurora.overrideAttrs (old: {
  pname = "mesa-aurora-tools";
  separateDebugInfo = false;
  buildInputs = old.buildInputs ++ [ gtest ];
  mesonFlags = builtins.filter
    (f: !(lib.hasPrefix "-Dtools=" f) && !(lib.hasPrefix "-Dbuild-tests=" f)
      && !(lib.hasPrefix "-Dvalgrind=" f))
    old.mesonFlags ++ [
    "-Dtools=asahi,drm-shim"
    "-Dbuild-tests=true"
    # The fork's hk_query_program_test target includes util/simple_mtx.h without the
    # valgrind dependency ("valgrind.h: No such file"); the driver build has no tests.
    "-Dvalgrind=disabled"
    # agx_disk_cache_init asserts a build-id note in the binary that contains it; the
    # gallium test executables link it statically and get none without this.
    "-Dc_link_args=-Wl,--build-id=sha1"
    "-Dcpp_link_args=-Wl,--build-id=sha1"
    "-Dinstall-mesa-clc=true"
    "-Dinstall-precomp-compiler=true"
  ];
  # Test programs the shim tests run but meson does not build by default.
  postBuild = ''
    ninja -j$NIX_BUILD_CORES src/gallium/drivers/asahi/asahi-vs-query \
      src/gallium/drivers/asahi/asahi-g17p-blit
  '';
  doCheck = true;
  checkPhase = ''
    runHook preCheck
    meson test --print-errorlogs --suite asahi --num-processes $NIX_BUILD_CORES \
      > asahi-tests.out 2>&1 && echo "asahi suite: PASS" > asahi-tests.status \
      || echo "asahi suite: FAIL (exit $?)" > asahi-tests.status
    cat asahi-tests.status
    tail -n 40 asahi-tests.out
    runHook postCheck
  '';
  postInstall = (old.postInstall or "") + ''
    t=$out/share/mesa-aurora-tests
    mkdir -p $t
    cp asahi-tests.out asahi-tests.status $t/
    # Per-test name/result/duration/output only: the full meson logs record the build
    # environment, whose $opencl path would make out <-> opencl a reference cycle.
    python3 - meson-logs/testlog.json > $t/results.json <<'PY'
import json, sys
rows = [json.loads(l) for l in open(sys.argv[1])]
print(json.dumps([{k: r.get(k) for k in ("name", "result", "duration", "returncode", "stdout")}
                  for r in rows], indent=1))
PY
    # Keep asahi_clc/mesa_clc in $out/bin too for convenience.
    cp $cross_tools/bin/asahi_clc $cross_tools/bin/mesa_clc $out/bin/ 2>/dev/null || true
    mkdir -p $out/share/mesa-aurora/include
    cp -r ../src/compiler/libcl $out/share/mesa-aurora/include/
  '';
  meta = (old.meta or { }) // {
    description = "aurora Mesa (T6041 patches) with asahi tools, drm-shim and host test logs";
  };
})
