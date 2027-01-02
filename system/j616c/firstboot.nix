# Backward-compatible alias; implementation lives in ../macbook/firstboot.nix.
{ ... }:
{
  imports = [ ../macbook/firstboot.nix ];
}
