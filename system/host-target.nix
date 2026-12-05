# The hardware-independent parts of the Host's target.nix and asahi-loop.nix
# (the rest of those files is x86_64 / Host-link specific, see DESIGN.md §1).
{ lib, pkgs, host, ... }:
let
  isOem = (host.user or "") == "" || (host.user or "") == "user";
in
{
  # System-wide zsh + oh-my-zsh + direnv defaults so OOBE-created users get them
  # immediately without waiting for Home Manager activation.
  programs.zsh = {
    enable = true;
    ohMyZsh = {
      enable = true;
      theme = "robbyrussell";
      plugins = [ "git" ];
    };
    shellAliases.ls = "lsd";
    interactiveShellInit = ''
      export PATH="$HOME/.cargo/bin:$HOME/.bun/bin:$HOME/.local/bin:$PATH"
    '';
  };
  programs.direnv = {
    enable = true;
    nix-direnv.enable = true;
  };
  users.defaultUserShell = pkgs.zsh;
  users.users = lib.optionalAttrs (!isOem) {
    ${host.user}.shell = pkgs.zsh;
  };

  # target.nix
  zramSwap.enable = true;
  services.power-profiles-daemon.enable = true;

  # asahi-loop.nix: the system python3 (loop tooling, scripts).
  environment.systemPackages = [ pkgs.python3 ];
}
