# Shared default user configuration payloads for both:
#   - /etc/os (seeded as real writable files into /home/<username> by os-oobe)
#   - Home Manager (when a user later runs `nixos-rebuild switch` with their real username)
#
# Asset paths (wallpaperPath, customThemeFile, customPowerActionLock) point at
# /etc/os and /run/current-system/sw/bin so there is zero `/home/<user>` path
# hardcoding and writable user JSON files never hold stale `/nix/store` hashes across GC.
{ lib, pkgs, host }:
let
  cleanPluginSrc = src: lib.cleanSourceWith {
    inherit src;
    filter = name: _type:
      let b = baseNameOf (toString name);
      in !(lib.elem b [ "__pycache__" ".direnv" ] || lib.hasSuffix ".pyc" b);
  };

  mkDmsPlugin = name: src: pkgs.runCommand "dms-plugin-${name}" { } ''
    cp -r ${cleanPluginSrc src} $out
    chmod -R u+w $out
    rm -rf "$out/__pycache__"
    for f in "$out"/*.qml; do
      [ -f "$f" ] || continue
      substituteInPlace "$f" --replace-quiet "@python3@" "${pkgs.python3}/bin/python3"
    done
  '';

  dmsSettingsJson = pkgs.writeText "dms-settings.json" (builtins.toJSON {
    currentThemeName = "custom";
    currentThemeCategory = "registry";
    customThemeFile = "/etc/os/.config/dms/themes/tokyoNightStorm/theme.json";
    displayNameMode = "model";
    mouseNaturalScroll = true;
    touchpadTapToClick = false;
    appIdSubstitutions = [ ];
    networkPreference = "wifi";
    cursorSettings = {
      theme = "System Default";
      size = 24;
      niri = { hideWhenTyping = false; hideAfterInactiveMs = 0; };
      hyprland = { hideOnKeyPress = false; hideOnTouch = false; inactiveTimeout = 0; };
      mango = { cursorHideTimeout = 0; };
    };
    notificationHistoryEnabled = false;
    osdPowerProfileEnabled = true;
    customPowerActionLock = "";
    enableFprint = host.sepTouchId or true;
    lockBeforeSuspend = true;
    loginctlLockIntegration = true;
    acLockTimeout = 300;
    batteryLockTimeout = 300;
    dmsWindowsFloatingSeeded = [ "niri" ];
    barConfigs = [
      {
        id = "default";
        name = "Main Bar";
        enabled = true;
        position = 0;
        screenPreferences = [ "all" ];
        showOnLastDisplay = true;
        leftWidgets = [ "launcherButton" "workspaceSwitcher" "focusedWindow" "music" ];
        centerWidgets = [ ];
        rightWidgets = [
          "systemTray"
          {
            id = "keyboard_layout_name";
            enabled = true;
            keyboardLayoutNameCompactMode = true;
          }
          "sysDash"
          "weather"
          "clock"
          "notificationButton"
          {
            id = "controlCenterButton";
            enabled = true;
            showMicPercent = true;
          }
        ];
        spacing = 0;
        innerPadding = -4;
        barInsetPadding = 14;
        barLengthPadding = 2;
        bottomGap = 0;
        attachToScreenEdge = false;
        transparency = 1;
        widgetTransparency = 1;
        followInterfaceStyle = true;
        widgetFollowInterfaceStyle = true;
        squareCorners = false;
        noBackground = false;
        maximizeWidgetIcons = false;
        maximizeWidgetText = false;
        widgetPadding = 8;
        batteryColorMode = "theme";
        gothCornersEnabled = false;
        gothCornerRadiusOverride = false;
        gothCornerRadiusValue = 12;
        borderEnabled = false;
        borderColor = "surfaceText";
        borderOpacity = 1;
        borderThickness = 1;
        widgetOutlineEnabled = false;
        widgetOutlineColor = "primary";
        widgetOutlineOpacity = 1;
        widgetOutlineThickness = 1;
        fontScale = 1;
        iconScale = 1;
        autoHide = false;
        autoHideStrict = false;
        autoHideDelay = 250;
        showOnWindowsOpen = false;
        openOnOverview = false;
        visible = true;
        popupGapsAuto = true;
        popupGapsManual = 4;
        maximizeDetection = false;
        useOverlayLayer = false;
        scrollEnabled = true;
        scrollXBehavior = "focusWindow";
        scrollYBehavior = "workspace";
        shadowIntensity = 0;
        shadowOpacity = 60;
        shadowColorMode = "default";
        shadowCustomColor = "#000000";
        clickThrough = false;
        hoverPopouts = false;
        hoverPopoutDelay = 150;
        island = false;
      }
    ];
    dockConfigs = [
      {
        id = "dock";
        name = "Dock";
        enabled = false;
        screenPreferences = [ "all" ];
        showOnLastDisplay = true;
        position = 1;
        mode = "compact";
        middleClickAction = "close";
        taskbarAlign = "center";
        widgetExpansion = "popout";
        iconSize = 40;
        spacing = 4;
        itemSpacing = 4;
        margin = 0;
        bottomGap = 0;
        transparency = 1;
        followInterfaceStyle = true;
        autoHide = false;
        smartAutoHide = false;
        useOverlayLayer = false;
        editOnRightClick = false;
        showOnFullscreen = false;
        openOnOverview = false;
        groupByApp = false;
        separatePinnedAndRunningApps = false;
        restoreSpecialWorkspaceOnClick = false;
        isolateDisplays = false;
        indicatorStyle = "circle";
        borderEnabled = false;
        borderColor = "surfaceText";
        borderOpacity = 1;
        borderThickness = 1;
        launcherEnabled = false;
        launcherLogoMode = "apps";
        launcherLogoCustomPath = "";
        launcherLogoColorOverride = "";
        launcherLogoSizeOffset = 0;
        launcherLogoBrightness = 0.5;
        launcherLogoContrast = 1;
        maxVisibleApps = 0;
        maxVisibleRunningApps = 0;
        showOverflowBadge = true;
        showTrash = false;
        trashFileManager = "default";
        trashCustomCommand = "";
        magnification = false;
        magnificationScale = 130;
        magnificationProfile = "parabolic";
        magnificationExpand = false;
        order = [ ];
        widgets = [
          { id = "dock_launcher"; widgetId = "dockLauncher"; enabled = true; }
          { id = "dock_apps"; widgetId = "appsDock"; enabled = true; }
          { id = "dock_trash"; widgetId = "dockTrash"; enabled = true; }
        ];
      }
    ];
    configVersion = 42;
  });

  dmsPluginSettingsJson = pkgs.writeText "dms-plugin-settings.json" (builtins.toJSON {
    sysDash = { enabled = true; };
  });

  dmsSessionJson = pkgs.writeText "dms-session.json" (builtins.toJSON {
    wallpaperPath = "/etc/os/Pictures/Wallpapers/art002e009288orig.jpg";
    nightModeEnabled = false;
    dockPins = { dock = [ ]; };
    configVersion = 7;
  });

  defaultMimeApps = {
    "text/html" = "google-chrome.desktop";
    "application/xhtml+xml" = "google-chrome.desktop";
    "x-scheme-handler/http" = "google-chrome.desktop";
    "x-scheme-handler/https" = "google-chrome.desktop";
    "x-scheme-handler/about" = "google-chrome.desktop";
    "x-scheme-handler/unknown" = "google-chrome.desktop";
    "x-scheme-handler/zoommtg" = "zoom-meetings.desktop";
    "x-scheme-handler/zoomus" = "zoom-meetings.desktop";
  };

  hexBindings = lib.optionalString (host.hex or true) (lib.concatStringsSep "\n    " [
    ''Ctrl+Shift+Space repeat=false hotkey-overlay-title="Hex: Toggle dictation" { spawn "hex" "dictation" "toggle"; }''
    ''Alt+Shift+V repeat=false hotkey-overlay-title="Hex: Paste last dictation" { spawn "hex" "paste-last"; }''
  ]);
  niriConfigText = builtins.replaceStrings
    [ "layout \"us\"" "// @hex-bindings@" ] [ "layout \"${host.keyboard}\"" hexBindings ]
    (builtins.readFile ./niri.kdl)
    + ''

      // DMS owns writable display, theme, layout, input, rule, and bind fragments.
      include optional=true "dms/colors.kdl"
      include optional=true "dms/layout.kdl"
      include optional=true "dms/alttab.kdl"
      include optional=true "dms/binds.kdl"
      include optional=true "dms/outputs.kdl"
      include optional=true "dms/windowrules.kdl"
      include optional=true "dms/cursor.kdl"
      include optional=true "dms/wpblur.kdl"
      include optional=true "dms/input.kdl"
    '';

  niriOutputsFile = pkgs.writeText "niri-outputs.kdl" ''
      output "Unknown-1" { scale ${toString host.scale}; }
      output "eDP-1" { scale ${toString host.scale}; }
  '';

  niriConfigFile = pkgs.writeText "niri-config.kdl" niriConfigText;

  ghosttyConfigText = ''
    font-family = JetBrains Mono
    font-family = JetBrainsMono Nerd Font
    font-family = Noto Color Emoji
    theme = tokyonight-storm
    font-size = 12
    window-padding-x = 8
    window-padding-y = 6
    keybind = ctrl+shift+k=clear_screen
  '';

  ghosttyConfigFile = pkgs.writeText "ghostty-config" ghosttyConfigText;

  hasGpu = (host.graphics or "aurora") == "aurora";
  mpvConfigFile = pkgs.writeText "mpv.conf" (
    ''
      profile=high-quality
      vo=${if hasGpu then "gpu-next" else "dmabuf-wayland,wlshm"}
      hwdec=${if hasGpu then "vaapi-copy" else "no"}
      video-sync=${if hasGpu then "display-resample" else "audio"}
      interpolation=${if hasGpu then "yes" else "no"}
      tscale=oversample
      osc=no
      osd-bar=no
      border=no
      keep-open=yes
      save-position-on-quit=yes
      ytdl-format=bestvideo[height<=?2160]+bestaudio/best
    ''
    + lib.optionalString hasGpu ''
      gpu-api=opengl
      gpu-context=wayland
    ''
  );
  mpvInputFile = pkgs.writeText "mpv-input.conf" ''
    Ctrl+f cycle fullscreen
    Ctrl+w quit
  '';

  piCompat = {
    maxTokensField = "max_tokens";
    requiresReasoningContentOnAssistantMessages = true;
    supportsDeveloperRole = false;
    supportsReasoningEffort = true;
    supportsStore = false;
    supportsStrictMode = false;
    supportsUsageInStreaming = true;
    thinkingFormat = "openai";
  };

  piModelsJson = pkgs.writeText "pi-models.json" (builtins.toJSON {
    "$schema" = "https://pi.dev/schemas/models.schema.json";
    providers = {
      llamacpp = {
        name = "Local AI (Qwen4-35B-A3B · Apple Silicon AGX GPU :8080)";
        api = "openai-completions";
        apiKey = "local";
        baseUrl = "http://127.0.0.1:8080/v1";
        compat = piCompat;
        models = [
          {
            id = "qwen4";
            name = "Qwen4-35B-A3B (Apple Silicon AGX + Blood · MTP + Vision · 128K)";
            reasoning = true;
            input = [ "text" "image" ];
            contextWindow = 131072;
            maxTokens = 32768;
            cost = {
              input = 0;
              output = 0;
              cacheRead = 0;
              cacheWrite = 0;
            };
            compat = piCompat;
            samplingParams = {
              temperature = 0.7;
              top_p = 0.95;
            };
            thinkingLevelMap = {
              minimal = "low";
              low = "low";
              medium = "high";
              high = "high";
              xhigh = "xhigh";
              max = "xhigh";
            };
          }
        ];
      };
    };
  });

  piSettingsJson = pkgs.writeText "pi-settings.json" (builtins.toJSON {
    "$schema" = "https://pi.dev/schemas/settings.schema.json";
    defaultProvider = "llamacpp";
    defaultModel = "qwen4";
    defaultThinkingLevel = "medium";
    enabledModels = [ "llamacpp/qwen4" ];
    modelThinkingLevels = {
      "llamacpp/qwen4" = "medium";
    };
  });

  dmsPlugins = {
    sysDash = mkDmsPlugin "sysDash" ./dms-plugins/sysDash;
  };

  osTemplateTree = pkgs.runCommand "os-etc-template" { } ''
    mkdir -p \
      "$out/.config/dms/themes/tokyoNightStorm" \
      "$out/.local/state/dms" \
      "$out/.config/niri/dms" \
      "$out/.config/ghostty/themes" \
      "$out/.config/mpv" \
      "$out/.pi/agent" \
      "$out/Pictures/Wallpapers"

    cp ${dmsSettingsJson} "$out/.config/dms/settings.json"
    cp ${dmsPluginSettingsJson} "$out/.config/dms/plugin_settings.json"
    cp -r ${./dms-themes/tokyoNightStorm}/. "$out/.config/dms/themes/tokyoNightStorm/"
    : > "$out/.config/dms/.firstlaunch"
    printf 'true' > "$out/.config/dms/.changelog-2.1"

    cp ${dmsSessionJson} "$out/.local/state/dms/session.json"
    cp ${./assets/wallpapers/art002e009288orig.jpg} "$out/Pictures/Wallpapers/art002e009288orig.jpg"

    cp ${niriConfigFile} "$out/.config/niri/config.kdl"
    cp ${niriOutputsFile} "$out/.config/niri/dms/outputs.kdl"

    cp ${ghosttyConfigFile} "$out/.config/ghostty/config"
    cp ${./ghostty-storm} "$out/.config/ghostty/themes/tokyonight-storm"
    cp ${./LICENSE-tokyonight} "$out/.config/ghostty/LICENSE-tokyonight"

    cp ${mpvConfigFile} "$out/.config/mpv/mpv.conf"
    cp ${mpvInputFile} "$out/.config/mpv/input.conf"

    cp ${piModelsJson} "$out/.pi/agent/models.json"
    cp ${piSettingsJson} "$out/.pi/agent/settings.json"

    cp ${./AGENTS.md} "$out/AGENTS.md"
  '';
in
{
  inherit
    defaultMimeApps
    dmsSettingsJson
    dmsPluginSettingsJson
    dmsSessionJson
    dmsPlugins
    ghosttyConfigText
    niriConfigText
    niriOutputsFile
    osTemplateTree
    piModelsJson
    piSettingsJson;
}
