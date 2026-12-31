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
  home.username = host.user;
  home.homeDirectory = "/home/${host.user}";
  home.stateVersion = "26.05";

  # System-wide agent guide for local/remote coding agents.
  home.file."AGENTS.md".source = ./AGENTS.md;

  # Earthrise default wallpaper + Tokyo Night Storm theme for Dux Shell (~/.config/dms).
  home.file."Pictures/Wallpapers/art002e009288orig.jpg".source = ./assets/wallpapers/art002e009288orig.jpg;

  xdg.configFile."dms/themes/tokyoNightStorm" = {
    source = ./dms-themes/tokyoNightStorm;
    recursive = true;
  };

  # Cleanly transition legacy DankMaterialShell dirs/symlinks and unmodified `/etc/os`
  # OOBE file seeds before HM checkLinkTargets (prevents `.hm-bak` clutter on an OOBE
  # user's first `nixos-rebuild switch`, while still backing up any user-modified files).
  home.activation.migrateDmsDirs = lib.hm.dag.entryBefore [ "checkLinkTargets" ] ''
    for base in "$HOME/.config" "$HOME/.local/state"; do
      if [ -d "$base/DankMaterialShell" ] && [ ! -L "$base/DankMaterialShell" ] && [ ! -e "$base/dms" ]; then
        mv "$base/DankMaterialShell" "$base/dms"
      fi
      if [ -L "$base/DankMaterialShell" ]; then
        rm -f "$base/DankMaterialShell"
      fi
    done
    for rel in \
      AGENTS.md \
      Pictures/Wallpapers/art002e009288orig.jpg \
      .config/niri/config.kdl \
      .config/ghostty/config \
      .config/ghostty/themes/tokyonight-storm \
      .config/ghostty/LICENSE-tokyonight \
      .config/mpv/mpv.conf \
      .config/mpv/input.conf \
      .config/dms/themes/tokyoNightStorm/theme.json \
      .config/dms/themes/tokyoNightStorm/preview-dark.svg \
      .config/dms/themes/tokyoNightStorm/preview-light.svg; do
      if [ -f "$HOME/$rel" ] && [ ! -L "$HOME/$rel" ] && [ -f "/etc/os/$rel" ] && cmp -s "$HOME/$rel" "/etc/os/$rel"; then
        rm -f "$HOME/$rel"
      fi
    done
  '';

  # Seed writable DMS config/state on fresh installs (preserving user edits) and
  # heal any stale `/nix/store/...` asset/locker hashes written by earlier seeds.
  home.activation.seedDmsDefaults = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
    dms_cfg="$HOME/.config/dms"
    dms_state="$HOME/.local/state/dms"
    mkdir -p "$dms_cfg" "$dms_state"
    if [ ! -f "$dms_cfg/settings.json" ]; then
      install -m 644 ${osDefaults.dmsSettingsJson} "$dms_cfg/settings.json"
    else
      ${pkgs.python3}/bin/python3 -B - "$dms_cfg/settings.json" "${if (host.sepTouchId or true) then "1" else "0"}" <<'DMS_MIGRATE_PY'
import json, pathlib, re, sys

p = pathlib.Path(sys.argv[1])
want_fprint = sys.argv[2] == "1"
try:
    data = json.loads(p.read_text())
except Exception:
    sys.exit(0)

changed = False
theme = data.get("customThemeFile", "")
if isinstance(theme, str) and re.match(r"^/nix/store/[a-z0-9]{32}-tokyoNightStorm/theme\.json$", theme):
    data["customThemeFile"] = "/etc/os/.config/dms/themes/tokyoNightStorm/theme.json"
    changed = True

lock_cmd = data.get("customPowerActionLock", "")
if isinstance(lock_cmd, str) and "swaylock" in lock_cmd:
    data["customPowerActionLock"] = ""
    data.setdefault("loginctlLockIntegration", True)
    data["lockBeforeSuspend"] = True
    if want_fprint:
        data["enableFprint"] = True
    if data.get("acLockTimeout", 0) == 0:
        data["acLockTimeout"] = 300
    if data.get("batteryLockTimeout", 0) == 0:
        data["batteryLockTimeout"] = 300
    changed = True
elif want_fprint and "enableFprint" not in data:
    data["enableFprint"] = True
    changed = True

