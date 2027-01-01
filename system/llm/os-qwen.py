"""Local AI (Qwen4-35B-A3B-UD-Q4_K_XL) consent downloader, offline staging, and Quickshell launcher."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import subprocess as sp
import sys
import time
import urllib.error
import urllib.request

BASE = "https://huggingface.co/ggml-org/Qwen4-35B-A3B-GGUF/resolve/main/"
UNSLOTH_UD_BASE = (
    "https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/"
    "e1bd2361e113c6445bcacb4f1f9c8b99e46a2dda/UD-Q4_K_XL/"
)
PROFILE = "qwen4-35b-a3b"

# Primary release profile: Qwen4-35B-A3B-UD-Q4_K_XL + mmproj-Q8_0 + mtp-Q4_0 (38.3 GB total).
# Exercised and benchmarked with agx-blood mixed Q4_K/Q5_K/Q6_K AGX3 GPU kernels (~110-117 tok/s,
# 128K f16 KV cache in ~35 GiB unified memory).
FILES: list[tuple[str, int, tuple[str, ...]]] = [
    (
        "Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf",
        25096552544,
        ("a890a0e126b81d9718d67d35f848c6e92d63d25e34984d4d2d663cedb40fd9ce",),
    ),
    (
        "Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf",
        11520258240,
        ("419b93856e79a6f2338160d98d3b6b75042c57786af92c3010405b7b808dc4b4",),
    ),
    (
        "mmproj-Qwen4-35B-A3B-Q8_0.gguf",
        614194208,
        ("a9a7a9f782a7865bf7df063814d0c7914d4c726979c397f9bcad7bd8a79cc491",),
    ),
    (
        "mtp-Qwen4-35B-A3B-Q4_0.gguf",
        1087188640,
        ("a0ffbc982c16e9a51d47a1cd71259ee1aef68bcf37f1435b1d6df23949e2ae57",),
    ),
]
FILE_URLS: dict[str, str] = {
    "Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf": UNSLOTH_UD_BASE
    + "Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf",
    "Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf": UNSLOTH_UD_BASE
    + "Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf",
}
# Also accept the verified local agx-blood Q4_0 MTP build when staging from local storage.
ALT_VARIANTS: dict[str, tuple[tuple[int, str], ...]] = {
    "mtp-Qwen4-35B-A3B-Q4_0.gguf": (
        (1069870752, "8dd9648352fd1f95c83998acac8850aa993dc24ced00209708212c1aa08a35a1"),
    ),
}
TOTAL = sum(n for _, n, _ in FILES)
GB = 10**9
GIB = 1024**3

SHARED = Path(os.environ.get("OS_QWEN_SHARED_DIR", f"/var/lib/models/{PROFILE}"))
DATA_HOME = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local/share"))
LOCAL = Path(os.environ.get("OS_QWEN_LOCAL_DIR", str(DATA_HOME / "os-qwen" / PROFILE)))
EXTRA_DIRS: list[Path] = [
    Path("/var/lib/models/qwen4-35b-a3b-ud"),
    Path("/var/lib/models/qwen4-35b-a3b-q8"),
    Path.home() / "models",
]
UD_SHARDS = (
    ("Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf", 25096552544),
    ("Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf", 11520258240),
)
Q8_SHARDS = (
    ("Qwen4-35B-A3B-Q8_0-00001-of-00003.gguf", 10948032),
    ("Qwen4-35B-A3B-Q8_0-00002-of-00003.gguf", 42619392576),
    ("Qwen4-35B-A3B-Q8_0-00003-of-00003.gguf", 6373625248),
)
CONSENT = LOCAL / "requested"
ASKED = LOCAL / "asked"
DOWNLOAD_UNIT = "os-qwen-download.service"
SERVER_UNIT = "os-qwen-server.service"
SERVER_URL = "http://127.0.0.1:8080"
DEFAULT_CTX = int(os.environ.get("OS_QWEN_CTX", "131072"))

RETRYABLE_CURL_CODES = {5, 6, 7, 16, 18, 22, 28, 35, 52, 55, 56, 92}
_LOG_PREFIX_RE = re.compile(r"^\d+\.\d+\.\d+\.\d+\s+[IWE]\s+\S+\s+")


def size(p: Path) -> int:
    try:
        return p.stat().st_size
    except FileNotFoundError:
        return 0


def accepted_sizes(name: str, count: int) -> set[int]:
    sizes = {count}
    for alt_sz, _ in ALT_VARIANTS.get(name, ()):
        sizes.add(alt_sz)
    return sizes


def file_url(name: str) -> str:
    if BASE.startswith("http://127.0.0.1"):
        return BASE + name
    return FILE_URLS.get(name, BASE + name)


def ready(root: Path) -> bool:
    return (root / "verified").is_file() and all(
        (root / f).is_file() and size(root / f) in accepted_sizes(f, n)
        for f, n, _ in FILES
    )


def ud_ready(root: Path) -> bool:
    return all((root / f).is_file() and size(root / f) == n for f, n in UD_SHARDS)


def q8_ready(root: Path) -> bool:
    return all((root / f).is_file() and size(root / f) == n for f, n in Q8_SHARDS)


def installed() -> Path | None:
    for r in (SHARED, LOCAL):
        if ready(r):
            return r
    return next((r for r in EXTRA_DIRS if ud_ready(r) or q8_ready(r)), None)


def progress(root: Path) -> int:
    return sum(
        min(n, max(size(root / f), size(root / (f + ".part")))) for f, n, _ in FILES
    )


def disk_free_bytes(root: Path) -> int:
    probe = root if root.exists() else root.parent
    probe.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(probe).free


def free_check(root: Path) -> None:
    needed = max(0, TOTAL - progress(root))
    free = disk_free_bytes(root)
    if free < needed + 2 * GB:
        raise RuntimeError(
            f"Need {needed / GB:.1f} GB plus 2 GB free. Available {free / GB:.1f} GB."
        )


def valid(p: Path, count: int, digests: tuple[str, ...]) -> bool:
    if not p.is_file():
        return False
    actual = size(p)
    allowed: list[tuple[int, tuple[str, ...]]] = [(count, digests)]
    for alt_sz, alt_sha in ALT_VARIANTS.get(p.name, ()):
        allowed.append((alt_sz, (alt_sha,)))
    matching_digests: set[str] = set()
    for exp_sz, exp_digests in allowed:
        if actual == exp_sz:
            matching_digests.update(exp_digests)
    if not matching_digests:
        return False
    with p.open("rb") as stream:
        got = hashlib.file_digest(stream, "sha256").hexdigest()
    return got in matching_digests


def verify_dir(src: Path) -> None:
    for name, count, digests in FILES:
        candidate = src / name
        print(f"Verifying {candidate}", flush=True)
        if not valid(candidate, count, digests):
            raise RuntimeError(f"Missing or invalid Qwen4 shard: {candidate}")


def fetch(root: Path, background: bool = False, from_dir: Path | None = None) -> None:
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if ready(root):
            return
        (root / "verified").unlink(missing_ok=True)
        free_check(root)
        for name, count, digests in FILES:
            final, temp = root / name, root / (name + ".part")
            if valid(final, count, digests):
                temp.unlink(missing_ok=True)
                continue
            if background and not CONSENT.is_file():
                return

            if from_dir is not None:
                candidate = from_dir / name
                if valid(candidate, count, digests):
                    print(f"Staging verified local {name}", flush=True)
                    shutil.copyfile(candidate, temp)
                    temp.replace(final)
                    continue

            if size(temp) > count:
                temp.unlink()
            if size(temp) < count:
                print(f"Downloading {name}", flush=True)
                cmd = [
                    "curl",
                    "--disable",
                    "--fail",
                    "--location",
                    "--proto",
                    "=https,http" if BASE.startswith("http://127.0.0.1") else "=https",
                    "--proto-redir",
                    "=https,http" if BASE.startswith("http://127.0.0.1") else "=https",
                    "--connect-timeout",
                    "15",
                    "--speed-limit",
                    "1024",
                    "--speed-time",
                    "90",
                    "--continue-at",
                    "-",
                    "--output",
                    str(temp),
                    "--silent",
                    "--show-error",
                    "--write-out",
                    "%{http_code}",
                    file_url(name),
                ]
                reply = sp.run(cmd, stdout=sp.PIPE, text=True)
                code = reply.returncode
                if code == 22 and reply.stdout.strip() in ("401", "403", "404", "410"):
                    raise RuntimeError(
                        f"Upstream returned HTTP {reply.stdout.strip()} for {name}. "
                        "Open Local AI to retry or check for an updated manifest."
                    )
                if code in RETRYABLE_CURL_CODES:
                    raise ConnectionError(f"Transfer interrupted (curl {code}).")
                if code != 0:
                    raise RuntimeError(
                        f"Download stopped (curl {code}). Check your network and disk space."
                    )
            print(f"Verifying {name}", flush=True)
            if not valid(temp, count, digests):
                temp.unlink(missing_ok=True)
                raise RuntimeError(
                    f"SHA-256 verification failed for {name}. Open Local AI to retry."
                )
            temp.replace(final)
        (root / "verified").touch()


def notify(msg: str) -> None:
    sp.run(["notify-send", "--app-name=Local AI", "Qwen4", msg], check=False)


def worker() -> None:
    delay = 15
    while CONSENT.is_file():
        try:
            if not installed():
                fetch(LOCAL, background=True)
            if installed():
                CONSENT.unlink(missing_ok=True)
                notify("Qwen4 is ready offline. Open Local AI to chat.")
            return
        except ConnectionError as exc:
            print(f"{exc} Retrying in {delay}s.", flush=True)
            time.sleep(delay)
            delay = min(delay * 2, 60)
        except (OSError, RuntimeError) as exc:
            CONSENT.unlink(missing_ok=True)
            notify(str(exc))
            raise


def service(action: str, unit: str = DOWNLOAD_UNIT) -> sp.CompletedProcess:
    return sp.run(["systemctl", "--user", action, unit], check=True)


def question(text: str, yes: str, no: str) -> bool:
    """Headless/non-Wayland fallback dialog (kept for unit tests and non-Quickshell environments)."""
    if shutil.which("zenity"):
        r = sp.run(
            [
                "zenity",
                "--question",
                "--title=Local AI",
                "--width=440",
                "--no-markup",
                f"--text={text}",
                f"--ok-label={yes}",
                f"--cancel-label={no}",
            ]
        )
        if r.returncode in (0, 1):
            return r.returncode == 0
    raise RuntimeError("Could not open the Local AI dialog.")


def server_healthy(url: str | None = None, timeout: float = 1.0) -> bool:
    target = url or SERVER_URL
    try:
        with urllib.request.urlopen(f"{target}/health", timeout=timeout) as resp:
            return resp.status == 200
    except urllib.error.HTTPError as exc:
        exc.close()
        return False
    except Exception:
        return False


def webui_ready(url: str | None = None, timeout: float = 1.5) -> tuple[bool, str]:
    """Verify GET / serves an actual 200 OK HTML chat application (never a JSON 404)."""
    target = url or SERVER_URL
    req = urllib.request.Request(
        f"{target}/",
        headers={"Accept-Encoding": "gzip"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = resp.headers.get("Content-Type", "").lower()
            body = resp.read(256)
            if resp.status == 200 and "text/html" in ctype and len(body) > 0:
                return True, ""
            return False, f"Unexpected response on {target}/ (HTTP {resp.status}, {ctype or 'no content-type'})"
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        return False, f"Web Chat UI returned HTTP {code} on {target}/"
    except Exception as exc:
        return False, str(exc)


def describe_model(root: Path) -> dict:
    is_q8 = q8_ready(root) and not ud_ready(root)
    mmproj = (root / "mmproj-Qwen4-35B-A3B-Q8_0.gguf").is_file()
    draft_q4 = (root / "mtp-Qwen4-35B-A3B-Q4_0.gguf").is_file()
    draft_q8 = (root / "mtp-Qwen4-35B-A3B-Q8_0.gguf").is_file()
    if is_q8:
        base_bytes = sum(n for _, n in Q8_SHARDS)
        quant = "Q8_0"
    else:
        base_bytes = sum(n for _, n in UD_SHARDS)
        quant = "UD-Q4_K_XL"
    ctx = DEFAULT_CTX
    extra_bytes = (614194208 if mmproj else 0) + (
        1087188640 if draft_q4 else (2006806176 if draft_q8 else 0)
    )
    total_bytes = base_bytes + extra_bytes
    return {
        "title": "Qwen4-35B-A3B",
        "quant": quant,
        "path": str(root),
        "weights_gb": round(total_bytes / GB, 1),
        "target_ram_bytes": int(total_bytes * 0.96),
        "ctx": ctx,
        "has_vision": mmproj,
        "has_mtp": draft_q4 or draft_q8 or not is_q8,
    }


def format_gib(num_bytes: int) -> str:
    if num_bytes <= 0:
        return ""
    return f"{num_bytes / GIB:.1f} GiB"


def clean_log_line(raw: str) -> str:
    line = raw.strip()
    if not line:
        return ""
    if "]: " in line and line.startswith(("Jan ", "Feb ", "Mar ", "Apr ", "May ", "Jun ", "Jul ", "Aug ", "Sep ", "Oct ", "Nov ", "Dec ")):
        line = line.split("]: ", 1)[1].strip()
    line = _LOG_PREFIX_RE.sub("", line)
    return line[:120]


def parse_startup_progress(
    journal_text: str,
    mem_bytes: int,
    target_bytes: int,
    healthy: bool,
    ui_ok: bool,
) -> tuple[int, float, str, str]:
    """Compute (step 1..4, progress 0..1, headline, latest_log_line) from systemd + HTTP probes."""
    lines = [clean_log_line(ln) for ln in journal_text.splitlines()]
    lines = [ln for ln in lines if ln and not ln.startswith("Started ")]
    last_line = lines[-1] if lines else ""

    if healthy and ui_ok:
        return 4, 1.0, "Ready — Opening Llama Chat…", last_line or "listening on http://127.0.0.1:8080"

    step = 1
    prog = 0.08
    headline = "Starting Local AI server…"

    if "Opened Apple" in journal_text or "llama_server: initializing" in journal_text:
        step = 1
        prog = 0.16
        headline = "Attached M4 Max 40-core AGX3 GPU…"

    if "load_model: loading model" in journal_text:
        step = 2
        mem_frac = min(1.0, max(0.0, mem_bytes / max(1, target_bytes)))
        prog = max(prog, 0.22 + 0.54 * mem_frac)
        headline = "Loading Qwen4-35B-A3B weights into unified memory…"

    if "loading draft model" in journal_text or "loaded multimodal model" in journal_text:
        step = 3
        prog = max(prog, 0.82)
        headline = "Loading speculative MTP head & vision projector…"

    if (
        "initializing, n_slots" in journal_text
        or "model loaded" in journal_text
        or "listening on" in journal_text
        or healthy
    ):
        step = 4
        prog = max(prog, 0.94)
        headline = "Allocating KV cache & verifying Web Chat UI…"

    return step, round(min(0.98, prog), 3), headline, last_line


def query_unit_props(unit: str) -> dict[str, str]:
    r = sp.run(
        [
            "systemctl",
            "--user",
            "show",
            unit,
            "--property=ActiveState,SubState,MemoryCurrent,InvocationID,Result,ExecMainStatus",
        ],
        stdout=sp.PIPE,
        stderr=sp.DEVNULL,
        text=True,
        check=False,
    )
    props: dict[str, str] = {}
    for line in r.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            props[k.strip()] = v.strip()
    return props


def parse_memory_current(raw: str) -> int:
    if not raw or not raw.isdigit():
        return 0
    val = int(raw)
    # systemd uses UINT64_MAX when MemoryCurrent is unset
    if val <= 0 or val >= (1 << 62):
        return 0
    return val


def query_unit_journal(unit: str, invocation_id: str) -> str:
    cmd = ["journalctl", "--user", "--no-pager", "-o", "cat", "-n", "40"]
    if invocation_id:
        cmd.append(f"_SYSTEMD_INVOCATION_ID={invocation_id}")
    else:
        cmd += ["-u", unit]
    r = sp.run(cmd, stdout=sp.PIPE, stderr=sp.DEVNULL, text=True, check=False)
    return r.stdout


def find_chrome() -> str | None:
    for candidate in (
        shutil.which("google-chrome-stable"),
        shutil.which("google-chrome"),
        "/run/current-system/sw/bin/google-chrome-stable",
        "/run/current-system/sw/bin/google-chrome",
    ):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def spawn_detached(argv: list[str]) -> bool:
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("niri"):
        r = sp.run(
            ["niri", "msg", "action", "spawn", "--", *argv],
            stdout=sp.DEVNULL,
            stderr=sp.DEVNULL,
            check=False,
        )
        if r.returncode == 0:
            return True
    try:
        sp.Popen(
            argv,
            stdin=sp.DEVNULL,
            stdout=sp.DEVNULL,
            stderr=sp.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        return True
    except OSError:
        return False


def spawn_chat_window() -> tuple[bool, str]:
    """Open Chrome app window ONLY after confirming both /health and / HTML UI are 200 OK."""
    if not server_healthy():
        return False, "Local AI server is not ready on 127.0.0.1:8080 yet."
    ui_ok, ui_err = webui_ready()
    if not ui_ok:
        return False, f"{ui_err}. Use Restart or Terminal Chat instead."
    chrome = find_chrome()
    if chrome:
        if spawn_detached([chrome, f"--app={SERVER_URL}"]):
            return True, ""
    if shutil.which("ghostty") and spawn_detached(["ghostty", "-e", "os-qwen", "chat"]):
        return True, ""
    return False, f"Open {SERVER_URL} in your browser to chat."


def open_webui() -> None:
    """Headless / fallback launcher that verifies Web UI 200 OK HTML before opening Chrome."""
    if not server_healthy():
        service("start", SERVER_UNIT)
    elif not webui_ready()[0]:
        service("restart", SERVER_UNIT)

    for _ in range(90):
        if server_healthy() and webui_ready()[0]:
            break
        time.sleep(0.5)

    chrome = find_chrome()
    if chrome and server_healthy() and webui_ready()[0]:
        os.execlp(chrome, chrome, f"--app={SERVER_URL}")
    os.execlp("ghostty", "ghostty", "-e", "os-qwen", "chat")


def active_download_shard(root: Path) -> str:
    for idx, (name, count, _digests) in enumerate(FILES, start=1):
        final = root / name
        part = root / (name + ".part")
        if final.is_file() and size(final) in accepted_sizes(name, count):
            continue
        cur = max(size(final), size(part))
        return f"Shard {idx}/{len(FILES)} · {name} ({cur / GB:.2f} / {count / GB:.2f} GB)"
    return ""


class LocalAiBackend:
    """JSONL controller driving LocalAi.qml with live GPU loading & download telemetry."""

    def __init__(self, welcome: bool = False, manage: bool = False) -> None:
        self.welcome = welcome
        self.manage = manage
        self.running = True
        self.auto_open = not manage
        self.expecting_start = False
        self.start_ts: float = 0.0
        self.error_msg = ""
        self._restarted_stale_ui = False
        self._last_payload = ""
        self._last_dl_bytes: int | None = None
        self._last_dl_ts: float | None = None
        self._dl_rate_bps: float = 0.0
        self._stdin_buf = ""

    def emit(self, obj: dict) -> None:
        raw = json.dumps(obj, separators=(",", ":"))
        if obj.get("event") == "state" and raw == self._last_payload:
            return
        if obj.get("event") == "state":
            self._last_payload = raw
        try:
            sys.stdout.write(raw + "\n")
            sys.stdout.flush()
        except BrokenPipeError:
            self.running = False

    def start_server(self, auto_open: bool, restart: bool = False) -> None:
        self.error_msg = ""
        self.auto_open = auto_open
        self.expecting_start = True
        self.start_ts = time.monotonic()
        try:
            service("restart" if restart else "start", SERVER_UNIT)
        except sp.CalledProcessError as exc:
            self.expecting_start = False
            self.error_msg = f"Failed to start {SERVER_UNIT} (exit {exc.returncode})."

    def stop_server(self) -> None:
        self.error_msg = ""
        self.expecting_start = False
        self.auto_open = False
        try:
            service("stop", SERVER_UNIT)
        except sp.CalledProcessError as exc:
            self.error_msg = f"Failed to stop {SERVER_UNIT} (exit {exc.returncode})."

    def start_download(self) -> None:
        self.error_msg = ""
        try:
            LOCAL.mkdir(parents=True, exist_ok=True)
            ASKED.touch()
            free_check(LOCAL)
            CONSENT.touch()
            service("start", DOWNLOAD_UNIT)
        except Exception as exc:
            self.error_msg = str(exc)

    def pause_download(self) -> None:
        self.error_msg = ""
        CONSENT.unlink(missing_ok=True)
        try:
            service("stop", DOWNLOAD_UNIT)
        except sp.CalledProcessError:
            pass

    def bootstrap(self) -> None:
        root = installed()
        if root is not None:
            props = query_unit_props(SERVER_UNIT)
            active = props.get("ActiveState", "")
            healthy = server_healthy(timeout=0.6)
            ui_ok, _ = webui_ready(timeout=0.8) if healthy else (False, "")

            if healthy and not ui_ok and not self._restarted_stale_ui:
                # Self-heal a running server started from an older build without embedded UI
                self._restarted_stale_ui = True
                self.start_server(auto_open=not self.manage, restart=True)
            elif active in ("active", "activating") or healthy:
                if not healthy and not self.manage:
                    self.expecting_start = True
                    self.auto_open = True
                    self.start_ts = time.monotonic()
            elif not self.manage and not self.welcome:
                # Cold start when user opens Local AI: begin loading onto GPU immediately
                self.start_server(auto_open=True, restart=False)
        elif CONSENT.is_file():
            try:
                service("start", DOWNLOAD_UNIT)
            except sp.CalledProcessError:
                pass

    def compute_download_state(self) -> dict:
        done = progress(LOCAL)
        now = time.monotonic()
        dl_props = query_unit_props(DOWNLOAD_UNIT)
        active = CONSENT.is_file() or dl_props.get("ActiveState") in ("active", "activating")

        if active:
            if self._last_dl_bytes is not None and self._last_dl_ts is not None:
                dt = max(0.05, now - self._last_dl_ts)
                delta = max(0, done - self._last_dl_bytes)
                inst = delta / dt
                if inst > 0 or self._dl_rate_bps == 0:
                    self._dl_rate_bps = inst if self._dl_rate_bps == 0 else (0.7 * self._dl_rate_bps + 0.3 * inst)
            self._last_dl_bytes = done
            self._last_dl_ts = now
        else:
            self._dl_rate_bps = 0.0
            self._last_dl_bytes = done
            self._last_dl_ts = now

        rem = max(0, TOTAL - done)
        free = disk_free_bytes(LOCAL)
        speed_text = f"{self._dl_rate_bps / (10**6):.1f} MB/s" if active and self._dl_rate_bps > 50_000 else ""
        eta_text = ""
        if active and self._dl_rate_bps > 50_000 and rem > 0:
            eta_s = int(rem / self._dl_rate_bps)
            mins, secs = divmod(eta_s, 60)
            eta_text = f"~{mins}m {secs:02d}s" if mins < 60 else f"~{mins // 60}h {mins % 60:02d}m"

        return {
            "done_gb": round(done / GB, 2),
            "total_gb": round(TOTAL / GB, 1),
            "remaining_gb": round(rem / GB, 1),
            "free_gb": round(free / GB, 1),
            "space_ok": free >= rem + 2 * GB,
            "active": active,
            "fraction": round(min(1.0, done / max(1, TOTAL)), 4),
            "speed_text": speed_text,
            "eta_text": eta_text,
            "shard_label": active_download_shard(LOCAL),
        }

    def tick(self) -> None:
        root = installed()
        if root is None:
            dl = self.compute_download_state()
            view = "downloading" if (dl["active"] or dl["done_gb"] > 0.05 and CONSENT.is_file()) else (
                "downloading" if (not self.welcome and dl["done_gb"] > 0.05 and not CONSENT.is_file()) else "consent"
            )
            self.emit({"event": "state", "view": view, "download": dl, "error": self.error_msg})
            return

        model = describe_model(root)
        props = query_unit_props(SERVER_UNIT)
        active_state = props.get("ActiveState", "inactive")
        mem_bytes = parse_memory_current(props.get("MemoryCurrent", ""))
        mem_text = format_gib(mem_bytes)
        inv_id = props.get("InvocationID", "")

        healthy = server_healthy(timeout=0.5) if active_state == "active" else False
        ui_ok, ui_err = webui_ready(timeout=0.7) if healthy else (False, "")

        if healthy and not ui_ok and not self._restarted_stale_ui:
            self._restarted_stale_ui = True
            self.start_server(auto_open=self.auto_open, restart=True)
            healthy = False

        if healthy:
            if not ui_ok and not self.error_msg:
                self.error_msg = f"{ui_err}. Click Restart to reload embedded Llama Chat UI, or use Terminal."
            if ui_ok and self.expecting_start and self.auto_open:
                self.expecting_start = False
                self.emit(
                    {
                        "event": "state",
                        "view": "starting",
                        "model": model,
                        "server": {
                            "url": SERVER_URL,
                            "memory_text": mem_text,
                            "elapsed_text": f"{max(0.1, time.monotonic() - self.start_ts):.1f}s" if self.start_ts else "",
                            "step": 4,
                            "progress": 1.0,
                            "headline": "Ready ✓ — Opening Llama Chat…",
                            "log_line": f"Verified 200 OK HTML on {SERVER_URL}/",
                            "auto_open": self.auto_open,
                            "webui_ok": True,
                        },
                        "error": "",
                    }
                )
                ok, err = spawn_chat_window()
                if ok:
                    time.sleep(0.28)
                    self.emit({"event": "close"})
                    self.running = False
                    return
                self.error_msg = err

            self.expecting_start = False
            self.emit(
                {
                    "event": "state",
                    "view": "running",
                    "model": model,
                    "server": {
                        "url": SERVER_URL,
                        "memory_text": mem_text,
                        "elapsed_text": "",
                        "step": 4,
                        "progress": 1.0,
                        "headline": "Ready",
                        "log_line": "",
                        "auto_open": self.auto_open,
                        "webui_ok": ui_ok,
                    },
                    "error": self.error_msg,
                }
            )
            return

        if active_state in ("active", "activating") or (
            self.expecting_start and (time.monotonic() - self.start_ts) < 3.0
        ):
            if self.start_ts <= 0:
                self.start_ts = time.monotonic()
            journal_text = query_unit_journal(SERVER_UNIT, inv_id)
            step, prog, headline, log_line = parse_startup_progress(
                journal_text,
                mem_bytes,
                model["target_ram_bytes"],
                healthy=False,
                ui_ok=False,
            )
            elapsed = f"{max(0.0, time.monotonic() - self.start_ts):.1f}s"
            self.emit(
                {
                    "event": "state",
                    "view": "starting",
                    "model": model,
                    "server": {
                        "url": SERVER_URL,
                        "memory_text": mem_text,
                        "elapsed_text": elapsed,
                        "step": step,
                        "progress": prog,
                        "headline": headline,
                        "log_line": log_line,
                        "auto_open": self.auto_open,
                        "webui_ok": False,
                    },
                    "error": self.error_msg,
                }
            )
            return

        # Inactive or failed
        if active_state == "failed" and not self.error_msg:
            journal_text = query_unit_journal(SERVER_UNIT, inv_id)
            tail = clean_log_line(journal_text.splitlines()[-1]) if journal_text.strip() else ""
            self.error_msg = f"Local AI server exited ({props.get('Result', 'failed')}). {tail}".strip()
        self.expecting_start = False
        self.emit(
            {
                "event": "state",
                "view": "stopped",
                "model": model,
                "server": {
                    "url": SERVER_URL,
                    "memory_text": "",
                    "elapsed_text": "",
                    "step": 0,
                    "progress": 0.0,
                    "headline": "Stopped",
                    "log_line": "",
                    "auto_open": self.auto_open,
                    "webui_ok": False,
                },
                "error": self.error_msg,
            }
        )

    def handle_cmd(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except Exception:
            return
        cmd = msg.get("cmd", "")
        if cmd == "start_server":
            self.start_server(auto_open=bool(msg.get("auto_open", True)), restart=False)
            self.tick()
        elif cmd == "restart_server":
            self._restarted_stale_ui = True
            self.start_server(auto_open=False, restart=True)
            self.tick()
        elif cmd == "stop_server":
            self.stop_server()
            self.tick()
        elif cmd == "set_auto_open":
            self.auto_open = bool(msg.get("auto_open", True))
            self.tick()
        elif cmd == "open_chat":
            ok, err = spawn_chat_window()
            if ok:
                self.emit({"event": "close"})
                self.running = False
            else:
                self.error_msg = err
                self.tick()
        elif cmd == "open_terminal":
            if shutil.which("ghostty") and spawn_detached(["ghostty", "-e", "os-qwen", "chat"]):
                self.emit({"event": "close"})
                self.running = False
            else:
                self.error_msg = "Could not launch Ghostty terminal."
                self.tick()
        elif cmd == "start_download":
            self.start_download()
            self.tick()
        elif cmd == "pause_download":
            self.pause_download()
            self.tick()
        elif cmd == "dismiss_welcome":
            LOCAL.mkdir(parents=True, exist_ok=True)
            ASKED.touch()
            self.running = False
        elif cmd == "quit":
            self.running = False

    def run(self) -> int:
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, "running", False))
        signal.signal(signal.SIGINT, lambda *_: setattr(self, "running", False))
        self.bootstrap()
        self.tick()

        sel = selectors.DefaultSelector()
        sel.register(sys.stdin, selectors.EVENT_READ)
        try:
            while self.running:
                events = sel.select(timeout=0.4)
                for _key, _mask in events:
                    chunk = os.read(sys.stdin.fileno(), 4096)
                    if not chunk:
                        self.running = False
                        break
                    self._stdin_buf += chunk.decode("utf-8", errors="replace")
                    while "\n" in self._stdin_buf:
                        line, self._stdin_buf = self._stdin_buf.split("\n", 1)
                        if line.strip():
                            self.handle_cmd(line)
                if self.running:
                    self.tick()
        finally:
            sel.close()
        return 0


def launch(root: Path, serve: bool = False) -> None:
    bin_name = "llama-server" if serve else "llama-cli"
    is_q8 = q8_ready(root) and not ud_ready(root)
    model_file = root / (Q8_SHARDS[0][0] if is_q8 else UD_SHARDS[0][0])
    kv_type = "q8_0" if is_q8 else "f16"
    ctx_size = str(DEFAULT_CTX)
    args = [
        bin_name,
        "--offline",
        "-m",
        str(model_file),
        "-ngl",
        "99",
        "-fa",
        "on",
        "-b",
        "2048",
        "-ub",
        "2048",
        "--cpu-mask",
        "0xffe0",
        "--cpu-strict",
        "1",
        "-t",
        "11",
        "-c",
        ctx_size,
        "-ctk",
        kv_type,
        "-ctv",
        kv_type,
        "--cache-ram",
        "0",
        "--load-mode",
        "auto",
        "--lazy-mode",
        "auto",
        "--reasoning-effort",
        "low",
        "--jinja",
    ]
    mmproj = root / "mmproj-Qwen4-35B-A3B-Q8_0.gguf"
    if mmproj.is_file():
        args += ["--mmproj", str(mmproj)]
    draft_q4 = root / "mtp-Qwen4-35B-A3B-Q4_0.gguf"
    draft_q8 = root / "mtp-Qwen4-35B-A3B-Q8_0.gguf"
    draft = draft_q4 if draft_q4.is_file() else (draft_q8 if draft_q8.is_file() else None)
    if draft is not None:
        args += ["-md", str(draft), "--spec-type", "draft-mtp", "--spec-draft-n-max", "2", "-ngld", "99"]
    elif not is_q8:
        args += ["--spec-type", "draft-mtp", "--spec-draft-n-max", "2", "-ngld", "99"]
    if serve:
        args += ["--alias", "qwen4", "--host", "127.0.0.1", "--port", "8080", "-np", "1"]
    os.execvp(args[0], args)


def pause_on_tty_error(msg: str) -> None:
    print(f"\nLocal AI error: {msg}", file=sys.stderr, flush=True)
    if sys.stdin.isatty():
        try:
            input("\nPress Enter to close…")
        except EOFError:
            pass


def chat_terminal(standalone: bool = False) -> None:
    """Attach interactive llama-cli TUI to the shared os-qwen-server (zero extra GPU RAM)."""
    root = installed()
    if not root:
        pause_on_tty_error("Qwen4 weights are not installed yet. Open Local AI to download them first.")
        raise SystemExit(1)

    if standalone:
        launch(root, serve=False)
        return

    if not server_healthy(timeout=0.8):
        model = describe_model(root)
        t0 = time.monotonic()
        try:
            service("start", SERVER_UNIT)
        except sp.CalledProcessError as exc:
            pause_on_tty_error(f"Could not start {SERVER_UNIT} (exit {exc.returncode}).")
            raise SystemExit(1)

        while not server_healthy(timeout=0.8):
            props = query_unit_props(SERVER_UNIT)
            state = props.get("ActiveState", "inactive")
            mem_bytes = parse_memory_current(props.get("MemoryCurrent", ""))
            inv_id = props.get("InvocationID", "")
            journal = query_unit_journal(SERVER_UNIT, inv_id)
            if state == "failed":
                tail = clean_log_line(journal.splitlines()[-1]) if journal.strip() else "server exited"
                pause_on_tty_error(f"{SERVER_UNIT} failed: {tail}")
                raise SystemExit(1)
            if time.monotonic() - t0 > 120:
                pause_on_tty_error(f"Timed out waiting for {SERVER_UNIT} on {SERVER_URL}.")
                raise SystemExit(1)
            _step, _prog, headline, _line = parse_startup_progress(
                journal, mem_bytes, model["target_ram_bytes"], False, False
            )
            mem_str = f" · {format_gib(mem_bytes)}" if mem_bytes > 0 else ""
            elapsed = time.monotonic() - t0
            sys.stdout.write(f"\r\033[K✦ {headline}{mem_str} [{elapsed:.1f}s]")
            sys.stdout.flush()
            time.sleep(0.35)
        sys.stdout.write("\r\033[K")
        sys.stdout.flush()

    os.execvp("llama-cli", ["llama-cli", "--server-base", SERVER_URL])


def can_use_quickshell() -> bool:
    if not os.environ.get("WAYLAND_DISPLAY"):
        return False
    if not shutil.which("quickshell"):
        return False
    qml_path = Path(os.environ.get("OS_QWEN_QML") or Path(__file__).with_name("LocalAi.qml"))
    return qml_path.is_file()


def launch_quickshell_ui(welcome: bool = False, manage: bool = False) -> int:
    qml_path = os.environ.get("OS_QWEN_QML") or str(Path(__file__).with_name("LocalAi.qml"))
    env = os.environ.copy()
    env["OS_QWEN_PY"] = sys.executable
    env["OS_QWEN_SCRIPT"] = str(Path(__file__).resolve())
    env["OS_QWEN_WELCOME"] = "1" if welcome else "0"
    env["OS_QWEN_MANAGE"] = "1" if manage else "0"
    return sp.run(["quickshell", "--no-duplicate", "-p", qml_path], env=env, check=False).returncode


def desktop(welcome: bool, manage: bool = False) -> None:
    root = installed()
    if root:
        if welcome:
            return
        if can_use_quickshell():
            launch_quickshell_ui(welcome=False, manage=manage)
            return
        open_webui()
        return

    LOCAL.mkdir(parents=True, exist_ok=True)
    if CONSENT.is_file():
        service("start", DOWNLOAD_UNIT)
        if not welcome:
            if can_use_quickshell():
                launch_quickshell_ui(welcome=False, manage=manage)
                return
            done = progress(LOCAL)
            if question(
                f"Qwen4  •  {done / GB:.1f} of {TOTAL / GB:.1f} GB downloaded\n\n"
                "The download resumes automatically after network interruptions and verifies SHA-256 digests before use.",
                "Pause download",
                "Keep downloading",
            ):
                CONSENT.unlink(missing_ok=True)
                service("stop", DOWNLOAD_UNIT)
        return

    if welcome and ASKED.exists():
        return

    if can_use_quickshell():
        launch_quickshell_ui(welcome=welcome, manage=manage)
        return

    remaining = max(0.0, (TOTAL - progress(LOCAL)) / GB)
    answer = question(
        f"Use Qwen4 on this Mac?\n\n"
        f"Download {remaining:.1f} GB from Hugging Face in the background. "
        "It resumes cleanly across sleep, Wi-Fi changes, and reboots. "
        "Open Local AI anytime to check progress, pause, or chat offline.",
        "Download" if progress(LOCAL) == 0 else "Resume",
        "Later",
    )
    ASKED.touch()
    if answer:
        free_check(LOCAL)
        CONSENT.touch()
        service("start", DOWNLOAD_UNIT)
        notify("Downloading Qwen4 in the background. Open Local AI to check progress or pause.")


def print_status() -> None:
    root = installed()
    if not root:
        suffix = " (downloading)" if CONSENT.exists() else ""
        print(f"{progress(LOCAL) / GB:.1f} / {TOTAL / GB:.1f} GB{suffix}")
        return
    meta = describe_model(root)
    props = query_unit_props(SERVER_UNIT)
    state = props.get("ActiveState", "inactive")
    mem = format_gib(parse_memory_current(props.get("MemoryCurrent", "")))
    healthy = server_healthy(timeout=0.5) if state == "active" else False
    ui_ok = webui_ready(timeout=0.5)[0] if healthy else False
    parts = [str(root), f"{meta['title']} ({meta['quant']})"]
    if healthy and ui_ok:
        parts.append(f"running on {SERVER_URL}" + (f" [{mem}]" if mem else ""))
    elif state in ("active", "activating"):
        parts.append(f"starting ({state})" + (f" [{mem}]" if mem else ""))
    else:
        parts.append("stopped")
    print(" · ".join(parts))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        nargs="?",
        default="open",
        choices=[
            "open",
            "manage",
            "welcome",
            "backend",
            "stop",
            "restart",
            "worker",
            "chat",
            "serve",
            "status",
            "stage",
            "verify",
            "files",
        ],
    )
    parser.add_argument("--welcome", action="store_true", help="Internal backend welcome mode")
    parser.add_argument("--manage", action="store_true", help="Open control panel without auto-closing")
    parser.add_argument("--standalone", action="store_true", help="Load weights directly in llama-cli instead of attaching to os-qwen-server")
    parser.add_argument("--models-dir", type=Path, help="Target models root directory (e.g. /var/lib/models)")
    parser.add_argument("--from-dir", type=Path, help="Optional verified local directory containing Qwen4 UD-Q4_K_XL GGUFs")
    args = parser.parse_args()

    if args.action == "files":
        for name, _, _ in FILES:
            print(name)
    elif args.action == "verify":
        if not args.from_dir:
            parser.error("verify requires --from-dir")
        verify_dir(args.from_dir)
    elif args.action == "stage":
        if not args.models_dir:
            parser.error("stage requires --models-dir")
        fetch(args.models_dir / PROFILE, background=False, from_dir=args.from_dir)
    elif args.action == "worker":
        worker()
    elif args.action == "backend":
        raise SystemExit(LocalAiBackend(welcome=args.welcome, manage=args.manage).run())
    elif args.action == "stop":
        service("stop", SERVER_UNIT)
        print("Stopped os-qwen-server.service and freed GPU memory.")
    elif args.action == "restart":
        service("restart", SERVER_UNIT)
        print("Restarting os-qwen-server.service…")
    elif args.action == "status":
        print_status()
    elif args.action == "chat":
        chat_terminal(standalone=args.standalone)
    elif args.action == "serve":
        root = installed()
        if not root:
            raise SystemExit("Qwen4 weights are not installed yet. Run 'os-qwen' to download.")
        launch(root, serve=True)
    else:
        try:
            desktop(
                welcome=(args.action == "welcome"),
                manage=(args.action == "manage" or args.manage),
            )
        except (OSError, RuntimeError, sp.CalledProcessError) as exc:
            print(f"Local AI error: {exc}", file=sys.stderr)
            if args.action != "welcome":
                notify(str(exc))
            raise SystemExit(1)


if __name__ == "__main__":
    main()
