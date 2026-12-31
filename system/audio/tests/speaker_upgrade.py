"""Run inside the pinned Aurora source tree with no network or hardware."""
import json
from pathlib import Path
import plistlib
import runpy
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path("packaging/upgrade").resolve()))
from aurora_speaker_upgrade import collect, ipsw, upgrade
from aurora_speaker_upgrade.asahi_firmware import audio_tuning as audio
from aurora_speaker_upgrade.asahi_firmware import buzzkill_matrix, lsm2_lattice

stage = runpy.run_path(sys.argv.pop(1))["stage"]
BUILD = ipsw.pin()[1][0][0]


def fake_volume(_volume, acoustic, root):
    def write(path, data):
        full = Path(root) / path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(plistlib.dumps(data))

    write(collect.SYSTEM_VERSION, {"ProductBuildVersion": BUILD})
    tunings = Path(collect.TUNINGS)
    write(tunings / audio.DATABASE, {f"AID{acoustic}": {}})
    write(tunings / audio.config_name(acoustic), {})
    write(tunings / f"AID{acoustic}/example.plist", {})


class OfflineTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.directory = self.root / "apple/audio-tuning"
        self.identity = SimpleNamespace(board="j616c", target_type=b"J616cAP",
                                        serial=b"fixture", unit=audio.unit_id(b"fixture"),
                                        acoustic=35, acoustic_raw=struct.pack("<I", 35), spts=b"sample")
        self.args = SimpleNamespace(at_boot=True, force=False, ipsw=None, scratch=tmp.name,
                                    chosen=str(self.root / "chosen"), installer_dirs=[str(self.directory)])
        # Exercise the real collector, manifest, bounded file reader, speaker
        # selection and acquire(). Only the Mac, network and DSP are synthetic.
        probe = collect.FakeRun(self.identity, "HOST", 3)
        lattice = struct.pack(f"<{lsm2_lattice.ENTRIES}Q", *range(1, lsm2_lattice.ENTRIES),
                              lsm2_lattice.FINAL_END)
        matrix = struct.pack("<20f", 0, 1, 1, 0, 0, 0, 0, 1, 0, 0, 1, 0, 1, 0, 0, 1, 1, 0, 0, 0)
        with (patch.object(ipsw, "open_system", return_value=(
                None, SimpleNamespace(fetched=0), BUILD, "fixture")),
              patch.object(collect, "stage", fake_volume),
              patch.object(audio, "probe", return_value=(self.identity.acoustic_raw, b"sample")),
              patch.object(audio, "probe_identity", return_value=("j616c", self.identity.unit)),
              patch("subprocess.run", probe),
              patch.object(lsm2_lattice, "read", return_value=lattice),
              patch.object(buzzkill_matrix, "read", return_value=matrix)):
            stage(self.root, self.root, None)

    def test_reverified_bundle(self):
        with patch.object(upgrade, "from_ipsw", side_effect=AssertionError("unexpected download")):
            bundle, info = upgrade.acquire(self.identity, self.args)
        self.assertIn(audio.BUZZKILL, bundle)
        self.assertEqual(info["source"], "macos-installer")
        self.assertEqual(info["macos_build"], BUILD)
        self.assertEqual(info["speaker_id"], 3)
        self.assertFalse((self.root / "state.json").exists())
        with self.assertRaisesRegex(ValueError, "already exists"):
            stage(self.root, self.root, None)

    def test_old_firstboot_marker_is_not_a_switch(self):
        store = upgrade.Store(str(self.root))
        record = {"source": "macos-installer", "switched": True}
        store.save(record)
        self.assertFalse(store.state().get("switched"))
        self.assertEqual(json.loads(Path(store.state_path).read_text()), record)
        record["digest"] = "verified"
        store.save(record)
        self.assertEqual(store.state(), record)

    def expect_online(self):
        with (patch.object(upgrade, "from_ipsw", side_effect=upgrade.Unreachable("offline")),
              self.assertRaises(upgrade.Unreachable)):
            upgrade.acquire(self.identity, self.args)

    def test_offline_boot_defers_to_retry_timer(self):
        self.args.installer_dirs = []
        with (patch.object(upgrade, "from_ipsw", side_effect=upgrade.Unreachable("offline")) as fetch,
              self.assertRaises(upgrade.Unreachable)):
            upgrade.acquire_waiting(self.identity, self.args, upgrade.NET_WAIT_S,
                                    sleep=lambda _: self.fail("boot polled for the network"))
        fetch.assert_called_once()

    def test_corrupt_data_and_manifest(self):
        path = self.directory / "AID35/example.plist"
        path.write_bytes(b"x" * path.stat().st_size)
        self.expect_online()
        (self.directory / audio.MANIFEST).write_text("{")
        self.expect_online()

    def test_stale_identity_or_unpinned_release(self):
        path = self.directory / audio.MANIFEST
        original = json.loads(path.read_bytes())
        for key, value in (("unit_id", "a" * 64), ("board", "j616s"),
                           ("macos_build", "unknown"), ("macos_build", [BUILD]), ("acoustic_id", 37)):
            with self.subTest(key=key):
                path.write_text(json.dumps({**original, key: value}))
                self.expect_online()
        path.write_text(json.dumps(original))
        self.identity.spts = b"different"
        self.expect_online()
        self.identity.spts = b"sample"
        Path(self.args.chosen).write_bytes(struct.pack(">I", 5))
        self.expect_online()

    def test_short_presets_and_manual_runs_use_restore_image(self):
        with patch.object(collect.lsm2_fill, "needs_fill", return_value=True):
            self.expect_online()
        self.args.force = True
        self.expect_online()
        self.args.force = False
        self.args.at_boot = False
        self.expect_online()


if __name__ == "__main__":
    unittest.main()
