# Desktop session, Wayland shell (niri + Dux Shell), apps, toolchains, and services.
{ config, lib, pkgs, inputs, host, ... }:
let
  isOem = (host.user or "") == "" || (host.user or "") == "user";
  agents = inputs.llm-agents.packages.${pkgs.stdenv.hostPlatform.system};
  rustupBin = lib.getExe' pkgs.rustup "rustup";

  # Retain Chrome's Wayland/GL flags with a process-local SME dispatch fix on M4.
  browser = if (host.graphics or "aurora") == "aurora" then
    pkgs.callPackage ./media/google-chrome-sme.nix {
      chrome = pkgs.google-chrome.override {
        commandLineArgs = "--ozone-platform=wayland --use-gl=angle --use-angle=gl --enable-features=AcceleratedVideoDecodeLinuxGL";
      };
    }
  else pkgs.google-chrome;

  zoomWebApp = pkgs.callPackage ./zoom.nix { };
  osDefaults = import ./os-defaults.nix { inherit lib pkgs host; };
  osLock = pkgs.writeShellScriptBin "os-lock" ''
    /run/wrappers/bin/sudo -K 2>/dev/null || true
    if ${lib.getExe config.programs.dux-shell.package} ipc call lock lock >/dev/null 2>&1; then
      exit 0
    fi
    exec ${lib.getExe pkgs.swaylock} -f
  '';
