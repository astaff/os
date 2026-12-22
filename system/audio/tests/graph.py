"""Run a real PipeWire graph without a session bus, sound hardware or a login."""
import json
import math
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parents[1]
MIC = "os.microphone"
CAPTURE = MIC + ".capture"
BUILTIN = "sgv2.mic.j616"
USB = "alsa_input.usb-Test.analog-stereo"
BT = "bluez_output.00_00_00_00_00_01"
SCO = "bluez_input.00:00:00:00:00:01"
INTERNAL = "bluez_input.00_00_00_00_00_01.0"
BT_CAPTURE = "bluez_capture_internal.00:00:00:00:00:01"
OTHER = "bluez_output.00_00_00_00_00_02"
SPEAKER = "sgv2.voicing.j616"
JACK = "alsa_output.platform-sound-jack.HiFi__Headphones__sink"
CLI = ([os.environ["OS_AUDIO"]] if "OS_AUDIO" in os.environ else
       [sys.executable, "-B", str(HERE / "tools/os_audio.py")])


def run(*cmd, timeout=5):
    process = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if process.returncode or "Error: " in process.stderr:
        raise RuntimeError(f"{cmd}: {process.stderr}")
    return process.stdout


class Graph:
    def __init__(self):
        nodes = json.loads(run("pw-dump"))
        self.nodes = {n["info"]["props"]["node.name"]: n for n in nodes
                      if n["type"] == "PipeWire:Interface:Node"}
        names = {n["id"]: name for name, n in self.nodes.items()}
        self.links = {(names.get(n["info"]["output-node-id"]),
                       names.get(n["info"]["input-node-id"]))
                      for n in nodes if n["type"] == "PipeWire:Interface:Link"}
        self.meta = {p["key"]: p.get("value") for n in nodes
                     if n["type"] == "PipeWire:Interface:Metadata"
                     and n["props"].get("metadata.name") in ("default", "os-audio")
                     for p in n.get("metadata", []) if p["subject"] == 0}

    def default(self, kind):
        return self.meta.get("default.audio." + kind, {}).get("name")

    def inputs(self):
        return {n for n, dest in self.links if dest == CAPTURE}

    def outputs(self, stream="test-call"):
        return {n for src, n in self.links if src == stream and n in self.nodes
                and self.nodes[n]["info"]["props"]["media.class"] == "Audio/Sink"}

    def muted(self, name):
        return any(p.get("mute") for p in self.nodes[name]["info"]["params"]["Props"])

    def running(self, name):
        return self.nodes[name]["info"]["state"] == "running"

    def __str__(self):
        return str((self.meta, self.links, {name: n["info"]["state"]
                                          for name, n in self.nodes.items()}))


def wait(condition, description):
    end = time.monotonic() + 5
    while True:
        graph = Graph()
        if condition(graph):
            print("ok", description, flush=True)
            return graph
        if time.monotonic() >= end:
            raise AssertionError(f"{description}: {graph}")
        time.sleep(0.035)


def remove(name):
    run("pw-cli", "destroy", str(Graph().nodes[name]["id"]))


def sink(name, extra=""):
    run("pw-cli", "create-node", "adapter",
        f'{{ factory.name=support.null-audio-sink node.name="{name}" media.class=Audio/Sink '
        f"audio.position=[ FL FR ] object.linger=true {extra} }}")


def select(name):
    run("wpctl", "set-default", str(Graph().nodes[name]["id"]))


def status():
    return json.loads(run(*CLI, "--json"))


def expect_sound(path, *, muted=False):
    # Wait for a full, fresh block beyond any buffered data from the old route.
    offset = path.stat().st_size + 8192
    end = time.monotonic() + 3
    with path.open("rb") as track:
        while time.monotonic() < end:
            if path.stat().st_size >= offset + 4096:
                track.seek(offset)
                signal = any(track.read(4096))
                if muted:
                    assert not signal, f"audio leaked while muted on {path.name}"
                if signal or muted:
                    return
                offset += 4096
            time.sleep(0.04)
    graph = Graph()
    muted = [n for n in graph.nodes if n in {MIC, USB, BUILTIN, SCO} and graph.muted(n)]
    raise AssertionError(f"No new signal on {path.name}, size={path.stat().st_size}, "
                         f"offset={offset}, muted={muted}, graph={graph}")


