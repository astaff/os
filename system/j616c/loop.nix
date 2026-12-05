# WD1 coverage and the loop's evidence contract on systemd (DESIGN.md §4). The
# OpenRC services rootfs/overlay/etc/init.d/m4max-{wdt,report} map to:
#
#   handoff mode (decided once per boot, before systemd starts; stage-2 activation)
#   ├─ loop     handoff.env of this boot, MODE=loop, or the initramfs's
#   │           /run/loop-wdt.deadline: m4max-wdt.service runs `loop-wdt --monitor`
#   │           (the run's hard deadline) + m4max-kmsg-beat; systemd never opens
#   │           /dev/watchdog0, so loop-wdt is the only feeder (as under Alpine).
#   ├─ product  MODE=product: systemd's own hardware watchdog on /dev/watchdog0
#   │           (RuntimeWatchdogSec=30s, RebootWatchdogSec=60s: fed through the
#   │           whole shutdown); m4max-wdt.service only keeps the run's hard
#   │           deadline (sleep, then `loop-wdt --reset`).
#   ├─ driver   no handoff (the daily-driver boot): as product, without a deadline.
#   └─ interactive  no handoff and no /dev/watchdog0: `loop-wdt --interactive`.
#
# WD1 is never disabled from here. The kernel is built WATCHDOG_NOWAYOUT with
# apple_wdt honoring it (gravity patch 0025, aurora patch 0001), so a dead systemd
# cannot stop WD1 either.
{ config, lib, pkgs, m4max, host, ... }:
let
  libexec = pkgs.runCommand "m4max-libexec" { } ''
    mkdir -p $out
    cp ${./libexec/handoff.sh} $out/handoff.sh
    cp ${./libexec/m4max-report} $out/m4max-report
    cp ${./libexec/m4max-desktop-probe} $out/m4max-desktop-probe
    chmod 755 $out/m4max-report $out/m4max-desktop-probe
    ln -s ${m4max.loop-wdt}/bin/loop-wdt $out/loop-wdt
  '';
  wdt = "${libexec}/loop-wdt";
  modeFile = "/run/m4max/wdt-mode";
  sysconf = "/run/systemd/system.conf.d/50-m4max-wdt.conf";

  # Decides the mode before systemd reads its configuration (stage 2 runs the
  # activation script, then execs systemd; systemd reads /run/systemd/system.conf.d).
  # Once per boot: a later `nixos-rebuild switch` never changes it.
  modeScript = ''
    if ! test -f ${modeFile}; then (
      export PATH=${lib.makeBinPath [ pkgs.coreutils pkgs.gnused ]}:$PATH
      mkdir -p /run/m4max /run/systemd/system.conf.d
      M4MAX_HANDOFF_ENV=/var/lib/asahi-loop/handoff.env
      . ${libexec}/handoff.sh
      if m4max_handoff_load; then mode=$HO_MODE
      elif test -f /run/loop-wdt.deadline; then mode=loop
      elif test -c /dev/watchdog0; then mode=driver
      else mode=interactive
      fi
      case $mode in
        product|driver)
          printf '[Manager]\nWatchdogDevice=/dev/watchdog0\nRuntimeWatchdogSec=30s\nRebootWatchdogSec=60s\n' > ${sysconf}.tmp
          mv ${sysconf}.tmp ${sysconf};;
        *) rm -f ${sysconf};;
      esac
      echo "$mode" > ${modeFile}
      echo "<6>LOOP: nixos: WD1 mode $mode" > /dev/kmsg 2>/dev/null || :
    )
    fi
  '';

  wdtService = pkgs.writeShellScript "m4max-wdt" ''
    set -u
    export PATH=${lib.makeBinPath [ pkgs.coreutils pkgs.gnused ]}
    mode=$(cat ${modeFile})
    M4MAX_HANDOFF_ENV=/var/lib/asahi-loop/handoff.env
    . ${libexec}/handoff.sh
    m4max_handoff_load; ho=$?
    rm -f /run/loop-wdt.ready
    case $mode in
      loop)
        if test $ho -eq 0; then echo "$HO_DEADLINE" > /run/loop-wdt.deadline; fi
        exec ${wdt} --monitor;;
      interactive)
        exec ${wdt} --interactive;;
      product|driver)
        echo driver > /run/loop-wdt.ready
        if test $ho -eq 0 && test "$HO_MODE" = product; then
          left=$((HO_DEADLINE - $(cut -d. -f1 /proc/uptime)))
          test "$left" -gt 0 || left=1
          echo "<6>LOOP: nixos: product mode, hard deadline in $left s" > /dev/kmsg
          sleep "$left"
          exec ${wdt} --reset
        fi
        exit 0;;
    esac
    exit 1
  '';