in
{
  imports = [ ./media ./audio ./llm ];

  services.tailscale = {
    enable = true;
    openFirewall = true;
    useRoutingFeatures = "client";
    extraSetFlags = lib.optionals (!isOem) [ "--operator=${host.user}" ];
  };
  networking.firewall.trustedInterfaces = [ "tailscale0" ];

  # ── Text login → niri + Dux Shell ───────────────────────────────────────
  services.greetd = {
    enable = !host.installMedia;
    useTextGreeter = true;
    settings.default_session = {
      user = "greeter";
      command = "${lib.getExe pkgs.tuigreet} --time --remember --asterisks --cmd niri-session-guarded";
    };
  };

  boot.kernel.sysctl."kernel.printk" = "1 4 1 7";
  systemd.services.greetd.serviceConfig.ExecStartPre = lib.mkBefore [
    "-${pkgs.util-linux}/bin/dmesg -n 1"
    "-${pkgs.coreutils}/bin/kill -RTMIN+21 1"
  ];

  programs.niri.enable = true;

  # Quickshell can miss hicolor on a fresh profile and then guess an SVG
  # relative to Exec, which often lives in a different store output. Expose
  # the merged app icons in Qt's unthemed fallback, preserving existing files.
  environment.extraSetup = ''
    pixmaps="$out/share/pixmaps"
    mkdir -p "$pixmaps"
    for icon in "$out"/share/icons/hicolor/{scalable,256x256,128x128,96x96,64x64,48x48,32x32,24x24,16x16}/apps/*.{svg,png}; do
      [ -f "$icon" ] || continue
      name=$(basename "$icon")
      stem="$pixmaps/''${name%.*}"
      if [ ! -e "$stem.svg" ] && [ ! -e "$stem.png" ]; then
        ln -s "$icon" "$pixmaps/$name"
      fi
    done
    # Orca uses different names for its desktop ID, window class and icon.
    for alias in com.orcaslicer.OrcaSlicer orca-slicer; do
      if [ -f "$pixmaps/OrcaSlicer.png" ] && [ ! -e "$pixmaps/$alias.png" ]; then
        ln -s OrcaSlicer.png "$pixmaps/$alias.png"
      fi
    done
    # Zenity ships an icon but omits the key in its hidden helper entry.
    zenity="$out/share/applications/org.gnome.Zenity.desktop"
    if [ -f "$zenity" ] && ! grep -q '^Icon=' "$zenity"; then
      sed -i '/^\[Desktop Entry\]$/a Icon=zenity' "$zenity"
    fi
  '';

  programs.dux-shell = {
    enable = true;
    plugins.sysDash.src = osDefaults.dmsPlugins.sysDash;
  };

  # Ensure iwd has claimed net.connman.iwd on the system bus before dms runs
  # DetectNetworkStack() (prevents concurrent nixos-rebuild switch restarts of
  # iwd.service + dms.service from falling back to pure networkd with wifiEnabled=false).
  systemd.user.services.dms.serviceConfig.ExecStartPre = [
    (pkgs.writeShellScript "dms-wait-iwd" ''
      for _ in $(seq 1 50); do
        ${pkgs.systemd}/bin/busctl --system status net.connman.iwd >/dev/null 2>&1 && exit 0
        sleep 0.1
      done
      exit 0
    '')
  ];

  # Dux Shell turns on hardware.i2c for external DDC/CI brightness; Mac I2C buses
  # carry USB-PD controllers (tps6598x is refused) and panel brightness is DCP's.
  hardware.i2c.enable = lib.mkForce false;

  # T6041 deep sleep (s2idle [deep] via t6041-sleep + Aura S2R mailbox);
  # hibernation stays disabled (coprocessor firmware state is not restored from an image).
  systemd.sleep.settings.Sleep = {
    AllowSuspend = "yes";
    AllowHibernation = "no";
    AllowHybridSleep = "no";
    AllowSuspendThenHibernate = "no";
    MemorySleepMode = "deep";
  };

  # Fix GNOME/gnome-keyring#206: OpenSession race crashing gnome-keyring-daemon
  # mid-session and respawning it locked (upstream MR !119 + !112 guard).
  nixpkgs.overlays = [
    (final: prev: {
      gnome-keyring = prev.gnome-keyring.overrideAttrs (old: {
        patches = (old.patches or [ ]) ++ [ ./patches/gnome-keyring-open-session-race.patch ];
      });
      llama-cpp-agx = final.callPackage ./llm/llama-agx.nix { };
      screen-record = final.callPackage ./screen-record.nix {
        niri = config.programs.niri.package;
        dux-shell = config.programs.dux-shell.package;
      };
    })
  ];
  environment.sessionVariables.NIXOS_OZONE_WL = "1";

  # ── Desktop plumbing ────────────────────────────────────────────────────
  hardware.bluetooth = {
    enable = true;
    # Fix BlueZ 5.87 regression (bluez#2285 / upstream b7d71e506785) where
    # load_remote_sep() discards cached remote A2DP SEPs on reconnect.
    package = pkgs.bluez.overrideAttrs (old: {
      patches = (old.patches or [ ]) ++ lib.optionals (old.version == "5.87") [
        ./patches/bluez-a2dp-load-remote-sep.patch
      ];
    });
  };
  services.upower.enable = true;
  services.udisks2.enable = true;
  services.gvfs.enable = true;
  # Let systemd-oomd terminate runaway apps in app.slice under unified-memory/swap
  # pressure while keeping the compositor (session.slice) protected.
  systemd.user.slices.app.sliceConfig = {
    ManagedOOMMemoryPressure = "kill";
    ManagedOOMSwap = "kill";
  };
  security.polkit.enable = true;
  # Silently mount/eject external USB and Thunderbolt SSDs when an unlocked local
  # wheel user plugs them in (internal Apple NVMe partitions remain UDISKS_IGNORE=1
  # and filesystem-mount-system still requires explicit authentication).
  security.polkit.extraConfig = ''
    polkit.addRule(function(action, subject) {
      if ((action.id == "org.freedesktop.udisks2.filesystem-mount" ||
           action.id == "org.freedesktop.udisks2.filesystem-mount-other-seat" ||
           action.id == "org.freedesktop.udisks2.eject-media" ||
           action.id == "org.freedesktop.udisks2.power-off-drive") &&
          subject.local && subject.active && subject.isInGroup("wheel")) {
        return polkit.Result.YES;
      }
    });
  '';
  security.pam.services.swaylock = { };
  # Lock down Dux Shell's built-in WlSessionLock so unauthenticated IPC cannot
  # unlock it and lock PAM strictly uses /etc/pam.d/dankshell{,-fprint}.
  environment.etc."dms/cli-policy.json".text = builtins.toJSON {
    disable_lock_ipc_unlock = true;
    disable_custom_lock_pam = true;
  };
  programs.dconf = {
    enable = true;
    profiles.user.databases = [
      {
        settings."org/gnome/desktop/interface".color-scheme = "prefer-dark";
      }
    ];
  };

  # Single default user template directory (/etc/os) seeded into /home/<username>
  # as real writable files by os-oobe on first boot, plus system-wide default MIME
  # associations (/etc/xdg/mimeapps.list) so OOBE accounts open links in Chrome/Zoom
  # rather than dux-shell's fallback dms-open.desktop picker.
  environment.etc."os".source = osDefaults.osTemplateTree;
  xdg.mime.defaultApplications = osDefaults.defaultMimeApps;

  # System-wide user units (/etc/systemd/user/) so every user (including OOBE-created
  # accounts before any nixos-rebuild) gets night-light, Tailscale tray, and Rust stable.
  systemd.user.services.night-light = {
    description = "Warm screen at night (4500 K, 19:00-07:00)";
    after = [ "graphical-session.target" ];
    partOf = [ "graphical-session.target" ];
    wantedBy = [ "graphical-session.target" ];
    unitConfig.ConditionEnvironment = "WAYLAND_DISPLAY";
    serviceConfig = {
      ExecStart = "${lib.getExe pkgs.wlsunset} -t 4500 -T 6500 -S 07:00 -s 19:00 -d 1800";
      Restart = "on-failure";
      RestartSec = 5;
    };
  };

  systemd.user.services.udiskie = {
    description = "Automount external USB and Thunderbolt drives";
    path = [
      pkgs.xdg-utils
      "/run/current-system/sw"
    ];
    after = [ "graphical-session.target" "dms.service" ];
    partOf = [ "graphical-session.target" ];
    wantedBy = [ "graphical-session.target" ];
    unitConfig.ConditionEnvironment = "WAYLAND_DISPLAY";
    serviceConfig = {
      ExecStart = "${lib.getExe pkgs.udiskie} --automount --no-config --no-tray";
      Restart = "on-failure";
      RestartSec = 5;
    };
  };

  systemd.user.services.tailscale-systray = {
    description = "Tailscale tray icon";
    path = [ "/run/current-system/sw" ];
    partOf = [ "graphical-session.target" ];
    after = [ "graphical-session.target" "dms.service" ];
    wantedBy = [ "graphical-session.target" ];
    serviceConfig = {
      ExecStart = "${lib.getExe pkgs.tailscale} systray";
      Restart = "on-failure";
      RestartSec = 3;
    };
  };

  systemd.user.services.rustup-default-stable = {
    description = "Default rustup to the latest stable Rust";
    wantedBy = [ "default.target" ];
    unitConfig.ConditionUser = "!@system";
    serviceConfig = {
      Type = "simple";
      RemainAfterExit = true;
      ExecStart = toString (pkgs.writeShellScript "rustup-default-stable" ''
        set -eu
        has_route() {
          ${pkgs.iproute2}/bin/ip route show default 2>/dev/null | ${pkgs.gnugrep}/bin/grep -q . \
            || ${pkgs.iproute2}/bin/ip -6 route show default 2>/dev/null | ${pkgs.gnugrep}/bin/grep -q .
        }
        if ! ${rustupBin} default >/dev/null 2>&1; then
          while ! has_route; do
            sleep 5
          done
          exec ${rustupBin} default stable
        fi
        if has_route; then
          ${rustupBin} update stable --no-self-update || true
        fi
      '');
      Restart = "on-failure";
      RestartSec = "30s";
    };
  };

  fonts.packages = with pkgs; [
    noto-fonts
    noto-fonts-color-emoji
    jetbrains-mono
    nerd-fonts.jetbrains-mono
  ];
  fonts.fontconfig.defaultFonts = {
    monospace = [ "JetBrains Mono" "JetBrainsMono Nerd Font" ];
    emoji = [ "Noto Color Emoji" ];
  };

  # ── Foreign binaries ────────────────────────────────────────────────────
  programs.nix-ld = {
    enable = true;
    libraries = with pkgs; [
      stdenv.cc.cc.lib
      zlib
      zstd
      openssl
      curl
      glib
      libGL
    ];
  };

  environment.systemPackages = with pkgs; [
    # Desktop apps
    browser
    zoomWebApp
    ghostty
    (pkgs.runCommandLocal "desktop-symbolic-icons" { } ''
      icons=${pkgs.adwaita-icon-theme}/share/icons/Adwaita/symbolic
      mkdir -p "$out/share/pixmaps"
      ln -s "$icons/devices/auth-fingerprint-symbolic.svg" "$out/share/pixmaps/auth-fingerprint.svg"
      ln -s "$icons/legacy/utilities-terminal-symbolic.svg" "$out/share/pixmaps/utilities-terminal.svg"
      ln -s "$icons/categories/applications-system-symbolic.svg" "$out/share/pixmaps/"
    '')
    vscode
    orca-slicer
    (mpv.override {
      scripts = with mpvScripts; [ uosc thumbfast mpris ];
    })
    swaylock
    osLock
    zenity
    libnotify

    # Coding agents
    antigravity-cli
    agents.claude-code
    agents.codex
    agents.pi

    # Toolchains & runtimes
    rustup
    gcc
    pkg-config
    uv
    bun
    nodejs_24
    gh
    direnv
    nix-direnv

    # TUIs
    impala
    bluetui
    wiremix

    # Media
    fastfetch
    ffmpeg-full
    yt-dlp
    wf-recorder
    slurp
    screen-record

    # Core CLI utilities
    git
    curl
    wget
    vim
    htop
    btop
    lsd
    ripgrep
    fd
    jq
    pciutils
    usbutils
    iw
    xwayland-satellite
    wl-clipboard
    brightnessctl
    playerctl
  ];
}
