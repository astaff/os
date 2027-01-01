"""Unit tests for Touch ID desktop onboarding & D-Bus backend (`python3 -B -m unittest discover -s system/touchid`)."""
from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("touchid_setup", HERE / "setup.py")
assert spec and spec.loader
ui = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ui)


class LauncherGatingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.marker = Path(tmp.name) / "offered"

    def _args(self, welcome: bool = True, sudo: bool = True) -> argparse.Namespace:
        return argparse.Namespace(
            welcome=welcome,
            sudo_enabled=sudo,
            backend=False,
            marker=self.marker,
        )

    def test_welcome_launches_quickshell_with_env_when_unenrolled(self):
        with (
            patch.object(ui, "sensor_ready_and_enrolled", return_value=(True, [])),
            patch.object(ui.sp, "run", return_value=MagicMock(returncode=0)) as run_mock,
        ):
            rc = ui.launch_ui(self._args(welcome=True, sudo=True))
            self.assertEqual(rc, 0)
            run_mock.assert_called_once()
            cmd = run_mock.call_args.args[0]
            env = run_mock.call_args.kwargs["env"]
            self.assertEqual(cmd[:3], ["quickshell", "--no-duplicate", "-p"])
            self.assertTrue(cmd[3].endswith("TouchIdSetup.qml"))
            self.assertEqual(env["OS_TOUCHID_WELCOME"], "1")
            self.assertEqual(env["OS_TOUCHID_SUDO"], "1")
            self.assertEqual(env["OS_TOUCHID_MARKER"], str(self.marker))

    def test_welcome_skips_when_marker_exists_but_manual_still_opens(self):
        self.marker.write_text("")
        with (
            patch.object(ui, "sensor_ready_and_enrolled", return_value=(True, [])),
            patch.object(ui.sp, "run", return_value=MagicMock(returncode=0)) as run_mock,
        ):
            self.assertEqual(ui.launch_ui(self._args(welcome=True)), 0)
            run_mock.assert_not_called()
            self.assertEqual(ui.launch_ui(self._args(welcome=False, sudo=False)), 0)
            run_mock.assert_called_once()
            self.assertEqual(run_mock.call_args.kwargs["env"]["OS_TOUCHID_WELCOME"], "0")
            self.assertEqual(run_mock.call_args.kwargs["env"]["OS_TOUCHID_SUDO"], "0")

    def test_welcome_skips_when_prints_already_enrolled(self):
        with (
            patch.object(ui, "sensor_ready_and_enrolled", return_value=(True, ["right-index-finger"])),
            patch.object(ui.sp, "run", return_value=MagicMock(returncode=0)) as run_mock,
        ):
            self.assertEqual(ui.launch_ui(self._args(welcome=True)), 0)
            run_mock.assert_not_called()

    def test_welcome_skips_quietly_when_sensor_unavailable(self):
        with (
            patch.object(ui, "sensor_ready_and_enrolled", return_value=(False, [])),
            patch.object(ui.time, "sleep"),
            patch.object(ui.sp, "run") as run_mock,
        ):
            self.assertEqual(ui.launch_ui(self._args(welcome=True)), 0)
            run_mock.assert_not_called()
            self.assertFalse(self.marker.exists())


class DeviceValidationTests(unittest.TestCase):
    def test_apple_device_filter_and_enrolled_list(self):
        service = MagicMock()
        fake_dbus = MagicMock()
        fake_dbus.DBusException = type("DBusError", (Exception,), {})
        fake_dbus.Interface.return_value = service
        bus = MagicMock()
        with patch.dict(sys.modules, dbus=fake_dbus):
            for devices in ([], ["/one", "/two"]):
                service.GetDevices.return_value = devices
                with self.assertRaises(RuntimeError):
                    ui.get_apple_device(bus)

            service.GetDevices.return_value = ["/dev0"]
            service.Get.return_value = "External USB fingerprint reader"
            with self.assertRaises(RuntimeError):
                ui.get_apple_device(bus)

            service.Get.return_value = "Apple secure enclave fingerprint sensor"
            path, _obj, dev, _props = ui.get_apple_device(bus)
            self.assertEqual(path, "/dev0")

            service.ListEnrolledFingers.return_value = ["right-index-finger"]
            self.assertEqual(ui.list_enrolled(dev, "astaff"), ["right-index-finger"])

            err = fake_dbus.DBusException()
            err.get_dbus_name = lambda: "net.reactivated.Fprint.Error.NoEnrolledPrints"
            service.ListEnrolledFingers.side_effect = err
            self.assertEqual(ui.list_enrolled(dev, "astaff"), [])

    def test_pick_default_finger_progression(self):
        self.assertEqual(ui.pick_default_finger([]), "right-index-finger")
        self.assertEqual(ui.pick_default_finger(["right-index-finger"]), "left-index-finger")
        all_five = [fid for fid, _ in ui.FINGER_SLOTS]
        self.assertEqual(ui.pick_default_finger(all_five), "right-index-finger")


