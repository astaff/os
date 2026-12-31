# Apple SEP / Touch ID biometric support for J616c (enabled by default).
#
# Policy (matching macOS):
#   - First login after reboot (`tuigreet` / `greetd`): password required (`requirePasswordAfterBoot = true`).
#   - First desktop login: non-blocking `os-touch-id --welcome` enrollment offer.
#   - Screen unlock (Dux Shell built-in `WlSessionLock`): Touch ID (`dankshell-fprint`) or password (`dankshell`, re-arms SEP lockout).
#   - `sudo` & Polkit: Touch ID or password (`touchIdSudo`, default true).
#
# Set `"sepTouchId": false` in `host.json` to fall back to read-only `keystore_only=1` SEP attach.
{ config, lib, pkgs, inputs, host, ... }:
let
  enabled = host.sepTouchId or true;
  useSudo = host.touchIdSudo or true;
  xartSector = host.sepXartStartSector or null;
  aurora = inputs.nixos-aurora;
  sepPkgs = aurora.nixosConfigurations.aurora-minimal.pkgs;

  touchIdPy = pkgs.python3.withPackages (ps: [
    ps.dbus-python
    ps.pygobject3
  ]);
  setupPy = builtins.path {
    path = ../touchid/setup.py;
    name = "os-touch-id-setup.py";
  };
  # Place TouchIdSetup.qml inside its own store directory so Quickshell's QML
  # directory scanner only indexes 1 file instead of walking /nix/store.
  setupQmlDir = pkgs.runCommand "os-touch-id-qml" { } ''
    install -Dm644 ${../touchid/TouchIdSetup.qml} "$out/TouchIdSetup.qml"
  '';
  checkGreetdPy = builtins.path {
    path = ../touchid/check-greetd.py;
    name = "check-greetd.py";
  };
  osTouchId = pkgs.writeShellScriptBin "os-touch-id" ''
    export PATH="${lib.makeBinPath [ pkgs.quickshell config.programs.dux-shell.package pkgs.polkit pkgs.systemd pkgs.fprintd pkgs.coreutils ]}:$PATH"
    export OS_TOUCHID_QML="${setupQmlDir}/TouchIdSetup.qml"
    exec ${touchIdPy}/bin/python3 -I -B ${setupPy} ${lib.optionalString useSudo "--sudo-enabled"} "$@"
  '';

  # Dux Shell's PamStack.js matches `- #0: right-index-finger` via `.includes("finger")`,
  # which misses thumb-only enrollments (`- #0: right-thumb`). Emit the canonical summary
  # line it also checks (`has fingerprints enrolled`) whenever any print `#0:` is listed.
  dmsFprintdList = pkgs.writeShellScriptBin "fprintd-list" ''
    out="$(${pkgs.fprintd}/bin/fprintd-list "$@" 2>&1)"
    rc=$?
    printf '%s\n' "$out"
    case "$out" in
      *"- #0:"*) printf '# User has fingerprints enrolled\n' ;;
    esac
    exit "$rc"
  '';

  # Reuse login's post-password `pam_aurora_touchid` re-arm rules for lock screens
  # so a successful password unlock clears any Touch ID sensor lockout while keeping
  # `fprintAuth = false` on the password stack (Dux Shell runs fingerprint auth in
  # parallel via `/etc/pam.d/dankshell-fprint`).
  lockPam = name:
    let
      loginAuth = config.security.pam.services.login.rules.auth;
      unix = config.security.pam.services.${name}.rules.auth.unix;
      afterPassword = rule: offset: {
        inherit (rule) modulePath control;
        inherit (unix) enable;
        order = unix.order + offset;
      };
    in
    {
      fprintAuth = false;
      allowNullPassword = false;
      rules.auth = {
        unix.control = lib.mkForce loginAuth.unix.control;
        aurora-touchid-rearm = afterPassword loginAuth.aurora-touchid-rearm 1;
        aurora-touchid-rearm-done = afterPassword loginAuth.aurora-touchid-rearm-done 2;
      };
    };
