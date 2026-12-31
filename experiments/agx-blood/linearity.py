#!/usr/bin/env python3
"""The type checker must reject mistakes in the actual runtime types."""
from pathlib import Path
import shutil
import subprocess
import tempfile


def check(package):
    tests = [
        ("move a queue", "", "priv fn valid(move q: Queue) { finish(move q) }"),
        ("close a queue twice", "use_after_move",
         "priv fn twice(move q: Queue) { finish(move q)\n finish(move q) }"),
        ("discard an allocation twice", "use_after_move",
         "priv fn twice(move a: Allocation) needs { Driver } { discard(move a)\n discard(move a) }"),
        ("lose an allocation", "linear_not_consumed",
         "priv fn lost(move a: Allocation) { let _ = a.dev }"),
        ("read through a consumed ticket", "use_after_move",
         "priv fn twice(move p: Packed) needs { Recorder } { let _ = consume(move p)\n let _ = consume(move p) }"),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for path in package.glob("*.blood"):
            shutil.copyfile(path, root / path.name)
        for name, required, source in tests:
            (root / "linearity.blood").write_text(source + "\n")
            run = subprocess.run(["blood", "check", "--offline", "--format=compact"], cwd=root,
                                 text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
            if required:
                ok = (run.returncode == 1 and f"rejected {required}:" in run.stdout
                      and "linearity.blood:" in run.stdout)
            else:
                ok = run.returncode == 0
            if not ok:
                raise RuntimeError(f"Unexpected compiler result for {name}\n{run.stdout}")
            print("PASS", name, required or "accepted")


if __name__ == "__main__":
    check(Path(__file__).resolve().parent / "runtime")
