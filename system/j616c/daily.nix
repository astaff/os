# J616c daily hardware integration: SMC thermal fan curve, 80% battery charge limit,
# Apple ISP 60 Hz setup, zero-copy Vulkan factory lens dewarp, 16K mTHP tuning,
# and DMA-heap/CEC/accel udev rules.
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

  # Unified-memory AGX3 tuning: cap GPU carveout at 85% (~54.4 GiB on 64 GiB M4 Max)
  # so 15% (~9.6 GiB) stays reserved for kernel, desktop, and CPU processes under
  # peak local LLM loads. Matches *.gpu across DT revisions (28a600000.gpu on T6041).
  systemd.services.m4max-gpu-tuning = {
    description = "M4 Max AGX3 GPU memory limit (85%), High Power profile, and P-core IRQ affinity";
    wantedBy = [ "multi-user.target" ];
    wants = [ "aurora-gpu-ready.service" ];
    after = [ "systemd-udevd.service" "systemd-udev-trigger.service" "aurora-gpu-ready.service" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = pkgs.writeShellScript "m4max-gpu-tuning" ''
        set -euo pipefail
        gpu_addr=""
        for d in /sys/devices/platform/*.gpu; do
          [ -d "$d" ] || continue
          base="''${d##*/}"
          gpu_addr="''${base%.gpu}"
          if [ -w "$d/gpu_mem_limit_pct" ]; then
            echo 85 > "$d/gpu_mem_limit_pct"
          fi
        done
        for p in /sys/class/platform-profile/platform-profile-*/profile; do
          if [ -w "$p" ]; then
            echo performance > "$p"
          fi
        done
        if [ -n "$gpu_addr" ]; then
          gpu_irq="$(${pkgs.gawk}/bin/awk -v m="''${gpu_addr}.mailbox-recv" '$0 ~ m {sub(/:/, "", $1); print $1; exit}' /proc/interrupts || true)"
          if [ -n "$gpu_irq" ] && [ -w "/proc/irq/$gpu_irq/smp_affinity_list" ]; then
            echo 0,5-9 > "/proc/irq/$gpu_irq/smp_affinity_list"
          fi
        fi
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

  systemd.services.m4max-battery-limit = {
    description = "M4 Max battery longevity charge limit (80% end)";
    wantedBy = [ "multi-user.target" ];
    after = [ "systemd-udevd.service" "systemd-udev-trigger.service" ];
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
    after = [ "systemd-udevd.service" "systemd-udev-trigger.service" ];
    restartTriggers = [ ./fancurve.py ];
    serviceConfig = {
      Type = "simple";
      RuntimeDirectory = "m4max-fancurve";
      ExecStart = "${pkgs.python3}/bin/python3 -I -B /etc/m4max/fancurve.py /run/m4max-fancurve/state.json";
      # Clean SIGTERM already hands manual fans back in fancurve.py's finally block;
      # run --handback only as a crash recovery fallback.
      ExecStopPost = "-${pkgs.runtimeShell} -c '[ \"$$SERVICE_RESULT\" = success ] || exec ${pkgs.python3}/bin/python3 -I -B /etc/m4max/fancurve.py --handback'";
      Restart = "on-failure";
      RestartSec = "5s";
      TimeoutStopSec = "15s";
    };
  };
}
