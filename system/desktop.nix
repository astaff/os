# Mirrored from the Host's /etc/nixos/desktop.nix. Changes are marked "m4-max:".
{ config, lib, pkgs, inputs, host, ... }:
let
  isOem = (host.user or "") == "" || (host.user or "") == "user";
  agents = inputs.llm-agents.packages.${pkgs.stdenv.hostPlatform.system};

  # m4-max: retain Chrome's launcher/flags, with a process-local SME dispatch fix.
  browser = if (host.graphics or "apple9") == "aurora" then
    pkgs.callPackage ./media/google-chrome-sme.nix {
      chrome = pkgs.google-chrome.override {
        commandLineArgs = "--ozone-platform=wayland --use-gl=angle --use-angle=gl --enable-features=AcceleratedVideoDecodeLinuxGL";
      };
    }
  else pkgs.google-chrome;

  inklingServer = pkgs.callPackage ./inkling/server.nix { };
  qwen4Server = pkgs.callPackage ./inkling/qwen4-server.nix { };
  screenRecord = pkgs.callPackage ./screen-record.nix {
    niri = config.programs.niri.package;
    dms-shell = config.programs.dms-shell.package;
  };
  osDefaults = import ./os-defaults.nix { inherit lib pkgs host; };

  # Fix WirePlumber autoswitch-bluetooth-profile.lua treating the initial "off"
  # profile (index 0) as a valid non-headset playback profile to restore to when
  # leaving HSP/HFP (e.g. after default-profile restores headset-head-unit).
  wireplumberBluezFix = pkgs.runCommand "wireplumber-bluez-autoswitch-fix" {
    src = "${config.services.pipewire.wireplumber.package}/share/wireplumber/scripts/device/autoswitch-bluetooth-profile.lua";
    nativeBuildInputs = [ pkgs.python3 ];
  } ''
    install -d "$out/share/wireplumber/scripts/device"
    python3 - "$src" "$out/share/wireplumber/scripts/device/autoswitch-bluetooth-profile.lua" <<'PY'
    import sys

    src_path, dst_path = sys.argv[1], sys.argv[2]
    text = open(src_path, "r", encoding="utf-8").read()

    replacements = [
      (
        '    if profile ~= nil and isHeadsetProfile (device, profile) then',
        '    if profile ~= nil and (isHeadsetProfile (device, profile) or profile.index == 0 or profile.name == "off") then',
      ),
      (
        '      else\n        log:info (device, "Saving non-headset profile " .. cur_profile.name)\n        saveNonHeadsetProfile (device, cur_profile.name)\n      end',
        '      elseif cur_profile.index ~= 0 and cur_profile.name ~= "off" then\n        log:info (device, "Saving non-headset profile " .. cur_profile.name)\n        saveNonHeadsetProfile (device, cur_profile.name)\n      end',
      ),
    ]
    for old, new in replacements:
      assert old in text, f"Expected snippet not found in {src_path}:\n{old}"
      assert text.count(old) == 1, f"Snippet matched multiple times in {src_path}:\n{old}"
      text = text.replace(old, new, 1)

    open(dst_path, "w", encoding="utf-8").write(text)
    PY
  '';
