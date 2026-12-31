"""Touch ID desktop onboarding, finger manager, and guided D-Bus enrollment for J616c."""
from __future__ import annotations

import argparse
import atexit
import getpass
import json
import os
from pathlib import Path
import signal
import subprocess as sp
import sys
import time

DEFAULT_MARKER = Path.home() / ".local/state/os-touch-id/offered"

FINGER_SLOTS = [
    ("right-index-finger", "Right Index Finger"),
    ("left-index-finger", "Left Index Finger"),
    ("right-thumb", "Right Thumb"),
    ("left-thumb", "Left Thumb"),
    ("right-middle-finger", "Right Middle Finger"),
]
FINGER_LABELS = dict(FINGER_SLOTS)

RETRY_MESSAGES = {
    "enroll-retry-scan": "Hold your finger lightly on the ring a moment longer before lifting.",
    "enroll-swipe-too-short": "Touch was too brief — rest your finger until the ring pulses green, then lift.",
    "enroll-finger-not-centered": "Center your fingertip squarely over the Touch ID ring.",
    "enroll-remove-and-retry": "Lift your finger completely off the Touch ID ring, then rest it again.",
}

MAX_SEP_PRINTS = 3

FAIL_MESSAGES = {
    "enroll-duplicate": "That fingerprint is already enrolled on this Mac.",
    "enroll-data-full": "All 3 Apple Secure Enclave fingerprint slots are full. Remove a finger first.",
    "enroll-disconnected": "The Touch ID sensor disconnected during enrollment. Please try again.",
    "enroll-unknown-error": "Touch ID sensor reported an error. Lift your finger and try again.",
}


def get_apple_device(bus):
    import dbus

    mgr = dbus.Interface(
        bus.get_object("net.reactivated.Fprint", "/net/reactivated/Fprint/Manager"),
        "net.reactivated.Fprint.Manager",
    )
    devs = list(mgr.GetDevices())
    if not devs:
        raise RuntimeError("Touch ID sensor is still initializing. Run 'systemctl status aurora-sep' for details.")
    if len(devs) != 1:
        raise RuntimeError("Disconnect external fingerprint readers so only built-in Touch ID is active.")
    path = devs[0]
    obj = bus.get_object("net.reactivated.Fprint", path)
    props = dbus.Interface(obj, "org.freedesktop.DBus.Properties")
    name = str(props.Get("net.reactivated.Fprint.Device", "name"))
    if "apple" not in name.lower() and "secure enclave" not in name.lower():
        raise RuntimeError(f"Unexpected fingerprint sensor: {name}")
    dev = dbus.Interface(obj, "net.reactivated.Fprint.Device")
    return path, obj, dev, props


def list_enrolled(dev, user: str) -> list[str]:
    import dbus

    try:
        return [str(f) for f in dev.ListEnrolledFingers(user)]
    except dbus.DBusException as exc:
        if exc.get_dbus_name() == "net.reactivated.Fprint.Error.NoEnrolledPrints":
            return []
        raise


def sensor_ready_and_enrolled() -> tuple[bool, list[str]]:
    import dbus

    try:
        bus = dbus.SystemBus()
        _path, _obj, dev, _props = get_apple_device(bus)
        return True, list_enrolled(dev, getpass.getuser())
    except Exception:
        return False, []


def refresh_dms_fprint() -> None:
    """Re-trigger Dux Shell's cached fprintd capability probe via IPC so Touch ID
    unlock works immediately on the very next screen lock without restarting DMS.
    """
    for val in ("false", "true"):
        try:
            sp.run(
                ["dms", "ipc", "call", "settings", "set", "enableFprint", val],
                stdout=sp.DEVNULL,
                stderr=sp.DEVNULL,
                timeout=3,
                check=False,
            )
        except Exception:
            break


def pick_default_finger(enrolled: list[str]) -> str:
    for fid, _label in FINGER_SLOTS:
        if fid not in enrolled:
            return fid
    return FINGER_SLOTS[0][0]


