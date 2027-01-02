# MacBook daily hardware integration: SMC thermal fan curve (Pro/Max), 80% battery
# charge limit, Apple ISP 60 Hz setup, zero-copy Vulkan factory lens dewarp (M4 IMX958),
# 16K mTHP tuning, relative AGX GPU memory limit (85%), and DMA-heap/CEC/accel udev rules.
{ config, lib, pkgs, ... }:
{
  services.ispDewarp.enable = true;

  # Apple Silicon 16 KiB page kernel mTHP tuning + PCIe ASPM L1.1/L1.2 substates:
  # keep 32 MiB PMD THP in madvise mode to avoid sparse-heap bloat, enable 2 MiB
  # contpte mTHP, use the 16K COLLAPSE_MAX_PTES_LIMIT (2047) for khugepaged, and
  # enable per-link PCIe ASPM L1 substates (respecting kernel errata exclusions).
  systemd.tmpfiles.rules = [
    "w- /sys/kernel/mm/transparent_hugepage/hugepages-32768kB/enabled - - - - madvise"
    "w- /sys/kernel/mm/transparent_hugepage/hugepages-2048kB/enabled - - - - always"
    "w- /sys/kernel/mm/transparent_hugepage/khugepaged/max_ptes_none - - - - 2047"
    "w- /sys/module/pcie_aspm/parameters/policy - - - - powersupersave"
    # Seed initial state.ini on fresh installs so power-profiles-daemon starts
    # directly in High Power (`performance`) on `platform_profile` without dipping to balanced.
    "d /var/lib/power-profiles-daemon 0755 root root -"
    "f /var/lib/power-profiles-daemon/state.ini 0644 root root - [State]\\nCpuDriver=placeholder\\nPlatformDriver=platform_profile\\nProfile=performance\\n"
  ];

  services.udev.extraRules = ''
    SUBSYSTEM=="dma_heap", KERNEL=="system", GROUP="video", MODE="0660"
    SUBSYSTEM=="cec", GROUP="video", MODE="0660"
    SUBSYSTEM=="accel", KERNEL=="accel*", GROUP="render", MODE="0660", TAG+="uaccess"
    ACTION=="add|change", SUBSYSTEM=="video4linux", ATTR{name}=="apple-isp", RUN+="${pkgs.python3}/bin/python3 -I -B /etc/macbook/isp-60hz.py $devnode"
    ACTION=="add", SUBSYSTEM=="power_supply", KERNEL=="macsmc-battery", ATTR{charge_control_end_threshold}="80"
  '';

  environment.etc."macbook/isp-60hz.py" = {
    source = ./isp-60hz.py;
    mode = "0755";
  };
  environment.etc."macbook/fancurve.py" = {
    source = ./fancurve.py;
    mode = "0755";
  };

  # Unified-memory AGX tuning: cap GPU carveout at 85% of system RAM so 15% stays
  # reserved for kernel, desktop, and CPU processes under peak local LLM loads.
  # Matches *.gpu across Apple Silicon SoCs.
  systemd.services.os-gpu-tuning = {
    description = "Apple Silicon AGX GPU memory limit (85%) and High Power profile";
    wantedBy = [ "multi-user.target" ];
    wants = [ "aurora-gpu-ready.service" ];
    after = [ "systemd-udevd.service" "systemd-udev-trigger.service" "aurora-gpu-ready.service" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = pkgs.writeShellScript "os-gpu-tuning" ''
        set -euo pipefail
        for f in /sys/devices/platform/*.gpu/gpu_mem_limit_pct; do
          if [ -w "$f" ]; then
            echo 85 > "$f"
          fi
        done
        for p in /sys/class/platform-profile/platform-profile-*/profile; do
          if [ -w "$p" ]; then
            echo performance > "$p"
          fi
        done
      '';
    };
  };

  # Default power-profiles-daemon (Type=dbus, After=multi-user.target, PrivateUsers=yes)
  # to performance once it acquires org.freedesktop.UPower.PowerProfiles.
  # `+` runs powerprofilesctl with real host root outside PrivateUsers=yes so polkit
  # authorizes `org.freedesktop.UPower.PowerProfiles.switch-profile` without a target cycle.
  systemd.services.power-profiles-daemon.serviceConfig.ExecStartPost = [
    "-+${lib.getExe' config.services.power-profiles-daemon.package "powerprofilesctl"} set performance"
  ];

  systemd.services.os-battery-limit = {
    description = "MacBook battery longevity charge limit (80% end)";
    wantedBy = [ "multi-user.target" ];
    after = [ "systemd-udevd.service" "systemd-udev-trigger.service" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = pkgs.writeShellScript "os-battery-limit" ''
        set -euo pipefail
        if [ -w /sys/class/power_supply/macsmc-battery/charge_control_end_threshold ]; then
          echo 80 > /sys/class/power_supply/macsmc-battery/charge_control_end_threshold
        fi
      '';
    };
  };

  # Active only when macsmc-hwmon exposes fan*_target (inert on fanless MacBook Airs).
  systemd.services.os-fancurve = {
    description = "MacBook SMC thermal fan curve";
    wantedBy = [ "multi-user.target" ];
    wants = [ "aurora-gpu-ready.service" ];
    after = [ "systemd-udevd.service" "systemd-udev-trigger.service" "aurora-gpu-ready.service" ];
    restartTriggers = [ ./fancurve.py ];
    unitConfig.ConditionPathExistsGlob = "/sys/bus/platform/devices/macsmc-hwmon/hwmon/hwmon*/fan*_target";
    serviceConfig = {
      Type = "simple";
      RuntimeDirectory = "os-fancurve";
      ExecStart = "${pkgs.python3}/bin/python3 -I -B /etc/macbook/fancurve.py /run/os-fancurve/state.json";
      # Clean SIGTERM already hands manual fans back in fancurve.py's finally block;
      # run --handback only as a crash recovery fallback.
      ExecStopPost = "-${pkgs.runtimeShell} -c '[ \"$$SERVICE_RESULT\" = success ] || exec ${pkgs.python3}/bin/python3 -I -B /etc/macbook/fancurve.py --handback'";
      Restart = "on-failure";
      RestartSec = "5s";
      TimeoutStopSec = "15s";
    };
  };
}
