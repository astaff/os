"""Unit & local HTTP resume tests for os-qwen (`python3 -B -m unittest discover -s system/llm`)."""
import hashlib
import http.server
import importlib.util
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
        for p in (self.p_shared, self.p_local, self.p_extra, self.p_consent, self.p_asked):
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
