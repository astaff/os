"""Build-time PAM policy test against upstream aurora-touchid-rearm test rig."""
import unittest
import test_rearm as upstream


class Greeter(unittest.TestCase):
    setUp = upstream.RearmTest.setUp
    tearDown = upstream.RearmTest.tearDown
    drop_prints = upstream.RearmTest.drop_prints

    def test_first_login_greetd_ends_boot_wait(self):
        self.rig.env["AURORA_REARM_TEST_PEER"] = "0"
        self.drop_prints()
        self.rig.lock("required")
        # Mirrors NixOS greetd (`auth substack login`) with password-only login stack.
        login = self.rig.conf / "login"
        login.write_text(
            "\n".join(
                line
                for line in login.read_text().splitlines()
                if not line.endswith(" finger")
            )
            + "\n"
        )
        (self.rig.conf / "greetd").write_text("auth substack login\n")
        self.assertNotEqual(
            self.rig.authenticate("greetd", "wrong", finger="match"), 0
        )
        self.assertEqual(self.rig.state(), "required")
        self.assertEqual(
            self.rig.authenticate("greetd", "right", rhost="192.0.2.1"), 0
        )
        self.assertEqual(self.rig.state(), "required")
        self.assertEqual(self.rig.authenticate("greetd", "right"), 0)
        self.assertEqual(self.rig.state(), "boot-wait-ended")


if __name__ == "__main__":
    unittest.main()