in
{
  imports = lib.optionals enabled [ (aurora + "/modules/sep.nix") ];

  config = lib.mkMerge [
    (lib.mkIf (!enabled) {
      boot.extraModprobeConfig = "options apple_sep keystore_only=1\n";

      systemd.services.j616c-sep-sleep = {
        description = "Apple SEP: read-only attach for T6041 deep sleep (apple_sep)";
        wantedBy = [ "multi-user.target" ];
        after = [ "local-fs.target" "systemd-udev-trigger.service" ];
        unitConfig.ConditionPathExists = "/dev/disk/by-partlabel/iBootSystemContainer";
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
          ExecStart = "${pkgs.kmod}/bin/modprobe apple_sep keystore_only=1";
        };
      };
    })

    (lib.mkIf enabled {
      aurora.sep.requirePasswordAfterBoot = true;
      aurora.sep.greeterFingerprint.enable = false;

      boot.extraModprobeConfig =
        lib.optionalString (xartSector != null) "options apple_sep xart_start_sector=${toString xartSector}\n";

      nixpkgs.overlays = [
        (_final: _prev: {
          inherit (sepPkgs)
            aurora-sep
            aurora-xart
            aurora-sep-sk
            aurora-sep-host-state
            fprintd
            libfprint;
          # PAM_SERVICE stays "greetd" through `auth substack login` on NixOS.
          # Admit local root-owned greetd to end post-boot password wait before
          # first enrollment while keeping remote logins, sudo, and sshd excluded.
          aurora-touchid-rearm = sepPkgs.aurora-touchid-rearm.overrideAttrs (old: {
            postPatch = (old.postPatch or "") + ''
              substituteInPlace touchid-rearm/aurora-touchid-rearm.c \
                --replace-fail '"plasmalogin", "login", NULL,' '"plasmalogin", "greetd", "login", NULL,'
            '';
            postCheck = (old.postCheck or "") + ''
              PYTHONPATH="$PWD/touchid-rearm/tests" python3 -B ${checkGreetdPy}
            '';
          });
        })
      ];

      # Expose `fprintd-list` and `/run/current-system/sw/lib/security/pam_fprintd.so`
      # so Dux Shell's built-in lock screen capability probe (`lockFingerprintReady`) succeeds.
      environment.pathsToLink = [ "/lib/security" ];
      environment.systemPackages = [
        pkgs.fprintd
        pkgs.keyutils
        osTouchId
        (pkgs.makeDesktopItem {
          name = "os-touch-id";
          desktopName = "Set up Touch ID";
          comment = "Enroll or add a fingerprint for screen unlock and sudo";
          exec = "${osTouchId}/bin/os-touch-id";
          icon = "auth-fingerprint";
          categories = [ "Settings" "Security" ];
        })
      ];

      # Order SEP bring-up after os-firstboot (/var/lib/os/firmware) and explicitly
      # load `spi_apple` (`--ignore-install` bypasses j616c/default.nix's modalias guard)
      # and ensure `iBootSystemContainer` is writable for xART session records.
      systemd.services.aurora-touchid-setup.after = [ "os-firstboot.service" ];
      systemd.services.aurora-sep = {
        after = [ "os-firstboot.service" "systemd-udev-trigger.service" ];
        serviceConfig.ExecStartPre = lib.mkBefore [
          "${pkgs.util-linux}/bin/blockdev --setrw /dev/disk/by-partlabel/iBootSystemContainer"
          "${pkgs.kmod}/bin/modprobe --ignore-install spi_apple"
        ];
      };

      security.pam.services = {
        sudo.fprintAuth = lib.mkForce useSudo;
        polkit-1.fprintAuth = lib.mkForce true;
        greetd.fprintAuth = lib.mkForce false;
        dankshell = lockPam "dankshell";
        swaylock = lockPam "swaylock";
      };

      # Parallel fingerprint PAM service for Dux Shell's built-in WlSessionLock
      # (`DMS_POLICY_DISABLE_CUSTOM_LOCK_PAM=1`), backed by Aurora's patched fprintd.
      # Must define all four PAM facility stacks (`account`/`password`/`session` in
      # addition to `auth`) so `pam_acct_mgmt()` does not fall through to `/etc/pam.d/other`
      # (`pam_deny.so`).
      environment.etc."pam.d/dankshell-fprint".text = ''
        auth     required ${pkgs.fprintd}/lib/security/pam_fprintd.so max-tries=1 timeout=90
        account  required ${pkgs.linux-pam}/lib/security/pam_permit.so
        password required ${pkgs.linux-pam}/lib/security/pam_deny.so
        session  required ${pkgs.linux-pam}/lib/security/pam_permit.so
      '';

      systemd.user.services.dms.path = lib.mkBefore [ dmsFprintdList ];

      systemd.user.services.os-touch-id-welcome = {
        description = "Offer optional Touch ID enrollment at first desktop login";
        after = [ "graphical-session.target" ];
        partOf = [ "graphical-session.target" ];
        wantedBy = [ "graphical-session.target" ];
        unitConfig.ConditionEnvironment = "WAYLAND_DISPLAY";
        serviceConfig = {
          Type = "simple";
          ExecStart = "${osTouchId}/bin/os-touch-id --welcome";
          Restart = "no";
        };
      };
    })
  ];
}
