{ writeShellApplication, pipewire, wireplumber, python3 }:
writeShellApplication {
  name = "os-audio";
  runtimeInputs = [ pipewire wireplumber ];
  text = ''
    exec ${python3}/bin/python3 -EsB ${./tools}/os_audio.py "$@"
  '';
}