def headset_mic(start):
    # Mirror WirePlumber's public loopback. Only the internal SCO
    # transport comes and goes when switching between profiles.
    return start("pw-loopback", "-c", "1", "-m", "[ MONO ]", "-C", INTERNAL,
                 "-i", f'node.name="{BT_CAPTURE}" media.class=Stream/Input/Audio/Internal '
                 "bluez5.loopback=true node.passive=true node.dont-fallback=true node.linger=true",
                 "-o", f'node.name="{SCO}" media.class=Audio/Source node.virtual=false '
                 "device.id=424242 bluez5.loopback=true priority.session=2010")


def exercise(start, tmp, session):
    tone = tmp / "tone.raw"
    tone.write_bytes(b"".join(struct.pack("<h", int(1000 * math.sin(i / 9)))
                              for i in range(48000)) * 60)

    def device(name, source=False, extra=""):
        if source:
            # A synchronous test source follows the graph's dummy driver.
            # audiotestsrc's free-running timer can stall on hot-unplug.
            media = "Audio/Source/Internal" if name == INTERNAL else "Audio/Source"
            start("pw-play", "--raw", "--rate", "48000", "--channels", "1", "--target", "0",
                  "-P", f'{{ node.name="{name}" media.class={media} {extra} }}', str(tone))
        else:
            sink(name, extra)

    def transport():
        device(INTERNAL, True, "bluez5.loopback=false api.bluez5.internal=true")
        wait(lambda g: (INTERNAL, BT_CAPTURE) in g.links and g.running(INTERNAL),
             "private SCO transport feeding public headset microphone")

    wait(lambda g: g.default("source") == MIC, "stable default source")
    device(SPEAKER, extra="priority.session=1000")
    device("alsa_input.platform-sound-jack", True, "priority.session=3000")
    device("sgv2.mic.raw.j616", True, "priority.session=4000")
    device("alsa_input.usb-Fake.monitor", True, "device.api=alsa device.bus=usb")
    wait(lambda g: g.default("sink") == SPEAKER and not g.inputs(), "no jack fallback")
    device(BUILTIN, True)
    wait(lambda g: g.inputs() == {BUILTIN}, "processed array")
    device(USB, True, "device.api=alsa device.bus=usb")
    graph = wait(lambda g: g.inputs() == {USB}, "USB first")
    assert not graph.running(USB) and not graph.running(BUILTIN)
    serial = graph.nodes[MIC]["info"]["props"]["object.serial"]
    select(BUILTIN)
    wait(lambda g: g.default("source") == BUILTIN, "respect explicit input")
    assert "bypasses" in status()["issues"][0]
    run(*CLI, "desk")
    wait(lambda g: g.default("source") == MIC, "return to automatic input")
    assert run("pactl", "get-default-source").strip() == MIC
    with (tmp / "microphone.raw").open("wb") as wav:
        recorder = start("pw-record", "--raw", "--rate", "16000", "--channels", "1",
                         "-P", "{ node.name=test-recorder }", "-", stdout=wav)
        wait(lambda g: (MIC, "test-recorder") in g.links and g.running(USB), "record over USB")
        expect_sound(tmp / "microphone.raw")
        remove(USB)
        wait(lambda g: g.inputs() == {BUILTIN} and g.running(BUILTIN), "cold fallback on USB loss")
        expect_sound(tmp / "microphone.raw")
        device(USB, True, "device.api=alsa device.bus=usb")
        time.sleep(0.3)
        graph = Graph()
        assert graph.inputs() == {BUILTIN} and not graph.running(USB), graph
        assert graph.nodes[MIC]["info"]["props"]["object.serial"] == serial
        assert recorder.poll() is None
        run("wpctl", "set-mute", str(graph.nodes[BUILTIN]["id"]), "1")
        wait(lambda g: g.muted(BUILTIN), "physical mute applied")
        remove(BUILTIN)
        graph = wait(lambda g: g.inputs() == {USB} and g.muted(MIC), "physical mute carried over")
        run("wpctl", "set-mute", str(graph.nodes[MIC]["id"]), "0")
        run("wpctl", "set-mute", str(graph.nodes[MIC]["id"]), "1")
        remove(USB)
        wait(lambda g: not g.inputs() and g.muted(MIC), "no input, mute remains on")
        device(BUILTIN, True)
        graph = wait(lambda g: g.inputs() == {BUILTIN} and g.running(BUILTIN) and g.muted(MIC),
                     "stable mute survives reconnect")
        if graph.muted(BUILTIN):
            run("wpctl", "set-mute", str(graph.nodes[BUILTIN]["id"]), "0")
        expect_sound(tmp / "microphone.raw", muted=True)
        run("wpctl", "set-mute", str(graph.nodes[MIC]["id"]), "0")
        expect_sound(tmp / "microphone.raw")
        device(USB, True, "device.api=alsa device.bus=usb")
        recorder.terminate()
        recorder.wait(timeout=3)
    wait(lambda g: g.inputs() == {USB} and not g.running(USB) and not g.running(BUILTIN),
         "recording ended, next preference ready")

    with (tmp / "pulse.raw").open("wb") as wav:
        client = start("parec", "--raw", "--channels=1", "--rate=16000",
                       "--property=node.name=test-pulse", stdout=wav)
        wait(lambda g: (MIC, "test-pulse") in g.links and g.running(USB), "Pulse default input")
        expect_sound(tmp / "pulse.raw")
        remove(USB)
        wait(lambda g: g.inputs() == {BUILTIN} and g.running(BUILTIN), "Pulse cold fallback")
        expect_sound(tmp / "pulse.raw")
        client.terminate()
        client.wait(timeout=2)
    device(USB, True, "device.api=alsa device.bus=usb")
    wait(lambda g: g.inputs() == {USB} and not g.running(USB), "idle after Pulse recording")
    # Hex's Linux default input goes through the ALSA compatibility PCM.
    with (tmp / "alsa.raw").open("wb") as wav:
        client = start("arecord", "-q", "-D", "default", "-t", "raw", "-f", "S16_LE",
                       "-r", "16000", "-c", "1", stdout=wav)
        wait(lambda g: any(a == MIC for a, _ in g.links) and g.running(USB), "ALSA default input")
        expect_sound(tmp / "alsa.raw")
        remove(USB)
        wait(lambda g: g.inputs() == {BUILTIN} and g.running(BUILTIN), "ALSA cold fallback")
        expect_sound(tmp / "alsa.raw")
        client.terminate()
        client.wait(timeout=2)
    # Model an independent USB clock for live re-selection. A disconnected
    # pw-play leaf can remain running on the recorder's shared dummy driver.
    run("pw-cli", "create-node", "adapter",
        f'{{ factory.name=audiotestsrc node.name="{USB}" media.class=Audio/Source '
        "audio.position=[ MONO ] object.linger=true device.api=alsa device.bus=usb }")
    device(BT + ".1", extra="priority.session=1010")
    headset = headset_mic(start)
    device(OTHER + ".1")
    device("bluez_input.00:00:00:00:00:02", True, "bluez5.loopback=true priority.session=2210")
    run(*CLI, "output", BT + ".1")
    wait(lambda g: g.default("sink") == BT + ".1" and g.inputs() == {USB},
         "desk with Bluetooth stereo and USB microphone")
    player = start("pw-play", "--raw", "--rate", "48000", "--channels", "1",
                   "-P", "{ node.name=test-call media.role=Communication "
                   "application.process.binary=test-caller }", str(tone))
    graph = wait(lambda g: g.outputs() == {BT + ".1"}, "call playback on headset")
    serial = graph.nodes["test-call"]["info"]["props"]["object.serial"]
    assert "test-caller" in status()["playing_apps"]
    with (tmp / "system.raw").open("wb") as wav:
        # Match Hex's per-application monitor, including its serial target.
        monitor = start("pw-record", "--raw", "--rate", "16000", "--channels", "1",
                        "-P", f'{{ node.name=hex-meeting-system-audio-1 target.object="{serial}" '
                        "node.dont-fallback=true node.dont-reconnect=true }", "-", stdout=wav)
        expect_sound(tmp / "system.raw")
        assert status()["hex_system"] == ["test-call"]
        run(*CLI, "headset")
        wait(lambda g: g.inputs() == {SCO} and not g.running(SCO), "idle headset selected")
        wait(lambda g: g.meta.get("test.profile") == "autoswitch-bluez-a2dp-profile",
             "monitor and idle loopback keep stereo")
        recorder = start("pw-record", "--raw", "--channels", "1", "-P",
                         "{ node.name=test-recorder }", "-", stdout=subprocess.DEVNULL)
        wait(lambda g: g.running(SCO) and not g.running(USB), "only headset microphone runs")
        wait(lambda g: g.meta.get("test.profile") == "autoswitch-bluez-headset-profile",
             "WirePlumber requests duplex through the loopback")
        transport()
        # A client bypassing the shared source can open another microphone.
        other = start("pw-record", "--raw", "--channels", "1", "--target", USB,
                      "-P", "{ node.name=pinned-mic }", "-", stdout=subprocess.DEVNULL)
        wait(lambda g: (USB, "pinned-mic") in g.links and g.running(USB) and
             any("multiple microphone paths" in issue for issue in status()["issues"]),
             "warn about an independent mic while the automatic mic is in use")
        other.terminate()
        other.wait(timeout=2)
        wait(lambda g: "pinned-mic" not in g.nodes and not g.running(USB),
             "the app released its own microphone")
        assert not any("multiple microphone paths" in issue for issue in status()["issues"])
        recorder.terminate()
        recorder.wait(timeout=2)
        wait(lambda g: g.meta.get("test.profile") == "autoswitch-bluez-a2dp-profile",
             "WirePlumber restores stereo after recording")
        remove(INTERNAL)
        recorder = start("pw-record", "--raw", "--channels", "1", "-P",
                         "{ node.name=test-recorder }", "-", stdout=subprocess.DEVNULL)
        wait(lambda g: g.meta.get("test.profile") == "autoswitch-bluez-headset-profile",
             "second recording requests duplex again")
        transport()
        pulse = start("pacat", "--playback", "--raw", "--channels=1", "--rate=48000",
                      "--property=node.name=pulse-call", str(tone))
        wait(lambda g: g.outputs("pulse-call") == {BT + ".1"}, "Pulse playback on headset")
        diag = status()
        assert diag["inputs"] == [SCO] and diag["recording"][0]["sources"] == [MIC], diag
        # Monitor every link event, including any transient path to a speaker.
        with (tmp / "links").open("w") as output:
            trace = start("stdbuf", "-oL", "pw-link", "-lm", stdout=output)
        expect_sound(tmp / "system.raw")
        remove(BT + ".1")
        wait(lambda g: g.default("sink") == "os.private" and g.outputs() == {"os.private"},
             "private playback during profile gap")
        expect_sound(tmp / "system.raw")
        device(BT + ".2", extra="priority.session=1010")
        wait(lambda g: g.outputs() == {BT + ".2"}, "headset returned with new profile")
        expect_sound(tmp / "system.raw")
        remove(INTERNAL)
        wait(lambda g: g.inputs() == {USB} and g.running(USB) and not g.running(SCO),
             "established SCO transport lost, public loopback still present")
        headset.terminate()
        headset.wait(timeout=2)
        remove(BT + ".2")
        wait(lambda g: g.outputs() == {"os.private"} and g.inputs() == {USB},
             "disconnect holds playback and switches mic")
        device("alsa_output.hdmi", extra="priority.session=2000")
        time.sleep(0.15)
        assert Graph().outputs() == {"os.private"}
        assert Graph().outputs("pulse-call") == {"os.private"}
        assert run("pactl", "get-default-sink").strip() == "os.private"
        device(BT + ".1")
        headset = headset_mic(start)
        wait(lambda g: g.outputs() == g.outputs("pulse-call") == {BT + ".1"} and SCO in g.nodes,
             "same headset returns during a recording")
        expect_sound(tmp / "system.raw")
        graph = Graph()
        assert graph.inputs() == {USB} and graph.running(USB) and not graph.running(SCO), graph
        run(*CLI, "headset")
        wait(lambda g: g.inputs() == {SCO} and g.running(SCO) and not g.running(USB),
             "explicit re-selection after a cold fallback")
        wait(lambda g: g.meta.get("test.profile") == "autoswitch-bluez-headset-profile",
             "duplex requested again after an explicit switch")
        transport()
        session.terminate()
        session.wait(timeout=4)
        session = start("wireplumber")
        wait(lambda g: g.inputs() == {SCO} and g.running(INTERNAL) and not g.running(USB)
             and g.meta.get("test.profile") == "autoswitch-bluez-headset-profile",
             "manager restart remembers headset mode within the same PipeWire session")
        remove(INTERNAL)
        wait(lambda g: g.inputs() == {USB} and g.running(USB) and not g.running(SCO),
             "second transport loss returns to USB")
        headset.terminate()
        headset.wait(timeout=2)
        remove(BT + ".1")
        wait(lambda g: g.outputs() == {"os.private"}, "second disconnect holds playback")
        run("wpctl", "clear-default")
        wait(lambda g: "default.configured.audio.sink" not in g.meta and
             g.outputs() == g.outputs("pulse-call") == {"os.private"},
             "clearing preferences does not authorize speakers")
        session.terminate()
        session.wait(timeout=4)
        session = start("wireplumber")
        extra = start("pw-play", "--raw", "--rate", "48000", "--channels", "1",
                      "-P", "{ node.name=reopened-call }", str(tone))
        wait(lambda g: g.default("sink") == "os.private" and
             g.outputs() == g.outputs("reopened-call") == {"os.private"},
             "reopened call held after clearing defaults and restarting WirePlumber")
        extra.terminate()
        extra.wait(timeout=2)
        device(JACK, extra="priority.session=1100")
        wait(lambda g: JACK in g.nodes and g.outputs() == {"os.private"},
             "jack arrival alone keeps playback private")
        select(JACK)
        wait(lambda g: g.outputs() == g.outputs("pulse-call") == {JACK} and g.inputs() == {USB},
             "explicit wired output keeps the working mic")
        remove(JACK)
        wait(lambda g: g.outputs() == g.outputs("pulse-call") == {"os.private"},
             "wired headset unplugged")
        device(JACK, extra="priority.session=1100")
        wait(lambda g: g.outputs() == g.outputs("pulse-call") == {JACK},
             "wired headset returned")
        remove(JACK)
        wait(lambda g: g.outputs() == {"os.private"}, "wired hold before selecting speakers")
        trace.terminate()
        trace.wait(timeout=2)
        links = (tmp / "links").read_text()
        assert "os.private" in links and BT + ".2" in links, links
        assert all(name not in links for name in (SPEAKER, "alsa_output.hdmi", OTHER)), links
        run(*CLI, "output", SPEAKER)
        wait(lambda g: g.outputs() == g.outputs("pulse-call") == {SPEAKER},
             "explicit output releases both clients")
        expect_sound(tmp / "system.raw")
        for proc in (player, monitor, recorder, pulse):
            assert proc.poll() is None, (proc.args, proc.returncode)
        # The per-app capture targets the player's serial and is expected to
        # exit on its removal. Stop it first to avoid racing that teardown.
        for proc in (monitor, player, recorder, pulse):
            proc.terminate()
            proc.wait(timeout=2)

    # A call can target a headset while the global output remains elsewhere.
    pinned = start("pw-play", "--raw", "--rate", "48000", "--channels", "1",
                   "-P", f'{{ node.name=pinned-call target.object="{OTHER}.1" }}', str(tone))
    wait(lambda g: g.outputs("pinned-call") == {OTHER + ".1"}, "per-app headset target")
    remove(OTHER + ".1")
    wait(lambda g: g.outputs("pinned-call") == {"os.private"} and g.default("sink") == SPEAKER,
         "only pinned call held on disconnect")
    run(*CLI, "output", SPEAKER)
    wait(lambda g: g.outputs("pinned-call") == {SPEAKER},
         "explicitly selecting the existing output releases a held per-app route")
    device(OTHER + ".1")
    select("alsa_output.hdmi")
    wait(lambda g: g.outputs("pinned-call") == {"alsa_output.hdmi"},
         "released app follows new preference despite stale headset target")
    assert pinned.poll() is None
    pinned.terminate()
    pinned.wait(timeout=2)

    # A client can specify a transient object serial instead of a name.
    other = Graph().nodes[OTHER + ".1"]["info"]["props"]["object.serial"]
    pinned = start("pw-play", "--raw", "--rate", "48000", "--channels", "1",
                   "-P", f'{{ node.name=serial-call target.object="{other}" }}', str(tone))
    wait(lambda g: g.outputs("serial-call") == {OTHER + ".1"}, "serial headset target")
    remove(OTHER + ".1")
    wait(lambda g: g.outputs("serial-call") == {"os.private"}, "serial headset target lost")
    with (tmp / "serial-links").open("w") as output:
        trace = start("stdbuf", "-oL", "pw-link", "-lm", stdout=output)
    session.terminate()
    session.wait(timeout=4)
    session = start("wireplumber")
    wait(lambda g: g.default("sink") and g.outputs("serial-call") == {"os.private"},
         "per-app headset hold survives manager restart")
    time.sleep(0.2)
    trace.terminate()
    trace.wait(timeout=2)
    links = (tmp / "serial-links").read_text()
    assert "os.private" in links and SPEAKER not in links and "alsa_output.hdmi" not in links, links
    pinned.terminate()
    pinned.wait(timeout=2)

    # Exercise the normal saved preference on a session manager restart.
    device(BT + ".4")
    run(*CLI, "output", BT + ".4")
    start("pw-play", "--raw", "--rate", "48000", "--channels", "1",
          "-P", "{ node.name=test-call }", str(tone))
    state = tmp / "wireplumber/default-nodes"
    wait(lambda g: g.outputs() == {BT + ".4"} and state.exists() and BT + ".4" in state.read_text(),
         "headset preference saved by WirePlumber")
    remove(BT + ".4")
    wait(lambda g: g.outputs() == {"os.private"}, "live call held before manager restart")
    with (tmp / "restart-links").open("w") as output:
        trace = start("stdbuf", "-oL", "pw-link", "-lm", stdout=output)
    session.terminate()
    session.wait(timeout=4)
    start("wireplumber")
    wait(lambda g: g.default("sink") == "os.private" and g.outputs() == {"os.private"},
         "saved headset hold after manager restart")
    time.sleep(0.2)
    trace.terminate()
    trace.wait(timeout=2)
    links = (tmp / "restart-links").read_text()
    assert "os.private" in links and SPEAKER not in links and "alsa_output.hdmi" not in links, links


