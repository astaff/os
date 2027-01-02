{ lib, rustPlatform }:

rustPlatform.buildRustPackage {
  pname = "os-oobe";
  version = "0.1.0";
  src = lib.cleanSourceWith {
    src = ./.;
    filter = name: _type:
      let b = baseNameOf (toString name);
      in !(lib.elem b [ "target" ".direnv" ] || lib.hasPrefix "result" b);
  };
  cargoLock.lockFile = ./Cargo.lock;

  meta = with lib; {
    description = "Minimal Tokyo Night Storm First-Boot OOBE TUI for Apple Silicon NixOS";
    platforms = platforms.linux;
    mainProgram = "os-oobe";
  };
}
