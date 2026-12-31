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
        with (
            patch.object(q, "UD_SHARDS", (("s1.gguf", 4), ("s2.gguf", 5))),
            patch.object(q, "EXTRA_DIRS", [ud_dir]),
            patch.object(q.os, "execvp") as mock_exec,
        ):
            self.assertEqual(q.installed(), ud_dir)
            q.launch(ud_dir, serve=True)
            cmd = mock_exec.call_args[0][1]
            self.assertIn(str(ud_dir / "s1.gguf"), cmd)
            self.assertIn(str(ud_dir / "mtp-Qwen4-35B-A3B-Q4_0.gguf"), cmd)
            self.assertIn("0xffe0", cmd)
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
        self.patches = [
            patch.object(q, "SHARED", root / "shared"),
            patch.object(q, "LOCAL", root / "local"),
            patch.object(q, "CONSENT", root / "local/requested"),
            patch.object(q, "ASKED", root / "local/asked"),
            patch.object(q, "UD_SHARDS", (("s1.gguf", 4), ("s2.gguf", 5))),
            patch.object(q, "EXTRA_DIRS", [self.ud_dir]),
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


if __name__ == "__main__":
    unittest.main()