class BackendStateMachineTests(unittest.TestCase):
    def _make_backend(self, marker: Path):
        fake_dbus = MagicMock()
        fake_dbus.DBusException = type("DBusError", (Exception,), {})
        fake_dbus_glib = MagicMock()
        fake_gi = MagicMock()
        fake_glib = MagicMock()
        fake_gi_repo = MagicMock(GLib=fake_glib)

        bus = MagicMock()
        bus.get_unique_name.return_value = ":1.77"
        fake_dbus.SystemBus.return_value = bus

        with patch.dict(
            sys.modules,
            {
                "dbus": fake_dbus,
                "dbus.mainloop": MagicMock(glib=fake_dbus_glib),
                "dbus.mainloop.glib": fake_dbus_glib,
                "gi": fake_gi,
                "gi.repository": fake_gi_repo,
            },
        ):
            backend = ui.TouchIdBackend(marker, welcome=True, sudo_enabled=True)

        events: list[dict] = []
        backend.emit = events.append
        return backend, events, fake_glib

    def test_polkit_unmaps_window_and_releases_sensor_before_pkcheck(self):
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d) / "offered"
            backend, events, fake_glib = self._make_backend(marker)
            dev = MagicMock()
            props = MagicMock()
            props.Get.side_effect = lambda _iface, key: 37 if key == "num-enroll-stages" else False
            backend.dev_path = "/dev0"
            backend.dev = dev
            backend.props = props
            backend.claimed = True
            backend.verifying = True

            # Polkit not cached yet -> must release sensor, emit authorizing, then spawn pkcheck after timeout
            with (
                patch.object(backend, "enroll_auth_cached", return_value=False),
                patch.object(backend, "connect_device", return_value=True),
                patch.object(ui, "list_enrolled", return_value=[]),
                patch.object(ui.sp, "Popen", return_value=MagicMock(pid=4321)) as popen_mock,
            ):
                backend.begin_enroll("right-index-finger")
                dev.VerifyStop.assert_called_once()
                dev.Release.assert_called_once()
                self.assertEqual(events[-1], {"event": "authorizing"})

                # Fire the 70ms Wayland unmap timer callback
                timeout_cb = fake_glib.timeout_add.call_args.args[1]
                timeout_cb()
                popen_mock.assert_called_once()
                pk_argv = popen_mock.call_args.args[0]
                self.assertIn("--allow-user-interaction", pk_argv)
                # pkcheck rejects `--flag=value` with exit code 126; assert space-separated flags
                for arg in pk_argv:
                    self.assertNotIn("=", arg)

                # Simulate successful Polkit auth (wait_status = 0)
                child_cb = fake_glib.child_watch_add.call_args.args[2]
                child_cb(4321, 0)
                dev.Claim.assert_called_once()
                dev.EnrollStart.assert_called_once_with("right-index-finger")
                self.assertEqual(events[-1]["event"], "enroll_started")
                self.assertEqual(events[-1]["finger"], "right-index-finger")
                self.assertEqual(events[-1]["stage"], 0)
                self.assertNotIn("total", events[-1])
                self.assertNotIn("edge_start", events[-1])

    def test_stage_progression_retry_and_completion_marker(self):
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d) / "offered"
            backend, events, _glib = self._make_backend(marker)
            dev = MagicMock()
            backend.dev = dev
            backend.claimed = True
            backend.enrolling = True
            backend.active_finger = "right-index-finger"

            backend._on_enroll_status("enroll-stage-passed", False)
            self.assertEqual(events[-1], {"event": "stage_passed", "stage": 1})

            # Verify stage count is uncapped (never clamped to 37)
            backend.stage = 37
            backend._on_enroll_status("enroll-stage-passed", False)
            self.assertEqual(events[-1], {"event": "stage_passed", "stage": 38})

            backend._on_enroll_status("enroll-swipe-too-short", False)
            self.assertEqual(events[-1]["event"], "retry")
            self.assertIn("brief", events[-1]["message"])

            with (
                patch.object(ui, "list_enrolled", return_value=["right-index-finger"]),
                patch.object(backend, "enroll_auth_cached", return_value=True),
                patch.object(ui, "refresh_dms_fprint") as dms_refresh_mock,
            ):
                backend._on_enroll_status("enroll-completed", True)

            dms_refresh_mock.assert_called_once()
            self.assertTrue(marker.exists())
            self.assertFalse(backend.enrolling)
            self.assertFalse(backend.claimed)
            self.assertEqual(backend.stage, 38)
            self.assertEqual(events[-1]["event"], "enroll_completed")
            self.assertEqual(events[-1]["enrolled"], ["right-index-finger"])

    def test_redo_and_remove_claim_before_delete_and_retry_busy_sensor(self):
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d) / "offered"
            backend, events, _glib = self._make_backend(marker)
            call_order: list[str] = []

            busy_err = backend.dbus.DBusException("Device already in use by another user")
            busy_err.get_dbus_name = lambda: "net.reactivated.Fprint.Error.AlreadyInUse"

            dev = MagicMock()
            claim_attempts = {"n": 0}

            def _claim(user: str) -> None:
                claim_attempts["n"] += 1
                if claim_attempts["n"] == 1:
                    raise busy_err
                call_order.append(f"Claim:{user}")

            dev.Claim.side_effect = _claim
            dev.DeleteEnrolledFinger.side_effect = lambda f: call_order.append(f"Delete:{f}")
            dev.EnrollStart.side_effect = lambda f: call_order.append(f"EnrollStart:{f}")
            dev.Release.side_effect = lambda: call_order.append("Release")

            props = MagicMock()
            props.Get.side_effect = lambda _iface, key: 37 if key == "num-enroll-stages" else False
            backend.dev_path = "/dev0"
            backend.dev = dev
            backend.props = props

            with (
                patch.object(backend, "enroll_auth_cached", return_value=True),
                patch.object(backend, "connect_device", return_value=True),
                patch.object(ui, "list_enrolled", return_value=["right-index-finger"]),
                patch.object(ui, "refresh_dms_fprint") as refresh_mock,
                patch.object(ui.time, "sleep"),
            ):
                # 1. Test Remove (delete_finger): must retry AlreadyInUse, Claim BEFORE Delete, then Release
                backend.delete_finger("right-index-finger")
                self.assertEqual(
                    call_order[:3],
                    [f"Claim:{backend.user}", "Delete:right-index-finger", "Release"],
                )
                refresh_mock.assert_called_once()

                # 2. Test Redo (begin_enroll with replace=True): must Claim BEFORE Delete AND EnrollStart
                call_order.clear()
                backend.release_all()
                call_order.clear()
                backend.begin_enroll("right-index-finger", replace=True)
                self.assertEqual(
                    call_order,
                    [
                        f"Claim:{backend.user}",
                        "Delete:right-index-finger",
                        "EnrollStart:right-index-finger",
                    ],
                )
                self.assertEqual(events[-1]["event"], "enroll_started")
                self.assertNotIn("total", events[-1])
                self.assertNotIn("edge_start", events[-1])

    def test_qml_ui_contract(self):
        qml = (HERE / "TouchIdSetup.qml").read_text(encoding="utf-8")
        for needle in (
            "WlrLayershell.namespace",
            'case "authorizing":',
            "Lift Your Finger",
            "Hold Steady",
            "ridgeCanvas",
            "Captures recorded: ",
            "root.stage >= 4",
            "onStageChanged:",
            "onFingerPresentChanged:",
            "onFlashModeChanged:",
        ):
            self.assertIn(needle, qml)

        for forbidden in (
            "totalStages",
            "edgeStart",
            "smoothProgress",
            "pctDone",
            "% complete",
            "STEP 1 OF 2",
            "STEP 2 OF 2",
            "/ 37",
            '"Scan " + root.stage',
        ):
            self.assertNotIn(forbidden, qml)


if __name__ == "__main__":
    unittest.main()
