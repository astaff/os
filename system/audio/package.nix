{ lib, writeShellApplication, pipewire, wireplumber, python3 }:
let
  toolsSrc = lib.cleanSourceWith {
    src = ./tools;
    filter = name: _type:
      let b = baseNameOf (toString name);
      in !(b == "__pycache__" || lib.hasSuffix ".pyc" b);
  };
in
writeShellApplication {
  name = "os-audio";
  runtimeInputs = [ pipewire wireplumber ];
  text = ''
    exec ${python3}/bin/python3 -EsB ${toolsSrc}/os_audio.py "$@"
  '';
}
