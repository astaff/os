# Mirrored from the Host's /etc/nixos/home.nix. Changes are marked "m4-max:".
# User-facing desktop/CLI packages and system-wide user units live in desktop.nix
# so OOBE-created users have them immediately; this module manages dotfiles,
# themes, DMS/pi writable seeds, niri/Ghostty/mpv config, and Home Manager state.
{ lib, pkgs, host, ... }:
let
  osDefaults = import ./os-defaults.nix { inherit lib pkgs host; };

  # Open a TUI in its own floating ghostty window (niri floats app-id tui.*)
  tui = name: cmd: "${lib.getExe pkgs.ghostty} --class=tui.${name} -e ${cmd}";
in
{
  imports = [ ./inkling ];

  home.username = host.user;
  home.homeDirectory = "/home/${host.user}";
  home.stateVersion = "26.05";

  # System-wide agent guide for local/remote coding agents (including pi + Inkling).
  home.file."AGENTS.md".source = ./AGENTS.md;

  # Dedicated Inkling-2-Mini pi config (qwen-server.service is system-wide in desktop.nix).
  services.inkling.enable = true;

  # Earthrise default wallpaper + Tokyo Night Storm theme + DankMaterialShell toolbar plugins.
  home.file."Pictures/Wallpapers/art002e009288orig.jpg".source = ./assets/wallpapers/art002e009288orig.jpg;

  xdg.configFile."DankMaterialShell/themes/tokyoNightStorm" = {
    source = ./dms-themes/tokyoNightStorm;
    recursive = true;
  };
  xdg.configFile."DankMaterialShell/plugins/llmQuota" = {
    source = osDefaults.dmsPlugins.llmQuota;
    recursive = true;
  };
  xdg.configFile."DankMaterialShell/plugins/ramUsage" = {
    source = osDefaults.dmsPlugins.ramUsage;
    recursive = true;
  };
  xdg.configFile."DankMaterialShell/plugins/sysTemp" = {
    source = osDefaults.dmsPlugins.sysTemp;
    recursive = true;
  };

  # Seed writable DMS config/state on fresh installs (preserves later user edits).
  home.activation.seedDmsDefaults = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
    dms_cfg="$HOME/.config/DankMaterialShell"
    dms_state="$HOME/.local/state/DankMaterialShell"
    mkdir -p "$dms_cfg" "$dms_state"
    if [ ! -f "$dms_cfg/settings.json" ]; then
      install -m 644 ${osDefaults.dmsSettingsJson} "$dms_cfg/settings.json"
    fi
    if [ ! -f "$dms_cfg/plugin_settings.json" ]; then
      install -m 644 ${osDefaults.dmsPluginSettingsJson} "$dms_cfg/plugin_settings.json"
    fi
    if [ ! -f "$dms_state/session.json" ]; then
      install -m 644 ${osDefaults.dmsSessionJson} "$dms_state/session.json"
    fi
    [ -e "$dms_cfg/.firstlaunch" ] || touch "$dms_cfg/.firstlaunch"
    [ -e "$dms_cfg/.changelog-1.6" ] || touch "$dms_cfg/.changelog-1.6"
  '';

  # Desktop & CLI apps are installed system-wide in desktop.nix so OOBE-created users
  # get them immediately in /run/current-system/sw/{bin,share/applications}.

  # Where rustup/cargo, `bun add -g` and `uv tool install` put binaries
  home.sessionPath = [
    "$HOME/.cargo/bin"
    "$HOME/.bun/bin"
    "$HOME/.local/bin"
  ];

  programs.bash.enable = true; # needed so sessionPath/variables get sourced
  programs.git = {
    enable = true;
    settings = {
      credential = {
        "https://github.com".helper = [ "" "!${lib.getExe pkgs.gh} auth git-credential" ];
        "https://gist.github.com".helper = [ "" "!${lib.getExe pkgs.gh} auth git-credential" ];
      };
      include.path = "~/.config/git/local.config";
    };
  };
  programs.direnv = {
    enable = true;
    nix-direnv.enable = true; # per-project `use flake` shells for native deps
  };

  programs.ghostty = {
    enable = true;
    settings = {
      font-family = [ "JetBrains Mono" "JetBrainsMono Nerd Font" "Noto Color Emoji" ];
      theme = "tokyonight-storm";
      font-size = 12; # m4-max: niri scales the whole output (host.scale)
      window-padding-x = 8;
      window-padding-y = 6;
      # Cmd+K arrives as Ctrl+Shift+K (see mac-keys.nix)
      keybind = [ "ctrl+shift+k=clear_screen" ];
    };
  };

  xdg.configFile."ghostty/themes/tokyonight-storm".source = ./ghostty-storm;
  xdg.configFile."ghostty/LICENSE-tokyonight".source = ./LICENSE-tokyonight;

  # ── Video: mpv on Vulkan (libplacebo) with zero-copy hardware decode ────
  programs.mpv = {
    enable = true;
    scripts = with pkgs.mpvScripts; [
      uosc # modern, mouse-friendly UI
      thumbfast # seekbar thumbnails
      mpris # media keys / waybar
    ];
    config = {
      profile = "high-quality";
      vo = if host.gpu == "none" then "dmabuf-wayland,wlshm" else "gpu-next";
      hwdec = if host.gpu == "nvidia" then "nvdec,vulkan,auto-safe" else if host.gpu == "none" then "no" else "vulkan,vaapi,auto-safe";
      video-sync = if host.gpu == "none" then "audio" else "display-resample";
      interpolation = host.gpu != "none";
      tscale = "oversample";
      osc = false; # uosc replaces it
      osd-bar = false;
      border = false;
      keep-open = true;
      save-position-on-quit = true;
      ytdl-format = "bestvideo[height<=?2160]+bestaudio/best";
    };
    bindings = {
      # Cmd+F / Cmd+W arrive as Ctrl+F / Ctrl+W
      "Ctrl+f" = "cycle fullscreen";
      "Ctrl+w" = "quit";
    };
  };

  # ── niri desktop ────────────────────────────────────────────────────────
  xdg.configFile."niri/config.kdl".text = osDefaults.niriConfigText;

  # Keep display settings writable for DMS, preserving layouts across rebuilds.
  home.activation.seedNiriOutputs = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
    niri_dms="$HOME/.config/niri/dms"
    mkdir -p "$niri_dms"
    if [ ! -e "$niri_dms/outputs.kdl" ]; then
      install -m 644 ${osDefaults.niriOutputsFile} "$niri_dms/outputs.kdl"
    fi
  '';

  programs.fuzzel.enable = true; # Spotlight (Cmd+Space)
  programs.swaylock.enable = true; # lock (Cmd+Ctrl+Q)
  services.mako.enable = true; # notifications

  programs.waybar = {
    enable = true;
    systemd.enable = true; # starts with niri-session's graphical-session.target
    settings.main = {
      layer = "top";
      height = 26;
      modules-left = [ "niri/workspaces" ];
      modules-center = [ "clock" ];
      modules-right = [
        "cpu"
        "memory"
        "pulseaudio"
        "bluetooth"
        "network"
        "battery"
        "tray"
      ];
      clock.format = "{:%a %d %b  %H:%M}";
      network.on-click = tui "wifi" (lib.getExe pkgs.impala);
      bluetooth.on-click = tui "bluetooth" (lib.getExe pkgs.bluetui);
      pulseaudio.on-click = tui "audio" (lib.getExe pkgs.wiremix);
    };
  };

  services.swayidle = {
    enable = false;
    timeouts = [
      {
        timeout = 600;
        command = "${lib.getExe pkgs.swaylock} -f";
      }
      # m4-max: no power-off-monitors (the Host has it at 900 s): powering the panel
      # down crashes the DCP firmware (black screen until a reboot), see DESIGN.md §9.
    ];
  };

  home.pointerCursor = {
    enable = true;
    package = pkgs.adwaita-icon-theme;
    name = "Adwaita";
    size = 24;
    gtk.enable = true;
  };

  dconf.settings."org/gnome/desktop/interface".color-scheme = "prefer-dark";
}
