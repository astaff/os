# Reading the M4 Max measurements

Start with the [findings](../RESULTS.md) for the comparison tables or the [commands](../README.md) to repeat a measurement. These files summarize local experiments. They contain no weights, prompts, images or completion text. A label identifies a run, and a build ID identifies the manifest that supplied the private libraries or the Nix package. Earlier builds remain here to preserve failed experiments and controls.

Run `python3 -B experiments/agx-blood/evidence/verify.py` from the OS checkout to recalculate the rates from the per-request data and check medians, parity, allocation counts and matching responses. This verifies the summary tables using the included CSVs. It does not re-run any GPU test.

[Compare local runs](compare.html) groups the request measurements by suite. The graph uses a zero baseline and scales each pair to the larger value. Missing counters appear as a dash. Run `python3 -B experiments/agx-blood/report.py --check` to validate the report.

### Check against the local logs

For an independent check of the exports, source the project environment from the OS checkout and run [rebuild.py](rebuild.py). It uses the original private builds and local log files. It creates a temporary directory, reruns the table generators there, compares the CSV bytes and checks the offline report. It leaves the saved evidence alone and never starts inference.

```sh
source experiments/agx-blood/env.sh
python3 -B experiments/agx-blood/evidence/rebuild.py
```

Add `--headers` with T7 mounted to include the tensor inventories from the four GGUF variants. [runs.txt](runs.txt) records the export order. The names in [builds.csv](builds.csv) select the archived variants. Each row of [comparisons.csv](comparisons.csv) specifies the model, a pair of `label/mode/depth/draft` selectors and whether the response digest, length, stop reason and draft counts must agree. A dash in the table column runs the check without exporting another table. Changing the original logs, iteration timings or build fingerprints can cause this snapshot check to fail. The standalone [verifier](verify.py) only needs the evidence files and the adjacent project sources.

## Throughput

| File | How to use it |
|---|---|
| [bench.csv](bench.csv) | Each row is one llama-bench test. `pp` and `tg` are the prompt and decode test lengths. `depth` is the preceding context for this benchmark. `median_ts` is the median of the listed samples in tokens/s. |
| [server.csv](server.csv) | One row per suite plus `all` for multi-suite runs. Here `depth` is the maximum draft width. `mean_ts` averages request-level generation rates. `pooled_ts` divides total generated tokens by generation time. `request_ts` divides the same total by request wall time including the prompt. Startup and pre-reading are separate. |
| [requests.csv](requests.csv) | One request per row. Sample IDs come from the three public suites. `end=length` indicates an output cap. The response digest covers the message returned by llama-server, including any reasoning field it returned. Newer runs also hash the input. |
| [repeat.csv](repeat.csv) | Repeated identical input in a single server. Compare rates only after checking the output digests. |
| [wait.csv](wait.csv) | Interleaved wait policies, one loaded model per label. Group by label and sample before comparing different CPU costs. `event-0` is blocking. Positive suffixes are the configured event polling budget in microseconds per wait. |
| [turns.csv](turns.csv) | Prefix reuse in a single chat slot. Match the same model, label and turn. The digest here covers final answer text only. A matching answer may still have a different number of generated tokens. |
| [bandwidth.csv](bandwidth.csv) | Payload bytes divided by median GPU kernel time. Each run reads a 64, 256 or 768 MiB buffer and validates checksums. Cache hits and DRAM traffic are not distinguished. |
| [lifecycle.csv](lifecycle.csv) | Repeated context creation and decode with one loaded model. Match lifetime totals with the same label, build and model in checks.csv. |
| [stages.csv](stages.csv) | GPU stage profile. Step 0 is prefill. Later steps process one token on Muse or two tokens on Qwen. `detail=True` rows subdivide larger categories and must not be added to them. Profiling affects scheduling. |

The sampled Q4_0 draft runs are `ud-sampled` with default thinking, `ud-replies` with thinking off and `ud-budget` with a 512-token reasoning budget. The last covers the first three inputs per suite. `answer_chars` in server.csv totals answer lengths after trimming outer whitespace and excluding any separate reasoning. It includes truncated replies. In streaming measurements the digest covers only the collected content message. `first_answer_s` starts at the client request and stops at the first non-whitespace final text. Empty answers have no latency observation. `median_first_answer_s` includes only requests that reached visible text.

The paired files group by suite and sample ID. `subset=all` includes changed answers. `subset=identical` includes only equal response digests. Savings are the sum of the earlier time minus the later time, in seconds. The same samples can appear in the suite and overall summaries. See [paired.py](../paired.py) for input checks and `--require-identical`.

The `system-chat` run uses the installed Mesa 27 package on Qwen UD with the same Q8_0 draft, projector, microbatch and worker placement as `ud-final`. [The paired summary](system-paired.csv) compares their rates. [Stock vs event](stock-event.csv) compares the same installed run with the narrow-reduction kernel and Blood event waits. [The preceding fast run vs event](event-paired.csv) holds responses and draft counts constant.

