# The Host user's own setup that lives outside the Host flake, made declarative
# (home-manager): the imperative `nix profile` packages and the hand-made dotfiles
# found on the Host (2026-10-02). Nothing secret is read or copied.
{ lib, pkgs, host, ... }:
let
  profile =
    if builtins.pathExists ./user-profile.json then
      lib.importJSON ./user-profile.json
    else
      { nixpkgs = [ ]; };
  # "llvmPackages.clang-unwrapped" -> pkgs.llvmPackages.clang-unwrapped
  byPath = name: lib.attrByPath (lib.splitString "." name)
    (throw "user-profile.json: ${name} is not in nixpkgs") pkgs;
  # The Host also uses zsh as the login shell (programs.zsh below), and its profile
  # copy of zsh would only duplicate it.
  wanted = lib.filter (n: n != "zsh") profile.nixpkgs;
in
{
  # ── `nix profile` packages (user-profile.json; stage.sh refreshes it from the
  # Host's live profile). Per user, as on the Host.
  home.packages = map byPath wanted;

  # ── ~/.zshrc / ~/.zprofile on the Host: oh-my-zsh (robbyrussell, git), direnv hook,
  # `ls` = lsd, the Home Manager session environment. Here oh-my-zsh comes from
  # nixpkgs instead of a ~/.oh-my-zsh clone; direnv's hook is home-manager's.
  programs.zsh = {
    enable = true;
    oh-my-zsh = {
      enable = true;
      theme = "robbyrussell";
      plugins = [ "git" ];
    };
    shellAliases.ls = "lsd";
  };

  # ── ~/.config/waybar/style.css on the Host (Tokyo Night colors over the default).
  programs.waybar.style = ''
    @import url("${pkgs.waybar}/etc/xdg/waybar/style.css");
    window#waybar { background-color: #1f2335; color: #c0caf5; }
    #workspaces button { color: #a9b1d6; }
    #workspaces button.active { background-color: #414868; color: #c0caf5; }
  '';
}