class TouchIdBackend:
    """Async GLib + D-Bus JSONL server spoken to by TouchIdSetup.qml."""

    def __init__(self, marker: Path, welcome: bool, sudo_enabled: bool) -> None:
        import dbus
        import dbus.mainloop.glib
        from gi.repository import GLib

        dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
        self.dbus = dbus
        self.GLib = GLib
        self.loop = GLib.MainLoop()
        self.bus = dbus.SystemBus()
        self.user = getpass.getuser()
        self.marker = marker
        self.welcome = welcome
        self.sudo_enabled = sudo_enabled

        self.dev_path = None
        self.dev_obj = None
        self.dev = None
        self.props = None

        self.claimed = False
        self.enrolling = False
        self.verifying = False
        self.active_finger = ""
        self.verify_selected_finger = ""
        self.stage = 0
        self.total_stages = 37
        self.edge_start = 22
        self.auth_pid: int | None = None
        self.auth_proc: sp.Popen | None = None
        self._stdin_buf = ""

        atexit.register(self.release_all)

    def emit(self, payload: dict) -> None:
        try:
            sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        except BrokenPipeError:
            self.quit()

    def touch_marker(self) -> None:
        try:
            self.marker.parent.mkdir(parents=True, exist_ok=True)
            self.marker.touch()
        except OSError:
            pass

    def enroll_auth_cached(self) -> bool:
        uname = self.bus.get_unique_name()
        if not uname:
            return False
        # NOTE: pkcheck's hand-rolled argv parser requires space-separated flags
        # (`--action-id <id>`), and exits 126 on `--action-id=<id>`.
        rc = sp.run(
            [
                "pkcheck",
                "--action-id",
                "net.reactivated.fprint.device.enroll",
                "--system-bus-name",
                uname,
            ],
            stdout=sp.DEVNULL,
            stderr=sp.DEVNULL,
            check=False,
        ).returncode
        return rc == 0

    def connect_device(self) -> bool:
        try:
            path, obj, dev, props = get_apple_device(self.bus)
        except Exception as exc:
            self.emit({"event": "unavailable", "message": str(exc)})
            return False

        if self.dev_path != path:
            self.dev_path = path
            self.dev_obj = obj
            self.dev = dev
            self.props = props
            self.bus.add_signal_receiver(
                self._on_enroll_status,
                signal_name="EnrollStatus",
                dbus_interface="net.reactivated.Fprint.Device",
                path=path,
            )
            self.bus.add_signal_receiver(
                self._on_verify_status,
                signal_name="VerifyStatus",
                dbus_interface="net.reactivated.Fprint.Device",
                path=path,
            )
            self.bus.add_signal_receiver(
                self._on_verify_finger_selected,
                signal_name="VerifyFingerSelected",
                dbus_interface="net.reactivated.Fprint.Device",
                path=path,
            )
            self.bus.add_signal_receiver(
                self._on_props_changed,
                signal_name="PropertiesChanged",
                dbus_interface="org.freedesktop.DBus.Properties",
                path=path,
            )
        return True

    def get_int_prop(self, name: str, default: int) -> int:
        try:
            return int(self.props.Get("net.reactivated.Fprint.Device", name))
        except Exception:
            return default

    def get_bool_prop(self, name: str, default: bool = False) -> bool:
        try:
            return bool(self.props.Get("net.reactivated.Fprint.Device", name))
        except Exception:
            return default

    def release_all(self) -> None:
        if self.dev is None:
            return
        if self.enrolling:
            try:
                self.dev.EnrollStop()
            except Exception:
                pass
            self.enrolling = False
        if self.verifying:
            try:
                self.dev.VerifyStop()
            except Exception:
                pass
            self.verifying = False
        if self.claimed:
            try:
                self.dev.Release()
            except Exception:
                pass
            self.claimed = False

    def send_overview(self, start_verify: bool = True) -> None:
        if not self.connect_device():
            return
        enrolled = list_enrolled(self.dev, self.user)
        slots = [
            {"id": fid, "label": label, "enrolled": fid in enrolled}
            for fid, label in FINGER_SLOTS
        ]
        self.emit(
            {
                "event": "state",
                "welcome": self.welcome,
                "sudo_enabled": self.sudo_enabled,
                "auth_cached": self.enroll_auth_cached(),
                "max_prints": MAX_SEP_PRINTS,
                "enrolled": enrolled,
                "default_finger": pick_default_finger(enrolled),
                "slots": slots,
            }
        )
        if start_verify and enrolled and not self.enrolling and self.auth_pid is None:
            self.start_passive_verify()

    def start_passive_verify(self) -> None:
        if self.dev is None or self.enrolling or self.verifying or self.auth_pid is not None:
            return
        try:
            if not self.claimed:
                self.dev.Claim(self.user)
                self.claimed = True
            self.verify_selected_finger = "any"
            self.dev.VerifyStart("any")
            self.verifying = True
        except Exception:
            self.release_all()

    def _rearm_passive_verify(self) -> bool:
        if not self.enrolling and self.auth_pid is None and self.dev is not None:
            try:
                enrolled = list_enrolled(self.dev, self.user)
                if enrolled:
                    self.start_passive_verify()
            except Exception:
                pass
        return False

    def run_with_enroll_auth(self, on_authorized) -> None:
        """Ensure net.reactivated.fprint.device.enroll is authorized via Polkit
        while our UI window is hidden and the sensor is unclaimed (so an already
        enrolled Touch ID finger OR password can satisfy Polkit cleanly).
        """
        if self.auth_pid is not None:
            return
        # Always release sensor before Polkit runs so pam_fprintd can also use Touch ID!
        self.release_all()

        if self.enroll_auth_cached():
            on_authorized()
            return

        self.emit({"event": "authorizing"})

        def _spawn_pkcheck() -> bool:
            uname = self.bus.get_unique_name()
            proc = sp.Popen(
                [
                    "pkcheck",
                    "--action-id",
                    "net.reactivated.fprint.device.enroll",
                    "--system-bus-name",
                    uname,
                    "--allow-user-interaction",
                ],
                stdout=sp.DEVNULL,
                stderr=sp.PIPE,
                text=True,
            )
            self.auth_proc = proc
            self.auth_pid = proc.pid

            def _on_done(_pid: int, wait_status: int) -> None:
                err_txt = ""
                if self.auth_proc is not None and self.auth_proc.stderr is not None:
                    try:
                        err_txt = self.auth_proc.stderr.read().strip()
                        self.auth_proc.stderr.close()
                    except Exception:
                        pass
                self.auth_proc = None
                self.auth_pid = None
                code = os.WEXITSTATUS(wait_status) if os.WIFEXITED(wait_status) else -1
                if code == 0:
                    on_authorized()
                else:
                    if code not in (1, 2) and err_txt:
                        self.emit({"event": "error", "message": f"Authentication error: {err_txt}"})
                    self.emit({"event": "auth_cancelled"})
                    self.send_overview(start_verify=True)

            self.GLib.child_watch_add(self.GLib.PRIORITY_DEFAULT, proc.pid, _on_done)
            return False

        # Give Wayland 70 ms to unmap our overlay before PolkitAuthModal opens and grabs focus.
        self.GLib.timeout_add(70, _spawn_pkcheck)

    def claim_with_retry(self, attempts: int = 25, delay_s: float = 0.1) -> None:
        """Claim the Touch ID device, waiting briefly if pam_fprintd from Polkit
        is still completing its ~630 ms post-match SEP template persistence.
        """
        last_exc: Exception | None = None
        for i in range(attempts):
            try:
                self.dev.Claim(self.user)
                self.claimed = True
                return
            except self.dbus.DBusException as exc:
                last_exc = exc
                name = exc.get_dbus_name() or ""
                msg = str(exc).lower()
                if ("alreadyinuse" in name.lower() or "already in use" in msg or "in progress" in msg) and i + 1 < attempts:
                    time.sleep(delay_s)
                    continue
                raise
        if last_exc is not None:
            raise last_exc

    def begin_enroll(self, finger: str, replace: bool = False) -> None:
        if finger not in FINGER_LABELS:
            finger = FINGER_SLOTS[0][0]

        def _after_auth() -> None:
            if not self.connect_device():
                return
            self.release_all()
            try:
                # fprintd requires Claim(user) BEFORE DeleteEnrolledFinger as well as EnrollStart.
                self.claim_with_retry()
                if replace:
                    enrolled_now = list_enrolled(self.dev, self.user)
                    if finger in enrolled_now:
                        self.dev.DeleteEnrolledFinger(finger)
                total = max(1, self.get_int_prop("num-enroll-stages", 37))
                self.total_stages = total
                self.edge_start = max(1, int(round(total * 0.60)))
                self.stage = 0
                self.active_finger = finger
                self.dev.EnrollStart(finger)
                self.enrolling = True
                self.emit(
                    {
                        "event": "enroll_started",
                        "finger": finger,
                        "label": FINGER_LABELS.get(finger, finger.replace("-", " ").title()),
                        "stage": 0,
                        "total": self.total_stages,
                        "edge_start": self.edge_start,
                        "finger_present": self.get_bool_prop("finger-present", False),
                        "finger_needed": self.get_bool_prop("finger-needed", True),
                    }
                )
            except Exception as exc:
                self.release_all()
                self.emit({"event": "error", "message": self._clean_dbus_err(exc)})
                self.send_overview(start_verify=True)

        self.run_with_enroll_auth(_after_auth)

    def delete_finger(self, finger: str) -> None:
        def _after_auth() -> None:
            if not self.connect_device():
                return
            self.release_all()
            try:
                # fprintd requires Claim(user) BEFORE DeleteEnrolledFinger(finger).
                self.claim_with_retry()
                self.dev.DeleteEnrolledFinger(finger)
                self.release_all()
                refresh_dms_fprint()
            except Exception as exc:
                self.release_all()
                self.emit({"event": "error", "message": self._clean_dbus_err(exc)})
            self.send_overview(start_verify=True)

        self.run_with_enroll_auth(_after_auth)

    def cancel_enroll(self) -> None:
        self.release_all()
        self.send_overview(start_verify=True)

    @staticmethod
    def _clean_dbus_err(exc: Exception) -> str:
        msg = str(exc)
        if ": " in msg:
            msg = msg.split(": ", 1)[1]
        return msg.strip() or "Touch ID operation failed."

    def _on_props_changed(self, iface: str, changed: dict, _invalidated: list) -> None:
        if iface != "net.reactivated.Fprint.Device":
            return
        if "finger-present" in changed or "finger-needed" in changed:
            fp = bool(changed["finger-present"]) if "finger-present" in changed else self.get_bool_prop("finger-present", False)
            fn = bool(changed["finger-needed"]) if "finger-needed" in changed else self.get_bool_prop("finger-needed", True)
            self.emit({"event": "sensor", "finger_present": fp, "finger_needed": fn})

    def _on_enroll_status(self, result: str, done: bool) -> None:
        if not self.enrolling:
            return
        res = str(result)
        is_done = bool(done)

        if res == "enroll-stage-passed":
            self.stage = min(self.total_stages, self.stage + 1)
            self.emit(
                {
                    "event": "stage_passed",
                    "stage": self.stage,
                    "total": self.total_stages,
                    "edge_start": self.edge_start,
                }
            )
            if is_done:
                self._finish_enroll_success()
            return

        if res == "enroll-completed":
            self.stage = self.total_stages
            self._finish_enroll_success()
            return

        if res in RETRY_MESSAGES and not is_done:
            self.emit({"event": "retry", "code": res, "message": RETRY_MESSAGES[res]})
            return

        # Fatal enrollment failure
        self.release_all()
        msg = FAIL_MESSAGES.get(res, f"Enrollment stopped ({res}). Please try again.")
        self.emit({"event": "enroll_failed", "code": res, "message": msg})
        self.send_overview(start_verify=True)

    def _finish_enroll_success(self) -> None:
        finger = self.active_finger
        self.release_all()
        self.touch_marker()
        refresh_dms_fprint()
        enrolled = list_enrolled(self.dev, self.user) if self.dev is not None else [finger]
        self.emit(
            {
                "event": "enroll_completed",
                "finger": finger,
                "label": FINGER_LABELS.get(finger, finger.replace("-", " ").title()),
                "enrolled": enrolled,
                "auth_cached": self.enroll_auth_cached(),
            }
        )

    def _on_verify_finger_selected(self, finger_name: str) -> None:
        self.verify_selected_finger = str(finger_name)

    def _on_verify_status(self, result: str, done: bool) -> None:
        if not self.verifying:
            return
        res = str(result)
        is_done = bool(done)
        if res == "verify-match":
            matched = self.verify_selected_finger
            enrolled = list_enrolled(self.dev, self.user) if self.dev is not None else []
            if (not matched or matched == "any") and len(enrolled) == 1:
                matched = enrolled[0]
            self.emit({"event": "verify_result", "matched": True, "finger": matched})
        elif res == "verify-no-match":
            self.emit({"event": "verify_result", "matched": False, "finger": ""})

        if is_done:
            self.release_all()
            self.GLib.timeout_add(650, self._rearm_passive_verify)

    def _on_stdin(self, fd: int, cond: int) -> bool:
        if cond & self.GLib.IO_IN:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                chunk = b""
            if not chunk:
                self.quit()
                return False
            self._stdin_buf += chunk.decode("utf-8", errors="replace")
            while "\n" in self._stdin_buf:
                line, self._stdin_buf = self._stdin_buf.split("\n", 1)
                line = line.strip()
                if line:
                    self.handle_cmd(line)
        if cond & (self.GLib.IO_HUP | self.GLib.IO_ERR):
            self.quit()
            return False
        return True

    def handle_cmd(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except Exception:
            return
        cmd = msg.get("cmd", "")
        if cmd == "init" or cmd == "overview":
            self.release_all()
            self.send_overview(start_verify=True)
        elif cmd == "enroll":
            self.begin_enroll(str(msg.get("finger", "")), replace=bool(msg.get("replace", False)))
        elif cmd == "delete":
            self.delete_finger(str(msg.get("finger", "")))
        elif cmd == "cancel_enroll":
            self.cancel_enroll()
        elif cmd == "dismiss_welcome":
            self.touch_marker()
            self.quit()
        elif cmd == "quit":
            self.quit()

    def quit(self) -> None:
        self.release_all()
        if self.loop.is_running():
            self.loop.quit()

    def run(self) -> int:
        signal.signal(signal.SIGTERM, lambda *_: self.quit())
        signal.signal(signal.SIGINT, lambda *_: self.quit())
        self.GLib.io_add_watch(
            sys.stdin.fileno(),
            self.GLib.IO_IN | self.GLib.IO_HUP | self.GLib.IO_ERR,
            self._on_stdin,
        )
        self.GLib.idle_add(lambda: (self.send_overview(start_verify=True), False)[1])
        self.loop.run()
        return 0


def launch_ui(args: argparse.Namespace) -> int:
    if args.welcome:
        if args.marker.exists():
            return 0
        for _ in range(45):
            ok, enrolled = sensor_ready_and_enrolled()
            if ok:
                if enrolled:
                    return 0
                break
            time.sleep(2)
        else:
            return 0

    qml_path = os.environ.get("OS_TOUCHID_QML") or str(Path(__file__).with_name("TouchIdSetup.qml"))
    env = os.environ.copy()
    env["OS_TOUCHID_PY"] = sys.executable
    env["OS_TOUCHID_SCRIPT"] = str(Path(__file__).resolve())
    env["OS_TOUCHID_WELCOME"] = "1" if args.welcome else "0"
    env["OS_TOUCHID_SUDO"] = "1" if args.sudo_enabled else "0"
    env["OS_TOUCHID_MARKER"] = str(args.marker)
    return sp.run(["quickshell", "--no-duplicate", "-p", qml_path], env=env, check=False).returncode


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--welcome", action="store_true", help="First-login non-blocking prompt")
    parser.add_argument("--sudo-enabled", action="store_true", help="Disclose sudo fingerprint auth")
    parser.add_argument("--backend", action="store_true", help="Internal JSONL D-Bus backend mode")
    parser.add_argument("--marker", type=Path, default=DEFAULT_MARKER)
    args = parser.parse_args()

    if args.backend:
        return TouchIdBackend(args.marker, args.welcome, args.sudo_enabled).run()
    return launch_ui(args)


if __name__ == "__main__":
    raise SystemExit(main())
