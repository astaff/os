"""Host-only checks for local inference and benchmark accounting."""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import build
import capture
import chat
import loop
import paired
import report
import results
import run
import runtime_loop
import server
import stage
import telemetry


def events(*parts):
    return [b"data: " + json.dumps(p).encode() + b"\n\n" for p in parts]


class AnswerTests(unittest.TestCase):
    def test_generated_lookups(self):
        import answers
        items = list(answers.cases())
        self.assertEqual(len(items), 24)
        self.assertEqual(items, list(answers.cases()))
        self.assertEqual(len({prompt for _, _, prompt, _ in items}), 24)
        for task, _, prompt, expected in items:
            if task == "lookup":
                ticket = prompt.split("Which bin contains ticket ")[1].split("?")[0]
                self.assertIn(f"\n{ticket},{expected}\n", prompt)

    def test_strict_answers(self):
        from answers import grade
        for content, finish, expected in [(" 93\n", "stop", True), ("93", "length", False),
                                          ("93.", "stop", False), (None, "stop", False)]:
            reply = {"choices": [{"message": {"content": content}, "finish_reason": finish}]}
            self.assertEqual(grade(reply, "93")["correct"], expected)


class FullBuildTests(unittest.TestCase):
    def test_compare_orders(self):
        import compare_builds
        from contextlib import redirect_stdout
        labels = ["sample-" + run for run in compare_builds.order]
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            text = "label,pp,tg,median_ts\n"
            for k, label in enumerate(labels):
                text += f"{label},2048,0,{(100, 110, 110, 100)[k]}\n{label},0,128,82\n"
            (dest / "bench.csv").write_text(text)
            with redirect_stdout(io.StringIO()) as result:
                compare_builds.summarize(dest, labels, False)
            self.assertIn("mean change +10.00%", result.getvalue())
            self.assertIn("by order +0.00%, +0.00%", result.getvalue())
            (dest / "bench.csv").write_text(text.replace("sample-b2", "sample-b1"))
            with self.assertRaises(ValueError):
                compare_builds.summarize(dest, labels, False)

    def test_control_and_candidate_flags(self):
        import compare_builds
        argv = ["compare_builds.py", "qwen", "trial", "--control", "trial", "--pre-sums", "3",
                "--chat", "--label", "edit", "--reference", "saved", "--dry-run"]
        with patch.dict(os.environ, {"GGML_AGX_AURORA27": "1"}), patch("sys.argv", argv), \
             patch.object(compare_builds, "settings", return_value=("both", "q4", {}, [])), \
             patch("builtins.print") as outputs, patch("subprocess.run") as run:
            compare_builds.main()
        run.assert_not_called()
        lines = [c.args for c in outputs.call_args_list]
        self.assertEqual([c[3] for c in lines[:6]], ["0", "3", "0", "3", "3", "0"])
        self.assertTrue(all("--reference saved" in c[4] for c in lines[:2]))
        self.assertTrue(all("--draft q4" in c[4] for c in lines[2:6]))
        self.assertTrue(lines[-1][4].endswith("--pair edit-a1 edit-b1 --pair edit-a2 edit-b2"))


class PendingAddressTests(unittest.TestCase):
    def test_submit_cancel_interior_and_indirect(self):
        with tempfile.TemporaryDirectory() as tmp:
            test = Path(tmp) / "pending"
            subprocess.run([build.cc, "-std=c++17", "-pthread", build.here / "trials/test_pending.cpp",
                            "-o", test], check=True)
            subprocess.run([test], check=True, capture_output=True)
            for case, detail in (("push", "field=push offset=4 interior=16383"),
                                 ("grid", "field=grid offset=0 interior=0")):
                p = subprocess.run([test, case], capture_output=True, text=True)
                self.assertEqual(p.returncode, 86, p.stderr)
                self.assertIn(f"blocked buffer={case}", p.stderr)
                self.assertIn(detail, p.stderr)


class QueueEditTests(unittest.TestCase):
    def test_gpu_fails_closed(self):
        trace = "[agb] alloc=13 free=13 submit=807 wait=775 q4=0\n"
        ok = "PASS runtime=1 samples=500 median_us=71.5 p95_us=90.2\n" + trace
        self.assertEqual(runtime_loop.validate("queue", ok)["queue_wait"], 775)
        for bad in (ok + trace, ok.replace("=807", "=806"), ok.replace("free=13", "free=12"),
                    ok.replace("wait=775", "wait=0"), ok.replace("runtime=1", "runtime=0"), trace):
            with self.assertRaises(RuntimeError):
                runtime_loop.validate("queue", bad)
        workspace = "PASS runtime=1 outputs=7676928 scratch_bytes=41943040\n" + trace.replace("=807", "=3")
        self.assertEqual(runtime_loop.validate("workspace", workspace)["workspace_submit"], 3)
        with self.assertRaises(RuntimeError):
            runtime_loop.validate("workspace", workspace.replace("41943040", "41940000"))


