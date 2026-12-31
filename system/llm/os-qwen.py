"""Local AI (Qwen4-35B-A3B-Q8_0) consent downloader, offline staging, and launcher."""
import argparse
import fcntl
import hashlib
import os
from pathlib import Path
import shutil
import subprocess as sp
import sys
import time
import urllib.request

BASE = "https://huggingface.co/ggml-org/Qwen4-35B-A3B-GGUF/resolve/main/"
PROFILE = "qwen4-35b-a3b"

# Exact LFS byte counts and accepted SHA-256 digests (MTP accepts both the
# current Hugging Face LFS revision and the verified Dec-2026 local release).
FILES: list[tuple[str, int, tuple[str, ...]]] = [
    (
        "Qwen4-35B-A3B-Q8_0-00001-of-00003.gguf",
        10948032,
        ("b03df4acf9c15005f646f0fe5800e08f6612d8e91542037c5efec740752afe97",),
    ),
    (
        "Qwen4-35B-A3B-Q8_0-00002-of-00003.gguf",
        42619392576,
        ("3c4409015f3c39342f41797094ba5d0789c4001c8cf5ad0162292f9737146ff7",),
    ),
    (
        "Qwen4-35B-A3B-Q8_0-00003-of-00003.gguf",
        6373625248,
        ("1711040e2f336c3772a028c25efd184327278ee07461ae4f2e913da883f15a8d",),
    ),
    (
        "mmproj-Qwen4-35B-A3B-Q8_0.gguf",
        614194208,
        ("a9a7a9f782a7865bf7df063814d0c7914d4c726979c397f9bcad7bd8a79cc491",),
    ),
    (
        "mtp-Qwen4-35B-A3B-Q8_0.gguf",
        2006806176,
        (
            "26cf4dec3de9cbca3ed3f5a72278b091f86ab90320d4eaffc2b1557b744f7eb2",
            "665a2bdff3350c3fece326cb27c93d181ef1a24eeaf7490cc07b9127714ab0e4",
        ),
    ),
]
TOTAL = sum(n for _, n, _ in FILES)
GB = 10**9

SHARED = Path(os.environ.get("OS_QWEN_SHARED_DIR", f"/var/lib/models/{PROFILE}"))
DATA_HOME = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local/share"))
LOCAL = Path(os.environ.get("OS_QWEN_LOCAL_DIR", str(DATA_HOME / "os-qwen" / PROFILE)))
EXTRA_DIRS: list[Path] = [
    Path("/var/lib/models/qwen4-35b-a3b-ud"),
    Path.home() / "models",
]
UD_SHARDS = (
    ("Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf", 25096552544),
    ("Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf", 11520258240),
)
CONSENT = LOCAL / "requested"
ASKED = LOCAL / "asked"
DOWNLOAD_UNIT = "os-qwen-download.service"
SERVER_UNIT = "os-qwen-server.service"
SERVER_URL = "http://127.0.0.1:8080"

RETRYABLE_CURL_CODES = {5, 6, 7, 16, 18, 22, 28, 35, 52, 55, 56, 92}


def size(p: Path) -> int:
    try:
        return p.stat().st_size
    except FileNotFoundError:
        return 0


def ready(root: Path) -> bool:
    return (root / "verified").is_file() and all(
        (root / f).is_file() and size(root / f) == n for f, n, _ in FILES
    )


def ud_ready(root: Path) -> bool:
    return all((root / f).is_file() and size(root / f) == n for f, n in UD_SHARDS)


def installed() -> Path | None:
    for r in (SHARED, LOCAL):
        if ready(r):
            return r
    return next((r for r in EXTRA_DIRS if ud_ready(r)), None)


def progress(root: Path) -> int:
    return sum(
        min(n, max(size(root / f), size(root / (f + ".part")))) for f, n, _ in FILES
    )


def free_check(root: Path) -> None:
    probe = root if root.exists() else root.parent
    probe.mkdir(parents=True, exist_ok=True)
    needed = max(0, TOTAL - progress(root))
    free = shutil.disk_usage(probe).free
    if free < needed + 2 * GB:
        raise RuntimeError(
            f"Need {needed / GB:.1f} GB plus 2 GB free. Available {free / GB:.1f} GB."
        )


