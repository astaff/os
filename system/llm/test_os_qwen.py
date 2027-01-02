"""Unit, state-machine, and local HTTP tests for os-qwen (`python3 -B -m unittest discover -s system/llm`)."""
import gzip
import hashlib
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import socketserver
import tempfile
import threading
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("os_qwen", HERE / "os-qwen.py")
assert spec and spec.loader
q = importlib.util.module_from_spec(spec)
spec.loader.exec_module(q)


def _write_fake_cpu_topology(
    cpu_dir: Path,
    policies: dict[str, tuple[int, str]],
    online: str | None = None,
) -> Path:
    cpufreq = cpu_dir / "cpufreq"
    cpufreq.mkdir(parents=True, exist_ok=True)
    for name, (freq_khz, related_cpus) in policies.items():
        pol = cpufreq / name
        pol.mkdir(parents=True, exist_ok=True)
        (pol / "cpuinfo_max_freq").write_text(f"{freq_khz}\n", encoding="utf-8")
        (pol / "related_cpus").write_text(f"{related_cpus}\n", encoding="utf-8")
    if online is not None:
        (cpu_dir / "online").write_text(f"{online}\n", encoding="utf-8")
    return cpu_dir


def _write_fake_meminfo(path: Path, gib: float) -> Path:
    kb = int(gib * 1024 * 1024)
    path.write_text(f"MemTotal:       {kb} kB\nMemFree:        {kb // 2} kB\n", encoding="utf-8")
    return path


class ConsentAndRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.p_shared = patch.object(q, "SHARED", root / "shared")
        self.p_local = patch.object(q, "LOCAL", root / "local")
        self.p_extra = patch.object(q, "EXTRA_DIRS", [])
        self.p_consent = patch.object(q, "CONSENT", root / "local/requested")
        self.p_asked = patch.object(q, "ASKED", root / "local/asked")
        self.p_qs = patch.object(q, "can_use_quickshell", return_value=False)
        for p in (self.p_shared, self.p_local, self.p_extra, self.p_consent, self.p_asked, self.p_qs):
            p.start()
            self.addCleanup(p.stop)
        self.service = patch.object(q, "service").start()
        self.notify = patch.object(q, "notify").start()
        self.question = patch.object(q, "question", return_value=False).start()
        self.addCleanup(patch.stopall)

    def test_later_leaves_network_untouched_and_suppresses_repeat_welcome(self):
        q.desktop(welcome=True)
        self.assertTrue(q.ASKED.exists())
        self.assertFalse(q.CONSENT.exists())
        self.service.assert_not_called()

        self.question.reset_mock()
        q.desktop(welcome=True)
        self.question.assert_not_called()

    def test_consent_records_marker_and_starts_worker_unit(self):
        self.question.return_value = True
        with patch.object(q, "free_check"):
            q.desktop(welcome=True)
        self.assertTrue(q.ASKED.exists())
        self.assertTrue(q.CONSENT.exists())
        self.service.assert_called_once_with("start", q.DOWNLOAD_UNIT)

    def test_prebaked_shared_weights_skip_welcome_prompt(self):
        q.SHARED.mkdir(parents=True)
        with patch.object(q, "FILES", [("a.gguf", 4, (hashlib.sha256(b"test").hexdigest(),))]):
            (q.SHARED / "a.gguf").write_bytes(b"test")
            (q.SHARED / "verified").touch()
            q.desktop(welcome=True)
        self.question.assert_not_called()
        self.service.assert_not_called()

    def test_missing_upstream_404_clears_consent_and_notifies(self):
        q.LOCAL.mkdir(parents=True)
        q.CONSENT.touch()
        payload = b"hello"
        digest = hashlib.sha256(payload).hexdigest()
        with (
            patch.object(q, "FILES", [("missing.gguf", len(payload), (digest,))]),
            patch.object(q, "TOTAL", len(payload)),
            patch.object(q.sp, "run", return_value=q.sp.CompletedProcess([], 22, "404")),
        ):
            with self.assertRaisesRegex(RuntimeError, "HTTP 404"):
                q.worker()
        self.assertFalse(q.CONSENT.exists())
        self.notify.assert_called_once()

    def test_stage_from_verified_local_directory(self):
        src = Path(self.tmp.name) / "t7-weights"
        dst = Path(self.tmp.name) / "staged"
        src.mkdir()
        payload = b"verified-gguf-bytes" * 100
        digest = hashlib.sha256(payload).hexdigest()
        (src / "shard.gguf").write_bytes(payload)
        with (
            patch.object(q, "FILES", [("shard.gguf", len(payload), (digest,))]),
            patch.object(q, "TOTAL", len(payload)),
        ):
            q.verify_dir(src)
            q.fetch(dst, background=False, from_dir=src)
            self.assertTrue(q.ready(dst))
            (src / "shard.gguf").write_bytes(b"corrupt")
            with self.assertRaises(RuntimeError):
                q.verify_dir(src)

    def test_ud_q4_k_xl_local_models_detected_and_launched(self):
        ud_dir = Path(self.tmp.name) / "models"
        ud_dir.mkdir()
        (ud_dir / "s1.gguf").write_bytes(b"1234")
        (ud_dir / "s2.gguf").write_bytes(b"56789")
        (ud_dir / "mtp-Qwen4-35B-A3B-Q4_0.gguf").write_bytes(b"d")
        cpu_dir = _write_fake_cpu_topology(
            Path(self.tmp.name) / "sys_cpu",
            {
                "policy0": (4512000, "0 5 6 7 8 9"),
                "policy1": (2592000, "1 2 3 4"),
                "policy10": (4512000, "10 11 12 13 14 15"),
            },
            online="0-15",
        )
        meminfo = _write_fake_meminfo(Path(self.tmp.name) / "meminfo", 64.0)
        with (
            patch.dict(os.environ, {"OS_QWEN_BACKEND": "agx3"}),
            patch.object(q, "UD_SHARDS", (("s1.gguf", 4), ("s2.gguf", 5))),
            patch.object(q, "EXTRA_DIRS", [ud_dir]),
            patch.object(q, "SYS_CPU_DIR", cpu_dir),
            patch.object(q, "PROC_MEMINFO", meminfo),
            patch.object(q.os, "execvp") as mock_exec,
        ):
            self.assertEqual(q.installed(), ud_dir)
            q.launch(ud_dir, serve=True)
            cmd = mock_exec.call_args[0][1]
            self.assertIn(str(ud_dir / "s1.gguf"), cmd)
            self.assertIn(str(ud_dir / "mtp-Qwen4-35B-A3B-Q4_0.gguf"), cmd)
            self.assertEqual(cmd[cmd.index("--cpu-mask") + 1], "0xffe1")
            self.assertEqual(cmd[cmd.index("-t") + 1], "12")
            self.assertEqual(cmd[cmd.index("-c") + 1], str(q.DEFAULT_CTX))
            self.assertIn("2048", cmd)


class WebUiVerificationAndBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.ud_dir = root / "models"
        self.ud_dir.mkdir()
        (self.ud_dir / "s1.gguf").write_bytes(b"1234")
        (self.ud_dir / "s2.gguf").write_bytes(b"56789")
        meminfo = _write_fake_meminfo(root / "meminfo", 64.0)
        self.patches = [
            patch.object(q, "SHARED", root / "shared"),
            patch.object(q, "LOCAL", root / "local"),
            patch.object(q, "CONSENT", root / "local/requested"),
            patch.object(q, "ASKED", root / "local/asked"),
            patch.object(q, "UD_SHARDS", (("s1.gguf", 4), ("s2.gguf", 5))),
            patch.object(q, "EXTRA_DIRS", [self.ud_dir]),
            patch.object(q, "PROC_MEMINFO", meminfo),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def test_webui_ready_rejects_json_404_and_accepts_gzipped_html(self):
        mode = {"root": "404_json"}
        seen_accept_encoding: list[str] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_GET(self):
                if self.path == "/health":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"status":"ok"}')
                    return
                seen_accept_encoding.append(self.headers.get("Accept-Encoding", ""))
                if mode["root"] == "404_json":
                    body = b'{"error":{"message":"File Not Found","type":"not_found_error","code":404}}'
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif mode["root"] == "200_json":
                    body = b'{"status":"ok"}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    raw_html = b"<!doctype html><html><head><title>Llama Chat</title></head><body>ok</body></html>"
                    gz = gzip.compress(raw_html)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(gz)))
                    self.end_headers()
                    self.wfile.write(gz)

        class ReusableTCPServer(socketserver.TCPServer):
            allow_reuse_address = True

        with ReusableTCPServer(("127.0.0.1", 0), Handler) as srv:
            port = srv.server_address[1]
            url = f"http://127.0.0.1:{port}"
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with patch.object(q, "SERVER_URL", url), patch.object(q, "spawn_detached") as mock_spawn:
                    self.assertTrue(q.server_healthy(url))
                    ok, err = q.webui_ready(url)
                    self.assertFalse(ok)
                    self.assertIn("404", err)
                    # spawn_chat_window MUST refuse to open Chrome onto a 404 page
                    chat_ok, chat_err = q.spawn_chat_window()
                    self.assertFalse(chat_ok)
                    self.assertIn("404", chat_err)
                    mock_spawn.assert_not_called()

                    mode["root"] = "200_json"
                    ok2, _ = q.webui_ready(url)
                    self.assertFalse(ok2)

                    mode["root"] = "200_gzip_html"
                    ok3, err3 = q.webui_ready(url)
                    self.assertTrue(ok3, err3)
                    self.assertTrue(any("gzip" in h for h in seen_accept_encoding))

                    with patch.object(q, "find_chrome", return_value="/usr/bin/google-chrome-stable"):
                        mock_spawn.return_value = True
                        chat_ok2, chat_err2 = q.spawn_chat_window()
                        self.assertTrue(chat_ok2, chat_err2)
                        mock_spawn.assert_called_once_with(
                            ["/usr/bin/google-chrome-stable", f"--app={url}"]
                        )
            finally:
                srv.shutdown()

    def test_parse_startup_progress_tracks_all_four_gpu_stages(self):
        s1, p1, h1, _ = q.parse_startup_progress(
            "[ggml-agx] Opened Apple M4 Max (G16C B1, 40c AGX3)",
            0,
            40_000_000_000,
            False,
            False,
        )
        self.assertEqual(s1, 1)
        self.assertGreaterEqual(p1, 0.15)
        self.assertIn("AGX3", h1)

        s1b, p1b, h1b, _ = q.parse_startup_progress(
            "[ggml-agx] Opened Apple M1 Pro (G13S B1, 16c AGX)",
            0,
            40_000_000_000,
            False,
            False,
        )
        self.assertEqual(s1b, 1)
        self.assertGreaterEqual(p1b, 0.15)
        self.assertIn("M1 Pro", h1b)

        s1c, _p1c, h1c, _ = q.parse_startup_progress(
            "llama_server: initializing",
            0,
            40_000_000_000,
            False,
            False,
        )
        self.assertEqual(s1c, 1)
        self.assertIn("Apple Silicon", h1c)

        s2, p2, _h2, _ = q.parse_startup_progress(
            "[ggml-agx] Opened Apple M4 Max\n0.00.007.340 I srv load_model: loading model '/models/qwen4.gguf'",
            20_000_000_000,
            40_000_000_000,
            False,
            False,
        )
        self.assertEqual(s2, 2)
        self.assertGreater(p2, 0.45)
        self.assertLess(p2, 0.80)

        s3, p3, _h3, _ = q.parse_startup_progress(
            "load_model: loading model\nloading draft model 'mtp.gguf'\nloaded multimodal model 'mmproj.gguf'",
            38_000_000_000,
            40_000_000_000,
            False,
            False,
        )
        self.assertEqual(s3, 3)
        self.assertGreaterEqual(p3, 0.82)

        s4, p4, _h4, _ = q.parse_startup_progress(
            "model loaded\nlistening on http://127.0.0.1:8080",
            40_000_000_000,
            40_000_000_000,
            True,
            False,
        )
        self.assertEqual(s4, 4)
        self.assertGreaterEqual(p4, 0.94)

        s5, p5, _h5, _ = q.parse_startup_progress("listening on", 40_000_000_000, 40_000_000_000, True, True)
        self.assertEqual(s5, 4)
        self.assertEqual(p5, 1.0)

    def test_backend_self_heals_stale_404_server_and_stops_cleanly(self):
        buf = io.StringIO()
        with (
            patch.object(q.sys, "stdout", buf),
            patch.object(q, "service") as mock_service,
            patch.object(q, "query_unit_props", return_value={"ActiveState": "active", "MemoryCurrent": str(48 * q.GIB)}),
            patch.object(q, "query_unit_journal", return_value="listening on http://127.0.0.1:8080"),
            patch.object(q, "server_healthy", return_value=True),
            patch.object(q, "webui_ready", return_value=(False, "HTTP 404")),
        ):
            b = q.LocalAiBackend(welcome=False, manage=True)
            b.bootstrap()
            mock_service.assert_called_once_with("restart", q.SERVER_UNIT)

            mock_service.reset_mock()
            b.handle_cmd(json.dumps({"cmd": "stop_server"}))
            mock_service.assert_called_once_with("stop", q.SERVER_UNIT)

    def test_backend_cold_start_auto_opens_when_webui_becomes_ready(self):
        buf = io.StringIO()
        state = {"active": "inactive", "healthy": False, "ui_ok": False}

        def fake_props(_unit):
            return {"ActiveState": state["active"], "MemoryCurrent": str(24 * q.GIB)}

        with (
            patch.object(q.sys, "stdout", buf),
            patch.object(q, "service") as mock_service,
            patch.object(q, "query_unit_props", side_effect=fake_props),
            patch.object(q, "query_unit_journal", return_value="load_model: loading model"),
            patch.object(q, "server_healthy", side_effect=lambda **_kw: state["healthy"]),
            patch.object(q, "webui_ready", side_effect=lambda **_kw: (state["ui_ok"], "")),
            patch.object(q, "spawn_chat_window", return_value=(True, "")) as mock_chat,
            patch.object(q.time, "sleep"),
        ):
            b = q.LocalAiBackend(welcome=False, manage=False)
            b.bootstrap()
            mock_service.assert_called_once_with("start", q.SERVER_UNIT)

            state["active"] = "active"
            b.tick()
            events = [json.loads(ln) for ln in buf.getvalue().splitlines() if ln.strip()]
            self.assertEqual(events[-1]["view"], "starting")
            mock_chat.assert_not_called()

            state["healthy"] = True
            state["ui_ok"] = True
            b.tick()
            mock_chat.assert_called_once()
            events = [json.loads(ln) for ln in buf.getvalue().splitlines() if ln.strip()]
            self.assertEqual(events[-1]["event"], "close")
            self.assertFalse(b.running)

    def test_terminal_chat_attaches_to_server_base_without_duplicate_model_load(self):
        with (
            patch.object(q, "server_healthy", return_value=True),
            patch.object(q, "service") as mock_service,
            patch.object(q.os, "execvp") as mock_exec,
        ):
            q.chat_terminal(standalone=False)
            mock_service.assert_not_called()
            mock_exec.assert_called_once_with(
                "llama-cli", ["llama-cli", "--server-base", q.SERVER_URL]
            )

        # If server is stopped, chat_terminal starts os-qwen-server.service first, then attaches
        calls = {"n": 0}

        def become_healthy(**_kw):
            calls["n"] += 1
            return calls["n"] >= 2

        with (
            patch.object(q, "server_healthy", side_effect=become_healthy),
            patch.object(q, "service") as mock_service,
            patch.object(q, "query_unit_props", return_value={"ActiveState": "active", "MemoryCurrent": "0"}),
            patch.object(q, "query_unit_journal", return_value=""),
            patch.object(q.time, "sleep"),
            patch.object(q.os, "execvp") as mock_exec,
        ):
            q.chat_terminal(standalone=False)
            mock_service.assert_called_once_with("start", q.SERVER_UNIT)
            mock_exec.assert_called_once_with(
                "llama-cli", ["llama-cli", "--server-base", q.SERVER_URL]
            )


