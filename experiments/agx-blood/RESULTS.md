# AGX inference on this M4 Max

**Qwen4-35B-A3B UD-Q4_K_XL reached 116.06 generated tokens/s and 106.00 including prompts** on the M4 Max with [the combined Q5 changes](#combining-the-two-q5-changes), one Q4_0 draft token and a 30 ms event wait. That is the fastest of the full 30-request runs. The rates include reasoning. For a direct comparison using the same Q8_0 draft, generation rose from 56.96 on the installed package to 111.98 on the private backend. A separate unassisted test reached 82.39 decode and 1,335 prompt tokens/s. Dense Muse Glimmer 1.5 30B reached 26.29 decode tokens/s with f16 KV. The [launchers](README.md#run-on-this-host) leave the system installation unchanged.

[Compare throughput and CPU use by workload](evidence/compare.html). For interactive use I would start with `./experiments/agx-blood/chat qwen --draft q4 --effort low --reasoning-budget 256` or `./experiments/agx-blood/chat muse --effort low`. Qwen with these settings produced [23 exact answers on 24 small tasks](#short-tasks-with-checkable-answers) at a 320-token output cap. Default thinking can spend the full generation budget before returning any answer text.

Keep Blood in charge of GPU allocation lifetimes, synchronization, submission, and the policy that emits specialized kernels. The largest throughput improvement came from getting 72 mixed-quantization matrices off the CPU. The ownership work also exposed a recorded-address bug. Replacing the entire backend in one pass would make both findings harder to isolate.

## Where the old number came from

[PR #3](https://github.com/astaff/llama.cpp/pull/3) measured Qwen4-35B-A3B Q8_0 with the Q8_0 vision projector. It reported **85.96 ± 0.15 tokens/s** on single-token `llama-bench tg128`. The higher numbers came from server requests using one-token MTP. [PR #2](https://github.com/astaff/llama.cpp/pull/2) used Inkling2 Mini with DSpark. [PR #1](https://github.com/astaff/llama.cpp/pull/1) used Vulkan with multiple streams. Only #3 serves as a Qwen4 baseline.

| Q8_0 configuration | Coding | Multimodal | Knowledge work | Mean |
|---|---:|---:|---:|---:|
| PR #3, no draft | 83.93 | 84.03 | 82.58 | 83.51 |
| Local installed, no draft, T7 | 77.60 | 80.14 | 80.19 | 79.31 |
| PR #3, one draft token | 105.93 | 108.13 | 106.58 | 106.88 |
| Local installed, one draft token, T7 | 99.18 | 101.71 | 100.33 | 100.41 |
| Local installed, one draft token, T7 with NVMe embedding | 103.37 | 106.11 | 104.12 | **104.54** |

These are arithmetic means of per-request decode rates in tokens/s. Each local row uses the same 30 public inputs, ten per suite. A concurrent Nix job affected two coding requests in the no-draft run. A clean repeat of that suite averaged 80.33. The table retains the original run. The PR does not specify the exact prompt subset, cap or command, so the local run tests the published configuration with a documented workload.

The best installed run generated 50,311 tokens, accepting 21,809 of 26,116 proposals (83.51%). Dividing total generated tokens by total generation time gives 104.16 tokens/s. Including prompt processing and the local HTTP request gives **97.19 tokens/s**. Model startup took 43.4 seconds separately. See [server summaries](evidence/server.csv) and [individual requests](evidence/requests.csv).

The three Qwen variants store the same 11,520,258,048-byte IQ4_NL per-layer token embedding. [ple.py](ple.py) read all three regions and verified SHA-256 `cd720cc0146767267d846b745fe9f2b70387e768f77801dea57b92cdcf4c53da`. Passing the local UD shard 2 through `--ple` keeps the large Q8_0 expert files on T7 and serves demand-paged lookups from NVMe. All 30 rates improved in the second run. Only ten responses had identical returned text hashes across the two runs. Those ten averaged 101.93 → 106.07. This is a paired observation, with cache state and run order as possible confounders. See the [paired results](evidence/paired.csv).

## Why the requested UD file ran slowly

The installed package and checkout share the PR #3 head `e46a94b117b6acefc86c16ed827e72a3c1e266c3`. The file changes the executed graph. The archived Q4_K_M has 120 Q4_K expert matrices and the archived Q8_0 has 120 Q8_0 expert matrices. Both fit native fused paths. The requested UD file mixes three types.

| Routed weights in Qwen UD | Count | Aggregate MiB | Installed placement |
|---|---:|---:|---|
| Q4_K gate/up | 48 | 6,912 | GPU |
| Q5_K gate/up | 32 | 5,632 | CPU |
| Q5_K down | 16 | 2,816 | CPU |
| Q6_K down | 24 | 5,040 | CPU |

The loader reports 42/42 layers offloaded even with **13,488 MiB** of these expert weights on the CPU. The installed model produced 82 graph splits and 41 GPU submissions per decode step. Routing the additional 72 matrices to AGX reduced that to two splits and one submission. The separate 10,986.57 MiB per-layer embedding stays file-backed. [Tensor inventory](evidence/shapes.csv) gives the actual dimensions.

The requested 24 GiB estimate is close to the **23.36 GiB of tensor payload outside the per-layer embedding** in Qwen UD. This includes 19.92 GiB of routed experts and a 0.55 GiB embedded draft. The full tensor payload is 34.09 GiB. Only eight of 256 experts per layer are selected for each token. Reading the routed subset once would touch 637.5 MiB, in addition to the shared layers, output head and other operations. The [header inventory](evidence/payload.csv) measures bytes in the model. Actual residency also depends on the draft head, GPU weight layouts, working buffers, KV cache and operating system page cache.

Worker placement compounded the problem. The native wait code pins a decode thread to core 0. In a generation-only benchmark, newly created CPU workers could inherit that single core. With 2,048 tokens of preceding context the installed median was 20.22 tokens/s. Explicitly placing the 11 workers on cores 5–15 raised it to 41.68. The comparisons below use `--cpu-mask 0xffe0 --cpu-strict 1` on both sides. The low unpinned rate would exaggerate the GPU speedup.

## Qwen UD on the actual workload

The 30 inputs cover 36,592 prompt tokens. Each run uses the same Q8_0 draft, Q8_0 projector, f16 KV, 2,048-token microbatch and 2,048-token output cap as the local PR comparison. Each input is a fresh request. Rates are generated tokens per second. The last column divides generated tokens by total wall time across requests. It includes prompt processing and protocol overhead and excludes startup and the optional pre-read.

| Aurora 27, one draft token | Coding | Multimodal | Knowledge work | Mean | Pooled decode | Including prompt |
|---|---:|---:|---:|---:|---:|---:|
| Current installed package, default fusions | 56.04 | 57.58 | 57.26 | **56.96** | 56.71 | **48.74** |
| Earlier mixed GPU, mask 42 | 96.12 | 98.12 | 96.60 | 96.95 | 96.72 | 83.79 |
| Guarded mask 63, Blood wait | 101.32 | 104.73 | 101.37 | **102.47** | 102.08 | 88.68 |
| Same, warm embedding | 102.59 | 105.43 | 100.86 | 102.96 | 102.42 | 88.93 |
| Guarded mask 63, native wait, warm embedding | 104.26 | 107.67 | 103.39 | **105.11** | 104.53 | 90.72 |
| Grouped prefill and Q4 overlap, Blood wait | 103.83 | 107.24 | 103.70 | **104.92** | 104.43 | **96.36** |
| Grouped prefill and Q4 overlap, native wait, warm embedding | 106.03 | 109.09 | 105.69 | **106.94** | 106.46 | **98.25** |
| Narrow reductions, Blood event wait, warm embedding | 109.77 | 112.94 | 109.01 | 110.57 | 110.07 | 101.40 |
| Two-row Q4 kernel, default Blood wait | 109.02 | 112.04 | 108.32 | **109.79** | 109.29 | **100.73** |
| Two-row Q4 kernel, Blood event wait, warm embedding | 111.27 | 114.32 | 110.34 | **111.98** | 111.46 | **102.60** |

The [installed comparison](evidence/system-paired.csv) uses the same UD file, Q8_0 draft, projection, 11-worker placement and request settings. Moving to the grouped, low-CPU Blood build improved the mean by **84.2%**. Generation was faster on every input. Prompt processing fell from 139.63 to 40.30 seconds. The two runs accepted 84.02% and 84.11% of proposed tokens respectively. The installed model produced 48,519 tokens in 995.50 seconds of request time on 3.71 scheduled CPU cores. The low-CPU build produced 50,808 tokens in 527.26 seconds on 0.029 cores. The returned messages differed on every request. This is an input-matched performance comparison across two graph policies. The numerical tests below separately isolate implementation changes.

The guarded configuration generated 50,808 tokens and accepted 22,092 of 26,267 proposals (84.11%). It was faster on [29 of 30 inputs](evidence/ud-paired.csv) than the earlier configuration. All 30 output hashes changed when changing the fusion policy. The comparison measures performance on the same inputs with different generated sequences. It does not demonstrate identical generation or improved answer quality. The [fixed-token comparison](evidence/parity.csv) holds the graph policy constant while changing the implementation of mixed experts.

Warming the 10.73 GiB table took 2.24 seconds and saved about 1.58 seconds in request time over 30 requests. [All output hashes matched](evidence/warm-paired.csv) and major faults fell from 148 to 8. The launcher leaves warming optional. Initial file cache state and concurrent activity vary between runs. For the effect of waiting alone, use the interleaved test below.

The first native wait run kept Blood buffer ownership and submission. It was [faster on all 30 prompts](evidence/peak-paired.csv) and matched every output hash, generated token count and draft acceptance total of the warmed Blood run. Scheduled process CPU time rose from 13.68 to 488.42 seconds. The two runs had different page cache histories. Native waiting recorded 2,846 major faults and only 512 MiB of reads during requests. A fault count and a byte count measure different things.

With [grouped prefill and Q4 overlap](#prompt-processing-and-independent-work), total prompt processing fell from 74.85 to **40.30 seconds**. Generation took 486.54 seconds, down from 497.73. Request wall time dropped from 572.92 to **527.26 seconds**. These two runs both used Blood waits and neither explicitly pre-read the embedding. [All 30 output hashes matched](evidence/final-paired.csv), with the same token counts and proposal totals. The grouped run decoded faster on 29 of 30 inputs. It used 15.30 seconds of process CPU time, or 0.029 scheduled cores. This includes some concurrent work on the desktop. Differing page residence and other CPU activity affect the comparison.

With the same new kernels, native waits and a pre-read cut [another 10.11 seconds](evidence/policy-paired.csv) from the 30 requests, at a cost of **471.73 extra CPU seconds**. Compared with the earlier warmed native run, [all 30 requests decoded faster](evidence/speed-paired.csv). The message digests, output token counts, stop reasons, proposal counts and acceptances match in both comparisons. The server reported a compute buffer of 336.34 MiB versus its initial 273.05 MiB estimate at shutdown. The installed build also reports a difference with speculation and the projector. The message compares scheduler sizes and does not by itself measure leaked memory.

The narrow reduction build with a 30 ms event budget (`ud-event`) generated 50,808 tokens in **461.62 seconds**. End-to-end request time was 501.08 seconds. Server startup (8.0 s) and pre-reading the embedding (2.26 s) are separate. This was [94.1% faster than the installed package](evidence/stock-event.csv) by the mean generation rate and saved 494.42 seconds across the 30 requests. The server used 455.99 CPU seconds, equivalent to **0.91 scheduled cores**. Compared with the preceding warmed native-wait build, [all 30 requests ran faster](evidence/event-paired.csv) with identical response digests, lengths, stop reasons and draft counts. Both kernels and wait strategy changed between these runs.

The [two-row kernel](policy/q4.blood) for the Q4_K portion of the target changed just the verification work in this comparison. With the Q8_0 head fixed, [all 30 requests ran faster](evidence/rows-paired.csv), with matching response digests, lengths, finish reasons and proposal counts. Mean decode improved by 1.27% and total request time fell by 5.88 seconds. These are separate runs, so a difference this small can include clock and cache effects.

Against the [current system package](evidence/overall.csv), the same two-row run was 96.59% faster by mean decode rate. Total request time fell from 995.50 to **495.21 seconds**. It generated 50,808 tokens, used 0.91 scheduled CPU cores and reported 94.16% compute time on its GPU client. Startup and the embedding pre-read added 10.29 and 4.82 seconds respectively. None of the 30 responses matched the installed default graph. This comparison measures throughput, with different sequences of generated tokens.

The [default wait](evidence/balanced.csv) with the same two-row kernel and Q8_0 head reached **109.79 tokens/s** and **100.73 including prompts**. All 30 messages, token counts, stop reasons and draft counts matched the event run. It used **15.85 CPU seconds** during 504.41 seconds of requests, compared with 450.18 CPU seconds during 495.21 seconds. That saves 434.33 CPU seconds at a cost of 9.20 seconds of wall time. The event run also pre-read the embedding. This comparison includes that difference in cache state. The interleaved study below isolates waiting.

### How much time the GPU spent computing

[The server measurements](evidence/server.csv) include a second comparison using per-client Linux DRM counters. All three runs processed the same six coding inputs, warmed the embedding and generated 3,072 tokens with a 512-token cap on each. The two private runs [matched responses and draft counts](evidence/client-paired.csv). The low-CPU run coincided with other CPU work for part of one request. Use these short runs to compare resource use.

| Configuration | Mean tokens/s | Server CPU cores | Compute time / elapsed | Median client residency |
|---|---:|---:|---:|---:|
| Installed (`client-stock`) | 56.25 | 3.646 | 47.36% | 14.81 GiB |
| Narrow reductions (`client-low`) | 105.08 | 0.042 | 94.90% | 29.36 GiB |
| Same, 30 ms event budget (`client-event`) | 106.84 | 0.905 | 95.44% | 29.36 GiB |

[telemetry.py](telemetry.py) takes deltas of `drm-engine-compute` once per client across each request. This estimates how often the server's compute queue was executing. It does not establish execution-unit occupancy, peak FLOP/s or DRAM traffic. Client residency covers the server's GPU mappings, including scratch and caches. The operating system's page cache for the 10.73 GiB embedding is separate.

The device-wide firmware counter reported just 4.2% for the installed run. The local kernel's `drivers/gpu/drm/asahi/g17/telemetry.rs` counts only one sampling period after a gap longer than two periods. Short bursts interleaved with CPU execution can be undercounted. Use the per-client column for this comparison.

### Choosing a draft for Qwen UD

A shorter [nine-request test](evidence/server.csv) (`draftcheck`) holds the target, projector, inputs, 30 ms event budget and pre-read constant. It uses the narrow reductions, before the two-row Q4 change. The cap is 512 generated tokens. Here and below, Q4_0 or Q8_0 describes only the head that proposes a token. The verifier is the same UD-Q4_K_XL target.

| Draft head | Decode tokens/s | Including prompt | Accepted proposals | Median GPU client residency |
|---|---:|---:|---:|---:|
| None | 81.43 | 68.13 | – | 26.15 GiB |
| Embedded in UD | 103.56 | 79.18 | 83.49% | 27.87 GiB |
| Q8_0 | 111.76 | 86.71 | 85.54% | 29.48 GiB |
| Q4_0 | 115.37 | 88.32 | 85.00% | 28.61 GiB |

The full 30-request run with Q4_0 and the two-row kernel (`ud-tuned4`) generated **50,713 tokens at 113.94 tokens/s** by mean request rate. Pooling generation time gives 112.95 tokens/s. Including prompts gives **104.05 tokens/s**. The verifier accepted 21,394 of 25,853 proposals (82.75%). The server used 0.91 CPU cores, and its GPU client recorded compute work for 94.5% of sampled time.

Keeping the Q4_0 head and switching to the [default wait without an explicit pre-read](evidence/light4.csv) gave **111.55 tokens/s** and **101.81 including prompts** (`ud-light4`). All 30 responses, lengths, stop reasons and proposal counts matched `ud-tuned4`. This saved 425.97 CPU seconds at a cost of 10.73 seconds of request time. The process used 16.66 CPU seconds during 498.14 seconds of requests and the GPU compute counter covered 93.51% of measured time. Page cache state and wait policy both differed. For a local command that uses these settings, run `./experiments/agx-blood/chat qwen --draft q4`.

[Holding the target and kernel fixed](evidence/heads.csv), Q4_0 was faster than Q8_0 on 23 of 30 inputs and improved the mean by **1.75%**. Four response digests matched. Different proposals can alter the batches evaluated by the target, which can affect floating-point rounding. These data do not measure answer quality. Keep Q8_0 as the reference head when checking implementation changes. Select `--draft q4` to try the faster head. The [earlier comparison](evidence/head-prelim.csv) changed both the draft and the kernel.

### Combining the two Q5 changes

The optional [qwen-fast](qwen-fast) launcher combines the [prefill change](#computing-the-q5-minimum-correction-once-per-group) with [activation sums](#reusing-activation-sums-at-decode). I compared this build (`joint-chat`) with the earlier `ud-tuned4` on [all 30 inputs](evidence/joint.csv). Both used the same Q4_0 head, target, graph settings, 30 ms event budget and warm embedding. The benchmark also loaded the Q8_0 projector for the multimodal requests. The terminal launcher takes text input and omits that projector.

| Qwen UD, Q4_0 head | Coding | Multimodal | Knowledge work | Mean | Pooled decode | Including prompt |
|---|---:|---:|---:|---:|---:|---:|
| Working build | 112.57 | 117.14 | 112.11 | 113.94 | 112.95 | 104.05 |
| Both Q5 changes | 115.01 | 119.46 | 113.72 | **116.06** | **115.02** | **106.00** |

[Relative to the lower-CPU Q4 command](evidence/compare.html), the same 30 messages took 19.72 seconds less to process, before the pre-read. Server CPU time rose from 16.66 to 436.27 seconds. This comparison changes the wait, pre-read and two kernels. For a daily chat on a machine running other jobs I would keep the default Blood wait.

The new build was faster on 30/30 inputs, improving mean decode by **1.87%** in this run. All message hashes, lengths, stop reasons and proposal counts matched. It generated 50,713 tokens and accepted 21,394 of 25,853 proposals. Request time fell from 487.41 to **478.42 seconds**. This includes prompt processing of 37.17 seconds. Startup took 11.60 seconds and the pre-read took 2.46 seconds separately. The server used 0.91 scheduled CPU cores. An earlier [controlled comparison](#reusing-activation-sums-at-decode) reversed the run order for the activation change. The two full runs were separated in time, so machine state can contribute to the difference.

The 2,048-token cap includes reasoning. **Only 11 of 30 requests showed final answer text and nine stopped normally.** These are speed measurements with the default high effort. For interactive use, [the streamed comparison](#when-the-first-answer-appears) measures the time until the answer becomes visible.

### Draft depth

On the first three prompts in each suite, with a 512-token cap, warmed embedding, native waiting and the grouped kernels, **one proposal was fastest**. These nine short requests screen settings. Use the 30-request results above for sustained generation. The accept rate counts accepted proposals divided by proposals made, including multiple proposals on a single step. See [the width trials](evidence/server.csv) under `width1` and `width0`.

| Maximum proposals | Adaptive | Accepted | Mean decode | Including prompt |
|---|---|---:|---:|---:|
| 1 | Yes | 85.54% | 108.08 | 84.11 |
| 2 | Yes | 73.34% | 106.64 | 83.48 |
| 2 | No | 63.05% | 105.89 | 83.35 |
| 3 | No | 46.66% | 93.71 | 75.15 |

I repeated the depth comparison with the two-row kernel, the Q4_0 head and the Blood event wait. On the same nine inputs, one adaptive proposal gave **117.29 tokens/s**, versus 113.42 for two adaptive proposals and 113.32 for two fixed proposals. Acceptance was 85.00%, 70.79% and 59.58%. The two-proposal runs had more major page faults. These short [`twohead1` and `twohead0` runs](evidence/server.csv) support the one-token setting.

### Sampling and the old 100-token comparison

The measured PR replication and the main 30-prompt UD experiments use temperature zero. The [Qwen model card](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF) recommends sampling. [Nine matched prompts](evidence/sampling.csv) with the Q8_0 draft, two-row kernel, default thinking effort and 512-token limit averaged 113.01 tokens/s greedy and **99.01 with the recommended settings**. The acceptance rate fell from 85.54% to 74.98%. Counting prompts gave 87.46 and 78.16 tokens/s. Sampling changes the sequence, the work in the sampler, and the number of proposals the verifier can reuse. The sampled run also had more disk reads. These rates are specific to the inputs and settings.

Two sampled requests and one greedy request returned final text before the short limit. Generated tokens include the model's reasoning. High generation throughput can coexist with a long delay before any answer is visible. The launcher prints both rates and the time to first visible text.

With the [model sampling settings](README.md#run-on-this-host), disabling the adaptive MTP skip policy kept more proposals in play. The proposed tokens can be the draft's top token or draws from the draft distribution. These runs hold the target settings and input order fixed. They do change generated sequences.

| Draft and policy, nine inputs | Accepted / proposed | Mean decode | Including prompt |
|---|---:|---:|---:|
| Q8_0, adaptive | 74.98% | 99.01 | 78.16 |
| Q8_0, fixed one | 67.15% | 104.46 | 82.09 |
| Q8_0, fixed one, probabilistic | 82.03% | 110.84 | 84.31 |
| Q4_0, adaptive | 77.31% | 100.27 | 78.86 |
| Q4_0, fixed one | 73.59% | 112.14 | 85.80 |
| Q4_0, fixed one, probabilistic | 79.98% | **113.63** | **87.55** |

For Q4_0, [disabling the adaptive policy](evidence/fixed-sampling.csv) increased the number of accepted proposals from 1,397 to 1,797. That is 31.5% and 42.2% of all generated tokens even though the fraction of proposals accepted decreased. [Sampling the draft](evidence/probabilistic.csv) increased the share to 44.3% and helped on five inputs. It used 0.78 scheduled CPU cores, up from 0.50. These short runs alone provide little evidence about a one-percent difference.

I then repeated the full 30 inputs with the Q4_0 head, `--sampling model`, `--fixed-draft`, `--draft-sampling probabilistic`, `--warm-ple` and `--event-us 30000`. The server generated **48,914 tokens** with a mean of **113.31 tokens/s**, 113.22 pooled and 103.95 including prompt processing. It accepted 21,697 of 27,186 proposed tokens (79.81%). This used 0.91 scheduled CPU cores and the DRM compute counter covered 92.16% of request time. Booting the model and pre-reading the embedding took 10.3 and 2.4 seconds separately.

| Suite | Mean decode | Including prompt | Normal stops with answer text in ten requests |
|---|---:|---:|---:|
| Coding | 111.22 | 108.39 | 2 |
| Multimodal | 115.46 | 103.89 | 8 |
| Knowledge work | 113.24 | 100.30 | 0 |

**Twenty requests reached the 2,048-token cap without returning final text.** The [comparison with greedy Q4_0 drafting](evidence/full-sampling.csv) includes a change to both target sampling and proposal policy. Throughput includes tokens used for reasoning and says little about when the model delivers an answer. The projector loaded for the public multimodal requests. Its warning about a minimum of 1,024 image tokens for grounding is relevant to evaluating image accuracy. I left the projection settings unchanged across the tests.

With `--effort off` the same 30 inputs generated **42,438 tokens in 415.10 seconds** including prompts. Mean decode was 112.49 tokens/s, pooled decode 112.66 and overall 102.24. The verifier accepted 83.05% of draft proposals. All 30 requests returned answer text and 14 stopped normally, including two coding, ten multimodal and two knowledge-work replies. The other 16 reached the limit. The earlier thinking run returned 8,201 characters of answer text, versus 158,254 here, counting partial replies in both cases. The prompt template and the recommended sampling parameters both change with effort. Character counts measure returned content and cannot establish answer quality.

On the first three inputs of each suite, the [reasoning budget test](evidence/server.csv) requested 512 thinking tokens within the same 2,048-token cap. The source messages match by digest. The rightmost column requires nonempty answer text and a normal stop.

| Sampled Qwen, nine inputs | Mean decode | Including prompt | Some answer text | Finished |
|---|---:|---:|---:|---:|
| Default | 113.62 | 103.48 | 4 | 4 |
| 512-token reasoning budget | 113.06 | 103.76 | 9 | 4 |
| Thinking off | 111.39 | 102.16 | 9 | 3 |

### When the first answer appears

I repeated those nine requests over a streaming connection and timed the first non-whitespace character of final answer text. These runs used model sampling, a Q4_0 head, one fixed probabilistic draft, the 30 ms wait and warm embedding. The wall clock includes prompt processing. The [individual measurements](evidence/requests.csv) use labels `stream-default`, `stream-512`, `stream-low` and `stream-off`.

| Reasoning | Mean decode | Including prompt | Median to visible text | Replies with text | Finished |
|---|---:|---:|---:|---:|---:|
| Default | 113.26 | 103.13 | 4.42 s | 4/9 | 4/9 |
| 512-token budget | 112.89 | 103.57 | 5.33 s | 9/9 | 4/9 |
| Low effort, 256-token budget | 111.04 | 100.39 | 2.69 s | 9/9 | 4/9 |
| Off | 111.43 | 102.22 | **0.74 s** | 9/9 | 3/9 |

The default median covers only the four replies with visible text. The other five used the whole 2,048-token allowance without a visible answer. With thinking off, first text arrived in 0.36–2.69 s. All nine replies started, but six were cut off. The template and sampling parameters also change when thinking is off. These results are useful for choosing a response-time trade-off. They do not grade the generated answers.

For the interactive Qwen command, I also used greedy sampling, the adaptive Q4_0 draft, the default Blood wait, low effort and a 256-token reasoning budget. This `stream-chat` run averaged **102.19 generated tokens/s** and **94.17 including prompts**. All nine requests showed answer text after 2.91–5.17 seconds, with a median of **3.42 seconds**. Three finished inside the cap. This run includes 13,352 generated tokens. The different number of tokens and different sampling and draft settings prevent a direct comparison of wait policies from this test.

Adding `--event-us 30000 --warm-ple` to the same greedy command (`stream-peak`) improved the rate on [all nine inputs](evidence/interactive.csv). The mean rose **6.4% to 108.73 tokens/s**, or **99.86 including prompts**. Median time to visible answer text fell from 3.42 s to 3.32 s. Each reply digest, length, stop reason and draft count matched. This saved 8.08 seconds across the requests and took 2.45 seconds to pre-read the embedding. Scheduled CPU consumption rose from 0.10 to 0.91 cores. I would use the default wait for occasional requests.

[The same nine low-effort requests with both Q5 changes](evidence/fast-stream.csv) (`joint-stream`) reached **110.62 tokens/s**, or **101.79 including prompts**. All nine ran faster than `stream-peak`. The three greedy runs matched on answer text, token counts, stop reasons and proposals.

| Low effort, streamed with 256 reasoning tokens | Mean decode | Including prompt | Time to first answer, median | Scheduled CPU cores |
|---|---:|---:|---:|---:|
| `chat qwen --draft q4` | 102.19 | 94.17 | 3.42 s | 0.100 |
| Also use a 30 ms event wait and pre-read | 108.73 | 99.86 | 3.32 s | 0.911 |
| `qwen-fast` | **110.62** | **101.79** | **3.23 s** | 0.910 |

Append `--effort low --reasoning-budget 256` to either launcher for these settings. Three requests finished and six hit the 2,048-token cap in each run.

I also tested combining prompt lookup with MTP. With the default fused draft injection the server reported KV position errors while returning successful HTTP responses. [server.py](server.py) now checks the server log before marking a measurement complete. Turning fused injection off removed those errors in three 256-token trials and gave 99.60 tokens/s in `hybrid-direct`. The launcher keeps lookup and MTP separate.

### Longer answers with the fast launcher

On all 30 inputs I tested `qwen-fast --effort low --reasoning-budget 256 --tokens 4096` with streaming, greedy decoding and the benchmark's vision projector. **All 30 replies contained visible answer text, 20 finished normally and ten reached the cap.** The median time from request to visible text was 3.11 seconds. These [measurements](evidence/server.csv) use label `joint-long`. The [requests](evidence/requests.csv) have the same source message hashes as `joint-chat`. Reasoning effort, streaming and the output allowance changed together.

| Workload | Mean generation, tokens/s | Including prompt | Median to first text | Finished |
|---|---:|---:|---:|---:|
| Coding | 108.10 | 106.91 | 2.95 s | 8/10 |
| Multimodal | 113.06 | 89.83 | 2.89 s | 10/10 |
| Knowledge work | 111.57 | 104.87 | 4.53 s | 2/10 |
| All | **110.91** | **104.54** | **3.11 s** | **20/30** |

Total generation was 71,798 tokens in 686.81 seconds of request time. Startup took 6.77 seconds and the pre-read took 2.46 more. The server used 0.94 scheduled CPU cores. Rates include reasoning. A normal stop does not grade an answer.

The nine inputs shared with `joint-stream` hold effort and sampling fixed. Raising only the cap from 2,048 to 4,096 took normal stops from three to six. The three previously complete replies retained their text hashes, lengths and draft counts. The three coding replies finished at 2,877, 3,967 and 3,972 tokens. All three knowledge-work replies still reached the cap. Across the full 30, seven normal stops occurred beyond 2,048 tokens. The longest input was 3,430 tokens, so the 8,192-token context accommodated every request without a context shift.

### Short tasks with checkable answers

[answers.py](answers.py) produced eight CSV lookups, eight Python output questions and eight cheapest-machine decisions with a RAM constraint. Each input had one answer and specified the required format. A normal stop and an exact string match after trimming whitespace counted as correct. The [264 individual checks](evidence/answers.csv) save input, expected and observed answer hashes. These use greedy sampling and independent requests in one server lifetime. Seconds are total wall time for all 24 requests including prompt processing and excluding startup. The longest Qwen table took up to 7,797 prompt tokens.

| Model and backend | Draft | Reasoning | Output cap | Lookup | Python | Filter | Exact | Seconds |
|---|---|---|---:|---:|---:|---:|---:|---:|
| Qwen system | None | Off | 64 | 5 | 0 | 6 | 11 | 94.67 |
| Qwen private | None | Off | 64 | 6 | 0 | 5 | 11 | 25.61 |
| Qwen system | Q4_0 | Off | 64 | 6 | 0 | 6 | 12 | 93.18 |
| Qwen private | Q4_0 | Off | 64 | 6 | 0 | 5 | 11 | 25.62 |
| Qwen private | Q8_0 | Off | 64 | 6 | 0 | 5 | 11 | 25.89 |
| Qwen private | Q4_0 | Off | 320 | 6 | 0 | 5 | 11 | 34.19 |
| Qwen system | Q4_0 | Low, 256 | 320 | 5 | 8 | 8 | 21 | 111.54 |
| Qwen private | Q4_0 | Low, 256 | 320 | 7 | 8 | 8 | **23** | **33.18** |
| Qwen fast | Q4_0 | Low, 256 | 320 | 7 | 8 | 8 | **23** | **31.87** |
| Muse installed | None | Low, 128 | 192 | 7 | 8 | 8 | 23 | 169.93 |
| Muse private | None | Low, 128 | 192 | 8 | 8 | 8 | **24** | 158.26 |

All 24 Qwen responses with `qwen-fast` matched the low-effort private build on answer hashes, lengths, stops and draft counts. The fast run saved 1.31 seconds of request time and used 2.85 seconds to pre-read the embedding before any requests. The same trade-off favors longer sessions.

**For Qwen I would keep low effort and a 256-token reasoning budget.** At the same 320-token cap, disabling reasoning took a similar amount of time and missed every Python question under the required format. Median time to visible text was 0.27 s with reasoning off and 0.91 s with it enabled. Qwen's one miss with low effort wrapped the right four digits in Markdown bold. The template also changes with the setting. Twelve more exact answers in this small test do not predict accuracy on general coding tasks.

### Which token scores changed

I also compared [4,080 fixed next-token predictions](evidence/distribution.csv) from the same text in each configuration. The [test](distribution.py) uses 16 chunks of 512 tokens from the coding and knowledge-work messages. It skips the first half of each chunk and excludes the draft and projector. The table uses the installed Aurora 27 package as the reference. The last two columns report agreement on the most likely token and mean KL divergence.

| Qwen graph | Perplexity | Agreement | Mean KL |
|---|---:|---:|---:|
| System repeat | 10.121232 | 100% | 0.000000 |
| Private C++ control with original settings | 10.121232 | 100% | 0.000000 |
| Same CPU experts, fixed C++ workspaces | 10.121232 | 100% | 0.000000 |
| Same CPU experts, Blood runtime | 10.121232 | 100% | 0.000000 |
| GPU experts, original fusion settings | 10.102263 | 93.529% | 0.019116 |
| GPU experts, limited hyper-connection fusions | 10.142415 | 93.701% | 0.021134 |
| CPU experts, same limited graph and fixed workspaces | 10.142415 | 93.701% | 0.021134 |
| GPU experts, complete private settings | 10.142415 | 93.701% | 0.021134 |

The `qwen-ownership` run kept the CPU experts for both workspace controls. The measured distribution stayed the same through the change to Blood ownership, waits and submission. Putting the experts on the GPU also changes where the graph is divided into pieces and which operations can be fused. The experiment cannot attribute the resulting differences to one shader.

The private graph's perplexity was **0.21% higher than the system repeat** on this sample. The largest individual KL divergence was 3.17. A small mean can hide larger changes at some positions. Adding deterministic sparse ordering or joining the shared gate had no measurable effect on these aggregate values at this width. The [Blood policy](policy/plan.blood) disables two hyper-connection fusions for batches above four tokens to keep the numerical path consistent across changes to expert placement.

For `qwen-matched` I used the private CPU-expert control as the reference, with identical graph switches and fixed workspaces. Its repeat and the GPU candidate both gave 10.142415 perplexity, **100% top-token agreement** and mean KL below the reported precision. The reference file is compressed. Even the repeat has maximum KL of 0.000059, so I used the scored repeat for the comparison. The full-precision replay checks below use a different test. This evidence supports moving the experts to the GPU within the tested configuration. Do not expect identical replies from the installed defaults.

### Holding the batch width constant

For each [full-vocabulary replay](evidence/parity.csv), the reference and candidate processed the same tokens at the same width. Every row below reproduced the initial prediction and every recorded score exactly. The count is per mode. For Muse I checked the Blood runtime alone and then the runtime with kernel selection enabled. On Aurora 27 the selector leaves the native dense kernels in place.

| Model and run | Reference | Cases per mode | Scores per mode |
|---|---|---:|---:|
| Qwen `final26q` | CPU experts, fixed scratch, stable ordering, W4 mask 42 | 8 | 206,602,240 |
| Qwen `final27q` | CPU experts, fixed scratch, stable ordering, guarded W4 mask 63 | 11 | 234,414,080 |
| Qwen `joint-exact`, both Q5 changes | Same reference as `final27q` | 11 | 234,414,080 |
| Muse `final26m`, each mode | Installed Mesa 26 package | 4 | 38,793,216 |
| Muse `final27m`, each mode | Private native control on Aurora 27 | 4 | 38,793,216 |
| Muse `final-widths`, both libraries | Installed Mesa 26, widths three, four and five | 3 | 29,094,912 |

A [separate test](evidence/chunks.csv) deliberately changed the width against a one-token reference over 64 positions. At widths two through four, Qwen changed the top prediction at **two positions** and the largest score difference was 3.031030. Muse retained every top prediction, with maximum differences of 0.434793 at widths two through four and 0.501985 at width five. At each width the private and reference paths agreed on the reported error statistics. Width one had zero error. These summaries explain why a change in draft depth needs its own accuracy check. They do not establish identical scores across widths.

## What the ownership experiment caught

The original mixed-model port could match the short prompt and still fail after a long prefill. Two independent effects showed up.

1. **Recorded commands outlived a scratch mapping.** During a 2,946-token prefill with 512-token microbatches, the cached layer states matched through the first five chunks. They differed starting in layer zero of the last 386-token chunk. The native split-K allocator grew from 2,129,920 to 3,162,112 bytes in that chunk. It released the old buffer before submitting earlier commands that contained its address. Even a correct timeline drain only waits for submitted work. Extra barriers, synchronous prefill and disabling replay each failed to fix this. Holding just the conversion mapping fixed still failed. Holding the split-K mapping fixed recovered the warm-run scores on the first try.
2. **Sparse attention consumed the right set in varying orders.** The native radix top-k kernel appended winning indices with an atomic counter. Floating-point reductions depend on order. [qsa-order.patch](qsa-order.patch) uses a subgroup prefix scan with the original tie rule. On Mesa 26 the native order changed in 4,300 of 5,280 row comparisons, even though membership was correct. The scan changed zero and selected the right set in all cases. The [order test](evidence/order.csv) covers eight column counts from 512 to 32,768, including ties. This is separate from the lifetime fix.

[Blood's allocation policy](runtime/ownership.blood) now reserves up to 24 MiB for f16 conversion and 16 MiB for split-K partials on first use. Both addresses stay fixed until GEMM teardown. This trades a bounded memory increase for stable recorded addresses. The [model-free test](workspace_test.cpp) records five different GEMMs before submitting and repeats with changed inputs. It checks 7,676,928 outputs and both guard regions, then checks that cleanup returns 40 MiB. Its allocation counters include the input, output and command buffers.

The [parity evidence](evidence/parity.csv) includes failures. Earlier `actual26` and `dense26` runs preceded the fix. In `reserve512` the installed backend and Blood backend use the same dense mask (`GGML_AGX_W5_FUSE=2`), and all scores agree. In `reserve2048` the reference is a private native control using stable top-k and the same fixed capacities, with the original CPU expert placement. This second comparison checks the mixed kernels and runtime within the repaired graph. It cannot establish equivalence to every observed output of the original nondeterministic graph. The 512 and 2,048 comparisons also use different accumulation orders.

### Recording GPU addresses before submission

[workspaces.py](workspaces.py) recompiles one translation unit in a temporary backend. On each successful GEMM workspace request it reconstructs the previous capacity rule. It keeps the actual addresses fixed. In [growth.csv](evidence/growth.csv), `pending=1` means the previous request used the same nonempty stream recording and the submission counter had not advanced. The reported capacity is what the old allocator would have used, in bytes.

| Input | Path | Growth inside a recording | Scores reproduced |
|---|---|---|---:|
| 2,537 tokens, microbatch 2,048 | Aurora 27, CPU experts, fixed C++ control | f16 conversion 1 → 8 → 16 MiB | 7,946,240 |
| 1,281 tokens, microbatch 2,048 | Aurora 27, GPU experts and Blood runtime | f16 conversion 671,744 → 5,259,264 → 10,502,144 bytes | 7,946,240 |
| 2,946 tokens, microbatch 512 | Mesa 26, GPU experts and Blood runtime | f16 conversion 256 KiB → 2 → 4 MiB, split-K 2,129,920 → 3,162,112 bytes | 7,946,240 |

For a four-token verification width the [llama.cpp comparator](../../src/llama.cpp/tools/agx-logit-parity/agx-logit-parity.cpp) first generates a one-token-at-a-time sequence. For Qwen it then resets the cache, processes the prompt again and records the wider scores. The comparison process starts with a single prefill. The reference is warm and the replay is cold. At width one the dump itself uses the initial prefill. These details matter when an allocator changes the addresses in the middle of the first recording.

The [standalone fix](trials/stock-workspaces.patch) changes only `agx-gemm.cpp` in the PR. It allocates each workspace lazily at the largest size the dispatcher already accepts. Both persist to cleanup. A separate [native build on each driver](evidence/native.csv) omitted the Blood libraries, the experimental shaders and the order patch. The Aurora 27 build also needed the compiler adapter. Each passed the 7,676,928-output GPU regression test, released 40 MiB of scratch and reproduced 7,946,240 scores plus the first prediction. These were the 2,946-token test on Mesa 26 and the 2,537-token test on Aurora 27. For the two long prompts this establishes that the C++ change alone suffices. It does not recover the throughput lost to CPU experts.

### Catching release before submission

I added a [temporary checker](README.md#check-outstanding-addresses-before-freeing-memory) that tests a retiring mapping against addresses in recorded arguments. On **both drivers**, the old conversion allocator attempted to release 262,144 bytes after four launches had been recorded. The address was in the conversion shader's push arguments at byte eight. Holding just that allocation fixed exposed a second attempted release after eight launches. The split-K address was at byte 16 of the GEMM arguments, with 2,129,920 bytes still in use. Submission was disabled in these two controls. The checker stopped each one before unbinding the mapping.

With both addresses held fixed, the native and Blood versions each submitted three recordings, checked 7,676,928 outputs and released 40 MiB. In the real [model replays](evidence/pending.csv), the checker saw 5,582 newly recorded launches for Qwen on Aurora 27 and 3,037 for Muse on Mesa 26. Both retained the first prediction and exactly reproduced 7,946,240 and 6,465,536 scores respectively. These counts exclude reuse of cached commands. The checker looks for values that could be addresses. It cannot prove all native pointer lifetimes. The ordinary inference and timing builds omit the checker.

### Testing the installed reference against itself

On Aurora 27, `system-exact` held W4 at 42 and W5 at 2. With these masks, the installed build reproduced its own recorded scores for prompts of 22, 24, 26 and 450 tokens. The private build matched those too. On three longer prompts the installed repeat changed. The [recorded differences](evidence/parity.csv) below compare each run to the **same installed dump** at the same verification width.

| Prompt | Width | Installed repeat, largest absolute logit change | Installed top-token changes | GPU experts with Blood, largest change | Top-token changes |
|---:|---:|---:|---:|---:|---:|
| 1,281 | 1 | 8.19 | 6/32 | 17.61 | 14/32 |
| 2,537 | 4 | 14.10 | 0/32 | 0 | 0/32 |
| 2,946 | 2 | 13.14 | 0/32 | 0 | 0/32 |

At 1,281 tokens the first token after prefill also differed in both replays. The comparator forces the original tokens, so I checked the first prediction separately. A dump that fails its own repeat is inconclusive as a correctness reference. At 2,537 tokens `edge-recheck` retained the CPU experts and switched the runtime alone. The original memory policy had a maximum error of 14.13. Blood reproduced all 7,946,240 scores. In `edge-reserved` the fixed C++ control and the GPU version both reproduced the fixed reference. Repeating both the 1,281-token and the 2,946-token cases against the fixed control (`fixed-more`) restored the correct initial prediction and exact scores on both sides. The test with the default masks is a separate comparison.

In `system-default-scores` I removed the graph guards, left both fusion masks at their defaults and enabled the mixed GPU expert kernels with paired Q5, Q4 overlap and grouped routes. This is a diagnostic configuration. **None of its six full score sequences was exact against the system dump.** On the four shorter prompts (16, 22, 24 and 450 tokens) the system reproduced its own scores. The unguarded GPU build changed five top predictions out of 224. The installed repeat itself failed on both longer cases, including a different prefill prediction on the 1,281-token case. The [production comparisons](evidence/parity.csv) use the graph guards, stable ordering and fixed workspaces on both sides. The exact score counts refer to those matched controls.

## Separating placement from runtime costs

The table shows medians of five samples from [llama-bench](evidence/bench.csv), with an empty starting context, f16 KV, batch 2,048, microbatch 512, W4 mask 42, W5 mask 2 and pinned workers. Each configuration measures one stream. The masks hold several layout-sensitive paths constant.

| Qwen UD | Mesa | Prompt 512, tokens/s | Decode 128, tokens/s |
|---|---:|---:|---:|
| Original system package | 26 | 280.53 | 42.19 |
| Private build, original execution paths | 26 | 308.14 | 42.96 |
| Blood queue and memory policy | 26 | 307.65 | 41.67 |
| Mixed GPU kernels and scratch recorder | 26 | 541.28 | 72.22 |
| Both | 26 | 541.45 | 71.71 |
| Updated system package | 27 | 270.03 | 40.54 |
| Private build, original execution paths | 27 | 304.85 | 42.16 |
| Both | 27 | 551.41 | 70.92 |

The later guarded mask 63 run (`hcpilot`) reached 553.32 prompt and 74.10 decode tokens/s on the same Aurora 27 benchmark. It changes the fusion policy as well as the kernels.

The private build uses its own C++ flags and includes disabled hooks. Its native control helps separate compilation and packaging differences from the effect of Blood. The runtime alone did not make inference faster. Keeping experts on the GPU gave the largest gain. On Mesa 26 after a 2,048-token prefix, the original package and the mixed implementation delivered 41.79 and 67.83 tokens/s. The server also reproduced the improvement on three repetitions of the same 512-token response with matching hashes in [repeat.csv](evidence/repeat.csv).

### Prompt processing and independent work

On the current Aurora 27 package, Qwen UD with a 2,048-token batch and microbatch, f16 KV and the same CPU placement went from **294 to 1,335 prompt tokens/s** and **44.19 to 82.39 unassisted decode tokens/s**. Those are separate `pp2048` and `tg128` tests, each starting from empty context. The total speedups of 4.54× and 1.86× include placement, compilation and fusion changes. The rows below separate the later changes within the mixed GPU implementation. Each cell is a [median](evidence/bench.csv) in tokens/s.

| Test | Change | Runs | Prompt 2,048 | Decode 128 |
|---|---|---:|---:|---:|
| `system-default` | System package, default fusions | 5 | 293.96 | 44.19 |
| `plain` | Guarded mask 63, direct experts | 3 | 576.19 | 75.20 |
| `overlapped` | Drop a false scratch dependency | 3 | 583.34 | 81.09 |
| `orderonly` | Also sort expert assignments | 3 | 586.40 | 80.76 |
| `overlaptile4` | Reuse weights for up to four assignments | 3 | 698.28 | 81.68 |
| `simd8` | Use 8 × 8 cooperative matrices | 5 | 1,246.37 | 80.90 |
| `compact` | Pack descriptors by expert | 5 | 1,271.88 | 80.84 |
| `sg` | Narrow direct reductions and scale matrix inputs | 5 | 1,290.96 | 81.62 |
| `dual` | Two adjacent Q4 rows during verification | 7 | **1,335.22** | **82.39** |

A separate seven-sample test (`dual-event`) used a 30 ms event budget with the same two-row build. It reached 1,301.74 prompt and 82.66 decode tokens/s. No speculative decoding is used by `llama-bench`.

The two-row kernel runs only on groups of 2–4 tokens. It does not run during single-token decode or the 2,048-token prompt. The difference between `sg` and `dual` here shows run-to-run variation. The isolated kernel trials below quantify the effect on verification.

With pre-existing context, the same `sg` build sustained 80.35 tokens/s after 2,048 tokens and 79.93 after 6,144. The installed package measured 43.65 and 43.83 respectively. These are medians of five `tg128` samples at each depth, excluding prefill and using the same worker placement.

At a 512-token microbatch, `compact512` reached 1,170.10 on a 512-token prompt and 80.61 on decode. Dropping the implicit sort-buffer dependency allows independent Q4_K gate/up reads in the same scheduling wave. The graph still tracks all three input ranges and the output. This applies only to direct dispatches that never access the sorting scratch. Keeping the dependency while using the four-assignment kernel (`tile4`) gave 694.37 prompt and 75.96 decode. This control helps separate the two effects.

The [routing kernel](policy/routes.blood) counts assignments for each of 256 experts plus an invalid-ID bucket. It groups them into runs of up to eight. The [matrix kernel](policy/matrix.blood) loads one weight tile for several tokens. It represents the integer inputs exactly in f16 and accumulates small partial dot products in f32. In `sg`, a scaled Q5_K code is at most 31 × 63 = 1,953, exact in binary16. A sum over 64 elements is bounded by 64 × 1,953 × 127, below 2²⁴. The minimum correction is bounded by 256 × 63 × 127. The Q6_K scale multiplies a 16-element dot, giving an absolute bound of 2²³. Each stage is exact before converting the partial results to i32. The last scaling and accumulation preserve the ARM order. This path activates for the profiled Q5_K and Q6_K expert shapes at 64 or more tokens on Mesa 27. A 512-token or 1,024-token chunk bounds the scratch requirement, depending on the projection.

The [stress test](evidence/group_probe.csv) compares 89,370,624 outputs to ARM on 1,057-, 529- and 1,025-token inputs, covering chunk boundaries, repeated and skipped routes, and an entire chunk with no valid route. The `compact-stress` and `sg-stress` runs each released 184 of 184 tracked allocations after 2,802 submissions. [GPU stage timings](evidence/stages.csv) give a separate view of the hot operations. Profiling serializes parts of the graph. The detailed rows are subsets of category totals.

### Computing the Q5 minimum correction once per group

The [optional matrix patch](trials/minbest.patch) factors the Q5_K minimum correction out of the inner product. It sums 16 signed activation codes at a time. The largest magnitude is 2,032, which is exactly representable in binary16. A separate cooperative matrix multiply applies the minima and accumulates into binary32. This cuts the number of matrix instructions used for the correction while preserving the final scaling order. The change targets long prompts.

On captured Qwen inputs with 512 tokens, the gate projection fell from 1,602 to 1,299 µs in `mmamin`. In [the full model](evidence/bench.csv), I alternated the private release and this one change in both orders. Each entry is the median of seven repetitions.

| Run order | Prompt 2,048 | Decode 128 |
|---|---:|---:|
| Original, `minbase1` | 1,298.42 | 81.82 |
| Changed, `minbest1` | 1,347.10 | 81.98 |
| Changed, `minbest2` | 1,339.97 | 81.71 |
| Original, `minbase2` | 1,298.91 | 81.88 |

The prompt improvement was **3.75%** in the first pair and **3.16%** in the second. The mean of the two prompt medians rose 3.46%. The decode medians moved in opposite directions, averaging within 0.01%. `minstress` checked the mixed kernels against ARM and released all 184 tracked allocations.

### Reusing activation sums at decode

The [optional packing patch](trials/sumport.patch) computes the sum of each 32-code activation group in the Q5_K producer. Each output row can reuse that sum for its minimum correction. The producer and its consumers are selected together for the entire recording, including tails. I tested short direct calls with 1–4 tokens on Aurora 27. Longer prefill continues to use the grouped kernel.

| Projection | Tokens | Previous µs | With sums µs |
|---|---:|---:|---:|
| Q5 gate | 1 | 17.95 | 15.35 |
| Q5 gate | 2 | 30.76 | 25.01 |
| Q5 down | 1 | 16.97 | 14.76 |
| Q5 down | 2 | 30.31 | 28.03 |
| Q6 down | 1 | 17.82 | 18.20 |
| Q6 down | 2 | 33.92 | 34.10 |

In `actsum` each entry is the best passing width by median time for the corresponding version, with activation packing included. This suggests enabling both Q5 projections and leaving Q6 alone (`GGML_AGX_PRE_SUMS=3`). The [model checks](evidence/parity.csv) matched 59,596,800 scores in `sumexact` with all three paths enabled and 39,731,200 in `minexact` with the prefill patch alone. Both used a reference with fixed scratch and matching graph settings.

With the Q4_0 draft and six coding prompts, turning on only the Q5 sums improved mean decode by **1.12%** in the first run order and **0.89%** in the second. Each change started from the same `sumport` binary. The mean of the two controls was 111.23 tokens/s and the mean with the new producer was 112.35. Throughput including prompts rose from 100.71 to 101.77 tokens/s. All four `sumgate` runs matched message hashes, generated lengths and proposal counts. Each request hit the 512-token cap during reasoning, with no visible final text. This test times the verification path. Both the [standalone prefill experiment](trials/minbest.patch) and the [decode experiment](trials/sumport.patch) are opt-in. The combined kernel passed the same eleven Qwen replays as the working build, with 234,414,080 exact scores and eleven initial predictions matched. It released 187 of 187 tracked buffers in the 2,802-submission stress test.

### How two-token verification got faster

1. The Q5_K and Q6_K kernels read GGUF weights directly. A GPU producer packs activations using the ARM Q8_K rounding and scaling rules. [experts.blood](policy/experts.blood) consumes them using integer dot products. [arithmetic.blood](policy/arithmetic.blood) reproduces division and the SwiGLU used on the old CPU path. The [probe](evidence/probe.csv) tests both valid and deliberately invalid routing IDs, repeated experts, nontrivial strides, all-zero blocks and chunk reuse. It compares against the ARM routines, including 262,144 SwiGLU outputs.
2. The existing Q4_K gate/up path sorts assignments even for a two-token verification. [q4.blood](policy/q4.blood) uses the existing planar weights and directly evaluates the eight selected slots for each token. Rounding the two scale products before the fused multiply-add was essential. On the real layer-zero gate the one-group variant cut the median from about 83 to 34 microseconds on Mesa 26 and 69 to 30 on Mesa 27. It leaves the native single-token path in place. On the first three coding requests, Mesa 26, the same 512-token cap and the same response hashes, decode rose from 79.22 to 90.51 tokens/s. The result is specific to verifying multiple tokens.
3. A graph split can leave a scalar gate standalone. In the long two-token case seven layers used a different floating-point reduction. [shared-gate.inc](shared-gate.inc) rejoins the extra workgroup only when its output is single-use, its memory ranges are disjoint, and the adjacent consumer already applies the sigmoid. Turning this on only for the mixed graph fixed the long prompt and introduced small differences elsewhere. The `join27` reference and test both normalize the reduction. The CPU still processes the mixed experts in the reference. Eleven cases matched exactly across 944 steps and 234,414,080 scores.
4. [pair.inc](pair.inc) identifies independent Q5_K gate/up operations that use the same activation and routing table. One Blood recording can prepare the shared input and issue both readers. The [runtime](runtime/record.blood) keeps their reads inside one linear ticket. It emits the second only after the first succeeds. [plan.blood](policy/plan.blood) also limits Qwen hyper-connection fusions by token count. Single-token gated projection and its standalone path gave different logits on the same tokens. The candidate keeps that projection separate for one token.

5. On Aurora 27 the revised direct kernels give four output rows to each 32-lane SIMD group. Eight lanes per row cooperate on four pairs of sub-blocks. XOR shuffles reduce only within the eight lanes. The [resident trials](evidence/live.csv) with corrected workgroup counts (`sizing`) cut the best median at two tokens from 38.46 to 31.90 µs for Q5_K gate and from 42.34 to 30.35 µs for Q5_K down. Q6_K down fell from 40.76 to 33.86 µs. Those are individual kernels. Moving from `compact` to `sg` improved unassisted full-model decode by about 1%.

6. Reading two adjacent planar Q4_K rows in one SIMD group shares activation loads. The shader unpacks the two halves of each word in parallel, restores the exact 4-bit values and keeps the original FP32 dot and reduction order. In a [shuffled comparison](evidence/live.csv) of seven edits, the two-row version cut the two-token gate median from 30.09 to 24.98 µs on Aurora 27. At four tokens the best widths gave 58.91 and 49.45 µs. The probe uses a 512-row matrix, so aligned pairs cannot straddle a 32-row tile.

A repeat with [the two-row and single-row sources](evidence/live.csv) in one worker (`final-compare`) reduced Q4 gate times from 30.02 to 24.75 µs at two tokens, 45.55 to 36.24 µs at three, and 58.90 to 49.12 µs at four. Each number is the fastest passing workgroup width by median over five trials, with the input fixed within each comparison.

Cached graph replay reuses a recorded command stream. The optional kernel counters count recorded dispatches, while submission and wait counters include replay. Neither the pair count nor the number of generated shaders is a count of generated tokens.

## What the Blood runtime buys

**Keep ownership, submission and synchronization together.** This is the part of the port that helped diagnose the long-prompt failure. Rewriting only the ioctl wrapper would have left the premature scratch release intact. The static [runtime](runtime/) owns the release rights for dynamic GPU buffers, controls the queue timeline, builds the compute packet and records producer, barrier and consumer ordering. Native code still owns the render device, its four initial mappings, mapping mechanisms, CDM encoding and the graph-level dependency scheduler. The [bridge](driver.inc) makes the remaining trust boundary explicit.

On each driver the [queue test](evidence/checks.csv) issued 807 submissions and freed all 13 tracked allocations. The workspace test freed 29 of 29 and the kernel probe freed 165 of 165. The latter checked 68 mixed-quantization cases against ARM and exercised a second, deliberately different Q5_K matrix. Across four token counts, 24 repetitions and forced scratch reuse it checked 1,966,080 paired outputs per driver. On Mesa 27 at two tokens, the median fell from 72.79 to 66.38 microseconds. See [paired dispatches](evidence/pair_probe.csv). An injected error suite separately covers malformed statuses, busy and stale handles, failed submissions, waits, VM errors, concurrent release and each failure point in the recorder.

[The CPU differential tester](ops.py) built a temporary copy of the pinned llama.cpp tester. It adds target shapes and exposes the pass column. It retains llama.cpp's random tensor generation, execution, CPU reference and tolerances. Both drivers passed [39 routed products and two Muse matrix products](evidence/ops.csv) apiece, including duplicate routes, skipped slots and token counts around the grouped dispatch threshold. The original comparison workers inherited one core during initialization. I restored the CPU mask on the two private test processes. The current harness disables decode pinning for these tests from startup. On Aurora 27 I also ran the upstream SwiGLU and top-k cases with hazard checking. All 6 supported SwiGLU cases and 476 supported top-k cases passed. The backend skipped 30 and 58 cases respectively.

The [matched wait test](waitstudy.py) kept one model resident, warmed the embedding and alternated which policy ran first. Each of six coding prompts generated 512 tokens per policy. Every response hash matched, both runs accepted 1,230 of 1,532 proposals, and neither recorded a major page fault. [Per-request data](evidence/wait.csv) include all twelve responses by hash.

| Wait policy | Mean decode, tokens/s | Process CPU seconds | Elapsed request seconds | Mean CPU cores |
|---|---:|---:|---:|---:|
| Blood | 99.63 | 1.19 | 35.56 | 0.033 |
| Native | 101.57 | 32.23 | 34.93 | 0.923 |

Blood uses a timeline wait with a timeout, then at most 1,024 polls within a 500 microsecond window and a blocking fallback. In this test it saved 96% of process CPU time at a 1.9% cost in mean decode rate. CPU accounting includes the native wait loop and time spent in WFE. This experiment does not measure power. The launcher defaults to Blood and offers `--native-wait` for throughput-sensitive use.

After enabling grouped prefill and Q4 overlap, I repeated the interleaved test with several budgets for a [Blood event wait](runtime/queue.blood). It uses the ARM timer event stream where available, checks the timeline on wake and has a bounded polling loop and blocking fallback. An event alone never allows the caller to reclaim a buffer. On all six prompts, all six policies matched response hashes. The [`eventpilot` rows](evidence/wait.csv) report no major faults.

| Wait policy | Mean decode, tokens/s | Scheduled cores |
|---|---:|---:|
| Default Blood | 102.19 | 0.031 |
| Blood blocking | 102.37 | 0.028 |
| Blood events, 2.5 ms | 102.04 | 0.168 |
| Blood events, 6 ms | 102.48 | 0.376 |
| Blood events, 30 ms | **103.68** | 0.903 |
| Native | **103.71** | 0.957 |

The [queue test](evidence/checks.csv) separately measured a small submission and wait loop. The median with a blocking wait was 81.0 µs, compared with 67.2 µs at a 2.5 ms event budget and 67.1 µs at 30 ms. A scheduler utilization hint of 832 for the temporary server (`clamp27`) changed the mean on six coding prompts from 100.23 to 100.42 tokens/s. The launcher leaves the scheduler hint unchanged.

The fastest two event-study results are effectively tied on this sample. `--event-us 30000` keeps all three responsibilities in Blood. The low-CPU default costs about 1.4% in this comparison. Process CPU time includes clock-gated waits and cannot tell us energy consumption.

[The type checker tests](linearity.py) use a scratch copy of the actual runtime package. The compiler accepts moving a queue into its finalizer. It rejects closing it twice, dropping a live allocation, discarding the same allocation twice and reusing a consumed activation ticket. Those guarantees apply within Blood. At the foreign function boundary a copied handle is a number. The runtime separately checks the handle generation, queue and device and serializes release with submission.

The [host fault test](test_runtime.cpp) also interleaves submissions, closes, stale-handle attempts, wait failures, unbind failures and retries over 32 reusable addresses. With a fixed seed it checked 32,768 operations, 8,686 adopted buffers and 6,220 successful timeline advances against a separate accounting model. This runs the linked Blood archive and substitutes a simulated driver for the hardware. It is separate from the real device counts above.

The later integration also routes host buffer access, staging-slot reuse, stream teardown and explicit event synchronization through a checked wait. The [host test](test_retire.cpp) injects failed waits and VM status failures with a fake device. A cached completed point must still pass the VM check. The test verifies that a future point is rejected before any ioctl. Where the native callback has no error return, the experimental process stops on a failed wait.

With one resident model at a time, [three context creation and destruction cycles](evidence/lifecycle.csv) per model completed without retaining any tracked bytes after model release. In `sync-reuse` the runtime handled 1,725 host synchronizations, 207 submissions and 305 buffer releases for Qwen. For Muse the corresponding counts were 697, 159 and 216. See [the counter totals](evidence/checks.csv) for each build. This test checks the GGML and AGX lifetimes in this harness. It does not measure page cache or every allocation inside Mesa.

### Isolating GPU ownership and submission

These [eight runs](evidence/server.csv) hold the GPU kernels, fixed GEMM addresses, projector, warmed embedding, Q8_0 head, worker placement and six coding requests constant. I ran the four configurations top to bottom and then in reverse. All 48 requests reproduced the corresponding returned-text hashes, lengths, stop reasons and proposal counts. Each cell below is the average of the two run summaries.

| Queue and wait | Labels | Mean decode | With prompts | CPU cores | Compute time / elapsed |
|---|---|---:|---:|---:|---:|
| Native queue, native wait | `owner-c1`, `owner-c2` | 107.81 | 97.94 | 0.951 | 95.4% |
| Blood queue, native wait | `owner-b1`, `owner-b2` | 108.16 | 98.27 | 0.949 | 95.4% |
| Blood queue, 30 ms events | `owner-e1`, `owner-e2` | 107.70 | 97.65 | 0.901 | 95.0% |
| Blood queue, default wait | `owner-l1`, `owner-l2` | 105.76 | 96.00 | 0.046 | 93.3% |

Switching only the device ownership and submission path moved mean decode about 0.3%. That difference is too small to claim a speedup. One native-control run overlapped a low-priority compile on the efficiency cores. One low-CPU run also saw other CPU work. The default Blood wait used about one twentieth of the scheduled CPU time of the native wait. The kernel-only mode still uses the Blood recorder for the new operations. It hands device mapping lifetimes and timeline submission to the original C++ implementation.

## Dense Muse inference

Muse Glimmer 1.5 30B touches its large dense matrices on each decode step. The [packed activation producer](policy/dense.blood) prepares the half-precision pairs and partial sums once per matrix. A 64 KiB scratch allocation is reused. The [selector](policy/plan.blood) enables it for the 6,656 × 19,968 and reverse matrix shapes on Mesa 26. Generic prefill stays on the existing kernels.

| Mesa 26, five runs | Prompt 256, tokens/s | Decode 64, tokens/s |
|---|---:|---:|
| Installed | 265.23 | 23.11 |
| Private native control | 264.08 | 23.09 |
| Blood runtime only | 265.47 | 23.38 |
| Blood runtime and kernels | 263.77 | **25.35** |

These are medians with q8_0 KV and 512-token batches and microbatches. The decode gain was 9.7% over the installed package. In the separate fixed-token comparison, the two private configurations each reproduced 38,793,216 scores across four cases on each driver. A kernel that won in isolation on Aurora 27 regressed at model scale in an earlier sweep. That path remains disabled there. The later `newdense27` run gave 24.42 tokens/s on the updated system package, 24.37 with the Blood runtime and 24.40 with both libraries enabled. The selector still delegated those dense kernels to the original implementation. Prompt processing was 267 tokens/s in all three runs.

With f16 KV, a 2,048-token batch, 512-token microbatch and `tg96`, the same selection (`m-compact`) reached **26.29 tokens/s**. Extending activation packing to the 4,096- and 202,048-row projections (`m-mplus`) preserved full-vocabulary parity but reached only 25.51. The default keeps packing limited to the large feed-forward layers. On a separate [timed GPU trace](evidence/stages.csv) these three operations accounted for about 24 ms per decode step.

With a 2,048-token prompt, 512- and 2,048-token microbatches gave 269.48 and 273.52 prompt tokens/s. The corresponding decode medians were 26.25 and 26.23. A 30 ms event budget gave 26.28 on an empty context. These small changes give little reason to spend an extra CPU core on Muse.

A second f16 control (`m-base`) measured 24.51 installed, 24.44 with the runtime alone and 26.21 with the packed kernels. Sharing one producer between adjacent Muse gate and up matrices (`m-duet`) matched all four fixed-token cases but slowed generation to 24.70. The private build uses independent producers.

After a 2,048-token prefix Muse sustained **23.44 tokens/s** with f16 KV, a 512-token microbatch and no draft. This is the median of three 96-token runs.

The 417 Q4_K matrices in the [inventory](evidence/shapes.csv) total 14,911,064,064 bytes, excluding the input token embedding. Reading that payload once per token at 25.35 tokens/s corresponds to about 378 GB/s. Dividing [Apple's advertised 546 GB/s](https://support.apple.com/en-us/121554) by those bytes gives 36.6 tokens/s in an ideal streaming model. This is a scale estimate. It ignores caches, other traffic, attention and compute. The [read test](bandwidth_test.cpp) uses the same buffer allocator and compute queue, and compares subgroup checksums with CPU results. Reading 768 MiB gave [494–496 GB/s](evidence/bandwidth.csv) across the two drivers and the streaming and pinned cache hints. At 26.29 tokens/s the dense matrices alone imply 392 GB/s, roughly 79% of that payload rate. At 100 tokens/s that same one-read model would require 1.49 TB/s. For Muse, verification of several accepted tokens per read is a more promising route to large gains than reducing submission overhead. Neither measurement counts physical DRAM traffic. Qwen's sparse experts and multi-token verification have very different traffic per generated token.

### Prompt lookup on Muse

The first three coding and three knowledge-work requests used 9,807 prompt tokens and a cap of 256 generated tokens each. With the default `xhigh` template, [the private backend](evidence/muse-stock.csv) improved the mean from 22.61 to 23.92 tokens/s. Adding [four-token prompt lookup](evidence/muse-lookup.csv) on the same private build raised the mean to **58.85 tokens/s**. The server accepted 1,094 of 1,174 suggested tokens. All six responses matched the private run without lookup. Prompt processing took about 39.6 seconds in both runs. Including it, throughput rose from 14.76 to 23.21 tokens/s.

**Five of the six requests hit the token limit.** Prompt lookup is an existing llama.cpp feature that proposes continuations of repeated text. A match allows the target to check several tokens in one pass over its dense weights. The gain on the first 256 tokens of these prompts does not predict the speed of a complete answer or of less repetitive text. The baseline also had some concurrent CPU work during the longer inputs.

With a 1,024-token cap and low effort, [the same six inputs](evidence/muse-low.csv) gave **23.88 tokens/s without lookup and 24.79 with it**. Acceptance fell to 38.31%. All requests returned some answer text, but only one finished without reaching the cap, in the no-lookup run. Only one pair matched exactly. Total request time rose from 274 to 287 seconds because the second run generated 586 more tokens. I also tried [seven proposals](evidence/muse-low-seven.csv) at low effort. They gave **25.00 tokens/s** and 21.22 including prompts, with 26.37% acceptance. Five responses hit the cap and none matched the no-lookup run. Keep lookup optional for this workload.

With default effort and a 1,024-token cap, each run generated 5,368 tokens across six prompts. Only one answer finished and only two contained any final-answer text. [Four proposals](evidence/muse-default.csv) and [seven proposals](evidence/muse-seven.csv) both helped on every input. Changing the verification width can change scores and generated text.

| Maximum proposals | Accepted | Mean decode | Pooled decode | Including prompt | Total request time | Responses matching baseline |
|---|---:|---:|---:|---:|---:|---:|
| 0 | — | 23.78 | 23.54 | 20.05 | 267.67 s | 6 |
| 4 | 89.87% | 50.06 | 44.36 | 33.41 | 160.65 s | 3 |
| 7 | 84.20% | 67.52 | 53.80 | 38.49 | 139.46 s | 4 |

At the shorter 256-token cap, seven, fifteen and thirty-one proposals averaged 82.42, 37.48 and 43.22 tokens/s. The longer verifier batches did more work per proposal even at high acceptance. The no-lookup test at 1,024 tokens included some concurrent CPU compilation. The total times and pooled rates give more weight to slow answers than the arithmetic means.

### Low effort with Muse sampling

I used the [model sampling preset](README.md#run-on-this-host), low reasoning effort and the same six inputs with a 1,024-token cap. The [paired measurements](evidence/muse-model.csv) show a higher decode rate on five of six prompts with lookup enabled. Only one of the 18 replies in the table finished before the cap. The others count as partial replies even if they contain answer text.

| Muse, six prompts | Mean decode | Including prompts | Generated tokens | Some answer text | Finished |
|---|---:|---:|---:|---:|---:|
| No lookup | 23.78 | 20.59 | 6,144 | 6 | 0 |
| Lookup up to seven | 24.88 | 21.05 | 5,458 | 6 | 1 |
| No lookup, request 256 thinking tokens | 23.79 | 20.60 | 6,144 | 5 | 0 |

The end-to-end rates are only 2.2% apart for the first two runs. One lookup reply stopped early. That is part of why total elapsed time fell from 298 to 259 seconds. For interactive work, start with low effort and leave lookup off unless you see repeats. The separate 256-token budget did not reliably leave room for the answer in this test.

## Reusing the conversation

The launcher keeps one server slot for the life of the chat. The [turn test](reuse.py) submitted a list of 64 short tasks and asked about two specific tasks. Each follow-up was then repeated with prefix reuse disabled. No earlier model response was included in the new input except its final answer text. On [the second Qwen run](evidence/turns.csv) 1,668 and 1,695 tokens were reusable. Processing the remaining 31 tokens took 248 and 181 ms, versus 1,575 and 1,652 ms for the full histories. The first trial included a 1,098 ms first follow-up. These are prompt times. New shapes can still have startup costs.

At a 32,768-token context limit and f16 KV, two new questions after about 29,500 history tokens took **0.22 and 0.19 seconds** including their short replies. Reprocessing the same histories took **23.47 and 23.52 seconds**. All five answers in `history-f16` were correct. The GPU client reported about 29.35 GiB resident. The test repeats the same prefix within a single server lifetime. With q8_0 KV in `history-q8_0`, all five answers were again correct. Reused follow-ups took 0.24 and 0.21 seconds. Full replay took 23.75 and 23.82 seconds. Client residency was 29.02 GiB, about 335 MiB less than with f16 KV. This short recall test provides no general accuracy comparison between KV formats.

With Qwen's `--effort off`, the input template also needs `--reasoning off`. The launcher supplies both. Each cached follow-up processed 25 new prompt tokens in 217 and 172 ms, versus 1,596 and 1,659 ms for full histories. These simple replies had two generated tokens each and completed in 246 and 198 ms.

On Muse, the same method reduced prompt time from about 6.65 s to 0.81 s. The default template specifies `xhigh` effort. The two cached follow-ups generated 1,484 and 671 tokens, including reasoning. One repeat generated a different number of tokens before giving the same final answer. Selecting `--effort low` cut those to 41 and 43, with the correct final numbers in **2.50 and 2.57 seconds**. This is a small latency example on simple questions. It does not establish quality on harder tasks.

I repeated the test with the [current private build](evidence/turns.csv). The times include the answer. Each row has five correct replies including the initial question. The answers here are short, with reasoning disabled on Qwen and low effort on Muse.

| Draft | First follow-up, reused / full | Second follow-up, reused / full |
|---|---:|---:|
| Qwen Q8_0 | 0.23 / 1.56 s | 0.18 / 1.62 s |
| Qwen Q4_0 | 0.27 / 1.59 s | 0.19 / 1.60 s |
| Muse without a draft | 2.50 / 8.32 s | 2.58 / 8.43 s |
| Muse prompt lookup | 2.16 / 8.02 s | 2.24 / 8.10 s |

## How quickly can we iterate?

With a matrix kept resident, the [interactive editor](loop.py) had medians of **141 ms to build Blood** and **203 ms through the GPU check**, excluding initial setup. These are nine edits after warm-up from `resident-next` in [live.csv](evidence/live.csv). A stable snapshot directory preserved the compiler cache. The loop saved each passing source package and continued after a deliberate syntax error. [select_policy.py](select_policy.py) rebuilt a saved edit in an independent release and checked the shader digest, workgroup size and row count.

The [queue editor](runtime_loop.py) checks a new runtime in a separate process while reusing the cached native objects. [Eleven trials](evidence/runtime_edits.csv) included one deliberate compile failure and five successful edits after it. The first trial took 637 ms. The median of nine further successful edits was **229 ms** from a source snapshot through compilation, linking, host fault injection and archival. These trials used the development compiler and did not wait for the GPU.

I also checked an optimized queue edit on Mesa 26 with `runtime_loop.py --release --workspace`. Compilation, host tests and GPU checks took **2.85 seconds** outside the queue for other benchmarks. Those jobs added 727 seconds waiting for device access. The submission test made 807 submissions, with 500 timed samples at 67.62 µs median and 70.74 µs p95. It released all 13 tracked allocations. The three-submission workspace check released 29 of 29. This is a single release validation, separate from the warm development timings.

The [copy and edit test](evidence/copies.csv) copied 9,505,226 bytes in 52 ms. In that copy, the median command times on nine warm development edits were 184 ms for a policy change and 252 ms for a runtime change including the relink and host tests. It ran the queue check outside those timers. These measurements include the Python command and artifact validation. The following lower-level timings use a separate harness.

[Nine distinct edits](evidence/iteration.csv) after a warm-up gave the following median wall times. The GPU check performs 807 real submissions on the queue. Each row starts from the source edit and includes the indicated steps. The GPU timings exclude waiting to acquire the benchmark lock. The CSV records that time separately in `release_lock` and `dev_lock`.

| Edit and check | Median ms |
|---|---:|
| Blood policy, release shared library | 267 |
| Blood runtime, release archive | 227 |
| Blood runtime, release relink | 265 |
| Blood runtime, release relink and host fault tests | 330 |
| Blood runtime, release relink, host and GPU checks | 413 |
| Blood runtime, development relink | 121 |
| Blood runtime, development relink and host fault tests | 318 |
| Blood runtime, development relink, host and GPU checks | 399 |
| Existing C++ command-stream file, compile and relink | 883 |
| Isolated C++ wait function, compile and relink | 58 |

The development build cuts feedback time compared with editing the existing command-stream translation unit. The isolated C++ control demonstrates the value of a small compilation unit in either language. Blood adds linear ownership and testable policy boundaries. Its CPU targets still need a GLSL and Mesa path for AGX. A full rewrite of ggml, the shader compiler or the NixOS driver would discard working code without an established speed advantage.

### Replaying a real layer

The [capture tool](capture.py) saved activations and expert choices from both GGUF models. The [resident worker](live.cpp) restores the original 256-index stride for Qwen. The gate with two tokens selected 13 distinct experts out of 16 assignments. With 512 tokens the three captured gate and down calls touched 147–158 distinct experts. This matters for reuse of the same weights.

In [live.csv](evidence/live.csv), `inputs` covers three repetitions each at one, two and four 32-thread SIMD groups per workgroup. All 90 Qwen results matched. In each of the four Muse projections exactly one width preserved the result across all three trials. I rejected the other 24 timings because the reduction changed at least one output. These are strict output checks for selecting a drop-in kernel. A floating-point difference by itself does not establish a loss of answer quality.

| Captured matrix | Tokens | SIMD groups | Median µs | Reference µs |
|---|---:|---:|---:|---:|
| Qwen Q4 gate | 2 | 1 | 24.70 | 68.83 |
| Qwen Q4 gate | 4 | 1 | 48.85 | 122.08 |
| Qwen Q5 gate | 512 | 2 | 1,601.33 | 5,689.46 |
| Qwen Q5 down | 512 | 4 | 1,592.71 | 6,014.92 |
| Qwen Q6 down | 512 | 4 | 1,547.54 | 6,367.62 |
| Muse packed up | 1 | 1 | 154.75 | 209.04 |
| Muse down | 1 | 4 | 156.42 | 171.04 |

These figures time a resident matrix. For Q4 and Muse the reference is the native AGX path. For Q5 and Q6 it is the private direct kernel, since the installed graph ran those expert matrices on the CPU. In a separate series with actual Blood rebuilds (`final-edits`), I timed eight trials for each of the Q4 and Q5 gates at two tokens, Q5 down at one and Q6 down at two. Discarding the first trial per matrix leaves 28 measurements. The median was **162 ms for the Blood build and 223 ms through the GPU check**. The comparison against an isolated C++ function above shows why the size of the compilation unit matters.

### Checking a changed activation packer

The earlier resident loop could reuse the original packing shader while the candidate changed its consumer. The current worker accepts a candidate producer as well and includes it in the shader digest. It keeps the control producer separate. In `pack-check`, a deliberately broken producer wrote zero scales. On saved Qwen activations, all three Q5 runs had 8,192 differing outputs each and all three Q6 runs had 8,388,608 each. The six unchanged runs had zero differences. [The raw rows](evidence/live.csv) retain all six failures.

[compare_builds.py](compare_builds.py) brings a chosen change back to inference. It checks saved scores first. For timing it reverses the run order in the second pair, with startup excluded. This catches changes that win a kernel test but hurt the model when surrounding operations compete for bandwidth or cache.

## Mesa and the operating system

The OS switched from the original PR build to a separate Aurora 27 build during this experiment. Its [Nix patch](../../system/patches/llama-agx-mesa-aurora-27.patch) and the [experimental compiler patch](aurora27.patch) are independent. Each modifies the same compiler translation unit. The experiment links a private backend against the pinned ggml base library. It does not switch NixOS, edit services, or modify the reference llama.cpp checkout.

The original compiler failed on a fresh Aurora 27 shader. Accepting the new binary tail alone was insufficient. The push-data offset in the serialized shader changed from 824 to 872 bytes on this stack. A wrong offset allowed a shader to compile and write incorrect data. The private adapter validates offsets and uses a separate cache for each ICD. It sets `HK_TIER0_REOPT=0` on Aurora 27. The [standalone test](abi_test.cpp) bypasses Blood. For each working combination it exercises 8-, 16- and 56-byte arguments with caching disabled, while populating the cache and again with cache hits. All 576 submissions per combination checked 1,024 output words and guard regions. [ABI results](evidence/abi.csv) include the original incompatibility. Revalidate after any driver or compiler change.

## Measurement conditions

One Apple M4 Max, G16C B1, 40 AGX3 cores, 64 GB unified memory, Linux 7.4.0-aurora27, drm_asahi HAL 200. The GPU reported 1,578 MHz maximum and a 52.93 GiB client limit at startup. The `installed` mode uses the pinned Mesa 26.3 stack. The `system` mode uses the current NixOS package with Aurora 27. Private builds use the compatibility patch on Aurora 27. All runs share this desktop. Times and request throughput can vary with other activity and page residence.

The [local server harness](server.py) loads [SpecBench 0.1.3](https://pypi.org/project/specbench-cli/0.1.3/) inputs for coding, multimodal and knowledge work. It uses one local Unix socket, one slot, flash attention, an 8,192-token context, f16 KV, a 2,048-token batch, no prompt caching and seed 42. Decoding is greedy except for runs marked `sampling=model`. The PR comparison uses a 2,048-token microbatch, a 2,048-token generation cap and the Q8_0 projector. A short warm-up is excluded. It measures throughput and draft acceptance. Answer quality is ungraded. A differing response hash indicates different output and cannot establish the cause. The fixed-token logit checks use a separate harness.