class ClientTests(unittest.TestCase):
    def test_reasoning_budget(self):
        args = SimpleNamespace(model="qwen", sampling="model", tokens=512, effort="default", reasoning_budget=128)
        params = server.parameters(args)
        self.assertEqual(params["reasoning_budget_tokens"], 128)
        self.assertEqual(params["temperature"], 1.0)
        args.reasoning_budget = None
        self.assertNotIn("reasoning_budget_tokens", server.parameters(args))
        for value, effort in ((-1, "low"), (512, "default"), (12, "off")):
            args.reasoning_budget, args.effort = value, effort
            with self.assertRaises(ValueError):
                server.parameters(args)

    @patch("chat.environment", return_value={})
    @patch("pathlib.Path.is_file", return_value=True)
    def test_context_and_kv(self, *_):
        for key in ("qwen", "muse"):
            cmd = chat.settings(key, "off", False, None, ctx=32768, kv="q8_0")[3]
            for flag, value in (("-c", "32768"), ("-ctk", "q8_0"), ("-ctv", "q8_0")):
                self.assertEqual(cmd[cmd.index(flag) + 1], value)
        for invalid in (dict(ctx=0), dict(kv="bad")):
            with self.assertRaises(ValueError):
                chat.settings("qwen", "off", False, None, **invalid)

    @patch("chat.environment", side_effect=lambda mode: {})
    @patch("pathlib.Path.is_file", return_value=True)
    def test_draft_settings(self, *_):
        opts = dict(fixed_draft=True, draft_sampling="probabilistic", sampling="model")
        _, _, env, cmd = chat.settings("qwen", "q4", False, False, **opts)
        self.assertEqual(env["GGML_AGX_MTP_ADAPTIVE"], "0")
        self.assertEqual(cmd[cmd.index("--spec-draft-sampling") + 1], "probabilistic")
        _, _, env, cmd = chat.settings("qwen", "q8", False, False)
        self.assertNotIn("GGML_AGX_MTP_ADAPTIVE", env)
        self.assertNotIn("--spec-draft-sampling", cmd)
        _, _, env, cmd = chat.settings("muse", "ngram", False, False, lookup=7)
        self.assertEqual(cmd[cmd.index("--spec-ngram-simple-size-n") + 1], "4")
        self.assertEqual(cmd[cmd.index("--spec-ngram-simple-size-m") + 1], "7")
        for draft, invalid in (("off", opts), ("ngram", opts), ("q4", dict(lookup=7)),
                               ("ngram", dict(lookup=0)), ("ngram", dict(lookup=1025)),
                               ("q8", dict(draft_sampling="probabilistic"))):
            with self.assertRaises(ValueError):
                chat.settings("qwen", draft, False, False, **invalid)

    def test_benchmark_rejects_incomplete_and_silent_draft_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "muse-server-both-d0.json"
            log = dst.with_suffix(".log")
            server.save_result(dst, dict(completed=False))
            with self.assertRaisesRegex(ValueError, "Unfinished"):
                results.server(dst, "test", [], [])
            server.save_result(dst, dict(completed=True))
            log.write_text("0.00.015.444 W load: warning\n0.00.115.444 I slot: server up\n")
            server.check_server_log(log)
            for error in ("0.13.675.892 E init: inconsistent sequence positions",
                          "1.00.193.490 E spec        draft: llama_process[0] returned -1",
                          "[ggml-agx ERROR] failed wait"):
                log.write_text("0.00.115.444 I slot: server up\n" + error + "\n")
                with self.assertRaisesRegex(RuntimeError, "line 2"):
                    results.server(dst, "test", [], [])
            self.assertFalse(dst.with_suffix(".json.tmp").exists())

    def test_sampling_settings(self):
        params = server.sampling_parameters
        self.assertEqual(params("muse", "default", "greedy"), dict(temperature=0, seed=42))
        self.assertEqual(params("muse", "low", "model"),
                         dict(temperature=1.0, top_p=0.95, top_k=64, min_p=0.0, seed=42))
        qwen = params("qwen", "default", "model")
        self.assertEqual(qwen, dict(temperature=1.0, top_p=0.95, top_k=20, min_p=0.0, seed=42,
                                    presence_penalty=0.0, repeat_penalty=1.0))
        self.assertEqual(params("q4", "off", "model"),
                         dict(qwen, temperature=0.7, top_p=0.8, presence_penalty=1.5))
        with self.assertRaises(ValueError):
            params("qwen", "default", "other")

    def test_ngram_does_not_load_a_second_model(self):
        args = server.command("muse", depth=4, draft="ngram")
        self.assertEqual(args[args.index("--spec-type") + 1], "ngram-simple")
        self.assertNotIn("-md", args)
        for option in ("--spec-ngram-simple-size-n", "--spec-ngram-simple-size-m"):
            self.assertEqual(args[args.index(option) + 1], "4")
        for width in (2, 7, 15):
            args = server.command("muse", depth=width, draft="ngram")
            self.assertEqual(args[args.index("--spec-ngram-simple-size-n") + 1], str(min(width, 4)))
            self.assertEqual(args[args.index("--spec-ngram-simple-size-m") + 1], str(width))

    @patch("chat.environment", return_value={})
    @patch("pathlib.Path.is_file", return_value=True)
    def test_muse_prompt_lookup_is_optional(self, *_):
        with patch.dict(os.environ, {"GGML_AGX_AURORA27": "0"}):
            self.assertEqual(chat.settings("muse", "auto", False, None)[1], "off")
            for base in (False, True):
                args = chat.settings("muse", "ngram", base, None, effort="low")[3]
                self.assertEqual(args[args.index("--spec-type") + 1], "ngram-simple")
                self.assertEqual(args[args.index("--spec-ngram-simple-size-m") + 1], "4")
                self.assertEqual(args[args.index("--reasoning-effort") + 1], "low")
                self.assertNotIn("-md", args)

    def test_optional_draft_staging(self):
        with tempfile.TemporaryDirectory() as tmp:
            model = Path(tmp) / "target.gguf"
            local = model.parent / "four.gguf"
            with patch.dict(server.models, qwen=model), patch.dict(server.auxiliary, draft4=(local.name, 4, "")):
                local.write_bytes(b"cut")
                self.assertEqual(server.draft_for("qwen", "q4"), server.archive / local.name)
                local.write_bytes(b"done")
                self.assertEqual(server.draft_for("qwen", "q4"), local)
                self.assertEqual(server.draft_for("q8", "q4"), server.archive / local.name)

    def test_visible_time_excludes_reasoning_and_whitespace(self):
        def fake_request(path, endpoint, data, timeout, on_delta):
            replies = events({"choices": [{"delta": {"reasoning_content": "skip"}}]},
                             {"choices": [{"delta": {"content": " "}}]},
                             {"choices": [{"delta": {"content": "visible"}}]},
                             {"choices": [{"delta": {"content": " text"}, "finish_reason": "stop"}],
                              "timings": {"predicted_n": 12}})
            return server.collect_stream(replies, on_delta)
        with patch("server.request", side_effect=fake_request), patch("server.time.monotonic", side_effect=[5, 8, 10]):
            _, elapsed, first = server.timed_request(None, dict(stream=True))
        self.assertEqual((elapsed, first), (5, 3))

    def test_stream_and_usage(self):
        replies = events({"choices": [{"delta": {"reasoning_content": "ignored"}}]},
                         {"choices": [{"delta": {"content": "a"}}]},
                         {"choices": [{"delta": {"content": "β"}, "finish_reason": "stop"}]},
                         {"choices": [], "timings": {"predicted_n": 4}})
        out = []
        data = server.collect_stream([b": heartbeat\n", *replies, b"data: [DONE]\n"], out.append)
        self.assertEqual(out, ["a", "β"])
        self.assertEqual(data["choices"][0]["message"], {"content": "aβ"})
        self.assertEqual(data["timings"]["predicted_n"], 4)

    @patch("sys.stderr", new_callable=io.StringIO)
    @patch("sys.stdout", new_callable=io.StringIO)
    @patch("chat.time.perf_counter", side_effect=[10.0, 11.25, 12.0])
    @patch("chat.request")
    def test_chat_timing_includes_prompt_and_skips_leading_whitespace(self, request, clock, stdout, stderr):
        def fake(path, endpoint, data, **opts):
            self.assertEqual(data["top_k"], 64)
            for text in (" ", "ab", "c"):
                opts["on_delta"](text)
            return dict(choices=[dict(finish_reason="length", message=dict(content=" abc"))],
                        timings=dict(prompt_ms=400, predicted_n=16, predicted_per_second=12.7))
        request.side_effect = fake
        self.assertTrue(chat.answer(None, [], "x", 16, True,
                                    sampling=server.sampling_parameters("muse", "low", "model")))
        self.assertEqual(stdout.getvalue(), " abc\n")
        self.assertIn("8.0 t/s including prompt", stderr.getvalue())
        self.assertIn("first answer text in 1.25 s", stderr.getvalue())
        self.assertIn("incomplete", stderr.getvalue())

    def test_incomplete_or_failed_generation(self):
        for data in (events({"error": {"message": "too long"}}),
                     events({"choices": [{"delta": {"content": "x"}, "finish_reason": "length"}]}),
                     events({"timings": {"predicted_n": 1}})):
            with self.assertRaises(RuntimeError):
                server.collect_stream(data, lambda text: None)

    @patch("sys.stderr", new_callable=io.StringIO)
    @patch("sys.stdout", new_callable=io.StringIO)
    @patch("chat.request")
    def test_turn_committed_only_with_final_text(self, request, stdout, stderr):
        history = []
        reply = dict(choices=[dict(finish_reason="length", message={"content": ""})],
                     timings=dict(predicted_n=2, predicted_per_second=5))
        request.return_value = reply
        self.assertFalse(chat.answer(None, history, "try", 2, False))
        self.assertEqual(history, [])
        self.assertIn("No final text", stderr.getvalue())
        reply["choices"][0]["message"] = {"content": "yes", "reasoning_content": "skip"}
        self.assertTrue(chat.answer(None, history, "again", 8, False))
        self.assertEqual(stdout.getvalue(), "yes\n")
        self.assertEqual(history, [{"role": "user", "content": "again"}, {"role": "assistant", "content": "yes"}])
        self.assertFalse(request.call_args.args[2]["cache_prompt"])
        reply["timings"]["cache_n"] = 93
        chat.answer(None, history, "follow-up", 8, False, cache_prompt=True)
        self.assertTrue(request.call_args.args[2]["cache_prompt"])
        self.assertIn("93 prompt tokens reused", stderr.getvalue())
        history.clear()
        chat.answer(None, history, "new", 8, False, cache_prompt=True)
        self.assertFalse(request.call_args.args[2]["cache_prompt"])

    @patch("chat.environment", return_value={"GGML_AGX_AURORA27": "1"})
    @patch("pathlib.Path.is_file", return_value=True)
    def test_mtp_uses_local_weights(self, *_):
        with patch.dict(os.environ, {"GGML_AGX_AURORA27": "1"}):
            mode, draft, env, args = chat.settings("qwen", "auto", False, None)
            self.assertEqual((mode, draft), ("both", "q8"))
            self.assertEqual(env["GGML_AGX_STABLE_TOPK"], "1")
            self.assertEqual(env["GGML_AGX_LIMIT_HC"], "1")
            self.assertEqual(env["GGML_AGX_Q4_OVERLAP"], "1")
            self.assertEqual(env["GGML_AGX_GROUP_EXPERTS"], "1")
            self.assertIn("--no-cache-prompt", args)
            self.assertIn("--cache-prompt", chat.settings("qwen", "auto", False, None, cache_prompt=True)[3])
            self.assertEqual(args[args.index("--spec-draft-n-max") + 1], "1")
            self.assertEqual(args[args.index("-md") + 1], str(server.draft_for("qwen", "q8")))
            self.assertNotIn("--ple", args)
            self.assertIn("--offline", args)
            with self.assertRaises(ValueError):
                chat.settings("muse", "embedded", False, None)
            with self.assertRaises(ValueError):
                chat.settings("q4", "embedded", False, False)

    @patch("chat.environment", side_effect=lambda mode: {"GGML_AGX_AURORA27": "1"})
    @patch("pathlib.Path.is_file", return_value=True)
    def test_installed_comparison_preserves_model_and_request_settings(self, *_):
        with patch.dict(os.environ, {"GGML_AGX_AURORA27": "1"}):
            mode, draft, env, cmd = chat.settings("qwen", "q8", True, None)
            self.assertEqual((mode, draft), ("system", "q8"))
            self.assertEqual(env, {"GGML_AGX_AURORA27": "1"})
            self.assertEqual(cmd, chat.settings("qwen", "q8", False, None)[3])
            self.assertEqual(cmd[cmd.index("-ub") + 1], "2048")

    @patch("chat.environment", side_effect=lambda mode: {})
    @patch("pathlib.Path.is_file", return_value=True)
    def test_mesa26_uses_older_policy(self, *_):
        with patch.dict(os.environ, {"GGML_AGX_AURORA27": "0"}):
            for model in ("qwen", "muse"):
                mode, _, env, _ = chat.settings(model, "off", False, None)
                self.assertEqual(mode, "both")
                self.assertNotIn("GGML_AGX_GROUP_EXPERTS", env)
                self.assertNotIn("GGML_AGX_Q4_OVERLAP", env)
            self.assertEqual(chat.settings("qwen", "off", False, None)[2]["GGML_AGX_W4_FUSE"], "42")
            for key, level in (("qwen", "off"), ("muse", "low"), ("muse", "medium")):
                cmd = chat.settings(key, "off", False, None, effort=level)[3]
                self.assertEqual(cmd[-2:], ["--reasoning-effort", level])
                if level == "off":
                    self.assertEqual(cmd[-4:-2], ["--reasoning", "off"])
                else:
                    self.assertNotIn("--reasoning", cmd)
            for key, level in (("muse", "off"), ("qwen", "medium")):
                with self.assertRaises(ValueError):
                    chat.settings(key, "off", False, None, effort=level)