[Installed versus two-row](overall.csv) compares the installed UD run with `ud-tuned`. [The two-row change](rows-paired.csv) compares `ud-event` with `ud-tuned` using identical requests, responses and draft counts. [The head comparison](heads.csv) holds the same two-row kernel fixed and changes only the proposal head to Q4_0 (`ud-tuned4`).

For Muse, [the first six comparisons](muse-stock.csv) measure the backend change at fixed draft settings. [Prompt lookup](muse-lookup.csv) measures adding four-token lookup to that build. Both use a 256-token cap. In later tests, `answer_chars` counts nonempty final-answer content after trimming whitespace, excluding any separate reasoning field. `with_text` counts requests that returned some content. `finished_text` also requires a normal stop. A blank field means the information was not recorded. None of these fields assesses answer quality. `sampling` and `effort` specify request settings independently.

The most useful server labels are `pr-full` and `pr-local` for the archived Q8_0 model, then `ud27`, `ud-fast`, `ud-warm`, `ud-peak`, `ud-final`, `ud-speed` and `ud-event` for successive UD configurations. `width0` and `width1` are short screening runs with adaptive draft sizing disabled and enabled, respectively. For the 2,048-token prompt benchmark compare `system-default`, `plain`, `overlapped`, `orderonly`, `tile4`, `overlaptile4`, `simd8`, `compact`, `sg` and `dual`. The `prefix-2048` and `prefix-6144` runs measure generation after a nonempty prompt. For the 512-token benchmark use `boards26`, `present27`, `hcpilot` and `compact512`. Mask values, microbatch, KV precision, CPU placement, compiler and waits can all affect performance.

The `interval_s` sample period includes reading telemetry around the request. The `elapsed_s` period only times the local request itself. In the server tables `gpu_busy` comes from device-wide firmware samples. It can undercount short bursts separated by waits. Use `client-stock`, `client-low` and `client-event` for the six-request resource comparison. The two private runs have [matching responses](client-paired.csv). When available, `client_compute_s` is the delta of the server's per-file DRM compute engine timers summed over unique clients. `client_fraction` divides that sum by the elapsed sampling interval. `resident_mib` is system-wide user GPU residency at each request boundary. `client_resident_mib` counts resident mappings owned by the server's clients, with the median in the suite summary. None of these figures measures process RSS, model file size or shader occupancy.

[Default versus event waiting](balanced.csv) compares `ud-tuned` to `ud-balanced` on the same Q8_0 head. The event run pre-read the embedding. The default run used ordinary demand paging. [The same test with Q4_0 drafting](light4.csv) compares `ud-tuned4` to `ud-light4`.

The labels `stream-off`, `stream-512`, `stream-default`, `stream-low`, `stream-chat` and `stream-peak` cover nine streamed Qwen requests each. The first-answer time starts before the local request and stops on the first non-whitespace segment of the final answer. Empty answers have no recorded time. The median excludes those empty cases. Compare counts alongside the median. [The low-effort wait comparison](interactive.csv) uses greedy sampling on both sides. Only the event run pre-read the embedding. [The two Q5 changes](fast-stream.csv) use the same low-effort inputs and the same 30 ms event wait on each side. The [sampled Muse lookup comparison](muse-model.csv) uses the same six input digests and the model sampling preset.

[Combined Q5 comparison](joint.csv) holds the target, Q4_0 draft and wait settings fixed for 30 prompts. `sumgate-a1`, `sumgate-b1`, `sumgate-b2` and `sumgate-a2` isolate the activation producer on the same binary. A disables precomputation and B sets `GGML_AGX_PRE_SUMS=3`. The four short runs share six coding prompts and a 512-token cap.

## Correctness and iteration

