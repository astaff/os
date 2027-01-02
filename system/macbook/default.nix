# Apple Silicon MacBook (M1-M4) hardware and boot chain.
#
# Boot chain:
#   iBoot -> enrolled Stage 1 Aura -> ESP m1n1/boot.bin
#   (Aura Stage 2 + chosen.bootargs + 1..N MacBook DTBs + Linux Image.gz + aura_initramfs)
#   -> NixOS systemd stage-1 initrd (apple-mailbox, apple-sart, nvme_apple, WD1 watchdog)
#   -> switch-root /sysroot (/nix/var/nix/profiles/system/init) -> systemd stage 2.
{ config, lib, pkgs, host, inputs, installerBoot, utils, ... }:
let
  auroraPkgs = inputs.nixos-aurora.packages.aarch64-linux;
  watchdogManager = {
    WatchdogDevice = "/dev/watchdog0";
    RuntimeWatchdogSec = "30s";
    RebootWatchdogSec = "60s";
    KExecWatchdogSec = "60s";
    DefaultTimeoutStopSec = "15s";
    DefaultTimeoutAbortSec = "10s";
  };

  macbookDtbStems = [
    # M1 / M1 Pro / M1 Max
    "t8103-j293" "t8103-j313"
    "t6000-j314s" "t6000-j316s" "t6001-j314c" "t6001-j316c"
    # M2 / M2 Pro / M2 Max (+ -fw27 variants)
    "t8112-j413" "t8112-j413-fw27" "t8112-j415" "t8112-j415-fw27" "t8112-j493" "t8112-j493-fw27"
    "t6020-j414s" "t6020-j416s" "t6021-j414c" "t6021-j416c"
    # M3 / M3 Pro / M3 Max (+ -25g83 variants)
    "t8122-j504" "t8122-j613" "t8122-j613-25g83" "t8122-j615" "t8122-j615-25g83"
    "t6030-j514s" "t6030-j516s" "t6031-j514c" "t6031-j516c" "t6034-j514m" "t6034-j516m"
    # M4 / M4 Pro / M4 Max
    "t8132-j604" "t8132-j713" "t8132-j715"
    "t6040-j614s" "t6040-j616s" "t6041-j614c" "t6041-j616c"
  ];