def main(test=exercise):
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        # Never connect to the user's bus, graph, device monitors or saved state.
        for key in list(os.environ):
            if key.startswith(("XDG_", "WIREPLUMBER_", "PIPEWIRE_", "PULSE_", "ALSA_", "DBUS_")):
                del os.environ[key]
        if test is exercise:
            os.environ.pop("HEX_APPLICATION_SUPPORT_DIR", None)
        # Use the packaged default PCM in isolation. No hardware PCM is
        # defined, even on a workstation with a custom ~/.asoundrc.
        pw = Path(shutil.which("pipewire")).resolve().parents[1]
        os.environ.update(HOME=directory, XDG_RUNTIME_DIR=directory, PIPEWIRE_RUNTIME_DIR=directory,
                          ALSA_PLUGIN_DIR=str(pw / "lib/alsa-lib"),
                          ALSA_CONFIG_PATH=str(pw / "share/alsa/alsa.conf.d/99-pipewire-default.conf"),
                          XDG_CONFIG_HOME=directory, XDG_STATE_HOME=directory,
                          XDG_DATA_HOME=directory, DBUS_SESSION_BUS_ADDRESS="unix:path=/nonexistent",
                          DBUS_SYSTEM_BUS_ADDRESS="unix:path=/nonexistent",
                          PULSE_SERVER=f"unix:{tmp}/pulse/native")
        pwconf = tmp / "pipewire/pipewire.conf.d"
        wpconf = tmp / "wireplumber/wireplumber.conf.d"
        pwconf.mkdir(parents=True)
        wpconf.mkdir(parents=True)
        scripts = tmp / "wireplumber/scripts"
        scripts.mkdir()
        rules = ""
        if "OS_AUDIO_PIPEWIRE_CONFIG" in os.environ:
            # Use the module's merged PipeWire, Pulse and Aurora drop-ins
            # and the same script search path as the systemd user service.
            root = Path(os.environ["OS_AUDIO_PIPEWIRE_CONFIG"])
            for path in root.glob("*/*.conf"):
                dest = tmp / "pipewire" / path.relative_to(root)
                dest.parent.mkdir(exist_ok=True)
                dest.symlink_to(path)
            os.environ["XDG_DATA_DIRS"] = os.environ["OS_AUDIO_WIREPLUMBER_PATH"]
            rules = (HERE / "tests/check-rules.lua").read_text()
        else:
            policy = HERE / "routing"
            shutil.copy(policy / "pipewire.conf", pwconf / "85-os-audio.conf")
            shutil.copy(policy / "wireplumber.conf", wpconf / "99-os-audio.conf")
            shutil.copy(policy / "os-audio.lua", scripts)
        # Observe the installed autoswitch policy's requests. No BlueZ
        # devices exist to act on them. The test simulates the node churn.
        (scripts / "observe-profile.lua").write_text(rules + """
local common = require ("common-utils")
SimpleEventHook {
  name = "test/observe-profile",
  interests = { EventInterest {
    Constraint { "event.type", "c", "autoswitch-bluez-headset-profile", "autoswitch-bluez-a2dp-profile" },
  } },
  execute = function (event)
    if tonumber (event:get_data ("device-id")) == 424242 then
      common.get_default_metadata_object ():set (
        0, "test.profile", "Spa:String", event:get_properties () ["event.type"])
    end
  end
}:register ()
""")
        (wpconf / "99-no-hardware.conf").write_text("""
wireplumber.components = [
  { name = observe-profile.lua, type = script/lua, provides = test.observe }
]
wireplumber.profiles = { main = {
  test.observe = required
  hardware.audio = disabled
  hardware.bluetooth = disabled
  hardware.video-capture = disabled
  support.dbus = disabled
  support.system-dbus = disabled
  support.logind = disabled
} }
""")
        (pwconf / "99-test.conf").write_text("""
context.properties = { module.rt = false module.jackdbus-detect = false }
context.spa-libs = { audiotestsrc = audiotestsrc/libspa-audiotestsrc }
""")

        children = []
        with (tmp / "log").open("w+") as log:
            def start(*cmd, stdout=log):
                child = subprocess.Popen(cmd, stdout=stdout, stderr=log)
                children.append(child)
                return child

            try:
                server = start("pipewire")
                for _ in range(250):
                    if (tmp / "pipewire-0").is_socket() or server.poll() is not None:
                        break
                    time.sleep(0.02)
                assert (tmp / "pipewire-0").is_socket()
                session = start("wireplumber")
                start("pipewire-pulse")
                test(start, tmp, session)
            except BaseException:
                log.seek(0)
                print("\n".join(line for line in log if "dbus" not in line and "mod.rt" not in line
                                and "skipping component" not in line)[-3200:])
                raise
            finally:
                for proc in reversed(children):
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait()


if __name__ == "__main__":
    main()