def valid(p: Path, count: int, digests: tuple[str, ...]) -> bool:
    if not p.is_file() or size(p) != count:
        return False
    with p.open("rb") as stream:
        got = hashlib.file_digest(stream, "sha256").hexdigest()
    return got in digests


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
                    BASE + name,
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
    if r.returncode not in (0, 1):
        raise RuntimeError("Could not open the Local AI dialog.")
    return r.returncode == 0


def server_healthy() -> bool:
    try:
        with urllib.request.urlopen(f"{SERVER_URL}/health", timeout=1.0) as resp:
            return resp.status == 200
    except Exception:
        return False


def open_webui() -> None:
    if not server_healthy():
        service("start", SERVER_UNIT)
        for _ in range(60):
            if server_healthy():
                break
            time.sleep(0.5)
    chrome = shutil.which("google-chrome-stable") or shutil.which("google-chrome")
    if chrome and server_healthy():
        os.execlp(chrome, chrome, f"--app={SERVER_URL}")
    os.execlp("ghostty", "ghostty", "-e", "os-qwen", "chat")


def launch(root: Path, serve: bool = False) -> None:
    bin_name = "llama-server" if serve else "llama-cli"
    is_ud = ud_ready(root) and not (root / FILES[0][0]).is_file()
    model_file = root / (UD_SHARDS[0][0] if is_ud else FILES[0][0])
    kv_type = "f16" if is_ud else "q8_0"
    ctx_size = "16384" if is_ud else "32768"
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
    mmproj = root / FILES[3][0]
    if mmproj.is_file():
        args += ["--mmproj", str(mmproj)]
    draft_q4 = root / "mtp-Qwen4-35B-A3B-Q4_0.gguf"
    draft_q8 = root / FILES[4][0]
    draft = draft_q4 if draft_q4.is_file() else (draft_q8 if draft_q8.is_file() else None)
    if draft is not None:
        args += ["-md", str(draft), "--spec-type", "draft-mtp", "--spec-draft-n-max", "1", "-ngld", "99"]
    elif is_ud:
        args += ["--spec-type", "draft-mtp", "--spec-draft-n-max", "1", "-ngld", "99"]
    if serve:
        args += ["--alias", "qwen4", "--host", "127.0.0.1", "--port", "8080", "-np", "1"]
    os.execvp(args[0], args)


def desktop(welcome: bool) -> None:
    root = installed()
    if root:
        if not welcome:
            open_webui()
        return
    LOCAL.mkdir(parents=True, exist_ok=True)
    if CONSENT.is_file():
        service("start", DOWNLOAD_UNIT)
        if not welcome:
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        nargs="?",
        default="open",
        choices=["open", "welcome", "worker", "chat", "serve", "status", "stage", "verify", "files"],
    )
    parser.add_argument("--models-dir", type=Path, help="Target models root directory (e.g. /var/lib/models)")
    parser.add_argument("--from-dir", type=Path, help="Optional verified local directory containing Qwen4 Q8 GGUFs")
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
    elif args.action == "status":
        root = installed()
        if root:
            print(root)
        else:
            suffix = " requested" if CONSENT.exists() else ""
            print(f"{progress(LOCAL) / GB:.1f} / {TOTAL / GB:.1f} GB{suffix}")
    elif args.action in ("chat", "serve"):
        root = installed()
        if not root:
            raise SystemExit("Qwen4 weights are not installed yet. Run 'os-qwen' to download.")
        launch(root, serve=(args.action == "serve"))
    else:
        try:
            desktop(welcome=(args.action == "welcome"))
        except (OSError, RuntimeError, sp.CalledProcessError) as exc:
            if args.action != "welcome":
                sp.run(
                    [
                        "zenity",
                        "--error",
                        "--no-markup",
                        "--title=Local AI",
                        f"--text={exc}",
                    ],
                    check=False,
                )
            raise SystemExit(1)


if __name__ == "__main__":
    main()
