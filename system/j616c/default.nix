# J616c (MacBook Pro 16" M4 Max / T6041) hardware and boot chain.
#
# Boot chain:
#   iBoot -> enrolled Stage 1 Aura -> ESP m1n1/boot.bin
#   (Aura Stage 2 + chosen.bootargs + t6041-j616c.dtb + Linux Image.gz + aura_initramfs)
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
    message = "The J616c installer boot path supports only / in the initrd fstab.";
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
  # plus socket-activated boltd for Thunderbolt 5 / USB4 PCIe tunnel authorization.
  services.power-profiles-daemon.package = auroraPkgs.power-profiles-daemon;
  services.upower.package = auroraPkgs.upower;
  services.hardware.bolt.enable = true;

  # Defer Apple MTP keyboard/trackpad probe out of stage-1 initrd so it binds in
  # stage-2 once /var/lib/os/firmware (apple/tpmtfw-j616c.bin), hid-magicmouse,
  # and hid-apple-mtp-haptic are mounted (prevents built-in hid_generic from
  # claiming Apple MTP multi-touch / actuator in initrd without firmware).
  boot.initrd.systemd.contents."/etc/modprobe.d/90-defer-stage2-fw.conf".text = ''
    blacklist dockchannel_hid
    blacklist dockchannel-hid
  '';

  # Ensure SART DMA filter loads alongside apple-mailbox + nvme_apple in stage-1 initrd,
  # and /dev/uhid is ready for Bluetooth LE HID in stage 2.
  boot.initrd.kernelModules = [ "apple-sart" ];
  boot.kernelModules = [ "uhid" ];
  boot.kernelParams = [ "firmware_class.path=/var/lib/os/firmware" ];

  # Keep flake input sources in the system closure so post-install
  # `nixos-rebuild switch --offline --flake "path:$HOME/os/system#j616c"` works with zero network.
  system.extraDependencies = [
    inputs.nixpkgs.outPath
    inputs.home-manager.outPath
    inputs.llm-agents.outPath
    inputs.hex.outPath
    inputs.nixos-aurora.outPath
  ];

  # ── Stage-1 systemd initrd + direct Aura Stage 2 boot.bin (no GRUB/EFE vars) ──
  boot.initrd.enable = true;
  boot.loader.grub.enable = false;
  boot.loader.systemd-boot.enable = false;
  boot.loader.efi.canTouchEfiVariables = false;
  boot.loader.initScript.enable = true;

  # Reproducible Stage 2 ESP payload (`nix build "path:$HOME/os/system#boot-bin"`).
  system.build.bootBin =
    let
      aura = auroraPkgs.aura;
      kernel = config.boot.kernelPackages.kernel;
      initrd = "${config.system.build.initialRamdisk}/${config.system.boot.loader.initrdFile}";
    in
    pkgs.runCommand "j616c-boot.bin" { nativeBuildInputs = [ pkgs.gzip pkgs.python3 ]; } ''
      gzip -nc ${kernel}/Image > Image.gz
      python3 ${../build-boot-bin.py} \
        ${lib.optionalString installerBoot "--installer"} \
        --aura ${aura}/lib/m1n1/m1n1.bin \
        --dtb ${kernel}/dtbs/apple/t6041-j616c.dtb \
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

  # Refuse drivers that touch SMC reset, USB-PD I2C, efuses, or Touch ID SPI,
  # plus duplicate `drm_aurora` (`aurora-agx` UAPI) so `aurora.ko` (`drm_asahi`
  # UAPI, `gpu_mem_limit_pct`, `llama-cpp-agx`, Mesa Honeykrisp) exclusively
  # binds `28a600000.gpu` (`apple,agx-t6041`) via `g15_plus_support=1` (since
  # `g15_plus_support=-1` yields M3+/M4 when `CONFIG_DRM_AURORA=m` is compiled in).
  # `blacklistedKernelModules` prevents udev/aurora-gpu-ready modalias autoloading
  # silently; `install <mod> :` blocks accidental modprobe while allowing
  # `modprobe --ignore-install spi_apple` in sep.nix.
  # `softdep apple_isp pre: ane_t6021` ensures 484000000.ane (`apple,t6041-ane`,
  # driven by `ane_t6021.ko` on M2–M5; `ane.ko` is M1-only) is ready before
  # `apple_isp` probes 580000000.isp so ANE MLVNR denoising attaches on first open.
  boot.blacklistedKernelModules = [
    "macsmc_reboot" "spi_apple" "tps6598x" "nvmem_apple_efuses" "softdog" "drm_aurora"
  ] ++ lib.optionals (!(host.audioAop or false)) [ "snd_soc_macaudio" ];
  boot.extraModprobeConfig =
    "options aurora g15_plus_support=1 mem_limit_pct=85\n"
    + "softdep apple_isp pre: ane_t6021\n"
    + lib.concatMapStrings (m: "install ${m} :\n") ([
      "macsmc-reboot" "macsmc_reboot" "spi-apple" "spi_apple"
      "tps6598x" "nvmem-apple-efuses" "nvmem_apple_efuses" "softdog"
      "drm-aurora" "drm_aurora"
    ] ++ lib.optionals (!(host.audioAop or false)) [ "snd-soc-macaudio" "snd_soc_macaudio" ]);

  services.timesyncd.enable = true;

  services.fwupd.enable = lib.mkForce false;

  system.stateVersion = "26.11";
}