class EvidenceTests(unittest.TestCase):
    def test_comparison_measurements(self):
        common = dict(label="a", model="qwen", mode="both", draft="q8", depth="1", context="1024",
                      kv="f16", ubatch="512", cap="128", stream="True", request="1", suite="coding",
                      sample="item", tg="60", pp_ms="400", tg_ms="600", elapsed_s="1.1", rate="100",
                      input_sha256="input", output_sha256="out", end="stop", answer_chars="14", first_answer_s=".45",
                      accepted="12", draft_n="20", server_cpu_s=".011", interval_s="1.1")
        second = dict(common, label="b", output_sha256="changed", first_answer_s="", answer_chars="0", end="length")
        def compare(*rows):
            return report.comparison(rows, "Trial", "a", "b", "A", "B", "")
        view = compare(common, second)["suites"]["all"]
        first, last = view["runs"]
        self.assertAlmostEqual(first["overall"], 60/1.1)
        self.assertAlmostEqual(first["cores"], .01)
        self.assertEqual((first["first"], first["mean"], first["accept"]), (.45, 100, 60))
        self.assertEqual((view["matches"], last["first"], last["stops"]), (0, None, 0))
        for altered in (dict(input_sha256="edited"), dict(kv="q8_0"), dict(stream="False"), dict(sample="other")):
            with self.assertRaises(ValueError):
                compare(common, dict(second, **altered))
        with self.assertRaises(ValueError):
            compare(common, common, second)

    def test_timed_lock(self):
        import fcntl
        from contextlib import redirect_stderr
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, "home", return_value=Path(tmp)), \
                patch.object(run, "lab", Path(tmp)), patch.object(run.resource, "setrlimit"), \
                patch.dict(os.environ, {"AGX_BENCH_WAIT": "0"}):
            lock = Path(tmp) / "benchmark.lock"
            env = dict(os.environ, AGX_CPUS=str(min(os.sched_getaffinity(0))))
            # A separate file description must not be able to acquire this lock.
            cmd = ["flock", "-n", "-E", "57", lock, "true"]
            rc, wait_ms = run.timed_guarded(cmd, env, subprocess.DEVNULL, subprocess.DEVNULL, 5)
            self.assertEqual(rc, 57)
            self.assertGreater(wait_ms, 0)
            self.assertEqual(run.guarded([sys.executable, "-c", "raise SystemExit(21)"],
                                         env, subprocess.DEVNULL, subprocess.DEVNULL, 5), 21)
            with lock.open("a") as guard, redirect_stderr(io.StringIO()):
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertNotEqual(run.guarded(["true"], env, None, None, 5), 0)

    def test_distribution_runtime_placement(self):
        import distribution
        with patch.object(distribution, "environment", side_effect=lambda mode: {"mode": mode}):
            self.assertEqual(distribution.configuration("native"), ("control", {"mode": "control"}))
            self.assertEqual(distribution.configuration("fixed"),
                             ("control", {"mode": "control", "GGML_AGX_FIXED_GEMM": "1"}))
            self.assertEqual(distribution.configuration("runtime"), ("runtime", {"mode": "runtime"}))

    def test_distribution_parser(self):
        import distribution
        log = ("Mean PPL(base)  : 1.5000 ± 0.01\nMean PPL(Q)   : 1.503 ± 0.02\n"
               "Mean PPL(Q)/PPL(base)  :  1.002000 ± 0.000780\n"
               "Mean    KLD:  0.001234 ± 0.001\nMedian  KLD: 0.00009\n"
               "Maximum KLD: 0.078\nSame top p: 98.000 ± 0.21 %\n")
        result = distribution.measure(log)
        self.assertEqual((result["base_ppl"], result["ratio_unc"], result["same_top_pct"]), (1.5, .00078, 98))
        for damaged in (log[:50], log.replace("0.078", "nan"), log.replace("1.503", "1e400")):
            with self.assertRaises(ValueError):
                distribution.measure(damaged)

    def test_compute_timestamps_use_distinct_matching_clients(self):
        with tempfile.TemporaryDirectory() as folder:
            proc = Path(folder)
            (proc / "fd").mkdir()
            (proc / "fdinfo").mkdir()
            for fd, client in (("3", 5), ("7", 5), ("8", 6)):
                (proc / "fd" / fd).symlink_to("/dev/dri/renderD128")
                (proc / "fdinfo" / fd).write_text(
                    f"drm-driver:\taurora\ndrm-client-id:\t{client}\n"
                    "drm-engine-compute:\t1500000000 ns\ndrm-resident-system:\t4 KiB\n")
            end = telemetry.clients(proc)
            self.assertEqual(len(end), 2)
            start = {k: (500000000, 0) for k in end}
            self.assertEqual(telemetry.client_delta(start, end), (2.0, 8192))
            self.assertEqual(telemetry.client_delta(end, start), (None, None))
            self.assertEqual(telemetry.client_delta(start, {}), (None, None))
            del start["5"]
            self.assertEqual(telemetry.client_delta(start, end), (None, None))

    def test_event_budget(self):
        env = {"AGB_RUNTIME": "1"}
        server.event_wait(env, None)
        self.assertNotIn("AGB_EVENT_US", env)
        for n in (0, 2500, 60000):
            server.event_wait(env, n)
            self.assertEqual(env["AGB_EVENT_US"], str(n))
        for opts, n in (({}, 0), ({"AGB_RUNTIME": "1", "AGB_STOCK_WAIT": "1"}, 2500),
                        (env, -1), (env, 60001)):
            with self.assertRaises(ValueError):
                server.event_wait(opts, n)

    def test_ranking_rejects_mismatch_and_missing_trials(self):
        def trial(src, exact, micros):
            return dict(groups=4, unroll=None, source_sha256=src, exact=exact,
                        candidate_us=micros, stock_us=20)
        rows = [trial("mixed", True, 1), trial("mixed", False, 1), trial("short", True, 2),
                trial("pass", True, 10), trial("pass", True, 14)]
        best, = loop.ranking(rows, 2)
        self.assertEqual((best["source_sha256"], best["median_us"]), ("pass", 12))

    def test_ranking_keeps_equal_sources_under_distinct_launches_separate(self):
        row = dict(groups=2, unroll=None, source_sha256="same", exact=True, candidate_us=11, stock_us=20)
        rows = [dict(row, candidate="a", lanes=8), dict(row, candidate="b", lanes=8),
                dict(row, candidate="a", lanes=16)]
        self.assertEqual(loop.ranking(rows, 2), [])
        best, = loop.ranking(rows + [dict(rows[1], candidate_us=9)], 2)
        self.assertEqual((best["candidate"], best["lanes"], best["median_us"]), ("b", 8, 10))

    def test_pair_requires_matching_prompts(self):
        def record(key, idx, sha):
            return dict(label=key, model="qwen", mode="both", depth="1", draft="q8",
                        suite="coding", sample=idx, context=8192, kv="f16", ubatch=2048,
                        cap=2048, pp=20, output_sha256=sha, rate=100)
        def run(rows):
            return paired.pair(rows, "qwen", ("a", "both", "1"), ("b", "both", "1"))
        rows = [record("a", 1, "d"), record("a", 2, "f"), record("b", 2, "e"), record("b", 1, "d")]
        self.assertEqual([r["cases"] for r in run(rows) if r["suite"] == "all"], [2, 1])
        alternate = [dict(r, draft="q4" if r["label"] == "b" else "q8") for r in rows]
        with self.assertRaises(ValueError):
            run(alternate)
        pairs = paired.pair(alternate, "qwen", ("a", "both", "1"), ("b", "both", "1"), after_draft="q4")
        self.assertEqual(pairs[0]["draft"], "q8 to q4")
        self.assertTrue(all(r["subset"] == "all" for r in run([dict(r, output_sha256="") for r in rows])))
        for bad in (rows[:-1], rows + [rows[0]], rows[:-1] + [dict(rows[-1], pp=21)]):
            with self.assertRaises(ValueError):
                run(bad)
        same = [dict(r, input_sha256="same", output_sha256="out", tg=1, end="stop", accepted=0, draft_n=1,
                     pp_ms=200 if r["label"] == "a" else 100) for r in rows]
        def strict(trial):
            return paired.pair(trial, "qwen", ("a", "both", "1"), ("b", "both", "1"), require_identical=True)
        self.assertEqual(strict(same)[0]["pp_saved_s"], 0.2)
        for key in ("input_sha256", "output_sha256", "end", "accepted", "tg", "draft_n", "effort"):
            with self.assertRaises(ValueError):
                strict(same[:-1] + [dict(same[-1], **{key: "other"})])

    @patch("sys.stdout", new_callable=io.StringIO)
    def test_atomic_staging(self, _):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "source.gguf"
            src.write_bytes(b"verified")
            digest = hashlib.sha256(src.read_bytes()).hexdigest()
            folder = Path(tmp) / "dest"
            folder.mkdir()
            target = folder / src.name
            with self.assertRaises(ValueError):
                stage.copy(src, folder, 8, "wrong")
            self.assertEqual(list(folder.iterdir()), [])
            stage.copy(src, folder, 8, digest)
            self.assertEqual(target.read_bytes(), b"verified")
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            src.write_bytes(b"modified")
            with self.assertRaises(ValueError):
                stage.copy(src, folder, 8, hashlib.sha256(src.read_bytes()).hexdigest())
            self.assertEqual(target.read_bytes(), b"verified")
            link = folder / "link"
            link.symlink_to(target)
            with self.assertRaises(ValueError):
                stage.verify(link, 8, digest)


