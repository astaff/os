"""Unit tests for Touch ID desktop onboarding (`python3 -B -m unittest discover -s system/touchid`)."""
import importlib.util
import os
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


class SetupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.marker = Path(tmp.name) / "offered"
        for name, result in (("ready", True), ("dialog", 0), ("enroll", True), ("fingers", [])):
            p = patch.object(ui, name, return_value=result)
            setattr(self, name, p.start())
            self.addCleanup(p.stop)

    def test_consent_enrolls_right_index_finger(self):
        ui.offer(self.marker, True, False)
        self.enroll.assert_called_once_with("right-index-finger")
        self.assertTrue(self.marker.exists())
        self.assertNotIn("sudo", self.dialog.call_args_list[0].args[1])

    def test_explicit_sudo_disclosure(self):
        ui.offer(self.marker, True, True)
        self.assertIn("sudo", self.dialog.call_args_list[0].args[1])

    def test_later_suppresses_welcome_but_allows_manual(self):
        self.dialog.return_value = 1
        ui.offer(self.marker, True, True)
        ui.offer(self.marker, True, True)
        self.enroll.assert_not_called()
        self.dialog.assert_called_once()
        self.dialog.return_value = 0
        ui.offer(self.marker, False, True)
        self.enroll.assert_called_once_with("right-index-finger")

    def test_no_sensor_skips_quietly_on_welcome(self):
        self.ready.return_value = False
        with patch.object(ui.time, "sleep"):
            ui.offer(self.marker, True, True)
        self.dialog.assert_not_called()
        self.enroll.assert_not_called()
        self.assertFalse(self.marker.exists())

    def test_sensor_disappears_before_enroll(self):
        self.ready.side_effect = [True, True, False]
        ui.offer(self.marker, True, True)
        self.enroll.assert_not_called()
        self.assertFalse(self.marker.exists())

    def test_existing_prints_skip_welcome_and_offer_next_finger_manually(self):
        self.fingers.return_value = ["right-index-finger"]
        ui.offer(self.marker, True, True)
        self.dialog.assert_not_called()
        self.enroll.assert_not_called()
        ui.offer(self.marker, False, True)
        self.enroll.assert_called_once_with("left-index-finger")

    def test_cancelled_enrollment_leaves_marker_unset(self):
        self.enroll.return_value = False
        ui.offer(self.marker, True, True)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.dialog.call_args.args[0], "warning")

    def test_dialog_error_leaves_marker_unset(self):
        self.dialog.return_value = 5
        ui.offer(self.marker, True, True)
        self.assertFalse(self.marker.exists())
        self.enroll.assert_not_called()


class EnrollmentSubprocessTests(unittest.TestCase):
    def test_enroll_subprocess_and_verification(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            panel = root / "zenity"
            tool = root / "fprintd-enroll"
            panel.write_text("#!/bin/sh\nexec cat > /dev/null\n")
            panel.chmod(0o700)
            with patch.dict(os.environ, PATH=f"{d}:{os.environ.get('PATH', '')}"):
                for status, found, expected in [
                    (0, ["right-index-finger"], True),
                    (0, [], False),
                    (1, ["right-index-finger"], False),
                ]:
                    tool.write_text(
                        f"#!/bin/sh\ntest \"$*\" = '-f right-index-finger' || exit 98\nexit {status}\n"
                    )
                    tool.chmod(0o700)
                    with patch.object(ui, "fingers", return_value=found):
                        self.assertIs(ui.enroll("right-index-finger"), expected)

    def test_dbus_device_filter(self):
        service = MagicMock()
        fake_dbus = MagicMock()
        fake_dbus.DBusException = type("DBusError", (Exception,), {})
        fake_dbus.Interface.return_value = service
        with patch.dict(sys.modules, dbus=fake_dbus):
            for devices in ([], ["/one", "/two"]):
                service.GetDevices.return_value = devices
                with self.assertRaises(RuntimeError):
                    ui.fingers()
            service.GetDevices.return_value = ["/one"]
            service.Get.return_value = "External USB fingerprint reader"
            with self.assertRaises(RuntimeError):
                ui.fingers()
            service.Get.return_value = "Apple Secure Enclave Touch ID sensor"
            service.ListEnrolledFingers.return_value = ["right-index-finger"]
            self.assertEqual(ui.fingers(), ["right-index-finger"])
            err = fake_dbus.DBusException()
            err.get_dbus_name = lambda: "net.reactivated.Fprint.Error.NoEnrolledPrints"
            service.ListEnrolledFingers.side_effect = err
            self.assertEqual(ui.fingers(), [])


if __name__ == "__main__":
    unittest.main()
