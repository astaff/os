# J616c daily hardware integration: SMC thermal fan curve, 80% battery charge limit,
# Apple ISP 60 Hz setup, zero-copy Vulkan factory lens dewarp, DMA-heap/CEC/accel
# udev rules, and ANE diagnostics.
{ lib, pkgs, ... }:
let
  diagnostics = pkgs.runCommand "j616c-ane-diagnostics" { } ''
    install -Dm755 ${./daily-tools/ane-job} $out/bin/ane-job
    mkdir -p $out/share/j616c-ane/conv3x3
    cp ${./daily-tools/conv3x3}/* $out/share/j616c-ane/conv3x3/
  '';
in
{
  # Kernel bootargs are baked into m1n1/boot.bin from ./kernel-bootargs.json by
  # build-boot-bin.py; m4max-gpu-tuning below applies GPU memory limit & profile at boot.
  # H16 ANE (ane_t6021) auto-loads at boot, exposes /dev/accel/accel0, and parks via
  # runtime PM when idle. All live camera denoising (Band0 TNR + MBNR + RNF + ISP<->ANE
  # MLVNR) runs inside upstream apple-isp + ANE hardware; services.ispDewarp handles
  # zero-copy Vulkan factory lens dewarp for the built-in camera.

  environment.systemPackages = [ diagnostics ];

  services.ispDewarp.enable = true;

  services.udev.extraRules = ''
    SUBSYSTEM=="dma_heap", KERNEL=="system", GROUP="video", MODE="0660"
    SUBSYSTEM=="cec", GROUP="video", MODE="0660"
    SUBSYSTEM=="accel", KERNEL=="accel*", GROUP="render", MODE="0660", TAG+="uaccess"
    ACTION=="add|change", SUBSYSTEM=="video4linux", ATTR{name}=="apple-isp", RUN+="${pkgs.python3}/bin/python3 -I -B /etc/m4max/isp-60hz.py $devnode"
    ACTION=="add", SUBSYSTEM=="power_supply", KERNEL=="macsmc-battery", ATTR{charge_control_end_threshold}="80"
  '';

  environment.etc."m4max/isp-60hz.py" = {
    source = ./isp-60hz.py;
    mode = "0755";
  };
  environment.etc."m4max/fancurve.py" = {
    source = ./fancurve.py;
    mode = "0755";
  };

  systemd.services.m4max-gpu-tuning = {
    description = "M4 Max AGX3 GPU memory limit (85%), High Power profile, and P-core IRQ affinity";
    wantedBy = [ "multi-user.target" ];
    after = [ "systemd-udevd.service" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = pkgs.writeShellScript "m4max-gpu-tuning" ''
        set -euo pipefail
        if [ -w /sys/devices/platform/28a600000.gpu/gpu_mem_limit_pct ]; then
          echo 85 > /sys/devices/platform/28a600000.gpu/gpu_mem_limit_pct
        fi
        if [ -w /sys/class/platform-profile/platform-profile-0/profile ]; then
          echo performance > /sys/class/platform-profile/platform-profile-0/profile
        fi
        gpu_irq="$(${pkgs.gawk}/bin/awk '/28a600000\.mailbox-recv/{sub(/:/, "", $1); print $1; exit}' /proc/interrupts || true)"
        if [ -n "$gpu_irq" ] && [ -w "/proc/irq/$gpu_irq/smp_affinity_list" ]; then
          echo 0,5-9 > "/proc/irq/$gpu_irq/smp_affinity_list"
        fi
      '';
    };
  };

  systemd.services.m4max-battery-limit = {
    description = "M4 Max battery longevity charge limit (75% start / 80% end)";
    wantedBy = [ "multi-user.target" ];
    after = [ "systemd-udevd.service" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = pkgs.writeShellScript "m4max-battery-limit" ''
        set -euo pipefail
        if [ -w /sys/class/power_supply/macsmc-battery/charge_control_end_threshold ]; then
          echo 80 > /sys/class/power_supply/macsmc-battery/charge_control_end_threshold
        fi
      '';
    };
  };

  systemd.services.m4max-fancurve = {
    description = "M4 Max SMC thermal fan curve (silent <55 C, smooth 1350..5777 rpm 60..95 C)";
    wantedBy = [ "multi-user.target" ];
    after = [ "systemd-udevd.service" ];
    restartTriggers = [ ./fancurve.py ];
    serviceConfig = {
      Type = "simple";
      RuntimeDirectory = "m4max-fancurve";
      ExecStart = "${pkgs.python3}/bin/python3 -I -B /etc/m4max/fancurve.py /run/m4max-fancurve/state.json";
      ExecStopPost = "-${pkgs.python3}/bin/python3 -I -B /etc/m4max/fancurve.py --handback";
      Restart = "on-failure";
      RestartSec = "5s";
      TimeoutStopSec = "15s";
    };
  };
}