class CaptureTests(unittest.TestCase):
    def test_validate_and_replay(self):
        import struct
        with tempfile.TemporaryDirectory() as tmp, patch("capture.lab", Path(tmp)), \
             patch.dict(os.environ, {"QWEN": "/data/ud.gguf"}):
            d = capture.location("real")
            d.mkdir(parents=True)
            m = 2
            path = d / "gate5-m2.bin"
            ids = struct.pack("<16I", *range(8), *range(4, 12))
            data = struct.pack("<5I", 0x31424741, 2048, 1, m, 8) + bytes(4 * m * 2048)
            path.write_bytes(data + ids)
            info = capture.info(path, "gate5", m)
            self.assertEqual((info["assignments"], info["distinct"]), (16, 12))
            manifest = dict(model="qwen", model_file="ud.gguf", files={path.name: info})
            (d / "manifest.json").write_text(json.dumps(manifest))
            actual, meta = capture.read("real", "gate5", m)
            self.assertEqual((path, info["sha256"]), (actual, meta["inputs_sha256"]))
            for bad in (data[:12], data[4:] + ids + bytes(4), data + ids + bytes(4),
                        data + ids[:-4] + b"\xff" * 4, data + bytes(64),
                        data[:-4] + struct.pack("<f", 1.0) + ids):
                path.write_bytes(bad)
                with self.assertRaises(ValueError):
                    capture.read("real", "gate5", m)

    def test_muse_same_input_and_safe_names(self):
        import struct
        for bad in ("", ".", "..", "../outside", "/tmp"):
            with self.assertRaises(ValueError):
                capture.location(bad)
        with tempfile.TemporaryDirectory() as tmp, patch("capture.lab", Path(tmp)), \
             patch.dict(os.environ, {"MUSE": "/data/muse.gguf"}):
            d = capture.location("one")
            d.mkdir(parents=True)
            path = d / "muse-m1.bin"
            path.write_bytes(struct.pack("<5I", 0x31424741, 6656, 1, 1, 0) + bytes(4 * 6656))
            info = capture.info(path, "muse", 1)
            manifest = dict(model="muse", model_file="muse.gguf", files={path.name: info})
            (d / "manifest.json").write_text(json.dumps(manifest))
            self.assertEqual(capture.read("one", "muse", 1), capture.read("one", "muse-pack", 1))
            with self.assertRaises(ValueError):
                capture.read("one", "gate4", 2)