in
{
  system.activationScripts.m4max-wdt-mode = {
    deps = [ "specialfs" ];
    text = modeScript;
  };

  systemd.services.m4max-wdt = {
    description = "m4-max loop: WD1 (adopts the watchdog the loop initramfs left armed)";
    wantedBy = [ "sysinit.target" ];
    before = [ "sysinit.target" "shutdown.target" ];
    unitConfig = {
      DefaultDependencies = false;
      ConditionPathExists = modeFile;
    };
    serviceConfig = {
      Type = "simple";
      ExecStart = wdtService;
      # loop-wdt publishes /run/loop-wdt.ready ("adopted"/"armed") within ~1 s.
      ExecStartPost = "${pkgs.bash}/bin/bash -c 'for i in $(seq 30); do test -f /run/loop-wdt.ready && exit 0; sleep 0.1; done; exit 1'";
      RemainAfterExit = true;
      # Stopping the feeder leaves WD1 armed: the Mac resets within 30 s (as Alpine).
      KillMode = "process";
    };
  };

  # One kernel-log record every 10 s for loop-wdt's 30 s idle bound (loop and
  # interactive modes only).
  systemd.services.m4max-kmsg-beat = {
    description = "m4-max loop: kernel-log heartbeat for the WD1 idle bound";
    wantedBy = [ "sysinit.target" ];
    after = [ "m4max-wdt.service" ];
    bindsTo = [ "m4max-wdt.service" ];
    unitConfig.DefaultDependencies = false;
    serviceConfig = {
      ExecCondition = "${pkgs.bash}/bin/bash -c 'case $(cat ${modeFile}) in loop|interactive) exit 0;; esac; exit 1'";
      ExecStart = pkgs.writeShellScript "m4max-kmsg-beat" ''
        while :; do
          printf '<7>m4max: beat %s\n' "$(${pkgs.coreutils}/bin/cut -d' ' -f1 /proc/uptime)" > /dev/kmsg
          ${pkgs.coreutils}/bin/sleep 10
        done
      '';
    };
  };

  # After a loop handoff: nixos.json into both stores, then reset (or reboot).
  systemd.services.m4max-report = {
    description = "m4-max loop: report this boot to the run's evidence stores, then reset to macOS";
    wantedBy = [ "multi-user.target" ];
    after = [ "multi-user.target" "m4max-wdt.service" ];
    path = with pkgs; [ coreutils gnused gnugrep gawk util-linux systemd kmod
      niri mesa-demos libinput.bin cage getent ];
    environment = {
      M4MAX_LIB = "${libexec}";
      M4MAX_WDT = wdt;
      M4MAX_DESKTOP_USER = host.user;
      # host.json "desktopProbe": nixos.json "desktop" (m4max-desktop-probe). Opt-in:
      # stopping the probe's niri may power the panel down (DCP firmware crash on
      # gravity); the report is published once before the probe runs.
      M4MAX_DESKTOP_PROBE = if host.desktopProbe or false then "1" else "0";
      # The probe starts niri with the session's own software-EGL setting (graphics.nix).
      M4MAX_NIRI_ALLOW_SOFTWARE_EGL = toString (config.environment.sessionVariables.NIRI_ALLOW_SOFTWARE_EGL or "0");
    };
    serviceConfig = {
      Type = "simple";
      ExecCondition = pkgs.writeShellScript "m4max-report-condition" ''
        export PATH=${lib.makeBinPath [ pkgs.coreutils pkgs.gnused ]}
        M4MAX_HANDOFF_ENV=/var/lib/asahi-loop/handoff.env
        . ${libexec}/handoff.sh
        m4max_handoff_load
        case $? in
          0) exit 0;;
          1) echo "Not a loop handoff: nothing to report"; exit 1;;
          *) echo "Ignoring $m4max_env (malformed or from another boot); removing it"; rm -f "$m4max_env"; exit 1;;
        esac
      '';
      ExecStart = "${libexec}/m4max-report";
    };
  };

  # The handoff's own requirements on this root (proposed/handoff-nixos.patch checks them).
  environment.etc."m4max/os".text = "nixos\n";
}
