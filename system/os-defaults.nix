# Shared default user configuration payloads for both:
#   - /etc/os (seeded as real writable files into /home/<username> by os-oobe)
#   - Home Manager (when a user later runs `nixos-rebuild switch` with their real username)
#
# Asset paths (wallpaperPath, customThemeFile) point directly into the Nix store so
# there is zero `/home/<user>` path hardcoding anywhere.
{ lib, pkgs, host }:
let
  mkDmsPlugin = name: src: pkgs.runCommand "dms-plugin-${name}" { } ''
    cp -r ${src} $out
    chmod -R u+w $out
    for f in "$out"/*.qml; do
      [ -f "$f" ] || continue
      substituteInPlace "$f" --replace-quiet "@python3@" "${pkgs.python3}/bin/python3"
    done
  '';

  dmsSettingsJson = pkgs.writeText "dms-settings.json" (builtins.toJSON {
    currentThemeName = "custom";
    currentThemeCategory = "registry";
    customThemeFile = "${./dms-themes/tokyoNightStorm}/theme.json";
    cornerRadius = 16;
    displayNameMode = "model";
    mouseNaturalScroll = true;
    touchpadTapToClick = false;
    touchpadDisableWhileTyping = true;
    touchpadNaturalScroll = true;
    controlCenterShowMicPercent = true;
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
    keyboardLayoutNameCompactMode = true;
    osdPowerProfileEnabled = true;
    customPowerActionLock = "${lib.getExe pkgs.swaylock} -f";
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
          "keyboard_layout_name"
          "camOverlay"
          "sysDash"
          "weather"
          "clock"
          "notificationButton"
          "controlCenterButton"
        ];
        spacing = 0;
        innerPadding = -4;
        barInsetPadding = 14;
        barLengthPadding = 2;
        bottomGap = 0;
        attachToScreenEdge = false;
        transparency = 1;
        widgetTransparency = 1;
        squareCorners = false;
        noBackground = false;
        maximizeWidgetIcons = false;
        maximizeWidgetText = false;
        removeWidgetPadding = false;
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
        scrollXBehavior = "column";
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
    configVersion = 18;
  });

  dmsPluginSettingsJson = pkgs.writeText "dms-plugin-settings.json" (builtins.toJSON {
    sysDash = { enabled = true; };
    camOverlay = { enabled = true; };
  });

  dmsSessionJson = pkgs.writeText "dms-session.json" (builtins.toJSON {
    wallpaperPath = "${./assets/wallpapers/art002e009288orig.jpg}";
    nightModeEnabled = false;
    configVersion = 4;
  });

  piModelsJson = pkgs.writeText "pi-models.json" (builtins.toJSON {
    "$schema" = "https://pi.dev/schemas/models.schema.json";
    providers.llamacpp = {
      name = "llama.cpp (:8080 Dedicated Qwen4-35B-A3B Q8_0 ggml-agx 128K)";
      baseUrl = "http://127.0.0.1:8080/v1";
      api = "openai-completions";
      apiKey = "local";
      compat = {
        supportsStore = false;
        supportsDeveloperRole = false;
        supportsReasoningEffort = true;
        supportsUsageInStreaming = true;
        supportsStrictMode = false;
        maxTokensField = "max_tokens";
        thinkingFormat = "openai";
        requiresReasoningContentOnAssistantMessages = true;
      };
      models = [
        {
          id = "qwen4-35b-a3b-q8";
          name = "Qwen4-35B-A3B Q8_0 (M4 Max ggml-agx 128K + Q8_0 KV + MTP-Q8_0 d=1 + Vision)";
          reasoning = true;
          thinkingLevelMap = {
            minimal = "low";
            low = "low";
            medium = "high";
            high = "high";
            xhigh = "xhigh";
            max = "xhigh";
          };
          input = [ "text" "image" ];
          contextWindow = 131072;
          maxTokens = 32768;
          cost = { input = 0; output = 0; cacheRead = 0; cacheWrite = 0; };
          compat = {
            supportsStore = false;
            supportsDeveloperRole = false;
            supportsReasoningEffort = true;
            supportsUsageInStreaming = true;
            supportsStrictMode = false;
            maxTokensField = "max_tokens";
            thinkingFormat = "openai";
            requiresReasoningContentOnAssistantMessages = true;
          };
          samplingParams = { temperature = 0.7; top_p = 0.95; };
        }
        {
          id = "inkling-2-mini";
          name = "Inkling 2 Mini 26B-A3B (M4 Max ggml-agx NVFP4-15G 128K + Q8_0 KV + Vision + DSpark n=7)";
          reasoning = true;
          thinkingLevelMap = {
            minimal = "minimal";
            low = "low";
            medium = "medium";
            high = "high";
            xhigh = "xhigh";
            max = null;
          };
          input = [ "text" "image" ];
          contextWindow = 131072;
          maxTokens = 32768;
          cost = { input = 0; output = 0; cacheRead = 0; cacheWrite = 0; };
          compat = {
            supportsStore = false;
            supportsDeveloperRole = false;
            supportsReasoningEffort = true;
            supportsUsageInStreaming = true;
            supportsStrictMode = false;
            maxTokensField = "max_tokens";
            thinkingFormat = "openai";
            requiresReasoningContentOnAssistantMessages = true;
          };
          samplingParams = { temperature = 1.0; top_p = 1.0; };
        }
      ];
    };
  });

  piSettingsJson = pkgs.writeText "pi-settings.json" (builtins.toJSON {
    "$schema" = "https://pi.dev/schemas/settings.schema.json";
    defaultProvider = "llamacpp";
    defaultModel = "qwen4-35b-a3b-q8";
    defaultThinkingLevel = "medium";
    modelThinkingLevels = {
      "llamacpp/qwen4-35b-a3b-q8" = "medium";
      "llama.cpp/qwen4-35b-a3b-q8" = "medium";
      "llamacpp/inkling-2-mini" = "medium";
      "llama.cpp/inkling-2-mini" = "medium";
    };
    enabledModels = [ "llamacpp/qwen4-35b-a3b-q8" ];
  });

  hexBindings = lib.optionalString (host.hex or false) (lib.concatStringsSep "\n    " [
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

  # Seed host-specific scaling once; DMS can replace it with the saved layout.
  niriOutputsFile = pkgs.writeText "niri-outputs.kdl" ''
      output "Unknown-1" { scale ${toString host.scale}; }
      output "eDP-1" { scale ${toString host.scale}; }
  '';

  niriConfigFile = pkgs.writeText "niri-config.kdl" niriConfigText;

  ghosttyConfigFile = pkgs.writeText "ghostty-config" ''
    font-family = JetBrains Mono
    font-family = JetBrainsMono Nerd Font
    font-family = Noto Color Emoji
    theme = tokyonight-storm
    font-size = 12
    window-padding-x = 8
    window-padding-y = 6
    keybind = ctrl+shift+k=clear_screen
  '';

  dmsPlugins = {
    sysDash = mkDmsPlugin "sysDash" ./dms-plugins/sysDash;
    camOverlay = mkDmsPlugin "camOverlay" ./dms-plugins/camOverlay;
  };

  osTemplateTree = pkgs.runCommand "os-etc-template" { } ''
    mkdir -p \
      "$out/.pi/agent" \
      "$out/.config/DankMaterialShell/plugins" \
      "$out/.local/state/DankMaterialShell" \
      "$out/.config/niri/dms" \
      "$out/.config/ghostty/themes"

    cp ${piModelsJson} "$out/.pi/agent/models.json"
    cp ${piSettingsJson} "$out/.pi/agent/settings.json"

    cp ${dmsSettingsJson} "$out/.config/DankMaterialShell/settings.json"
    cp ${dmsPluginSettingsJson} "$out/.config/DankMaterialShell/plugin_settings.json"
    cp -r ${dmsPlugins.sysDash} "$out/.config/DankMaterialShell/plugins/sysDash"
    cp -r ${dmsPlugins.camOverlay} "$out/.config/DankMaterialShell/plugins/camOverlay"
    : > "$out/.config/DankMaterialShell/.firstlaunch"
    : > "$out/.config/DankMaterialShell/.changelog-1.6"

    cp ${dmsSessionJson} "$out/.local/state/DankMaterialShell/session.json"

    cp ${niriConfigFile} "$out/.config/niri/config.kdl"
    cp ${niriOutputsFile} "$out/.config/niri/dms/outputs.kdl"

    cp ${ghosttyConfigFile} "$out/.config/ghostty/config"
    cp ${./ghostty-storm} "$out/.config/ghostty/themes/tokyonight-storm"
    cp ${./LICENSE-tokyonight} "$out/.config/ghostty/LICENSE-tokyonight"

    cp ${./AGENTS.md} "$out/AGENTS.md"
  '';
in
{
  inherit
    dmsSettingsJson
    dmsPluginSettingsJson
    dmsSessionJson
    dmsPlugins
    piModelsJson
    piSettingsJson
    niriConfigText
    niriOutputsFile
    osTemplateTree;
}
