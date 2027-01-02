"""Select a recording route or inspect it without opening a microphone."""
import argparse
import datetime
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time

import meeting

MIC = "os.microphone"
CAPTURE = MIC + ".capture"
HOLD = "os.private"
MONITOR = "hex-meeting-system-audio"
AUTOSWITCH = "bluetooth.autoswitch-to-headset-profile"


def command(*cmd):
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    if proc.returncode or "Error: " in proc.stderr:
        raise RuntimeError(f"{cmd[0]} failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout


def headset(name):
    if isinstance(name, str) and name.startswith(("bluez_input.", "bluez_output.")):
        return name.split(".")[1].replace(":", "_").upper() or None
    return None


def hex_monitor(name):
    # Hex numbers its per-target monitors. Other clients may share a prefix.
    name = name.lower()
    suffix = name.removeprefix(MONITOR + "-")
    return name == MONITOR or (suffix != name and suffix.isascii() and suffix.isdigit())


class Graph:
    def __init__(self, objects):
        self.nodes = {}
        self.meta = {}
        self.links = []
        self.active_links = set()
        # Match Hex's Linux app identifier, including client properties
        # omitted from the stream. One application can own several streams.
        clients = {str(item["id"]): (item.get("info") or {}).get("props", {})
                   for item in objects if item.get("type") == "PipeWire:Interface:Client"}
        profiles = {str(item["id"]): profile.get("name")
                    for item in objects if item.get("type") == "PipeWire:Interface:Device"
                    for profile in (item.get("info") or {}).get("params", {}).get("Profile", [])}
        for item in objects:
            kind = item.get("type", "").split(":")[-1]
            info = item.get("info") or {}
            if kind == "Node" and info.get("props"):
                props = info["props"]
                client = clients.get(str(props.get("client.id")), {})
                self.nodes[item["id"]] = {
                    "name": str(props.get("node.name") or ""),
                    "class": props.get("media.class", ""),
                    "app": next((p[key] for key in ("application.process.binary", "application.name")
                                 for p in (props, client) if isinstance(p.get(key), str) and p[key]), None),
                    "state": info.get("state"),
                    "profile": profiles.get(str(props.get("device.id"))) or props.get("api.bluez5.profile"),
                    "codec": props.get("api.bluez5.codec"),
                    "loopback": props.get("bluez5.loopback") in (True, "true"),
                    "internal": "node.link-group" in props,
                    "monitor": any(props.get(k) in (True, "true")
                                   for k in ("stream.capture.sink", "stream.monitor")),
                    "muted": any(p.get("mute") in (True, "true")
                                 for p in info.get("params", {}).get("Props", [])),
                }
            elif kind == "Metadata" and item.get("props", {}).get("metadata.name") in (
                    "default", "sm-settings", "os-audio"):
                self.meta.update({p["key"]: p.get("value") for p in item.get("metadata", [])
                                  if p.get("subject") == 0})
            elif kind == "Link" and info and info.get("state") != "error":
                edge = info["output-node-id"], info["input-node-id"]
                self.links.append(edge)
                if info.get("state") == "active":
                    self.active_links.add(edge)

    def default(self, role, configured=False):
        key = "default.configured.audio." if configured else "default.audio."
        value = self.meta.get(key + role)
        return value.get("name") if isinstance(value, dict) else None

    def devices(self, kind):
        return {n["name"]: i for i, n in self.nodes.items()
                if n["name"] and n["class"] == f"Audio/{kind}" and n["state"] != "error"}

    def headset_output(self, name):
        if self.meta.get(AUTOSWITCH) is False:
            raise ValueError(f"WirePlumber {AUTOSWITCH} is disabled.")
        inputs = {headset(n) for n, i in self.devices("Source").items()
                  if n.startswith("bluez_input.") and self.nodes[i]["loopback"]}
        candidates = [s for s in self.devices("Sink")
                      if s.startswith("bluez_output.") and headset(s) and headset(s) in inputs]
        current = self.default("sink")
        if name is None:
            if current in candidates:
                return current
            if len(candidates) == 1 and current != HOLD and not headset(current):
                return candidates[0]
        if name not in candidates:
            raise ValueError("Select one connected Bluetooth output with a matching duplex "
                             "microphone. Check os-audio status and WirePlumber autoswitch.")
        return name

    def check_meeting_target(self, settings, result):
        labs = settings.get("labs", {})
        choice = labs.get("meeting_audio_source_choice") if labs.get("meeting_audio_source") else None
        if not choice or choice == "all":
            result["hex_target"] = "all outputs"
            return
        # Don't print an app or device saved in the profile. Compare the
        # selected ID to the live graph, including a monitor on a wrong app.
        kind = "app" if "app" in choice else "output"
        target = choice[kind]["id"]
        available = target in (result["playing_apps"] if kind == "app" else self.devices("Sink"))
        result["hex_target"] = kind
        if not available:
            result["issues"].append(f"selected Hex meeting {kind} is not active")
        field = "app" if kind == "app" else "name"
        for src, dst in self.links:
            if (src in self.nodes and dst in self.nodes
                    and hex_monitor(self.nodes[dst]["name"])
                    and self.nodes[src][field] != target):
                result["issues"].append(f"Hex system track differs from selected {kind}")
                break

    def active_sources(self, consumers):
        # An app override and a recorder following the default can open two
        # inputs. Resolve the passive loopback before comparing active links.
        # A device can remain running on a shared clock with no consumer.
        def feeds(targets):
            return {a for a, b in self.active_links if b in targets and a in self.nodes
                    and self.nodes[a]["class"] == "Audio/Source"}

        inputs = feeds(consumers)
        direct = {a for a in inputs if self.nodes[a]["name"] != MIC}
        if inputs != direct:
            direct.update(feeds({i for i, n in self.nodes.items() if n["name"] == CAPTURE}))
        return direct

    def summary(self):
        source, sink = self.default("source"), self.default("sink")
        selection = self.meta.get("os.audio.mode")
        mode = selection.get("name", "desk") if isinstance(selection, dict) else "desk"
        links = sorted({(self.nodes[a]["name"], self.nodes[b]["name"])
                        for a, b in self.links if a in self.nodes and b in self.nodes})
        physical = [a for a, b in links if b == CAPTURE]
        monitors = [a for a, b in links if hex_monitor(b)]
        issues = []
        recording = []
        consumers = set()
        for key, stream in self.nodes.items():
            name = stream["name"]
            if stream["class"] != "Stream/Input/Audio" or stream["internal"] or name == CAPTURE:
                continue
            peers = sorted({self.nodes[a]["name"] for a, b in self.links
                            if b == key and a in self.nodes})
            if hex_monitor(name):
                if not peers or stream["state"] != "running":
                    issues.append(f"{name} has no running feed")
                continue
            if stream["monitor"]:
                continue
            app = stream["app"] or name
            recording.append({"app": app, "sources": peers, "state": stream["state"]})
            if stream["state"] == "running":
                consumers.add(key)
            if not peers or (stream["state"] == "running" and peers != [source]):
                issues.append(f"{app} is not linked to the default microphone")
        if len(self.active_sources(consumers)) > 1:
            issues.append("multiple microphone paths are active. Check app input overrides")
        if MIC not in self.devices("Source"):
            issues.append("Automatic Microphone is unavailable")
        elif source != MIC:
            issues.append("default input bypasses Automatic Microphone")
        elif len(physical) != 1:
            issues.append(f"{len(physical)} backing microphones linked")
        elif headset(mode) and headset(physical[0]) != headset(mode):
            issues.append("using fallback input")
        if sink == HOLD:
            issues.append("playback held privately")
        elif any(dest == HOLD for _, dest in links):
            issues.append("individual app playback held privately")
        if self.meta.get(AUTOSWITCH) is False:
            issues.append("WirePlumber Bluetooth autoswitch is disabled")
        for role, active in (("source", source), ("sink", sink)):
            choice = self.default(role, configured=True)
            if choice and choice != active and not (headset(choice) and headset(choice) == headset(active)):
                issues.append(f"configured {role} differs from active {role}")
        devices = [n for n in self.nodes.values() if n["class"] in ("Audio/Source", "Audio/Sink")]
        for device in devices:
            name = device["name"]
            if device["state"] == "error":
                issues.append(f"{name} in error")
            if device["loopback"] and device["state"] == "running" and device["internal"]:
                # WirePlumber's public Bluetooth mic can remain linked while
                # its internal transport is still missing or being replaced.
                if not any(b.startswith("bluez_capture_internal.") and headset(a) == headset(name)
                           for a, b in links):
                    issues.append(f"{name} waiting for a Bluetooth microphone transport")
        apps = sorted({n["app"] for n in self.nodes.values()
                       if n["class"] == "Stream/Output/Audio" and n["state"] == "running"
                       and n["app"] and n["app"].lower() != "hex" and not n["internal"]})
        return {"source": source, "sink": sink, "mode": mode, "inputs": physical,
                "recording": recording, "autoswitch": self.meta.get(AUTOSWITCH),
                "hex_system": monitors, "playing_apps": apps, "devices": devices, "issues": issues}


def snapshot():
    return Graph(json.loads(command("pw-dump")))


def diagnostics():
    graph = snapshot()
    result = graph.summary()
    motd = Path("/run/motd.d/50-aurora-speakers.motd")
    if motd.is_file():
        result["issues"].append(
            "built-in speakers held at safe floor until speaker qualification completes "
            "(run: sudo aurora-speaker-upgrade)"
        )
    # Report relevant deviations without printing saved device names, meeting
    # content or unrelated settings. Never invoke Hex in diagnostics.
    path = meeting.hex_dir() / "settings.json"
    if path.is_file():
        try:
            settings = json.loads(path.read_bytes())
            checks = [
                (settings.get("microphone") in (None, "system-default"), "a fixed microphone"),
                (settings.get("release_microphone_while_idle"), "idle capture enabled"),
                (not settings.get("avoid_bluetooth_microphone", True), "Bluetooth avoidance enabled"),
                (settings.get("meetings", {}).get("enabled"), "meetings disabled"),
                (settings.get("labs", {}).get("meeting_audio_source"), "meeting audio choice disabled"),
            ]
            result["issues"].extend(f"Hex has {problem}" for ok, problem in checks if not ok)
            graph.check_meeting_target(settings, result)
        except (OSError, ValueError, AttributeError, TypeError, KeyError):
            result["issues"].append("cannot inspect Hex audio settings")
    return result


def set_default(role, name):
    # The headset profile can replace its output (and recycle the global ID)
    # between commands. Use the same named preference as wpctl set-default.
    command("pw-metadata", "-n", "default", "0", "default.configured.audio." + role,
            json.dumps({"name": name}), "Spa:String:JSON")


def route(graph, action, name):
    # Resolve current objects on each invocation. Never persist global IDs.
    output = action == "output"
    if not output and MIC not in graph.devices("Source"):
        raise ValueError("Automatic Microphone is unavailable. Check audioRouting in host.json.")
    if action == "headset":
        name = graph.headset_output(name)
    if action in ("headset", "output") and name not in graph.devices("Sink"):
        raise ValueError("Choose a connected output node from os-audio status.")
    if not output:
        sources = graph.devices("Source")
        old = sources.get(graph.default("source"))
        if old is not None and graph.nodes[old]["muted"]:
            command("wpctl", "set-mute", str(sources[MIC]), "1")
        # A repeated command is an explicit choice too. Distinguish it from
        # an unsolicited hotplug after a fallback to a working microphone.
        selection = {"name": name or "desk", "request": str(time.monotonic_ns())}
        command("pw-metadata", "-n", "os-audio", "0", "os.audio.mode",
                json.dumps(selection), "Spa:String:JSON")
        set_default("source", MIC)
    if name:
        set_default("sink", name)
        if graph.default("sink", configured=True) == name:
            # Selecting an unchanged default otherwise sends no WirePlumber
            # event, leaving a disconnected per-app headset on hold.
            command("pw-metadata", "-n", "default", "0", "os.audio.reselect",
                    str(time.monotonic_ns()), "Spa:String")


def configure_hex(app):
    settings = json.loads(Path(__file__).with_name("hex-settings.json").read_text())
    if app:
        if app != "all" and app not in snapshot().summary()["playing_apps"]:
            raise ValueError("Choose an app currently playing, as listed by os-audio status.")
        settings["labs.meeting_audio_source_choice"] = (
            "all" if app == "all" else {"app": {"id": app, "name": app}})
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json") as tmp:
        json.dump(settings, tmp)
        tmp.flush()
        print(command("hex", "settings", "apply", tmp.name).strip())


def show(result):
    if "error" in result:
        print(" !", result["error"])
    elif "devices" in result:
        print("Input", result["source"])
        print("Automatic Microphone", result["mode"], "←", ", ".join(result["inputs"]) or "unlinked")
        for stream in result["recording"]:
            print(" ", stream["app"], stream["state"], "←", ", ".join(stream["sources"]) or "unlinked")
        print("Output", result["sink"])
        if "hex_target" in result:
            print("Hex meeting selection", result["hex_target"])
        print("Hex system track", ", ".join(result["hex_system"]) or "no monitor linked")
        print("Playing apps", ", ".join(result["playing_apps"]) or "none")
        for device in result["devices"]:
            print(" ", device["class"], device["name"], device["state"],
                  "muted" if device["muted"] else "", device["profile"] or "", device["codec"] or "")
        for issue in result["issues"]:
            print(" !", issue)
    else:
        print("Hex meeting", result["status"])
        offset = result.get("microphone_start_offset_us")
        if offset is not None:
            print(f"First microphone packet relative to system audio  {offset / 1000:+.1f} ms")
        for track in ("microphone", "system"):
            row = result[track]
            print(track.capitalize())
            if "frames" in row:
                print(f"  {row['duration_ms'] / 1000:.3f} s at {row['rate']} Hz"
                      f"   {row['dropped_packets']} dropped packets"
                      f"   {row['invalid_samples']} invalid samples")
                if row["all_zero"]:
                    print(f" ! All {row['scanned_ms']} ms scanned are silent")
                if row["longest_zero_ms"]:
                    print(f"  Longest digital silence  {row['longest_zero_ms']} ms"
                          f" at {row['longest_zero_start_ms'] / 1000:.3f} s")
            if row.get("reported_gaps"):
                print(" ! Reported gaps", json.dumps(row["reported_gaps"]))
            if row.get("stalled_ms"):
                print(f" ! No new frames for {row['stalled_ms']} ms")
            for key in ("warning", "error"):
                if row.get(key):
                    print(" !", row[key])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--watch", action="store_true", help="follow changes once a second")
    parser.add_argument("--meeting", metavar="DIRECTORY|latest", help="inspect both local Hex WAV tracks")
    parser.add_argument("--json", action="store_true", help="one JSON object per snapshot")
    actions = parser.add_subparsers(dest="action")
    actions.add_parser("status", help="show the current graph without recording (default)")
    actions.add_parser("desk", help="prefer USB, then built-in mic, and keep current output")
    actions.add_parser("headset", help="pair a Bluetooth output with its microphone").add_argument(
        "name", metavar="SINK", nargs="?")
    actions.add_parser("output", help="explicitly choose an output").add_argument("name", metavar="SINK")
    actions.add_parser("hex", help="apply Hex audio settings and optionally choose an app").add_argument(
        "name", metavar="APP|all", nargs="?")
    args = parser.parse_args()
    if args.action not in (None, "status"):
        if args.watch or args.meeting or args.json:
            parser.error("diagnostic flags are read-only")
        if args.action == "hex":
            configure_hex(args.name)
        else:
            route(snapshot(), args.action, getattr(args, "name", None))
        return
    directory = None
    if args.meeting:
        directory = (meeting.latest(meeting.hex_dir() / "meetings", args.watch)
                     if args.meeting == "latest" else Path(args.meeting))
    progress = {}
    previous = None
    while True:
        try:
            result = meeting.report(directory, progress) if directory else diagnostics()
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            if not args.watch or directory:
                raise
            # Keep a live graph watch useful across a PipeWire restart.
            result = {"error": str(exc)}
        if result != previous:
            if args.json:
                data = {"time": time.time(), **result} if args.watch else result
                print(json.dumps(data, sort_keys=True), flush=True)
            else:
                if args.watch:
                    print(datetime.datetime.now().isoformat(timespec="seconds"))
                show(result)
                sys.stdout.flush()
        if not args.watch or (directory and result["status"] not in ("starting", "recording")):
            return
        previous = result
        time.sleep(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        sys.exit(f"os-audio: {exc}")