| File | What it checks |
|---|---|
| [payload.csv](payload.csv) | All tensor bytes grouped by function. Recompute with `python3 -B shapes.py --payload`. GGUF metadata, runtime allocations and file caching are excluded. |
| [shapes.csv](shapes.csv) | Selected tensor dimensions and sizes from actual GGUF headers. Qwen includes routed target matrices only. Muse includes the Q4_K dense weights except the input embedding. |
| [parity.csv](parity.csv) | Fixed tokens, full vocabulary. Multiply `n_tokens` by `n_vocab` to count compared logits. Use `exact`, which also requires the comparator's zero-difference sentinel. `baseline`, `reference` and `reference_build` identify the comparator when available. |
| [native.csv](native.csv) | Standalone one-file GEMM fix in the original backend, with only the driver adapter added on Aurora 27. The patch digest, saved scores and released bytes are checked by `verify.py`. |
| [pending.csv](pending.csv) | Checks before unbinding a buffer on both drivers. `blocked` is the expected result for each old growth path. `recordings` counts submitted streams with newly inspected arguments. `words` sums their counts of distinct nonzero candidate values. |
| [growth.csv](growth.csv) | Reconstructed conversion and split-K capacity changes. `pending=1` marks another request in the same unsubmitted recording. The real workspace had a fixed address. |
| [distribution.csv](distribution.csv) | Fixed next-token predictions. The reference is compressed by llama.cpp. Use the scored repeat as the perplexity control. `qwen-ownership` varies fixed C++ and Blood memory management. `qwen-diagnostic` varies graph settings. `qwen-matched` holds the graph switches and scratch policy constant. |
| [chunks.csv](chunks.csv) | Deliberate changes to the number of tokens per graph using a width-one reference. Compare the private and original paths at the same width. |
| [answers.csv](answers.csv) | Strict answer checks on generated questions. Correct answers require a normal stop and matching hashes of the trimmed answer and the expected string. `answer-fast` tests the combined Q5 build with event waits and an embedding pre-read. `answer-limit` repeats Qwen with thinking disabled and the 320-token cap used by `answer-reason`. |
| [checks.csv](checks.csv) | Device queue, workspace, ordering and kernel probes. Allocation counts cover buffers tracked by the Blood runtime. |
| [probe.csv](probe.csv) | Direct kernel trials against ARM. Includes comparison errors and timing. |
| [pair_probe.csv](pair_probe.csv) | Paired Q5_K projections with distinct weights and one shared activation. |
| [group_probe.csv](group_probe.csv) | Grouped prefill checked against ARM. Multiply outputs by trials within each build. |
| [ops.csv](ops.csv) | llama.cpp CPU differential tests. The target list contains 39 routed and two dense products per driver. Skips and failures are separate. The no_pin column records whether the test process disabled automatic core pinning from startup. |
| [order.csv](order.csv) | Sparse top-k repeatability and set membership. |
| [abi.csv](abi.csv) | Shader compiler serialization and cache checks per driver. Includes intentionally incompatible probes. |
| [live.csv](live.csv) | Matrix-resident kernel trials. Each reported kernel time is the median of 21 timed pairs after four warmups. Compare `candidate_us` and `stock_us` on a passing row. `total_ms` includes compilation and the checks. Earlier runs can include lock contention in `setup_s`. Later runs separate `lock_s`. For `--compare`, `snapshot_ms` is the one-time preparation time per candidate where recorded. The label `lane4` used a conservative padded launch. `sizing` adjusts dispatch dimensions for each candidate. |
| [copies.csv](copies.csv) | Timings for independent build copies and edits. Exclude the initial warm-up. Each runtime edit includes relinking and the host fault tests. |
| [builds.csv](builds.csv) | Build manifest IDs and hashes of Blood inputs, native inputs, native cache, compiled policy, runtime archive and linked backend. The older `dual` cache digest comes from the retained object files. The backend can differ because each relink embeds a search path. |
| [runtime_edits.csv](runtime_edits.csv) | Runtime editor trials. `step=pass` indicates completion. Trial 6 of `runtime-typing` intentionally fails to compile. `base_build` identifies the unchanged starting build. `digest` identifies the candidate source. |
| [iteration.csv](iteration.csv) | Wall time in milliseconds for each distinct code edit. Build, relink and test columns are cumulative for that path. |

For an interactive edit saved with `--keep-passing`, `policy_sha256` identifies the tested source directory under `build/agx-blood/policies`. `source_sha256` identifies the emitted shader input. Multiple policies can generate the same shader for one shape. The `missing_pairs` column counts retried timestamp pairs. A missing firmware timestamp does not count as a zero-duration trial. A failed submit, failed wait, mismatched output or guard violation still rejects the test.

For new queue edits, `elapsed_ms` includes waiting for any other benchmark. `active_ms` subtracts `queue_lock_ms` and `workspace_lock_ms`. The iteration table records lock acquisition times separately as `release_lock` and `dev_lock` in milliseconds. Its cumulative GPU test timings exclude those waits.

`system-exact` and `system-default-scores` test the current system package against itself as well as the private backend. The former selects W4 mask 42 and W5 mask 2. The latter leaves both masks at their defaults and omits the private graph guards. `edge-recheck` switches allocation policy on the 2,537-token case. `prefill_match` records whether the first prediction agrees before forcing saved tokens. [The results](../RESULTS.md#testing-the-installed-reference-against-itself) explain the differing rows. The verifier checks the set of differences by configuration, mode and case. A new failure changes the verdict.

The parity failures under `actual26` and `dense26` predate the stable workspace fix. `opt58ref` and `check58` exposed a remaining reduction difference on the long prompt. `fold26` and `fold27` changed the shared gate reduction on only one side of the comparison. The later controls hold the reduction and fusion policy constant. Trace counters for kernel selection count recorded dispatches. Cached command streams can be replayed without new recordings. A normal server or parity process can retain compiler caches at exit. The dedicated lifecycle test explicitly destroys the device cache to check the final byte and handle counts.
