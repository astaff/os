"""Opt-in test with the real Linux client and synthetic speech inside Nix."""
import json
import os
from pathlib import Path
import time
import wave

import graph
from graph import BT, BUILTIN, CLI, INTERNAL, MIC, SCO, USB, headset_mic, remove, run, sink, wait


def voice(start, tmp, name, phrase, props):
    path = tmp / (name + ".wav")
    run("espeak-ng", "-v", "en-us", "-s", "145", "-w", path, phrase)
    with wave.open(str(path), "rb") as wav:
        rate = wav.getframerate()
        samples = wav.readframes(wav.getnframes())
    path.write_bytes((b"\0" * rate + samples) * 30)
    return start("pw-play", "--raw", "--rate", str(rate), "--channels", "1",
                 "-P", f"{{ node.name={name} {props} }}", path)


def exercise(start, tmp, session):
    wait(lambda g: g.default("source") == MIC, "private graph ready")
    sink(BT + ".1")
    run(*CLI, "output", BT + ".1")
    voice(start, tmp, BUILTIN, "The garden is full of beautiful flowers.",
          "media.class=Audio/Source node.autoconnect=false")
    voice(start, tmp, USB, "The yellow train arrives at the station every morning.",
          "media.class=Audio/Source node.autoconnect=false device.api=alsa device.bus=usb")
    wait(lambda g: g.inputs() == {USB} and not g.running(USB), "idle on USB")
    service = start("hex", "service")
    for _ in range(300):
        if service.poll() is not None:
            raise AssertionError("Hex stopped during startup")
        if "Hex dictation is ready" in (tmp / "log").read_text(errors="replace"):
            break
        time.sleep(0.1)
    print(run("hex", "status"))
    run("hex", "dictation", "start")
    wait(lambda g: g.running(MIC) and g.running(USB) and not g.running(BUILTIN),
         "dictation captures USB only")
    time.sleep(5)
    words = run("hex", "dictation", "stop", "--print", timeout=70).lower()
    assert "train" in words or "station" in words, words
    print("ok dictation recognized synthetic speech", flush=True)
    wait(lambda g: not g.running(USB) and not g.running(BUILTIN), "Hex released idle mic")

    player = voice(start, tmp, "test-call", "I would like to order a large pizza for dinner.",
                   "application.process.binary=test-caller media.role=Communication")
    wait(lambda g: g.outputs() == {BT + ".1"}, "independent call audio")
    run(*CLI, "hex", "test-caller")
    headset = headset_mic(start)
    wait(lambda g: SCO in g.nodes, "headset microphone available")
    run(*CLI, "headset")
    wait(lambda g: g.inputs() == {SCO} and not g.running(SCO) and not g.running(USB),
         "idle Bluetooth selection keeps mics closed")
    # A successful CLI exit can also mean the request is still pending.
    # Require a confirmed ID and only ever stop this test's meeting.
    reply = json.loads(run("hex", "meetings", "record", "--json", timeout=15))
    meeting_id = reply.get("id")
    assert meeting_id, "Hex did not confirm the recording"

    def same_meeting():
        current = json.loads(run("hex", "status", "--json"))["meeting"]
        assert current["state"] == "recording" and current.get("id") == meeting_id, current

    same_meeting()
    wait(lambda g: g.meta.get("test.profile") == "autoswitch-bluez-headset-profile" and
         g.running(SCO) and not g.running(USB) and not g.running(BUILTIN),
         "Hex capture requests duplex only on the selected headset")
    voice(start, tmp, INTERNAL, "The airplane flies over the ocean.",
          "media.class=Audio/Source/Internal node.autoconnect=false "
          "bluez5.loopback=false api.bluez5.internal=true")
    wait(lambda g: (INTERNAL, graph.BT_CAPTURE) in g.links and g.running(INTERNAL) and
         any(a == "test-call" and b.startswith("hex-meeting-system")
             for a, b in g.links),
         "Hex recording both tracks")
    status = graph.status()
    assert status["hex_target"] == "app" and status["hex_system"] == ["test-call"], status
    assert not status["issues"], status
    with (tmp / "watch").open("wb") as log:
        watcher = start(*CLI, "--json", "--watch", "--meeting", "latest", stdout=log)
    time.sleep(5)
    remove(BT + ".1")
    remove(INTERNAL)
    wait(lambda g: g.outputs() == {"os.private"} and g.inputs() == {USB} and g.running(USB)
         and not g.running(SCO) and not g.running(BUILTIN), "cold fallback to USB, playback held")
    same_meeting()
    headset.terminate()
    headset.wait(timeout=2)
    time.sleep(5)
    remove(USB)
    wait(lambda g: g.outputs() == {"os.private"} and g.running(BUILTIN),
         "second loss switches to internal mic")
    same_meeting()
    time.sleep(2)
    sink(BT + ".2")
    headset_mic(start)
    wait(lambda g: g.outputs() == {BT + ".2"} and g.running(BUILTIN) and
         SCO in g.nodes and not g.running(SCO), "only playback returns to the headset")
    time.sleep(3)
    assert player.poll() is None
    same_meeting()
    print("ok same Hex meeting through both losses and playback recovery", flush=True)
    print(run("hex", "meetings", "stop", "--id", meeting_id, timeout=15))
    assert watcher.wait(timeout=10) == 0
    observations = [json.loads(line) for line in (tmp / "watch").read_text().splitlines()]
    active = [r for r in observations if r["status"] == "recording"]
    assert len(active) >= 5, observations
    for track in ("microphone", "system"):
        assert active[-1][track]["frames"] > active[0][track]["frames"]
        assert not any("stalled_ms" in r[track] for r in active), active
    print("ok live diagnostics followed both tracks", flush=True)
    for _ in range(150):
        if json.loads(run("hex", "status", "--json"))["meeting"]["state"] == "idle":
            break
        time.sleep(0.2)
    result = json.loads(run(*CLI, "--json", "--meeting", "latest"))
    print(result)
    assert result["status"] == "complete" and "microphone_start_offset_us" in result, result
    human = run(*CLI, "--meeting", "latest")
    assert "First microphone packet" in human and human.count("dropped packets") == 2, human
    for track in ("microphone", "system"):
        row = result[track]
        assert "error" not in row and row["duration_ms"] >= 14000
        assert not row["all_zero"] and not row["invalid_samples"]
        assert not row["dropped_packets"] and not row["reported_gaps"], row
    run("hex", "quit", timeout=15)
    service.wait(timeout=15)
    root = Path(os.environ["HEX_APPLICATION_SUPPORT_DIR"]) / "meetings"
    directory = root / meeting_id
    assert list(root.glob("*/manifest.json")) == [directory / "manifest.json"]
    mic = run("hex", "transcribe", directory / "microphone.wav", timeout=60).lower()
    call = run("hex", "transcribe", directory / "system.wav", timeout=60).lower()
    print("microphone:", mic)
    print("app:", call)
    assert "airplane" in mic or "ocean" in mic, mic
    assert "train" in mic or "station" in mic, mic
    assert "garden" in mic or "flowers" in mic, mic
    assert call.count("pizza") >= 2 or call.count("dinner") >= 2, call
    assert "pizza" not in mic and not any(w in call for w in ("airplane", "ocean", "train", "garden"))


if __name__ == "__main__":
    if not os.environ.get("NIX_BUILD_TOP"):
        raise SystemExit("Run with the audio-hex-recording-test Nix package.")
    graph.main(exercise)
