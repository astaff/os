{ lib, runCommand, python3, curl }:
let
  src = lib.cleanSourceWith {
    src = ./.;
    filter = name: _type:
      let b = baseNameOf (toString name);
      in !(lib.elem b [ "__pycache__" ".direnv" ] || lib.hasSuffix ".pyc" b);
  };
in
runCommand "os-qwen-tests" { nativeBuildInputs = [ python3 curl ]; } ''
  export HOME="$TMPDIR" PYTHONDONTWRITEBYTECODE=1
  cd ${src}
  python3 -B -m unittest discover -s . -p 'test_*.py' -v
  touch "$out"
''