class RealCurlResumeTest(unittest.TestCase):
    def test_interrupted_transfer_resumes_at_exact_byte_offset(self):
        payload = os.urandom(65536)
        digest = hashlib.sha256(payload).hexdigest()
        cutoff = 29123
        ranges_seen: list[int] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_GET(self):
                rng = self.headers.get("Range", "")
                start = int(rng.split("bytes=")[1].split("-")[0]) if rng.startswith("bytes=") else 0
                ranges_seen.append(start)
                if start == 0:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload[:cutoff])
                    self.wfile.flush()
                    self.close_connection = True
                else:
                    chunk = payload[start:]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{len(payload)-1}/{len(payload)}")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.end_headers()
                    self.wfile.write(chunk)

        class ReusableTCPServer(socketserver.TCPServer):
            allow_reuse_address = True

        with tempfile.TemporaryDirectory() as td, ReusableTCPServer(("127.0.0.1", 0), Handler) as srv:
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                dst = Path(td) / "dl"
                with (
                    patch.object(q, "BASE", f"http://127.0.0.1:{port}/"),
                    patch.object(q, "FILES", [("sample.gguf", len(payload), (digest,))]),
                    patch.object(q, "TOTAL", len(payload)),
                ):
                    with self.assertRaises(ConnectionError):
                        q.fetch(dst)
                    self.assertEqual((dst / "sample.gguf.part").stat().st_size, cutoff)
                    self.assertFalse(q.ready(dst))

                    q.fetch(dst)
                    self.assertTrue(q.ready(dst))
                    self.assertEqual((dst / "sample.gguf").read_bytes(), payload)
                    self.assertEqual(ranges_seen, [0, cutoff])

                    # Second call is a verified no-op (0 HTTP requests)
                    q.fetch(dst)
                    self.assertEqual(ranges_seen, [0, cutoff])
            finally:
                srv.shutdown()


class CpuTopologyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_m1_m2_air_4e_4p_topology(self):
        cpu_dir = _write_fake_cpu_topology(
            self.root / "m1",
            {
                "policy0": (2064000, "0 1 2 3"),
                "policy4": (3204000, "4 5 6 7"),
            },
            online="0-7",
        )
        topo = q.detect_p_core_topology(cpu_dir)
        self.assertEqual(topo["cpus"], [4, 5, 6, 7])
        self.assertEqual(topo["threads"], 4)
        self.assertEqual(topo["cpu_list"], "4-7")
        self.assertEqual(topo["cpu_mask"], "0xf0")
        self.assertEqual(topo["source"], "cpufreq")

    def test_m3_pro_6e_6p_topology(self):
        cpu_dir = _write_fake_cpu_topology(
            self.root / "m3pro",
            {
                "policy0": (2748000, "0 1 2 3 4 5"),
                "policy6": (4056000, "6 7 8 9 10 11"),
            },
            online="0-11",
        )
        topo = q.detect_p_core_topology(cpu_dir)
        self.assertEqual(topo["cpus"], [6, 7, 8, 9, 10, 11])
        self.assertEqual(topo["threads"], 6)
        self.assertEqual(topo["cpu_list"], "6-11")
        self.assertEqual(topo["cpu_mask"], "0xfc0")

    def test_m4_base_6e_4p_topology(self):
        cpu_dir = _write_fake_cpu_topology(
            self.root / "m4",
            {
                "policy0": (2892000, "0 1 2 3 4 5"),
                "policy6": (4464000, "6 7 8 9"),
            },
            online="0-9",
        )
        topo = q.detect_p_core_topology(cpu_dir)
        self.assertEqual(topo["cpus"], [6, 7, 8, 9])
        self.assertEqual(topo["threads"], 4)
        self.assertEqual(topo["cpu_list"], "6-9")
        self.assertEqual(topo["cpu_mask"], "0x3c0")

    def test_m4_max_split_p_clusters_and_offline_filter(self):
        cpu_dir = _write_fake_cpu_topology(
            self.root / "m4max",
            {
                "policy0": (4512000, "0 5 6 7 8 9"),
                "policy1": (2592000, "1 2 3 4"),
                "policy10": (4512000, "10 11 12 13 14 15"),
            },
            online="0-15",
        )
        topo = q.detect_p_core_topology(cpu_dir)
        self.assertEqual(topo["cpus"], [0, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15])
        self.assertEqual(topo["threads"], 12)
        self.assertEqual(topo["cpu_list"], "0,5-15")
        self.assertEqual(topo["cpu_mask"], "0xffe1")

        # Offline CPUs 12-15 are excluded cleanly
        (cpu_dir / "online").write_text("0-11\n", encoding="utf-8")
        topo_off = q.detect_p_core_topology(cpu_dir)
        self.assertEqual(topo_off["cpus"], [0, 5, 6, 7, 8, 9, 10, 11])
        self.assertEqual(topo_off["threads"], 8)
        self.assertEqual(topo_off["cpu_list"], "0,5-11")
        self.assertEqual(topo_off["cpu_mask"], "0xfe1")

    def test_uniform_freq_and_fallbacks(self):
        uniform_dir = _write_fake_cpu_topology(
            self.root / "uniform",
            {"policy0": (3000000, "0 1"), "policy2": (3000000, "2 3")},
            online="0-3",
        )
        topo_u = q.detect_p_core_topology(uniform_dir)
        self.assertEqual(topo_u["cpus"], [0, 1, 2, 3])
        self.assertEqual(topo_u["threads"], 4)
        self.assertEqual(topo_u["source"], "cpufreq-uniform")

        online_only_dir = self.root / "online_only"
        online_only_dir.mkdir()
        (online_only_dir / "online").write_text("0-3,6-7\n", encoding="utf-8")
        topo_o = q.detect_p_core_topology(online_only_dir)
        self.assertEqual(topo_o["cpus"], [0, 1, 2, 3, 6, 7])
        self.assertEqual(topo_o["threads"], 6)
        self.assertEqual(topo_o["cpu_list"], "0-3,6-7")
        self.assertEqual(topo_o["source"], "online")

        empty_dir = self.root / "missing"
        with patch.object(q.os, "cpu_count", return_value=8):
            topo_c = q.detect_p_core_topology(empty_dir)
        self.assertEqual(topo_c["cpus"], [0, 1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(topo_c["threads"], 8)
        self.assertEqual(topo_c["cpu_list"], "0-7")
        self.assertEqual(topo_c["cpu_mask"], "0xff")
        self.assertEqual(topo_c["source"], "cpu_count")


class MemorySufficiencyAndFullChoiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ud_dir = self.root / "models"
        self.ud_dir.mkdir()
        (self.ud_dir / "s1.gguf").write_bytes(b"1234")
        (self.ud_dir / "s2.gguf").write_bytes(b"56789")
        (self.ud_dir / "mmproj-Qwen4-35B-A3B-Q8_0.gguf").write_bytes(b"v")
        (self.ud_dir / "mtp-Qwen4-35B-A3B-Q4_0.gguf").write_bytes(b"d")

        self.plat_dir = self.root / "sys_platform"
        gpu_dev = self.plat_dir / "288000000.gpu"
        gpu_dev.mkdir(parents=True)
        (gpu_dev / "gpu_mem_limit_pct").write_text("85\n", encoding="utf-8")

        self.cpu_dir = _write_fake_cpu_topology(
            self.root / "sys_cpu",
            {"policy0": (2064000, "0 1 2 3"), "policy4": (3492000, "4 5 6 7")},
            online="0-7",
        )

        self.patches = [
            patch.object(q, "SHARED", self.root / "shared"),
            patch.object(q, "LOCAL", self.root / "local"),
            patch.object(q, "CONSENT", self.root / "local/requested"),
            patch.object(q, "ASKED", self.root / "local/asked"),
            patch.object(q, "UD_SHARDS", (("s1.gguf", 4), ("s2.gguf", 5))),
            patch.object(q, "EXTRA_DIRS", [self.ud_dir]),
            patch.object(q, "SYS_CPU_DIR", self.cpu_dir),
            patch.object(q, "SYS_PLATFORM_DIR", self.plat_dir),
            patch.object(q, "SYS_DRM_DIR", self.root / "no_drm"),
            patch.object(q, "SYS_AURORA_MEM_LIMIT", self.root / "no_param"),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def test_full_llm_choice_preserved(self):
        names = [name for name, _, _ in q.FILES]
        self.assertIn("Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf", names)
        self.assertIn("Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf", names)
        self.assertIn("mmproj-Qwen4-35B-A3B-Q8_0.gguf", names)
        self.assertIn("mtp-Qwen4-35B-A3B-Q4_0.gguf", names)
        self.assertEqual(q.DEFAULT_CTX, 131072)

        os_qwen_src = (HERE / "os-qwen.py").read_text(encoding="utf-8")
        local_ai_src = (HERE / "LocalAi.qml").read_text(encoding="utf-8")
        for text in (os_qwen_src, local_ai_src):
            self.assertNotIn("M4 Max 40-core AGX3 GPU", text)
            self.assertNotIn("M4 Max 40-Core AGX3 GPU", text)
            self.assertNotIn("M4 Max AGX3", text)
            self.assertNotIn("M4 Max 40-core GPU", text)

    def test_memory_check_and_status_json_across_ram_sizes(self):
        mem16 = _write_fake_meminfo(self.root / "mem16", 16.0)
        with patch.object(q, "PROC_MEMINFO", mem16):
            info16 = q.system_memory_info(self.ud_dir)
            self.assertEqual(info16["ram_total_gb"], 16.0)
            self.assertEqual(info16["required_ram_gb"], 48.0)
            self.assertFalse(info16["memory_ok"])
            self.assertIn("16.0 GiB", info16["warning"])

            buf = io.StringIO()
            with (
                patch.object(q.sys, "stdout", buf),
                patch.object(q, "query_unit_props", return_value={"ActiveState": "inactive"}),
            ):
                q.print_status(as_json=True)
            status_obj = json.loads(buf.getvalue())
            self.assertEqual(status_obj["ram_total_gb"], 16.0)
            self.assertEqual(status_obj["required_ram_gb"], 48.0)
            self.assertFalse(status_obj["memory_ok"])
            self.assertEqual(status_obj["cpu_threads"], 4)
            self.assertEqual(status_obj["cpu_list"], "4-7")
            self.assertEqual(status_obj["cpu_mask"], "0xf0")
            self.assertEqual(status_obj["ctx"], 131072)

        mem64 = _write_fake_meminfo(self.root / "mem64", 62.3)
        with patch.object(q, "PROC_MEMINFO", mem64):
            info64 = q.system_memory_info(self.ud_dir)
            self.assertEqual(info64["ram_total_gb"], 62.3)
            self.assertEqual(info64["required_ram_gb"], 48.0)
            self.assertTrue(info64["memory_ok"])

            # Lowering sysfs gpu_mem_limit_pct to 50% makes 62.3 GiB insufficient
            (self.plat_dir / "288000000.gpu" / "gpu_mem_limit_pct").write_text("50\n", encoding="utf-8")
            info_pct50 = q.system_memory_info(self.ud_dir)
            self.assertGreater(info_pct50["required_ram_gb"], 62.3)
            self.assertFalse(info_pct50["memory_ok"])

    def test_low_ram_refuses_launch_unless_forced(self):
        mem16 = _write_fake_meminfo(self.root / "mem16", 16.0)
        with patch.object(q, "PROC_MEMINFO", mem16):
            with patch.object(q.os, "execvp") as mock_exec:
                with self.assertRaises(q.LowMemoryError):
                    q.launch(self.ud_dir, serve=True)
                mock_exec.assert_not_called()

                # chat_terminal refuses cleanly before starting systemd unit
                with (
                    patch.object(q, "server_healthy", return_value=False),
                    patch.object(q, "service") as mock_srv,
                    patch.object(q, "pause_on_tty_error") as mock_pause,
                ):
                    with self.assertRaises(SystemExit) as ctx:
                        q.chat_terminal(standalone=False)
                    self.assertEqual(ctx.exception.code, 1)
                    mock_srv.assert_not_called()
                    mock_pause.assert_called_once()

                # Backend cold start & start_server refuse without calling systemctl
                buf = io.StringIO()
                with (
                    patch.object(q.sys, "stdout", buf),
                    patch.object(q, "service") as mock_srv,
                    patch.object(q, "query_unit_props", return_value={"ActiveState": "inactive"}),
                ):
                    b = q.LocalAiBackend(welcome=False, manage=False)
                    b.bootstrap()
                    b.tick()
                    mock_srv.assert_not_called()
                    b.handle_cmd(json.dumps({"cmd": "start_server", "auto_open": True}))
                    mock_srv.assert_not_called()
                    events = [json.loads(ln) for ln in buf.getvalue().splitlines() if ln.strip()]
                    self.assertEqual(events[-1]["view"], "stopped")
                    self.assertFalse(events[-1]["memory"]["memory_ok"])
                    self.assertIn("OS_QWEN_ALLOW_LOW_MEM=1", events[-1]["error"])

                # --force allows launch with full model & dynamic P-core mask
                q.launch(self.ud_dir, serve=True, force=True)
                mock_exec.assert_called_once()
                cmd = mock_exec.call_args[0][1]
                self.assertEqual(cmd[cmd.index("--cpu-mask") + 1], "0xf0")
                self.assertEqual(cmd[cmd.index("-t") + 1], "4")
                self.assertEqual(cmd[cmd.index("-c") + 1], "131072")

                mock_exec.reset_mock()
                with patch.dict(os.environ, {"OS_QWEN_ALLOW_LOW_MEM": "1"}):
                    q.launch(self.ud_dir, serve=False)
                mock_exec.assert_called_once()


class CrossGenerationAccelerationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ud_dir = self.root / "models"
        self.ud_dir.mkdir()
        (self.ud_dir / "s1.gguf").write_bytes(b"1234")
        (self.ud_dir / "s2.gguf").write_bytes(b"56789")
        (self.ud_dir / "mmproj-Qwen4-35B-A3B-Q8_0.gguf").write_bytes(b"v")
        (self.ud_dir / "mtp-Qwen4-35B-A3B-Q4_0.gguf").write_bytes(b"d")

        self.drm_dir = self.root / "drm"
        drv_target = self.root / "bus_drivers/aurora"
        drv_target.mkdir(parents=True)
        rnode_dev = self.drm_dir / "renderD128/device"
        rnode_dev.mkdir(parents=True)
        (rnode_dev / "driver").symlink_to(drv_target)

        self.icd = self.root / "aurora_icd.aarch64.json"
        self.icd.write_text('{"ICD":{"library_path":"libvulkan_aurora.so"}}\n', encoding="utf-8")

        self.cpu_dir = _write_fake_cpu_topology(
            self.root / "sys_cpu",
            {"policy0": (2064000, "0 1"), "policy2": (3228000, "2 3 4 5 6 7 8 9")},
            online="0-9",
        )
        self.mem64 = _write_fake_meminfo(self.root / "mem64", 64.0)
        self.mem16 = _write_fake_meminfo(self.root / "mem16", 16.0)

    def test_detects_agx3_on_m4_vulkan_on_m1_mbp_and_cpu_without_gpu(self):
        dt_m4 = self.root / "dt_m4"
        dt_m4.write_bytes(b"apple,j616c\x00apple,t6041\x00apple,arm-platform\x00")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OS_QWEN_BACKEND", None)
            os.environ.pop("GGML_DISABLE_AGX", None)
            os.environ.pop("GGML_DISABLE_VULKAN", None)

            m4 = q.detect_acceleration_backend(self.drm_dir, dt_m4, self.icd)
            self.assertEqual(m4["mode"], "agx3")
            self.assertIn("AGX3", m4["label"])

            for board, soc in (("j293", "t8103"), ("j314s", "t6000"), ("j316c", "t6001")):
                dt_m1 = self.root / f"dt_{board}"
                dt_m1.write_bytes(f"apple,{board}\x00apple,{soc}\x00apple,arm-platform\x00".encode())
                m1 = q.detect_acceleration_backend(self.drm_dir, dt_m1, self.icd)
                self.assertEqual(m1["mode"], "vulkan", f"{board}/{soc} must select Honeykrisp Vulkan")
                self.assertIn("Vulkan", m1["label"])

                # Without Vulkan ICD on M1, falls back cleanly to ARMv8.5-A CPU
                m1_no_vk = q.detect_acceleration_backend(self.drm_dir, dt_m1, self.root / "missing_icd.json")
                self.assertEqual(m1_no_vk["mode"], "cpu")

            # Without Apple DRM render node, falls back cleanly to CPU even on M4 DT
            no_gpu = q.detect_acceleration_backend(self.root / "no_drm", dt_m4, self.icd)
            self.assertEqual(no_gpu["mode"], "cpu")

    def test_build_launch_args_for_m4_agx3_m1_vulkan_and_cpu_fallback(self):
        dt_m4 = self.root / "dt_m4"
        dt_m4.write_bytes(b"apple,j616c\x00apple,t6041\x00")
        dt_m1 = self.root / "dt_m1max"
        dt_m1.write_bytes(b"apple,j316c\x00apple,t6001\x00")

        with (
            patch.object(q, "UD_SHARDS", (("s1.gguf", 4), ("s2.gguf", 5))),
            patch.object(q, "SYS_CPU_DIR", self.cpu_dir),
            patch.object(q, "SYS_DRM_DIR", self.drm_dir),
            patch.object(q, "AURORA_VULKAN_ICD", self.icd),
            patch.object(q, "PROC_MEMINFO", self.mem64),
        ):
            # 1. M4 Max 64 GiB -> full AGX3 + f16 KV + --cache-ram 0 + draft-mtp
            with patch.object(q, "PROC_DT_COMPAT", dt_m4):
                args_m4, env_m4 = q.build_launch_args(self.ud_dir, serve=True)
            self.assertEqual(args_m4[args_m4.index("-ngl") + 1], "99")
            self.assertEqual(args_m4[args_m4.index("-ctk") + 1], "f16")
            self.assertIn("--cache-ram", args_m4)
            self.assertIn("draft-mtp", args_m4)
            self.assertEqual(env_m4, {})

            # 2. M1 Max 64 GiB -> Honeykrisp Vulkan + q8_0 KV + --fit on + GGML_DISABLE_AGX=1
            with patch.object(q, "PROC_DT_COMPAT", dt_m1):
                args_m1, env_m1 = q.build_launch_args(self.ud_dir, serve=True)
            self.assertEqual(args_m1[args_m1.index("-ngl") + 1], "99")
            self.assertEqual(args_m1[args_m1.index("-ctk") + 1], "q8_0")
            self.assertIn("--fit", args_m1)
            self.assertNotIn("draft-mtp", args_m1)
            self.assertEqual(env_m1, {"GGML_DISABLE_AGX": "1"})

            # 3. CPU fallback -> -ngl 0 + GGML_DISABLE_AGX=1 + GGML_DISABLE_VULKAN=1
            with patch.object(q, "PROC_DT_COMPAT", dt_m1):
                args_cpu, env_cpu = q.build_launch_args(self.ud_dir, serve=True, cpu_fallback=True)
            self.assertEqual(args_cpu[args_cpu.index("-ngl") + 1], "0")
            self.assertNotIn("--fit", args_cpu)
            self.assertEqual(env_cpu, {"GGML_DISABLE_AGX": "1", "GGML_DISABLE_VULKAN": "1"})

    def test_force_low_mem_propagates_to_user_systemd_and_clears_on_stop(self):
        buf = io.StringIO()
        with (
            patch.object(q.sys, "stdout", buf),
            patch.object(q, "SHARED", self.root / "shared"),
            patch.object(q, "LOCAL", self.root / "local"),
            patch.object(q, "UD_SHARDS", (("s1.gguf", 4), ("s2.gguf", 5))),
            patch.object(q, "EXTRA_DIRS", [self.ud_dir]),
            patch.object(q, "PROC_MEMINFO", self.mem16),
            patch.object(q, "query_unit_props", return_value={"ActiveState": "inactive"}),
            patch.object(q, "query_unit_journal", return_value=""),
            patch.object(q, "server_healthy", return_value=False),
            patch.object(q, "service") as mock_srv,
            patch.object(q, "set_service_low_mem_override") as mock_override,
        ):
            b = q.LocalAiBackend(welcome=False, manage=True)
            b.handle_cmd(json.dumps({"cmd": "start_server", "auto_open": False, "force": True}))
            mock_override.assert_called_once_with(True)
            mock_srv.assert_called_once_with("start", q.SERVER_UNIT)

            mock_override.reset_mock()
            mock_srv.reset_mock()
            b.handle_cmd(json.dumps({"cmd": "stop_server"}))
            mock_srv.assert_called_once_with("stop", q.SERVER_UNIT)
            mock_override.assert_called_once_with(False)

    def test_serve_with_fallback_retries_cpu_when_gpu_exits_before_healthy(self):
        class FakeFailedGpuProc:
            def poll(self):
                return 134

            def send_signal(self, _sig):
                return

        dt_m1 = self.root / "dt_m1pro"
        dt_m1.write_bytes(b"apple,j314s\x00apple,t6000\x00")
        with (
            patch.object(q, "UD_SHARDS", (("s1.gguf", 4), ("s2.gguf", 5))),
            patch.object(q, "SYS_CPU_DIR", self.cpu_dir),
            patch.object(q, "SYS_DRM_DIR", self.drm_dir),
            patch.object(q, "PROC_DT_COMPAT", dt_m1),
            patch.object(q, "AURORA_VULKAN_ICD", self.icd),
            patch.object(q, "PROC_MEMINFO", self.mem64),
            patch.object(q.sp, "Popen", return_value=FakeFailedGpuProc()) as mock_popen,
            patch.object(q, "launch") as mock_launch,
        ):
            q.serve_with_fallback(self.ud_dir)
            mock_popen.assert_called_once()
            mock_launch.assert_called_once_with(self.ud_dir, serve=True, force=False, cpu_fallback=True)


if __name__ == "__main__":
    unittest.main()
