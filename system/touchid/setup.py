"""Touch ID desktop onboarding and finger enrollment for J616c."""
import argparse
import getpass
import os
from pathlib import Path
import subprocess as sp
import sys
import time

DEFAULT_MARKER = Path.home() / ".local/state/os-touch-id/offered"
CANDIDATE_FINGERS = (
    "right-index-finger",
    "left-index-finger",
    "right-thumb",
    "left-thumb",
    "right-middle-finger",
)


def ready() -> bool:
    try:
        return len(fingers()) >= 0
    except Exception:
        return False


def fingers() -> list[str]:
    import dbus

    bus = dbus.SystemBus()
    mgr = dbus.Interface(
        bus.get_object("net.reactivated.Fprint", "/net/reactivated/Fprint/Manager"),
        "net.reactivated.Fprint.Manager",
    )
    devs = list(mgr.GetDevices())
    if len(devs) != 1:
        raise RuntimeError(
            "Keep only the built-in Touch ID sensor connected during enrollment."
        )
    obj = bus.get_object("net.reactivated.Fprint", devs[0])
    props = dbus.Interface(obj, "org.freedesktop.DBus.Properties")
    name = str(props.Get("net.reactivated.Fprint.Device", "name"))
    if "apple" not in name.lower() and "secure enclave" not in name.lower():
        raise RuntimeError(f"Unexpected fingerprint sensor: {name}")
    dev = dbus.Interface(obj, "net.reactivated.Fprint.Device")
    try:
        return [str(f) for f in dev.ListEnrolledFingers(getpass.getuser())]
    except dbus.DBusException as exc:
        if exc.get_dbus_name() == "net.reactivated.Fprint.Error.NoEnrolledPrints":
            return []
        raise


def dialog(kind: str, text: str, ok_label: str = "OK", cancel_label: str = "Cancel") -> int:
    cmd = [
        "zenity",
        f"--{kind}",
        "--title=Touch ID",
        "--width=440",
        "--no-markup",
        f"--text={text}",
    ]
    if kind == "question":
        cmd += [f"--ok-label={ok_label}", f"--cancel-label={cancel_label}"]
    return sp.run(cmd, check=False).returncode


def enroll(finger: str = "right-index-finger") -> bool:
    label = finger.replace("-", " ")
    proc = sp.Popen(
        ["fprintd-enroll", "-f", finger],
        stdout=sp.PIPE,
        stderr=sp.STDOUT,
        text=True,
    )
    zen = sp.Popen(
        [
            "zenity",
            "--progress",
            "--pulsate",
            "--auto-close",
            "--title=Touch ID",
            "--width=440",
            "--no-markup",
            f"--text=Rest and lift your {label} repeatedly on the Touch ID sensor until enrollment finishes.",
        ],
        stdin=sp.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            if zen.poll() is not None:
                proc.terminate()
                break
            clean = line.strip()
            if clean and zen.stdin is not None:
                try:
                    zen.stdin.write(f"# {clean}\n")
                    zen.stdin.flush()
                except BrokenPipeError:
                    proc.terminate()
                    break
        rc = proc.wait(timeout=10)
        if zen.stdin is not None:
            try:
                if rc == 0:
                    zen.stdin.write("100\n")
                zen.stdin.close()
            except BrokenPipeError:
                pass
        zen_rc = zen.wait(timeout=5)
        if rc != 0 or zen_rc != 0:
            return False
        return finger in fingers()
    finally:
        if proc.stdout is not None:
            proc.stdout.close()
        if zen.stdin is not None and not zen.stdin.closed:
            zen.stdin.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        if zen.poll() is None:
            zen.terminate()
            zen.wait()


def pick_next_finger(existing: list[str]) -> str | None:
    for f in CANDIDATE_FINGERS:
        if f not in existing:
            return f
    return None


def offer(marker: Path, first: bool, sudo_enabled: bool) -> None:
    if first and marker.exists():
        return
    try:
        if first:
            for _ in range(45):
                if ready():
                    break
                time.sleep(2)
            else:
                return
        if not ready():
            if not first:
                dialog(
                    "warning",
                    "Touch ID is still initializing or unavailable. Run 'aurora-sep status' for details.",
                )
            return

        existing = fingers()
        if first and existing:
            return

        target = pick_next_finger(existing)
        if target is None:
            if not first:
                dialog("info", "Touch ID already has five fingers enrolled on this account.")
            return

        scope = (
            "unlock the screen and approve sudo and system prompts"
            if sudo_enabled
            else "unlock the screen and approve system prompts"
        )
        if existing:
            prompt = (
                f"Touch ID is active ({', '.join(existing)}).\n\n"
                f"Add {target.replace('-', ' ')} so you can also use it to {scope}?"
            )
            yes_lbl, no_lbl = "Add Finger", "Cancel"
        else:
            prompt = (
                f"Use Touch ID on this Mac?\n\n"
                f"Use your fingerprint to {scope}. "
                "Your password is still required on first login after restart."
            )
            yes_lbl, no_lbl = "Set up Touch ID", "Later"

        rc = dialog("question", prompt, yes_lbl, no_lbl)
        if rc == 1:
            if first:
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.touch()
            return
        if rc != 0:
            return

        if not ready():
            return
        now_existing = fingers()
        if first and now_existing:
            return

        if enroll(target):
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
            dialog("info", "Touch ID is ready.")
        else:
            dialog(
                "warning",
                "Touch ID enrollment did not complete. You can open 'Set up Touch ID' anytime to try again.",
            )
    except Exception:
        if not first:
            dialog(
                "warning",
                "Could not talk to the Touch ID service. Make sure only the built-in sensor is connected.",
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--welcome", action="store_true", help="First-login non-blocking prompt")
    parser.add_argument("--sudo-enabled", action="store_true", help="Disclose sudo fingerprint auth")
    parser.add_argument("--marker", type=Path, default=DEFAULT_MARKER)
    args = parser.parse_args()
    offer(args.marker, args.welcome, args.sudo_enabled)


if __name__ == "__main__":
    main()
