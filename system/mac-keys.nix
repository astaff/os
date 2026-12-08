# macOS keybindings everywhere.
#
#   Cmd = Super      Opt = Alt      Ctrl = Ctrl
#
# xremap grabs the physical keyboards at the evdev level, rewrites combos and
# re-emits them from a virtual keyboard, so GTK, Qt, Chrome/Electron, XWayland
# apps and terminals all see the translation. It asks niri which window is
# focused, so terminals get terminal-style translations (Cmd+C -> Ctrl+Shift+C)
# and Ctrl+C stays SIGINT, exactly like Terminal.app.
#
# xremap first looks for an exact modifier match across all entries (top to
# bottom), then an inexact one, where extra modifiers carry over
# (Cmd+Shift+Z -> Ctrl+Shift+Z).
{ config, lib, pkgs, host, ... }:
let
  niri = action: {
    launch = [ (lib.getExe config.programs.niri.package) "msg" "action" ] ++ action;
  };
  screenRecord = pkgs.callPackage ./screen-record.nix {
    niri = config.programs.niri.package;
    dms-shell = config.programs.dms-shell.package;
  };

  terminals = [ "/ghostty/" "/^tui[.]/" "/kitty|alacritty|foot|wezterm/" ];
  browsers = [ "/chrom/" "/firefox/" ];

  ctrlOf = keys: lib.listToAttrs (map (k: lib.nameValuePair "Super-${k}" "C-${k}") keys);

  # Cmd+letter -> Ctrl+letter. q/h/m are left for niri (quit/hide/minimize),
  # Space/Tab/` are left for niri (Spotlight, app switcher, window cycling).
  cmd =
    ctrlOf (lib.stringToCharacters "abcdefgijklnoprstuvwxyz")
    // ctrlOf (map toString (lib.range 0 9))
    // ctrlOf [ "equal" "minus" "comma" "slash" "semicolon" "apostrophe" "enter" "leftbrace" "rightbrace" ]
    // {
      "Super-dot" = "esc"; # Cmd+. cancels
      "Super-Shift-leftbrace" = "C-Shift-tab"; # previous tab
      "Super-Shift-rightbrace" = "C-tab"; # next tab
      "Super-left" = "home";
      "Super-right" = "end";
      "Super-up" = "C-home";
      "Super-down" = "C-end";
      "Super-backspace" = [ "Shift-home" "backspace" ];
    };

  # In terminals every Cmd combo is swallowed unless it has a terminal meaning,
  # so Cmd+Z / Cmd+S / Cmd+D can never leak through as ^Z / ^S / ^D.
  terminal =
    lib.mapAttrs (_: _: [ ]) cmd
    // lib.listToAttrs (map (n: lib.nameValuePair "Super-${toString n}" "Alt-${toString n}") (lib.range 1 9))
    // {
      "Super-c" = "C-Shift-c";
      "Super-v" = "C-Shift-v";
      "Super-a" = "C-Shift-a";
      "Super-t" = "C-Shift-t";
      "Super-n" = "C-Shift-n";
      "Super-w" = "C-Shift-w";
      "Super-f" = "C-Shift-f";
      "Super-k" = "C-Shift-k"; # clear screen (bound in home.nix)
      "Super-d" = "C-Shift-o"; # split right
      "Super-Shift-d" = "C-Shift-e"; # split down
      "Super-equal" = "C-equal";
      "Super-minus" = "C-minus";
      "Super-0" = "C-0";
      "Super-comma" = "C-comma";
      "Super-Shift-leftbrace" = "C-Shift-tab";
      "Super-Shift-rightbrace" = "C-tab";
      "Super-left" = "home";
      "Super-right" = "end";
      "Super-up" = "Shift-pageup";
      "Super-down" = "Shift-pagedown";
      "Super-backspace" = "C-u";
    };

  # Opt+arrows as readline word jumps. Exact, so Ctrl+Opt+arrows still reach niri.
  terminalOption = {
    "Alt-left" = "Alt-b";
    "Alt-right" = "Alt-f";
  };

  browser = {
    "Super-leftbrace" = "Alt-left"; # back
    "Super-rightbrace" = "Alt-right"; # forward
    "Super-y" = "C-h"; # history
    "Super-Alt-i" = "C-Shift-i"; # devtools
    "Super-Alt-j" = "C-Shift-j"; # console
    "Super-Alt-u" = "C-u"; # view source
  };

  # Opt: word-wise movement and deletion
  option = {
    "Alt-left" = "C-left";
    "Alt-right" = "C-right";
    "Alt-Shift-left" = "C-Shift-left";
    "Alt-Shift-right" = "C-Shift-right";
    "Alt-backspace" = "C-backspace";
    "Alt-delete" = "C-delete";
  };

  # Cocoa's Emacs-style Ctrl keys that work in every macOS text field
  cocoa = {
    "C-a" = "home";
    "C-e" = "end";
    "C-b" = "left";
    "C-f" = "right";
    "C-p" = "up";
    "C-n" = "down";
    "C-d" = "delete";
    "C-h" = "backspace";
    "C-k" = [ "Shift-end" "delete" ];
  };

  # Things macOS does at the system level
  system = {
    "Super-Shift-3" = niri [ "screenshot-screen" ];
    "Super-Shift-4" = niri [ "screenshot" ];
    "Super-Shift-5" = niri [ "screenshot-window" ];
    "Super-Shift-6" = { launch = [ (lib.getExe screenRecord) ]; };
    "Super-Ctrl-f" = niri [ "fullscreen-window" ];
    "C-left" = niri [ "focus-workspace-up" ]; # previous Space
    "C-right" = niri [ "focus-workspace-down" ]; # next Space
    "C-up" = niri [ "toggle-overview" ]; # Mission Control
    "C-down" = niri [ "toggle-overview" ];
  };

  # xremap 0.15.14 builds its uinput key bitmask from evdev's named keys, which
  # omits KEY_DO_NOT_DISTURB (0x24f, emitted by plain F6 on Apple MTP keyboards).
  xremapPkg = pkgs.xremap.niri.overrideAttrs (old: {
    postPatch = (old.postPatch or "") + ''
      substituteInPlace src/device.rs \
        --replace-fail \
          'let mut relative_axes:' \
          $'keys.insert(Key::new(0x24f)); // KEY_DO_NOT_DISTURB (Apple MTP F6)\n    let mut relative_axes:'
    '';
  });

  xremapConfig = (pkgs.formats.yaml { }).generate "xremap.yml" {
    modmap = lib.optional host.swapAltSuper {
      name = "Cmd next to the spacebar";
      remap = {
        "Alt_L" = "Super_L";
        "Super_L" = "Alt_L";
      };
    };
    keymap = [
      { name = "macOS system"; exact_match = true; remap = system; }
      { name = "Terminals"; application.only = terminals; remap = terminal; }
      { name = "Terminal Opt"; exact_match = true; application.only = terminals; remap = terminalOption; }
      { name = "Browsers"; application.only = browsers; remap = browser; }
      { name = "Cmd"; remap = cmd; }
      { name = "Opt"; exact_match = true; application.not = terminals; remap = option; }
      { name = "Cocoa Ctrl"; exact_match = true; application.not = terminals; remap = cocoa; }
    ];
  };
in
{
  # uinput for the virtual keyboard; input group to read the real ones.
  # (Anything running as your user can read raw keystrokes via the input group.)
  hardware.uinput.enable = true;
  users.users = lib.optionalAttrs ((host.user or "") != "" && (host.user or "") != "user") {
    ${host.user}.extraGroups = [ "input" "uinput" ];
  };

  # xremap grabs the physical Apple MTP keyboard and re-emits keys via uinput,
  # which libinput treats as an external keyboard and won't pair with the
  # internal touchpad for disable-while-typing (DWT). Mark xremap as internal
  # so DWT triggers on remapped keystrokes.
  environment.etc."libinput/local-overrides.quirks".text = ''
    [xremap virtual keyboard]
    MatchName=xremap
    AttrKeyboardIntegration=internal
  '';

  systemd.user.services.xremap = {
    description = "xremap: macOS keybindings";
    wantedBy = [ "graphical-session.target" ];
    partOf = [ "graphical-session.target" ];
    after = [ "graphical-session.target" ];
    serviceConfig = {
      ExecStart = "${lib.getExe' xremapPkg "xremap"} --watch=device ${xremapConfig}";
      Restart = "on-failure";
      RestartSec = 1;
    };
  };
}
