"""Read only Hex's technical manifest fields and its two local audio tracks."""
import json
import math
import os
from pathlib import Path
import struct
import time


def hex_dir():
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    return Path(os.environ.get("HEX_APPLICATION_SUPPORT_DIR") or data / "hex")


def manifest(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("missing meeting manifest")
    doc = json.loads(path.read_bytes())
    if not isinstance(doc, dict) or doc.get("status") not in (
            "starting", "recording", "transcribing", "complete", "interrupted", "failed"):
        raise ValueError("invalid meeting manifest")
    return doc


def latest(root, watching):
    candidates = []
    for path in root.glob("*/manifest.json"):
        try:
            if path.parent.is_symlink():
                continue
            doc = manifest(path)
            if not watching and doc["status"] in ("starting", "recording", "transcribing"):
                continue
            candidates.append((int(doc["created_at_ms"]), path.parent))
        except (OSError, KeyError, ValueError, TypeError):
            continue
    if not candidates:
        raise ValueError("No matching Hex meeting. Pass --meeting DIRECTORY to inspect a specific one.")
    return max(candidates)[1]


def scan(path, live):
    # Hex writes a 44-byte mono IEEE-float header. During recording its size
    # lags by up to 30 s. Read a bounded tail in watch mode, once per track.
    with path.open("rb") as stream:
        header = stream.read(44)
        if len(header) != 44 or header[:4] != b"RIFF" or header[8:16] != b"WAVEfmt " \
                or header[36:40] != b"data":
            raise ValueError("invalid Hex WAV header")
        size, fmt, channels, rate, byte_rate, width, bits, _, declared = struct.unpack_from(
            "<IHHIIHH4sI", header, 16)
        if ((size, fmt, channels, width, bits) != (16, 3, 1, 4, 32)
                or not 0 < rate <= 384000 or byte_rate != rate * width):
            raise ValueError("expected a mono float32 Hex WAV")
        length = os.fstat(stream.fileno()).st_size - 44
        if not live and (declared != length or length % width
                         or int.from_bytes(header[4:8], "little") != length + 36):
            raise ValueError("incomplete WAV or inconsistent header length")
        frames = length // width
        count = min(frames, 3 * rate) if live else frames
        stream.seek(44 + (frames - count) * width)
        longest = run = zeros = invalid = start = 0
        left = count
        pos = frames - count
        while left:
            block = stream.read(min(left, 65536) * width)
            if not block or len(block) % width:
                raise ValueError("truncated audio samples")
            left -= len(block) // width
            for (value,) in struct.iter_unpack("<f", block):
                if value == 0:
                    zeros += 1
                    run += 1
                else:
                    if not math.isfinite(value):
                        invalid += 1
                    if run > longest:
                        start, longest = pos - run, run
                    run = 0
                pos += 1
        if run > longest:
            start, longest = pos - run, run
        return {
            "frames": frames,
            "rate": rate,
            "duration_ms": frames * 1000 // rate,
            "scanned_ms": count * 1000 // rate,
            "zero_ms": zeros * 1000 // rate,
            "all_zero": bool(count and zeros == count),
            "longest_zero_ms": longest * 1000 // rate,
            "longest_zero_start_ms": start * 1000 // rate if longest else None,
            "invalid_samples": invalid,
        }


def report(directory, progress=None):
    doc = manifest(directory / "manifest.json")
    active = doc.get("status") in ("starting", "recording")
    result = {"status": doc.get("status"), "duration_ms": doc.get("duration_ms")}
    for name in ("microphone", "system"):
        track = doc.get(name)
        if not isinstance(track, dict):
            result[name] = {"error": "missing track metadata"}
            continue
        row = result[name] = {
            "reported_gaps": track.get("gaps", []),
            "first_arrival_us": track.get("first_arrival_us"),
            "dropped_packets": track.get("dropped_packets", 0),
            "warning": track.get("warning"),
        }
        # A supplied manifest must never direct the tool to an arbitrary file.
        path = directory / (name + ".wav")
        try:
            if path.is_symlink() or not path.is_file():
                raise ValueError("audio unavailable")
            row.update(scan(path, active))
            if not row["frames"]:
                row["error"] = "no audio frames"
            if not active and track.get("samples", row["frames"]) != row["frames"]:
                row["error"] = "frame count differs from manifest"
            if not active and track.get("sample_rate") not in (None, row["rate"]):
                row["error"] = "sample rate differs from manifest"
            if active and progress is not None:
                before, since = progress.get(name, (None, 0))
                now = time.monotonic()
                if before != row["frames"]:
                    progress[name] = (row["frames"], now)
                elif now - since >= 3:
                    row["stalled_ms"] = int((now - since) * 1000)
        except (OSError, ValueError) as exc:
            row["error"] = str(exc)
    # Both arrivals use Hex's meeting clock. A relative start delay can be
    # visible even when the gap counter (between successive packets) is zero.
    mic, remote = (result[t].get("first_arrival_us") for t in ("microphone", "system"))
    if all(type(t) is int and 0 <= t < 2**64 for t in (mic, remote)):
        result["microphone_start_offset_us"] = mic - remote
    return result