class EditTests(unittest.TestCase):
    def test_selection_requires_a_complete_passing_launch(self):
        import select_policy as sp
        row = dict(source_sha256="x", exact=True, groups=1, lanes=8, rows_per_group=4,
                   unroll=None, differences=0, candidate_us=9, stock_us=13, rel_l2=0)
        scan = dict(matrix="gate5", tokens=2, mesa=27, scan=True, rows=[row, row], repeat=2)
        best = sp.select(scan)
        self.assertEqual((best["rows_per_group"], best["groups"], best["trials"]), (4, 1, 2))
        candidate = dict(row, candidate="trial", policy_sha256="a" * 64)
        saved = dict(scan, scan=False, rows=[candidate, candidate])
        self.assertEqual(sp.select(saved)["policy_sha256"], "a" * 64)
        with self.assertRaises(ValueError):
            sp.select(dict(saved, scan=True))
        with self.assertRaises(ValueError):
            sp.select(dict(saved, rows=[dict(candidate, policy_sha256=None)] * 2))
        for broken in (dict(scan, repeat=3), dict(scan, rows=[row, dict(row, exact=False)]),
                       dict(scan, rows=[row, dict(row, differences=1)]), dict(scan, scan=False),
                       dict(scan, rows=[row, dict(row, rows_per_group=8)])):
            with self.assertRaises(ValueError):
                sp.select(broken)
        with patch("select_policy.emit", return_value=(1, 4, 8, b"local")):
            with self.assertRaises(ValueError):
                sp.check_launch(None, scan, best)
            valid = dict(best, source_sha256=hashlib.sha256(b"local").hexdigest())
            sp.check_launch(None, scan, valid)
            with self.assertRaises(ValueError):
                sp.check_launch(None, scan, dict(valid, rows_per_group=2))

    def test_frozen_package_keeps_unchanged_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "input"
            source.mkdir()
            (source / "package.blood").write_text("a")
            snapshot = root / "compiler"
            key = build.freeze_package(source, snapshot)
            stat = (snapshot / "package.blood").stat()
            (source / "shader.blood").write_text("b")
            self.assertNotEqual(key, build.freeze_package(source, snapshot))
            self.assertEqual(stat.st_mtime_ns, (snapshot / "package.blood").stat().st_mtime_ns)
            (source / "shader.blood").unlink()
            self.assertEqual(key, build.freeze_package(source, snapshot))
            self.assertFalse((snapshot / "shader.blood").exists())
            self.assertEqual((source / "package.blood").read_text(), "a")

    def test_kept_source_survives_further_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            work = path / "work"
            work.mkdir()
            (work / "package.blood").write_text("first")
            (work / "unrelated.txt").write_text("ignored")
            key = build.freeze_package(work, path / "a")
            self.assertEqual(key, build.freeze_package(work, path / "b"))
            (work / "package.blood").write_text("second")
            self.assertNotEqual(key, build.freeze_package(work, path / "c"))
            saved = build.keep_package(path / "a", key, path / "policies")
            self.assertEqual(saved, build.keep_package(path / "b", key, path / "policies"))
            self.assertEqual((saved / "package.blood").read_text(), "first")
            self.assertFalse((saved / "unrelated.txt").exists())
            (saved / "package.blood").write_text("modified")
            with self.assertRaisesRegex(ValueError, "overwrite"):
                build.keep_package(path / "b", key, path / "policies")


    def test_rows_and_lane_widths(self):
        self.assertEqual(loop.validate_rows(4, 2048, 2, 4), 32)
        self.assertEqual(loop.validate_rows(14, 19968, 4, 32), 32)
        self.assertEqual(loop.validate_rows(45, 2048, 2, 16), 32)
        self.assertEqual(loop.validate_rows(46, 512, 4, 32), 32)
        for lanes in (8, 16, 32):
            self.assertEqual(loop.validate_rows(5, 2048, 2, 64 // lanes), lanes)
            self.assertEqual(loop.validate_rows(6, 512, 4, 128 // lanes), lanes)
        for args in ((4, 2048, 1, 4), (4, 6656, 4, 16), (6, 512, 1, 3), (5, 2048, 0, 0),
                     (5, 2048, 32, 32), (45, 2048, 2, 8), (48, 256, 8, 32)):
            with self.assertRaises(ValueError):
                loop.validate_rows(*args)


    @patch("sys.stdout", new_callable=io.StringIO)
    def test_copy_build_verifies_inputs_and_uses_new_inodes(self, _):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "build/agx-blood"
            target, native = out / "bin", out / "backend"
            target.mkdir(parents=True)
            native.mkdir()
            dll = target / "libagx_policy.so"
            obj = native / "dispatch.cpp.o"
            for p in (dll, native / "dispatch.cpp", obj, native / "dispatch.cpp.d"):
                p.write_text(p.name)
            with patch.multiple(build, root=root, out=out, bin_dir=target, local=native, stamp=target / "ready.json"):
                manifest = dict(cache=build.native_cache(), artifacts=build.hashes([dll]))
                build.write_manifest(manifest)
                for name in ("..", "a/b", "", "/tmp"):
                    with self.assertRaises(SystemExit):
                        build.copy_build(name, manifest)
                build.copy_build("change", manifest)
                copy = out / "variants/change"
                self.assertFalse((copy / "backend/dispatch.cpp.d").exists())
                self.assertEqual(json.loads((copy / "bin/ready.json").read_text()), manifest)
                for src in (dll, obj):
                    trial = copy / src.relative_to(out)
                    self.assertEqual(src.read_bytes(), trial.read_bytes())
                    self.assertFalse(src.samefile(trial))
                    trial.write_text("changed")
                    self.assertEqual(src.read_text(), src.name)
                with self.assertRaises(SystemExit):
                    build.copy_build("change", manifest)
                obj.write_text("changed")
                with self.assertRaisesRegex(SystemExit, "cache"):
                    build.copy_build("bad", manifest)
                self.assertFalse((out / "variants/bad").exists())

    def test_partial_build_publishes_only_after_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            target = out / "bin"
            target.mkdir()
            header = target / "agx_runtime.h"
            header.write_text("current ABI")
            stamp = target / "ready.json"
            stamp.write_text("previous")
            products = ["libagx_runtime.a", "test_runtime", "libggml-agx.so.1"]
            for name in products:
                (target / name).write_text("old")
            args = SimpleNamespace(part="runtime", source=None)

            def staged(options, dest):
                self.assertIs(options, args)
                self.assertNotEqual(dest, target)
                self.assertEqual((dest / header.name).read_text(), "current ABI")
                for name in products:
                    (dest / name).write_text("new")
                    self.assertEqual((target / name).read_text(), "old")

            def failing(options, dest):
                staged(options, dest)
                raise RuntimeError("host check failed")

            with patch.multiple(build, out=out, bin_dir=target, stamp=stamp), \
                    patch.object(build, "package_inputs", return_value={"queue": "v2"}):
                with patch.object(build, "compile_all", failing), self.assertRaises(RuntimeError):
                    build.build_partial(args, {"queue": "v2"})
                with patch.object(build, "compile_all", staged):
                    with self.assertRaisesRegex(SystemExit, "changed during compilation"):
                        build.build_partial(args, {"queue": "v1"})
                    self.assertEqual(stamp.read_text(), "previous")
                    build.build_partial(args, {"queue": "v2"})
                self.assertEqual(json.loads(stamp.read_text()), {})
                self.assertEqual(header.read_text(), "current ABI")
                for name in products:
                    self.assertEqual((target / name).read_text(), "new")


if __name__ == "__main__":
    unittest.main()