in
{
  imports = [ ./media ./audio ];

  services.tailscale = {
    enable = true;
    openFirewall = true;
    useRoutingFeatures = "client"; # exit nodes + subnet routes
    extraSetFlags = lib.optionals (!isOem) [ "--operator=${host.user}" ]; # `tailscale up` + tray without sudo
  };
  networking.firewall.trustedInterfaces = [ "tailscale0" ];

  # ── Text login → niri ───────────────────────────────────────────────────
  services.greetd = {
    enable = !host.installMedia;
    useTextGreeter = true; # keeps boot messages off the TUI
    settings.default_session = {
      user = "greeter";
      command = "${lib.getExe pkgs.tuigreet} --time --remember --asterisks --cmd niri-session-guarded";
    };
  };

  # Keep kernel printk (e.g. Broadcom brcmfmac init) and systemd status lines off tuigreet's VT;
  # full logs still go to dmesg / journalctl.
  boot.kernel.sysctl."kernel.printk" = "1 4 1 7";
  systemd.services.greetd.serviceConfig.ExecStartPre = lib.mkBefore [
    "-${pkgs.util-linux}/bin/dmesg -n 1"
    "-${pkgs.coreutils}/bin/kill -RTMIN+21 1"
  ];

  programs.niri.enable = true; # session, portals, gnome-keyring
  # Fix GNOME/gnome-keyring#206: OpenSession race crashing gnome-keyring-daemon
  # mid-session and respawning it locked (upstream MR !119 + !112 guard).
  nixpkgs.overlays = [
    (final: prev: {
      gnome-keyring = prev.gnome-keyring.overrideAttrs (old: {
        patches = (old.patches or [ ]) ++ [ ./patches/gnome-keyring-open-session-race.patch ];
      });
    })
  ];
  environment.sessionVariables.NIXOS_OZONE_WL = "1"; # native Wayland Chrome/Electron

  # ── Desktop plumbing ────────────────────────────────────────────────────
  security.rtkit.enable = true;
  services.pipewire = {
    enable = true;
    alsa.enable = true;
    pulse.enable = true;
    wireplumber = {
      configPackages = [ wireplumberBluezFix ];
      extraConfig."51-bluez-dont-restore-off" = {
        "monitor.bluez.rules" = [
          {
            matches = [ { "device.name" = "~bluez_card\\..*"; } ];
            actions.update-props."session.dont-restore-off-profile" = true;
          }
        ];
      };
    };
  };
  # m4-max: Bluetooth is BCM4388 over PCIe (hci_bcm4377; controller up in
  # lkg-bt-03); driver and firmware come from the NixOS bundle (stage.sh).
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
  security.polkit.enable = true;
  security.pam.services.swaylock = { };
  programs.dconf = {
    enable = true; # dark mode preference for GTK/Chrome
    profiles.user.databases = [
      {
        settings."org/gnome/desktop/interface".color-scheme = "prefer-dark";
      }
    ];
  };

  # Single default user template directory (/etc/os) seeded into /home/<username>
  # as real writable files by os-oobe on first boot.
  environment.etc."os".source = osDefaults.osTemplateTree;

  # System-wide user units (/etc/systemd/user/) so every user (including OOBE-created
  # accounts before any nixos-rebuild) gets local LLM :8080, night-light, and Tailscale tray.
  # Qwen4-35B-A3B Q8_0 takes priority on :8080 when its weights are present; otherwise Inkling-2-Mini runs.
  systemd.user.services.qwen4-server = {
    description = "Qwen4-35B-A3B Q8_0 Local LLM Server (:8080, ggml-agx 128K + Q8_0 KV + MTP-Q8_0 + Vision)";
    after = [ "default.target" ];
    wantedBy = [ "default.target" ];
    conflicts = [ "qwen-server.service" ];
    unitConfig.ConditionPathExists = [
      "|/var/lib/models/qwen4-35b-a3b/Qwen4-35B-A3B-Q8_0-00001-of-00003.gguf"
      "|%h/models/qwen4-35b-a3b/Qwen4-35B-A3B-Q8_0-00001-of-00003.gguf"
    ];
    serviceConfig = {
      Type = "simple";
      ExecStart = "${qwen4Server}/bin/qwen4-server";
      SuccessExitStatus = "0 143";
      Restart = "on-failure";
      RestartSec = 5;
    };
  };

  systemd.user.services.qwen-server = {
    description = "Dedicated Inkling-2-Mini Local LLM Server (:8080, ggml-agx -np 2 + Q8_0 KV + Vision + DSpark n=7)";
    after = [ "default.target" ];
    wantedBy = [ "default.target" ];
    conflicts = [ "qwen4-server.service" ];
    unitConfig.ConditionPathExists = [
      "!/var/lib/models/qwen4-35b-a3b/Qwen4-35B-A3B-Q8_0-00001-of-00003.gguf"
      "!%h/models/qwen4-35b-a3b/Qwen4-35B-A3B-Q8_0-00001-of-00003.gguf"
      "|/var/lib/models/inkling/Inkling-2-Mini-NVFP4.gguf"
      "|/var/lib/models/inkling/Inkling-2-Mini-NVFP4-15G.gguf"
      "|%h/llama/models/Inkling-2-Mini-NVFP4.gguf"
    ];
    serviceConfig = {
      Type = "simple";
      ExecStart = "${inklingServer}/bin/inkling-server";
      SuccessExitStatus = "0 143";
      Restart = "on-failure";
      RestartSec = 5;
    };
  };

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

  systemd.user.services.tailscale-systray = {
    description = "Tailscale tray icon";
    # Connect opens the login URL through xdg-open and the desktop browser.
    path = [ "/run/current-system/sw" ];
    partOf = [ "graphical-session.target" ];
    after = [ "graphical-session.target" ];
    wantedBy = [ "graphical-session.target" ];
    serviceConfig = {
      ExecStart = "${lib.getExe pkgs.tailscale} systray";
      Restart = "on-failure";
      RestartSec = 3;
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
  # uv-managed Pythons, pip wheels and npm/bun native addons are generic-Linux
  # ELF files. nix-ld gives them a dynamic loader and the usual shared libs.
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
    # Desktop apps (installed system-wide so OOBE-created users have them in
    # /run/current-system/sw/{bin,share/applications} immediately on first boot).
    browser
    ghostty
    vscode
    orca-slicer
    (mpv.override {
      scripts = with mpvScripts; [ uosc thumbfast mpris ];
    })
    fuzzel
    swaylock
    mako

    # Coding agents & local LLM servers (Qwen4-35B-A3B + Inkling-2-Mini)
    agents.claude-code
    agents.codex
    agents.pi
    qwen4Server
    inklingServer

    # Toolchains & runtimes
    rustup
    gcc # linker for rustc
    pkg-config
    uv
    bun
    nodejs_24
    gh
    direnv
    nix-direnv

    # TUIs (also on waybar clicks)
    impala # wifi (iwd)
    bluetui # bluetooth
    wiremix # audio (PipeWire)

    # Media
    fastfetch # system and hardware summary
    ffmpeg-full # codecs and VAAPI filters (Aurora AVD via media/default.nix)
    yt-dlp
    wf-recorder
    slurp
    screenRecord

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
    iw # m4-max: brcmfmac diagnostics (the loop's wifi stage uses it)
    xwayland-satellite # X11 apps under niri; niri starts it on demand
    wl-clipboard
    pulseaudio # pactl client for PipeWire source routing (e.g. Hex mic picker / Bluetooth avoidance)
    brightnessctl
    playerctl
  ];
}