in
{
  imports = [
    inputs.nixos-aurora.nixosModules.hardware
    ./safety.nix
    ./access.nix
    ./firstboot.nix
    ./oobe.nix
    ./isp-dewarp.nix
  ];

  nixpkgs.hostPlatform = "aarch64-linux";

  # The installer stamps the single root device into the Aura command line.
  # rd.fstab=no would also skip any additional initrd filesystems.
  assertions = lib.optional installerBoot {
    assertion = lib.all (fs: !utils.fsNeededForBoot fs || fs.mountPoint == "/")
      (builtins.attrValues config.fileSystems);
    message = "The MacBook installer boot path supports only / in the initrd fstab.";
  };

  # Pull binary-cached kernel, Mesa/RustiCL/Lavapipe, AVD VA-API bridge, and
  # substituter configuration from nixos-aurora without global nixpkgs overlays.
  aurora.hardware = {
    substituter.enable = true;
    kernel.enable = true;
    graphics.enable = (host.graphics or "aurora") == "aurora";
    audio.enable = false;    # system/audio/ configures os-audio + speakerguardd-v2 + patched speaker-upgrade
    firmware.enable = false; # /var/lib/os/firmware + avd-fw + wireless-regdb managed below
    platform.enable = false; # omit aurora-stub-finish / loginShellInit / NetworkManager drop-ins
  };

  # Touch Bar (tiny-dfr) for M1/M2 13" MacBook Pros (j293, j493); udev-triggered, inert elsewhere.
  hardware.apple.touchBar.enable = true;

  # Native systemd hardware watchdog handover across initrd and stage 2 (apple_wdt),
  # plus bounded stop timeouts so shutdown never outlives the 60s RebootWatchdogSec.
  boot.initrd.systemd.settings.Manager = watchdogManager;
  systemd.settings.Manager = watchdogManager;
  systemd.user.settings.Manager = {
    DefaultTimeoutStopSec = "10s";
    DefaultTimeoutAbortSec = "5s";
  };
  environment.etc."systemd/system.conf.d/90-mount-ratelimit.conf".text = ''
    [Manager]
    ManagerEnvironment=SYSTEMD_DEFAULT_MOUNT_RATE_LIMIT_BURST=50
  '';
  # Eagerly mount binfmt_misc so systemd-binfmt never stalls sysinit.target on automount ratelimit.
  systemd.services.systemd-binfmt.wants = [ "proc-sys-fs-binfmt_misc.mount" ];

  # Use Aurora's binary-cached daemons for Apple Silicon platform-profile class support
  # (apple-clpc in power-profiles-daemon) and macsmc-battery charge/time-to-empty fixes (upower),
  # plus socket-activated boltd for Thunderbolt / USB4 PCIe tunnel authorization.
  services.power-profiles-daemon.package = auroraPkgs.power-profiles-daemon;
  services.upower.package = auroraPkgs.upower;
  services.hardware.bolt.enable = true;

  # Defer Apple DockChannel MTP keyboard/trackpad probe (M2-M4) and Touch Bar Z2
  # digitizer probe (j293, j493) out of stage-1 initrd so they bind in stage-2 once
  # /var/lib/os/firmware (apple/tpmtfw-*.bin, apple/dfrmtfw-*.bin) is mounted.
  # M1 SPI HID keyboard/trackpad (spi_hid_apple) stays unaffected.
  boot.initrd.systemd.contents."/etc/modprobe.d/90-defer-stage2-fw.conf".text = ''
    blacklist dockchannel_hid
    blacklist dockchannel-hid
    blacklist apple_z2
    blacklist apple-z2
  '';

  # Ensure SART DMA filter loads alongside apple-mailbox + nvme_apple in stage-1 initrd,
  # and /dev/uhid is ready for Bluetooth LE HID in stage 2.
  boot.initrd.kernelModules = [ "apple-sart" ];
  boot.kernelModules = [ "uhid" ];
  boot.kernelParams = [ "firmware_class.path=/var/lib/os/firmware" ];

  # Keep flake input sources in the system closure so post-install
  # `nixos-rebuild switch --offline --flake "path:$HOME/os/system#macbook"` works with zero network.
  system.extraDependencies = [
    inputs.nixpkgs.outPath
    inputs.home-manager.outPath
    inputs.llm-agents.outPath
    inputs.hex.outPath
    inputs.nixos-aurora.outPath
  ];

  # ── Stage-1 systemd initrd + direct Aura Stage 2 boot.bin (no GRUB/EFI vars) ──
  boot.initrd.enable = true;
  boot.loader.grub.enable = false;
  boot.loader.systemd-boot.enable = false;
  boot.loader.efi.canTouchEfiVariables = false;
  boot.loader.initScript.enable = true;

  # Reproducible Stage 2 ESP payload (`nix build "path:$HOME/os/system#oem-boot-bin"` or `#boot-bin`).
  # When installerBoot is true or host.dtb == null, bundles all 29 M1-M4 MacBook DTBs (+ variants).
  # When host.dtb is set (e.g. "t6041-j616c"), bundles that single DTB.
  system.build.bootBin =
    let
      aura = auroraPkgs.aura;
      kernel = config.boot.kernelPackages.kernel;
      initrd = "${config.system.build.initialRamdisk}/${config.system.boot.loader.initrdFile}";
      dtbName = if installerBoot then null else (host.dtb or null);
      dtbStem = if dtbName != null then lib.removeSuffix ".dtb" dtbName else null;
      drvName = if dtbStem != null then "${dtbStem}-boot.bin" else "macbook-boot.bin";
      dtbArgs =
        if dtbStem != null then
          "--dtb ${kernel}/dtbs/apple/${dtbStem}.dtb"
        else
          "--dtb-dir ${kernel}/dtbs/apple ${lib.concatMapStringsSep " " (s: "--board ${s}") macbookDtbStems}";
    in
    pkgs.runCommand drvName { nativeBuildInputs = [ pkgs.gzip pkgs.python3 pkgs.dtc ]; } ''
      gzip -nc ${kernel}/Image > Image.gz
      python3 ${../build-boot-bin.py} \
        ${lib.optionalString installerBoot "--installer"} \
        --aura ${aura}/lib/m1n1/m1n1.bin \
        ${dtbArgs} \
        --image-gz Image.gz \
        --initrd ${initrd} \
        --bootargs-json ${./kernel-bootargs.json} \
        --out $out
    '';

  # ── Storage: LABEL=os on fresh installs (overridable via host.rootDevice) ──
  fileSystems."/" = {
    device = host.rootDevice or "/dev/disk/by-label/os";
    fsType = "ext4";
    options = [ "noatime" ];
  };

  # ── Firmware: runtime /var/lib/os/firmware + aurora-avd-fw + wireless-regdb ──
  hardware.firmware = [ auroraPkgs.avd-fw pkgs.wireless-regdb ];
  hardware.firmwareCompression = "none";
  hardware.enableRedistributableFirmware = false;
  systemd.tmpfiles.rules = [
    "L+ /lib/firmware - - - - /run/current-system/firmware"
  ];
  services.udev.extraRules = ''
    # Host-driven Force Touch trackpad clicks on MTP trackpads with an actuator node.
    ACTION=="add|bind", SUBSYSTEM=="hid", DRIVER=="magicmouse", ENV{HID_NAME}=="Apple MTP multi-touch", TEST=="../of_node/actuator", ATTR{[module/hid_magicmouse]parameters/haptic_press}="Y"
    # Let external USB HID keyboards/mice wake the Mac from sleep when docked.
    SUBSYSTEM=="usb", ACTION=="add", ENV{DEVTYPE}=="usb_interface", ATTR{bInterfaceClass}=="03", RUN+="${pkgs.runtimeShell} -c 'test -w \"$$1\" && echo enabled > \"$$1\" || true' -- /sys%p/../power/wakeup"
  '';
  environment.etc."modprobe.d/firmware.conf".text = lib.mkForce "options firmware_class path=/var/lib/os/firmware";
  system.activationScripts.udevd = lib.mkForce ''
    if [ -e /proc/sys/kernel/hotplug ]; then
      echo "" > /proc/sys/kernel/hotplug
    fi
    mkdir -p /var/lib/os/firmware/apple
    for f in ${pkgs.wireless-regdb}/lib/firmware/regulatory.db*; do
      base="''${f##*/}"
      if [ ! -e "/var/lib/os/firmware/$base" ]; then
        ln -sf "$f" "/var/lib/os/firmware/$base"
      fi
    done
    for f in ${auroraPkgs.avd-fw}/lib/firmware/apple/avd-fw-*.bin; do
      [ -e "$f" ] || continue
      base="''${f##*/}"
      ln -sf "$f" "/var/lib/os/firmware/apple/$base"
    done
    if [ -e /sys/module/firmware_class/parameters/path ]; then
      echo -n "/var/lib/os/firmware" > /sys/module/firmware_class/parameters/path
    fi
  '';

  systemd.services.regdb-reload = {
    description = "Reload the kernel regulatory database after the rootfs is mounted";
    wantedBy = [ "multi-user.target" ];
    after = [ "os-firstboot.service" ];
    before = [ "iwd.service" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = "${pkgs.iw}/bin/iw reg reload";
    };
  };

  boot.kernel.sysctl = {
    "kernel.panic" = 0; # a panic hangs and WD1 resets the Mac (never PSCI)
    "kernel.sysrq" = 1;
    # Remove the 100% frequency floor on realtime threads (PipeWire, speakerguardd-v2,
    # threaded IRQs) so schedutil clocks cores proportionally to actual work.
    "kernel.sched_util_clamp_min_rt_default" = 0;
  };

  # NixOS's sysctl.nix unconditionally emits vm.mmap_rnd_compat_bits when
  # CONFIG_ARCH_MMAP_RND_COMPAT_BITS_MAX exists, even though 16K-page Apple
  # Silicon kernels disable CONFIG_COMPAT (causing systemd-sysctl ENOENT).
  environment.etc."sysctl.d/55-nixos-aslr-entropy.conf".source = lib.mkForce (
    pkgs.runCommand "55-nixos-aslr-entropy.conf"
      {
        inherit (config.boot.kernelPackages.kernel) configfile;
      }
      (
        ''
          set +e
          mmap_rnd_bits_max=$(grep "^CONFIG_ARCH_MMAP_RND_BITS_MAX=" "$configfile" | grep --only-matching "[0-9]*$")
          set -e
          if [[ -z "$mmap_rnd_bits_max" ]]; then
            echo "Unable to determine mmap_rnd_bits_max. Check your kernel configfile is valid."
            exit 1
          fi
          echo "vm.mmap_rnd_bits=$mmap_rnd_bits_max" >> "$out"
        ''
        + lib.optionalString (with pkgs.stdenv.hostPlatform; (!is32bit && !isLoongArch64)) ''
          if grep -q "^CONFIG_COMPAT=y$" "$configfile"; then
            set +e
            mmap_rnd_compat_bits_max=$(grep "^CONFIG_ARCH_MMAP_RND_COMPAT_BITS_MAX=" "$configfile" | grep --only-matching "[0-9]*$")
            set -e
            if [[ -z "$mmap_rnd_compat_bits_max" ]]; then
              echo "Unable to determine mmap_rnd_compat_bits_max. Check your kernel configfile is valid."
              exit 1
            fi
            echo "vm.mmap_rnd_compat_bits=$mmap_rnd_compat_bits_max" >> "$out"
          fi
        ''
      )
  );

  # Refuse drivers that touch USB-PD I2C, efuses, or softdog, plus duplicate
  # `drm_aurora` (`aurora-agx` UAPI) so `aurora.ko` (`drm_asahi` UAPI,
  # `gpu_mem_limit_pct`, `llama-cpp-agx`, Mesa Honeykrisp) exclusively binds GPU
  # nodes across M1-M4 via `g15_plus_support=1` (relative `mem_limit_pct=85`).
  # `spi_apple` (M1 SPI HID + Touch Bar + SEP), `macsmc_reboot` (M4 monitor-free reset),
  # and `snd_soc_macaudio` (M1-M4 audio) remain unblacklisted.
  # `softdep apple_isp pre: ane ane_t6021` covers both M1 (`ane.ko`) and M2-M4 (`ane_t6021.ko`).
  boot.blacklistedKernelModules = [
    "tps6598x" "nvmem_apple_efuses" "softdog" "drm_aurora"
  ];
  boot.extraModprobeConfig =
    "options aurora g15_plus_support=1 mem_limit_pct=85\n"
    + "softdep apple_isp pre: ane ane_t6021\n"
    + lib.concatMapStrings (m: "install ${m} :\n") [
      "tps6598x" "nvmem-apple-efuses" "nvmem_apple_efuses" "softdog"
      "drm-aurora" "drm_aurora"
    ];

  services.timesyncd.enable = true;

  services.fwupd.enable = lib.mkForce false;

  system.stateVersion = "26.11";
}
