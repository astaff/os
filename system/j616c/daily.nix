# J616c daily hardware integration: SMC thermal fan curve, Apple ISP 60 Hz setup,
# zero-copy Vulkan factory-calibrated PipeWire camera dewarp, DMA-heap/CEC/accel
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
  # Boot command line + runtime vendor firmware path (/var/lib/os/firmware) +
  # 85% AGX GPU memory ceiling (~52.9 GiB on 64 GiB M4 Max for 128K Q8_0 + GUI headroom).
  boot.kernelParams = lib.mkForce ((lib.importJSON ./kernel-bootargs.json) ++ [
    "firmware_class.path=/var/lib/os/firmware"
    "aurora.mem_limit_pct=85"
    "aurora.client_mem_limit_pct=85"
  ]);

  # Match macOS 27.2.1 (26B131) 0xc11f MLVNR thresholds (14x enter / 11x exit):
  # daylight uses ISP Band0 TNR + MBNR + RNF + 2x2-SSAA without stacking dark-room
  # ANE MLVNR (which locks smooth moving skin in daylight); ANE MLVNR auto-engages
  # in low light at >= 14x gain. Also baked into kernel patch 0006.
  boot.extraModprobeConfig = ''
    options apple_isp mlvnr_enter_gain=3584 mlvnr_exit_gain=2816
  '';

  # H16 ANE (ane_t6021) auto-loads at boot on macOS 27.2 (26B123), exposes
  # /dev/accel/accel0 (ABI 3), and parks itself via runtime PM when idle.
  # All live camera denoising (Band0 TNR + MBNR + RNF + ISP<->ANE MLVNR) runs
  # inside kernel apple-isp + ANE hardware; services.cameraOverlay handles
  # zero-copy Apple ISP lens dewarp and generalized external USB UVC overlays.

  environment.systemPackages = [ diagnostics ];

  services.cameraOverlay.enable = true;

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
