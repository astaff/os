{ lib, rustPlatform }:

rustPlatform.buildRustPackage {
  pname = "os-oobe";
  version = "0.1.0";
  src = ./.;
  cargoLock.lockFile = ./Cargo.lock;

  meta = with lib; {
    description = "Minimal Tokyo Night Storm First-Boot OOBE TUI for J616c NixOS";
    platforms = platforms.linux;
    mainProgram = "os-oobe";
  };
}