if changed:
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(p)
DMS_MIGRATE_PY
    fi
    if [ ! -f "$dms_cfg/plugin_settings.json" ]; then
      install -m 644 ${osDefaults.dmsPluginSettingsJson} "$dms_cfg/plugin_settings.json"
    fi
    if [ ! -f "$dms_state/session.json" ]; then
      install -m 644 ${osDefaults.dmsSessionJson} "$dms_state/session.json"
    else
      ${pkgs.gnused}/bin/sed -i \
        -e 's|/nix/store/[a-z0-9]\{32\}-art002e009288orig\.jpg|/etc/os/Pictures/Wallpapers/art002e009288orig.jpg|g' \
        "$dms_state/session.json"
    fi
    [ -e "$dms_cfg/.firstlaunch" ] || touch "$dms_cfg/.firstlaunch"
    [ -e "$dms_cfg/.changelog-2.1" ] || printf 'true' > "$dms_cfg/.changelog-2.1"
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

  # Default browser & Zoom URL scheme handlers (shared with system-wide /etc/xdg/mimeapps.list).
  xdg.mimeApps = {
    enable = true;
    defaultApplications = osDefaults.defaultMimeApps;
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
    } // lib.optionalAttrs hasGpu {
      gpu-api = "opengl";
      gpu-context = "wayland";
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

  # Seed writable Pi coding-agent defaults pointing at Local AI (`os-qwen-server`,
  # 127.0.0.1:8080/v1, model `qwen4`, 128K context) and retire legacy inkling/32K entries
  # while preserving any custom providers or settings added by the user.
  home.activation.seedPiDefaults = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
    pi_dir="$HOME/.pi/agent"
    mkdir -p "$pi_dir"
    if [ ! -f "$pi_dir/models.json" ]; then
      install -m 644 ${osDefaults.piModelsJson} "$pi_dir/models.json"
    else
      ${pkgs.python3}/bin/python3 -B - "$pi_dir/models.json" "${osDefaults.piModelsJson}" <<'PI_MODELS_PY'
import json, pathlib, sys

dst = pathlib.Path(sys.argv[1])
seed = json.loads(pathlib.Path(sys.argv[2]).read_text())
try:
    data = json.loads(dst.read_text())
except Exception:
    sys.exit(0)

providers = data.setdefault("providers", {})
cur = providers.get("llamacpp")
legacy_ids = {"qwen4-35b-a3b-q8", "inkling-2-mini"}
models = [m for m in (cur or {}).get("models", []) if isinstance(m, dict)]
cur_ids = {m.get("id") for m in models}
stale_qwen = any(m.get("id") == "qwen4" and m.get("contextWindow") == 32768 for m in models)
if cur is None or (cur.get("baseUrl") == "http://127.0.0.1:8080/v1" and ((cur_ids & legacy_ids) or stale_qwen)):
    providers["llamacpp"] = seed["providers"]["llamacpp"]
    tmp = dst.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(dst)
PI_MODELS_PY
    fi

    if [ ! -f "$pi_dir/settings.json" ]; then
      install -m 644 ${osDefaults.piSettingsJson} "$pi_dir/settings.json"
    else
      ${pkgs.python3}/bin/python3 -B - "$pi_dir/settings.json" <<'PI_SETTINGS_PY'
import json, pathlib, sys

dst = pathlib.Path(sys.argv[1])
try:
    data = json.loads(dst.read_text())
except Exception:
    sys.exit(0)

changed = False
legacy_models = {"qwen4-35b-a3b-q8", "inkling-2-mini"}
if data.get("defaultProvider") == "llamacpp" and data.get("defaultModel") in legacy_models:
    data["defaultModel"] = "qwen4"
    changed = True

enabled = data.get("enabledModels")
if isinstance(enabled, list):
    new_enabled = []
    for item in enabled:
        if item in ("llamacpp/qwen4-35b-a3b-q8", "llama.cpp/qwen4-35b-a3b-q8"):
            item = "llamacpp/qwen4"
        elif item in ("llamacpp/inkling-2-mini", "llama.cpp/inkling-2-mini"):
            continue
        if item not in new_enabled:
            new_enabled.append(item)
    if new_enabled != enabled:
        data["enabledModels"] = new_enabled or ["llamacpp/qwen4"]
        changed = True

levels = data.get("modelThinkingLevels")
if isinstance(levels, dict):
    lvl = levels.get("llamacpp/qwen4-35b-a3b-q8") or levels.get("llamacpp/qwen4") or data.get("defaultThinkingLevel", "medium")
    stale_keys = [k for k in levels if any(old in k for old in legacy_models)]
    if stale_keys:
        for k in stale_keys:
            levels.pop(k, None)
        levels["llamacpp/qwen4"] = lvl
        changed = True

if changed:
    tmp = dst.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(dst)
PI_SETTINGS_PY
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
