# J616c hardware and boot chain. Replaces the Host's detected-hardware.nix,
# target.nix and gpu.nix/nixos-hardware (x86_64: AMD microcode, amdgpu, GRUB/EFI).
#
# Boot chain (unchanged up to the switch_root; DESIGN.md §2):
#   iBoot -> stage-1 m1n1 (stub "Alpine-M4-Development") -> ESP m1n1/boot.bin
#   (m1n1 + this kernel's Image.gz + t6041-j616c.dtb + the loop initramfs)
#   -> loop init: WD1 takeover, partitions read-only except the ESP and p4,
#   marker check -> switch_root /data /nix/var/nix/profiles/system/init
#   -> NixOS stage 2 (activation) -> systemd.
# So: no NixOS initrd, no bootloader. /sbin/init is kept pointing at the current
# generation (boot.loader.initScript) for the loop's existing handoff.
{ config, lib, pkgs, host, m4max, inputs, ... }:
let
  hasIds = builtins.pathExists ./ids.nix;
  ids = if hasIds then import ./ids.nix else null;
  false' = "${pkgs.coreutils}/bin/false";
  avdFw = pkgs.buildPackages.callPackage ../media/avd-fw.nix { };
in
{
  imports = [
    ./loop.nix
    ./safety.nix
    ./access.nix
    ./firstboot.nix
    ./oobe.nix
    ./camera-overlay.nix
  ];

  nixpkgs.hostPlatform = "aarch64-linux";

  # ── Kernel: GravityLinux 3b85d81f656a (profile "system") or aurora-silicon
  #    9cbdd0734d9e (profile "aurora") + the recipe's patches/configs + nixos.config ─
  boot.kernelPackages = pkgs.linuxPackagesFor m4max.kernel;
  # BlueZ needs /dev/uhid before connecting Bluetooth LE mice and keyboards.
  boot.kernelModules = [ "uhid" ];
  # The m1n1 bundle carries the bootargs; firmware_class.path lets the kernel load
  # Mac-extracted vendor firmware at runtime from /var/lib/os/firmware (no Apple blobs in git).
  boot.kernelParams = [ "firmware_class.path=/var/lib/os/firmware" ];
  # The merged kernel config is read at evaluation time (import from derivation); keep
  # it in the closure so the Mac can re-evaluate without an x86_64 builder.
  # (Only the Nix-built kernel reads its config through a derivation; the loop-built
  # one reads the staged file, which is part of /etc/nixos anyway.)
  # Keep flake input sources in the system closure so `os-oobe` can run
  # `nixos-rebuild switch --offline --flake /etc/nixos#j616c` with zero network.
  system.extraDependencies =
    [ inputs.nixpkgs.outPath inputs.home-manager.outPath inputs.llm-agents.outPath inputs.hex.outPath inputs.nixos-aurora.outPath ]
    ++ lib.optional (m4max.kernel.passthru.configIsDerivation or false) m4max.kernel.configfile;

  # ── No initrd, no bootloader ─────────────────────────────────────────────
  boot.initrd.enable = false;
  boot.loader.grub.enable = false;
  boot.loader.systemd-boot.enable = false;
  boot.loader.efi.canTouchEfiVariables = false;
  # switch-to-configuration boot/switch writes /sbin/init -> the new generation.
  boot.loader.initScript.enable = true;

  # ── Storage: LABEL=os on fresh installs; falls back to ids.nix or host.rootDevice ──
  fileSystems."/" = {
    device = host.rootDevice or (if hasIds then "/dev/disk/by-partuuid/${ids.rootPartuuid}" else "/dev/disk/by-label/os");
    fsType = "ext4";
    options = [ "noatime" ]; # as the Host's target.nix
  };
  # No swap partition (every other partition is off limits); zram: host-target.nix.

  # ── Firmware: runtime /var/lib/os/firmware + wireless-regdb (zero Apple blobs in store/git) ──
  hardware.firmware = [ pkgs.wireless-regdb ];
  # The loop kernel has no FW_LOADER_COMPRESS (gravity and aurora alike): NixOS's
  # default zstd-compressed firmware tree (*.zst) would be invisible to brcmfmac and
  # hci_bcm4377. (The GPU and DCP firmware come from iBoot, not /lib/firmware.)
  hardware.firmwareCompression = "none";
  # linux-firmware has nothing for this machine (the Host's
  # enableRedistributableFirmware is an x86 laptop setting).
  hardware.enableRedistributableFirmware = false;
  # Never clobber firmware_class.path=/var/lib/os/firmware in modprobe.d or stage-2 activate.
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
    if [ -e "${avdFw}/lib/firmware/apple/avd-fw-v5-t1.bin" ] && [ ! -e "/var/lib/os/firmware/apple/avd-fw-v5-t1.bin" ]; then
      ln -sf "${avdFw}/lib/firmware/apple/avd-fw-v5-t1.bin" "/var/lib/os/firmware/apple/avd-fw-v5-t1.bin"
    fi
    if [ -e /sys/module/firmware_class/parameters/path ]; then
      echo -n "/var/lib/os/firmware" > /sys/module/firmware_class/parameters/path
    fi
  '';

  # cfg80211 is built-in, so its faux regulatory driver probes at initcall time --
  # before the kernel mounts the ext4 root -- and the regulatory.db firmware load
  # always ENOENTs at boot, leaving the regdomain at "00" (world). The db is linked
  # into /var/lib/os/firmware by the udevd activation script above; reload it once
  # userspace is up. NL80211_CMD_RELOAD_REGDB re-reads it from firmware_class.path
  # and re-processes the pending reg hints; brcmfmac then applies the AP's country
  # IE on association as usual.
  systemd.services.regdb-reload = {
    description = "Reload the kernel regulatory database after the rootfs is mounted";
    wantedBy = [ "sysinit.target" ];
    before = [ "iwd.service" ];
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${pkgs.iw}/bin/iw reg reload";
    };
  };

  # ── Kernel behaviour the loop relies on (rootfs/overlay/etc/sysctl.d) ──────
  boot.kernel.sysctl = {
    "kernel.panic" = 0; # a panic hangs and WD1 resets the Mac (never PSCI)
    "kernel.sysrq" = 1;
  };

  # Drivers that would touch Mac hardware the loop keeps away from
  # (rootfs/overlay/etc/modprobe.d/m4max.conf, CONTRACT: no extra reset paths).
  # apple_wdt is built in, so its line is documentation only (so is nvmem-apple-spmi
  # on aurora). Aurora adds modules gravity never built (its asahi.config is mostly
  # =m): of those, the SMC power button/lid (macsmc-input: logind would act on a
  # lid close, and there is no suspend) stays refused. With AOP off, also
  # refuse modular macaudio. For built-in drivers the audio module excludes
  # the speaker card in WirePlumber. The SMC battery/charger (macsmc-power)
  # is enabled (reviewed 2026-12-01): it only reads SMC keys at probe (B0AV/CHCE/
  # CHCC/CH0R/BSFC, features CHTE/CH0C/CH0I/CH0J/CHLS/CHWA, BCF0 size) and
  # registers macsmc-battery (capacity, voltage, current, health, charge
  # thresholds) and macsmc-ac (online, limits) — no SMC writes at probe. It
  # writes SMC charge keys (CHLS/CHWA/CH0C/CHTE/CH0I/CH0J) only when userspace
  # writes them. Its designed emergency paths are kept: battery voltage below
  # the design minimum (B0AV < BITV) triggers a forced shutdown after 1500 ms,
  # and the BCF0 empty flag triggers an orderly poweroff — an exhausted battery
  # ends in the same WD1/apple_wdt path back to macOS as a normal poweroff.
  boot.extraModprobeConfig = lib.concatMapStrings (m: "install ${m} ${false'}\n") ([
    "apple_wdt" "macsmc-reboot" "macsmc_reboot" "rtc-macsmc" "rtc_macsmc" "spi-apple" "spi_apple"
    "spmi-apple-controller" "spmi_apple_controller" "tps6598x" "nvmem-apple-efuses"
    "nvmem_apple_efuses" "nvmem-apple-spmi" "nvmem_apple_spmi" "softdog"
  ] ++ lib.optionals (!(host.audioAop or false)) [ "snd-soc-macaudio" "snd_soc_macaudio" ]);

  # No RTC driver (rtc-macsmc is refused above): systemd starts from its build-time
  # epoch / the last saved clock, timesyncd corrects it once Wi-Fi is up.
  services.timesyncd.enable = true;

  # The HV's virtual UART (ttySAC0), as Alpine's inittab; harmless when absent.
  systemd.services."serial-getty@ttySAC0" = {
    enable = true;
    wantedBy = [ "getty.target" ];
    unitConfig.ConditionPathExists = "/dev/ttySAC0";
  };

  # fwupd (LVFS/UEFI capsules) does not apply to a Mac and must not touch the ESP.
  services.fwupd.enable = lib.mkForce false;

  system.stateVersion = "26.11"; # first NixOS on this disk: the nixpkgs release it starts on
}
