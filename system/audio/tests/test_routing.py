"""Policy command validation on snapshots. No client connects to a graph."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import os_audio as audio


def node(key, name, kind, **props):
    return {"type": "PipeWire:Interface:Node", "id": key, "info": {
        "props": {"node.name": name, "media.class": kind, **props}, "state": "running"}}


def link(src, dst):
    return {"type": "PipeWire:Interface:Link", "info": {
        "output-node-id": src, "input-node-id": dst, "state": "active"}}


A = "bluez_output.AA_BB_CC_DD_EE_FF.1"
B = "bluez_output.00_11_22_33_44_55.2"


class RoutingTest(unittest.TestCase):
    def setUp(self):
        self.nodes = [
            node(1, audio.MIC, "Audio/Source"), node(2, A, "Audio/Sink"),
            node(3, B, "Audio/Sink"), node(4, "bluez_input.aa:bb:cc:dd:ee:ff",
                                         "Audio/Source", **{"bluez5.loopback": True}),
            node(5, "bluez_input.00_11_22_33_44_55.0", "Audio/Source/Internal",
                 **{"bluez5.loopback": False}),
        ]

    def test_only_named_bluetooth_pair(self):
        graph = audio.Graph(self.nodes)
        self.assertEqual(graph.headset_output(None), A)
        for current in (B, audio.HOLD):
            graph.meta["default.audio.sink"] = {"name": current}
            with self.assertRaises(ValueError):
                graph.headset_output(None)
            self.assertEqual(graph.headset_output(A), A)
        with self.assertRaises(ValueError):
            graph.headset_output(B)
        self.nodes.append(node(6, "bluez_input.00:11:22:33:44:55", "Audio/Source",
                               **{"bluez5.loopback": "true"}))
        graph = audio.Graph(self.nodes)
        with self.assertRaises(ValueError):
            graph.headset_output(None)
        graph.meta["default.audio.sink"] = {"name": B}
        self.assertEqual(graph.headset_output(None), B)
        self.assertEqual(graph.headset_output(A), A)
        graph.meta[audio.AUTOSWITCH] = False
        with self.assertRaisesRegex(ValueError, "disabled"):
            graph.headset_output(None)

    def test_failed_selection_never_changes_anything(self):
        with patch.object(audio, "command") as command:
            for mode, arg in (("output", "missing"), ("headset", B)):
                with self.assertRaises(ValueError):
                    audio.route(audio.Graph(self.nodes), mode, arg)
            command.assert_not_called()

    def test_desk_preserves_output_and_mute(self):
        self.nodes[3]["info"]["params"] = {"Props": [{"mute": True}]}
        graph = audio.Graph(self.nodes)
        graph.meta["default.audio.source"] = {"name": graph.nodes[4]["name"]}
        with patch.object(audio, "command") as command:
            audio.route(graph, "desk", None)
            calls = [call.args for call in command.call_args_list]
        self.assertEqual(calls[0], ("wpctl", "set-mute", "1", "1"))
        self.assertEqual(calls[1][2:5], ("os-audio", "0", "os.audio.mode"))
        self.assertEqual(json.loads(calls[1][5])["name"], "desk")
        self.assertEqual(calls[2][4], "default.configured.audio.source")
        self.assertEqual(json.loads(calls[2][5]), {"name": audio.MIC})
        self.assertEqual(len(calls), 3)

    def test_per_app_routes_and_monitor_health(self):
        graph = audio.Graph(self.nodes + [
            node(6, "remote", "Stream/Output/Audio",
                 **{"client.id": "7", "application.name": "Call"}),
            {"type": "PipeWire:Interface:Client", "id": 7,
             "info": {"props": {"application.process.binary": "example-call"}}},
            node(8, "wrong-microphone", "Stream/Input/Audio"), link(4, 8),
            node(9, audio.MONITOR + "-1", "Stream/Input/Audio"), link(6, 9),
            node(10, audio.MONITOR + "-2", "Stream/Input/Audio"),
            node(11, "meter", "Stream/Input/Audio", **{"stream.capture.sink": True}),
            {"type": "PipeWire:Interface:Node", "info": None},
        ])
        graph.meta["default.audio.source"] = {"name": audio.MIC}
        summary = graph.summary()
        self.assertEqual(summary["playing_apps"], ["example-call"])
        self.assertEqual(summary["hex_system"], ["remote"])
        self.assertEqual(len(summary["recording"]), 1)
        self.assertIn("wrong-microphone is not linked to the default microphone", summary["issues"])
        self.assertIn(audio.MONITOR + "-2 has no running feed", summary["issues"])

    def test_exact_monitor_names(self):
        for suffix in ("", "-12"):
            self.assertTrue(audio.hex_monitor(audio.MONITOR + suffix))
        for suffix in ("-", "-1wrong", "-another-app", "x", "-٣"):
            self.assertFalse(audio.hex_monitor(audio.MONITOR + suffix))

    def test_active_mics_resolve_the_automatic_route(self):
        streams = self.nodes + [
            node(6, audio.CAPTURE, "Stream/Input/Audio"), link(4, 6),
            node(7, "hex", "Stream/Input/Audio"), link(1, 7),
            node(8, "browser", "Stream/Input/Audio"),
            node(9, "sgv2.mic.j616", "Audio/Source"),
            node(10, "monitor", "Stream/Input/Audio", **{"stream.capture.sink": True}),
            link(9, 10),
        ]

        def multiple(*extra):
            result = audio.Graph(streams + list(extra)).summary()
            return any("multiple microphone paths" in issue for issue in result["issues"])

        paused = link(9, 8)
        paused["info"]["state"] = "paused"
        self.assertFalse(multiple(paused))
        self.assertFalse(multiple(link(1, 8)))
        self.assertFalse(multiple(link(4, 8)))  # Same mic, direct path.
        self.assertTrue(multiple(link(9, 8)))

    def test_bluetooth_loopback_is_not_proof_of_transport(self):
        self.nodes[3]["info"]["props"].update({"node.link-group": "bluetooth", "device.id": "8"})
        self.nodes.extend([
            node(7, "bluez_capture_internal.AA:BB:CC:DD:EE:FF", "Stream/Input/Audio/Internal"),
            {"type": "PipeWire:Interface:Device", "id": 8,
             "info": {"params": {"Profile": [{"name": "headset-head-unit-msbc"}]}}},
            node(9, "bluez_input.AA_BB_CC_DD_EE_FF.0", "Audio/Source/Internal"),
        ])
        graph = audio.Graph(self.nodes)
        self.assertEqual(graph.nodes[4]["profile"], "headset-head-unit-msbc")
        self.assertTrue(any("transport" in item for item in graph.summary()["issues"]))
        self.nodes.append(link(9, 7))
        self.assertFalse(any("transport" in item for item in audio.Graph(self.nodes).summary()["issues"]))

    def test_read_only_hex_check(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(audio.meeting, "hex_dir", return_value=Path(tmp)), \
                patch.object(audio, "snapshot", return_value=audio.Graph(self.nodes)):
            saved = '{"microphone":"private device","avoid_bluetooth_microphone":true}'
            path = Path(tmp) / "settings.json"
            path.write_text(saved)
            result = audio.diagnostics()
            self.assertIn("Hex has a fixed microphone", result["issues"])
            self.assertNotIn("private device", str(result))
            self.assertEqual(path.read_text(), saved)

    def test_hex_target_mismatch_and_inactive_selection(self):
        graph = audio.Graph(self.nodes + [
            node(6, "voice", "Stream/Output/Audio", **{"application.process.binary": "call"}),
            node(7, audio.MONITOR, "Stream/Input/Audio"), link(6, 7),
        ])
        for choice, issues in (
                ("all", []),
                ({"app": {"id": "call"}}, []),
                ({"output": {"id": A}}, ["Hex system track differs from selected output"]),
                ({"app": {"id": "private-app"}}, ["selected Hex meeting app is not active",
                                                   "Hex system track differs from selected app"])):
            with self.subTest(choice=choice):
                result = graph.summary()
                result["issues"].clear()
                graph.check_meeting_target({"labs": {"meeting_audio_source": True,
                                           "meeting_audio_source_choice": choice}}, result)
                self.assertEqual(result["issues"], issues)
                self.assertNotIn("private-app", str(result))

    def test_hex_only_changes_the_app_when_requested(self):
        def apply(*args):
            self.assertEqual(args[:3], ("hex", "settings", "apply"))
            changes.append(json.loads(Path(args[3]).read_text()))
            return ""

        changes = []
        with patch.object(audio, "command", side_effect=apply), \
                patch.object(audio, "snapshot", return_value=audio.Graph([
                    node(6, "stream", "Stream/Output/Audio",
                         **{"application.name": "test-app"})])), redirect_stdout(io.StringIO()):
            audio.configure_hex(None)
            audio.configure_hex("test-app")
            audio.configure_hex("all")
            with self.assertRaises(ValueError):
                audio.configure_hex("not-a-player")
        choice = "labs.meeting_audio_source_choice"
        self.assertEqual(len(changes), 3)
        self.assertNotIn(choice, changes[0])
        self.assertEqual(changes[1][choice]["app"]["id"], "test-app")
        self.assertEqual(changes[2][choice], "all")
