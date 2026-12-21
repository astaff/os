"""Synthetic files in the format written by Hex's meeting/audio_writer.rs."""
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import meeting


def wave(samples, declared=None, rate=16000):
    count = len(samples) * 4 if declared is None else declared
    header = struct.pack("<4sI8sIHHIIHH4sI", b"RIFF", 36 + count, b"WAVEfmt ",
                         16, 3, 1, rate, rate * 4, 4, 32, b"data", count)
    return header + struct.pack(f"<{len(samples)}f", *samples)


class MeetingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.directory = self.root / "fixture"
        self.directory.mkdir()
        self.doc = {"title": "private meeting", "status": "complete", "created_at_ms": 5,
                    "microphone": {}, "system": {}}
        self.mic = self.directory / "microphone.wav"
        self.system = self.directory / "system.wav"
        self.save()

    def save(self):
        (self.directory / "manifest.json").write_text(json.dumps(self.doc))

    def test_independent_tracks(self):
        self.doc["system"] = {"first_arrival_us": 31000}
        self.doc["microphone"] = {"gaps": [{"start_ms": 4000, "duration_ms": 2000}],
                                  "dropped_packets": 2, "warning": "digital_silence",
                                  "first_arrival_us": 63000}
        self.save()
        # A run across a chunk boundary, signed zero, and a shorter run at EOF.
        self.mic.write_bytes(wave([0.1] * 64000 + [-0.0] * 32000 + [0.1] + [0.0] * 8000))
        self.system.write_bytes(wave([1e-20, float("nan"), float("inf")]))
        result = meeting.report(self.directory)
        mic, system = result["microphone"], result["system"]
        self.assertEqual(mic["longest_zero_ms"], 2000)
        self.assertEqual(mic["longest_zero_start_ms"], 4000)
        self.assertEqual(mic["zero_ms"], 2500)
        self.assertEqual(mic["reported_gaps"], self.doc["microphone"]["gaps"])
        self.assertEqual(mic["first_arrival_us"], 63000)
        self.assertEqual(result["microphone_start_offset_us"], 32000)
        self.assertEqual(mic["dropped_packets"], 2)
        self.assertEqual(mic["warning"], "digital_silence")
        self.assertEqual(system["invalid_samples"], 2)
        self.assertEqual(system["reported_gaps"], [])
        self.assertIsNone(system["longest_zero_start_ms"])
        self.assertNotIn("private meeting", str(result))

    def test_first_packet_offset_without_packet_loss(self):
        for mic, remote, expected in ((12000, 18000, -6000), (0, 0, 0),
                                      (None, 2, None), ("missing", 10, None)):
            with self.subTest(mic=mic, remote=remote):
                self.doc["microphone"]["first_arrival_us"] = mic
                self.doc["system"]["first_arrival_us"] = remote
                self.save()
                result = meeting.report(self.directory)
                self.assertEqual(result.get("microphone_start_offset_us"), expected)

    def test_live_header_lag_bounded_tail_and_stall(self):
        self.doc["status"] = "recording"
        self.save()
        self.system.write_bytes(wave([0.2] * 16000 + [0] * 48000, declared=0))
        self.mic.write_bytes(wave([0.2] * 16000, declared=0))
        progress = {}
        with patch.object(meeting.time, "monotonic", side_effect=[0, 0, 3.5, 3.5]):
            a = meeting.report(self.directory, progress)
            with self.mic.open("ab") as stream:
                stream.write(struct.pack("<f", 0.25))
            b = meeting.report(self.directory, progress)
        self.assertEqual(a["system"]["duration_ms"], 4000)
        self.assertEqual(a["system"]["scanned_ms"], 3000)
        self.assertEqual(a["system"]["longest_zero_start_ms"], 1000)
        self.assertTrue(a["system"]["all_zero"])
        self.assertEqual(b["system"]["stalled_ms"], 3500)
        self.assertNotIn("stalled_ms", b["microphone"])

    def test_bad_track_does_not_hide_the_other(self):
        self.mic.write_bytes(wave([0.5])[:-1])
        self.system.write_bytes(wave([0.5]))
        self.doc["system"] = {"samples": 2}
        self.save()
        result = meeting.report(self.directory)
        self.assertIn("incomplete", result["microphone"]["error"])
        self.assertIn("frame count", result["system"]["error"])
        self.system.write_bytes(wave([]))
        self.mic.write_bytes(b"not a wave")
        self.doc["system"] = {}
        self.save()
        result = meeting.report(self.directory)
        self.assertIn("header", result["microphone"]["error"])
        self.assertIn("no audio", result["system"]["error"])

    def test_no_arbitrary_paths(self):
        self.mic.write_bytes(wave([0.2]))
        self.system.symlink_to(self.mic)
        self.doc["system"] = {"file": "../fixture/microphone.wav"}
        self.save()
        self.assertIn("unavailable", meeting.report(self.directory)["system"]["error"])
        self.system.unlink()
        self.assertIn("unavailable", meeting.report(self.directory)["system"]["error"])

    def test_latest(self):
        for subdir, body in (("active", '{"created_at_ms":6,"status":"recording"}'),
                             ("bad", "{"), ("old", '{"status":"complete","created_at_ms":1}')):
            (self.root / subdir).mkdir()
            (self.root / subdir / "manifest.json").write_text(body)
        self.assertEqual(meeting.latest(self.root, False), self.directory)
        self.assertEqual(meeting.latest(self.root, True), self.root / "active")
