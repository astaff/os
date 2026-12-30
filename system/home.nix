# Home Manager user environment: dotfiles, themes, DMS writable seeds, niri/Ghostty/mpv
# config, mimeapps, zsh, and optional Hex dictation.
# User-facing desktop/CLI packages and system-wide user units live in desktop.nix
# so OOBE-created users have them immediately.
{ lib, pkgs, host, ... }:
let
  osDefaults = import ./os-defaults.nix { inherit lib pkgs host; };
  hasGpu = (host.graphics or "aurora") == "aurora";
in
{
  imports = lib.optional (host.hex or false) ./audio/hex.nix;

  home.username = host.user;
  home.homeDirectory = "/home/${host.user}";
  home.stateVersion = "26.05";

  # System-wide agent guide for local/remote coding agents.
  home.file."AGENTS.md".source = ./AGENTS.md;

  # Earthrise default wallpaper + Tokyo Night Storm theme + DankMaterialShell toolbar plugin.
  home.file."Pictures/Wallpapers/art002e009288orig.jpg".source = ./assets/wallpapers/art002e009288orig.jpg;

  xdg.configFile."DankMaterialShell/themes/tokyoNightStorm" = {
    source = ./dms-themes/tokyoNightStorm;
    recursive = true;
  };
  xdg.configFile."DankMaterialShell/plugins/sysDash" = {
    source = osDefaults.dmsPlugins.sysDash;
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

  # Where rustup/cargo, `bun add -g` and `uv tool install` put binaries.
  home.sessionPath = [
    "$HOME/.cargo/bin"
    "$HOME/.bun/bin"
    "$HOME/.local/bin"
  ];

  programs.bash.enable = true; # sources sessionPath/variables
  programs.zsh = {
    enable = true;
    oh-my-zsh = {
      enable = true;
      theme = "robbyrussell";
      plugins = [ "git" ];
    };
    shellAliases.ls = "lsd";
  };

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

  # Ghostty config shared from os-defaults.nix (single source of truth for OOBE + HM).
  xdg.configFile."ghostty/config".text = osDefaults.ghosttyConfigText;
  xdg.configFile."ghostty/themes/tokyonight-storm".source = ./ghostty-storm;
  xdg.configFile."ghostty/LICENSE-tokyonight".source = ./LICENSE-tokyonight;

  # Default browser & Zoom URL scheme handlers.
  xdg.mimeApps = {
    enable = true;
    defaultApplications = {
      "text/html" = "google-chrome.desktop";
      "x-scheme-handler/http" = "google-chrome.desktop";
      "x-scheme-handler/https" = "google-chrome.desktop";
      "x-scheme-handler/about" = "google-chrome.desktop";
      "x-scheme-handler/unknown" = "google-chrome.desktop";
      "x-scheme-handler/zoommtg" = "zoom-meetings.desktop";
      "x-scheme-handler/zoomus" = "zoom-meetings.desktop";
    };
  };

  # ── Video: mpv with hardware decode (AVD VAAPI via media/default.nix) ───
  programs.mpv = {
    enable = true;
    scripts = with pkgs.mpvScripts; [
      uosc # modern, mouse-friendly UI
      thumbfast # seekbar thumbnails
      mpris # media keys
    ];
    config = {
      profile = "high-quality";
      vo = if hasGpu then "gpu-next" else "dmabuf-wayland,wlshm";
      hwdec = if hasGpu then "vaapi-copy" else "no";
      video-sync = if hasGpu then "display-resample" else "audio";
      interpolation = hasGpu;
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

  programs.swaylock.enable = true; # lock (Cmd+Ctrl+Q)

  home.pointerCursor = {
    enable = true;
    package = pkgs.adwaita-icon-theme;
    name = "Adwaita";
    size = 24;
    gtk.enable = true;
  };
}
