# Blood experiments for ggml-agx on M4 Max

This is an opt-in backend for the [Qwen4 PR #3 fork](https://github.com/astaff/llama.cpp/pull/3) at `e46a94b117b6acefc86c16ed827e72a3c1e266c3`. It runs real ggml graphs on the 40-core M4 Max. [Results and decisions](RESULTS.md) cover the old 100+ tokens/s result, the mixed-quantization slowdown and the limits of the prototype.

The useful porting boundary is the queue, buffer ownership, kernel selection and shader generation. Keep the ggml ABI, graph planner and AGX compiler in place while iterating. The two Blood packages have separate build products and lifetimes.

- [runtime](runtime/) is a static library. It owns the state of an open queue and its dynamic mappings, emits HAL200 compute submissions, controls waits and sequences the scratch buffer used by the new kernels.
- [policy](policy/) is a reloadable library. It picks supported shapes and generates specialized GLSL. glslang and Mesa produce native AGX instructions. Blood targets the CPU here. See the [compiler targets](https://github.com/anomalyco/blood/blob/v0.0.26/docs/targets.md) and [FFI guide](https://github.com/anomalyco/blood/blob/v0.0.26/docs/guide/ffi.md).
- [backend.patch](backend.patch) connects those two libraries to a private copy of ggml-agx. The original checkout, system libraries and services stay in place. [qsa-order.patch](qsa-order.patch) stabilizes sparse attention when enabled. [aurora27.patch](aurora27.patch) adapts the compiler to the system driver.

## Run on this host

The private build is ready on this machine. Open the [offline comparison](evidence/compare.html) to switch between generation speed, full request time and CPU use by workload. From the OS repository, pick a command for a local answer or interactive chat. To review the measurements without starting inference, run `python3 -B experiments/agx-blood/evidence/verify.py`.

```sh
./experiments/agx-blood/chat qwen --draft q4 --effort low --reasoning-budget 256
./experiments/agx-blood/chat qwen --draft q4 --effort low --reasoning-budget 256 --event-us 30000 --warm-ple
./experiments/agx-blood/chat muse --effort low
./experiments/agx-blood/qwen-fast --effort low --reasoning-budget 256
```

<details>
<summary>Baseline, archived models, sampling and context examples</summary>

```sh
./experiments/agx-blood/chat qwen "Explain GPU timeline semaphores in two sentences."
./experiments/agx-blood/chat qwen --event-us 30000 --warm-ple
./experiments/agx-blood/chat qwen --draft q4
./experiments/agx-blood/chat qwen --event-us 30000 --warm-ple --draft q4
./experiments/agx-blood/chat qwen --baseline
./experiments/agx-blood/chat q8 --baseline
./experiments/agx-blood/chat q4
./experiments/agx-blood/chat muse --draft ngram --effort low
./experiments/agx-blood/chat qwen --sampling model
./experiments/agx-blood/chat qwen --sampling model --draft q4 --fixed-draft \
    --draft-sampling probabilistic --event-us 30000 --warm-ple
./experiments/agx-blood/chat qwen --effort off --sampling model --draft q4 --fixed-draft \
    --draft-sampling probabilistic --event-us 30000 --warm-ple
./experiments/agx-blood/chat qwen --reasoning-budget 512 --sampling model
./experiments/agx-blood/chat qwen --ctx 32768 --kv f16 --effort off
./experiments/agx-blood/chat muse --draft ngram --lookup 7
```

</details>

[qwen-fast](qwen-fast) runs the optional build with both Q5 changes. It selects a Q4_0 draft, a 30 ms event wait and an embedding pre-read. Use `--dry-run` to check the build and server flags. It accepts the same prompt and generation options as `chat qwen`. To use the default high-effort template for a throughput comparison, omit both reasoning options. Use the [build instructions](#check-a-change-on-the-full-model) to recreate the optional binary after cleaning the build directory.

The first two commands traded CPU time for throughput on [nine streamed requests](RESULTS.md#when-the-first-answer-appears). The default wait averaged 102.19 generated tokens/s on 0.10 scheduled CPU cores. The second command averaged 108.73 on 0.91 cores, with matching response hashes. All nine returned answer text, and three finished before the 2,048-token cap.

For the faster launcher, the same nine requests averaged 110.62 generated tokens/s and 101.79 including prompts. It matched all nine answer hashes. For the [30-request throughput test](RESULTS.md#combining-the-two-q5-changes) with high reasoning effort it averaged 116.06 during generation. That rate includes reasoning and several requests ended before any visible answer.

For longer requests, add `--tokens 4096` to the low-effort `qwen-fast` command. [Across all 30 prompts](RESULTS.md#longer-answers-with-the-fast-launcher) it reached 110.91 tokens/s during generation, 104.54 including prompts, with a median of 3.11 seconds to first text. All 30 returned some answer text and 20 finished normally. On the nine prompts shared with the shorter test, six finished with the larger cap.

For a short correctness check, I used a 320-token output cap on Qwen and 192 on Muse. Qwen with the first command's settings got [23 of 24 exact answers](RESULTS.md#short-tasks-with-checkable-answers) in 33 seconds. With reasoning off at the same cap it got 11 in 34 seconds. Muse with low effort and a 128-token reasoning budget got 24 in 158 seconds. The longer speed tests leave answer quality ungraded.

### Where to make a change

| Change | Starting point | Check first |
|---|---|---|
| Buffer lifetimes and reuse | [ownership.blood](runtime/ownership.blood) | [Host fault tests](#edit-memory-waits-and-submissions), then [outstanding addresses](#check-outstanding-addresses-before-freeing-memory) |
| Submission packets and waits | [queue.blood](runtime/queue.blood) | [Runtime editor](#edit-memory-waits-and-submissions) with `--gpu` |
| Packing and barrier placement | [record.blood](runtime/record.blood) and [pack.blood](policy/pack.blood) | [Compare the producer and its consumer](RESULTS.md#checking-a-changed-activation-packer) |
| Qwen expert kernels | [q4.blood](policy/q4.blood), [experts.blood](policy/experts.blood) and [matrix.blood](policy/matrix.blood) | [Replay a captured layer](#replay-inputs-from-the-two-models) |
| Muse feed-forward kernels | [dense.blood](policy/dense.blood) | [Resident editor](#iterate-without-loading-a-full-model) with `--matrix muse-pack` |
| Which kernels or fusions run | [plan.blood](policy/plan.blood) | [Score comparisons](#compare-numerical-results), then [whole-model timings](#check-a-change-on-the-full-model) |

The [resident editor](#iterate-without-loading-a-full-model) keeps a matrix on the GPU across changes. A warm Qwen edit through the GPU check took [223 ms at the median](RESULTS.md#replaying-a-real-layer). The [runtime editor](#edit-memory-waits-and-submissions) starts a fresh queue for each edit. A separate [timing harness](RESULTS.md#how-quickly-can-we-iterate) measured 399 ms through relinking, simulated failures and 807 real GPU submissions on a development build.

### Chat settings

The [launcher](chat) runs the UD Qwen model with Aurora 27 when the driver is present. `chat qwen --baseline` keeps the batch size, workers and draft fixed while switching to the installed package. The Q8 baseline command uses the original PR build on Mesa 26. The launcher sources the environment in its own process. Model files stay in place. Exit with `/quit` or reset history with `/clear`. Follow-up turns reuse the matching prefix in the one active slot. The first turn after a reset ignores the old prefix. Use `--no-cache-prompt` to reprocess each turn. Single requests and the performance suite disable this reuse.

Qwen uses a one-token Q8_0 draft when available. In the full [30-prompt comparison](RESULTS.md#choosing-a-draft-for-qwen-ud), the smaller Q4_0 draft averaged 1.75% faster with the same UD target. The returned text differed on 26 requests. With the default Blood wait and no pre-read, `chat qwen --draft q4` reached **111.55 tokens/s** and matched all 30 responses of the faster Q4_0 event run. These tests measure speed and leave answer quality ungraded.

Each answer reports the server's generation rate, then the same generated token count divided by the whole request time including prompt processing. Both counts include reasoning tokens. Streaming also reports how long it took to see the first non-whitespace answer text. These measurements exclude startup and any explicit pre-read. Single-token answers are too short for useful decode rates.

Blood waits are the default. On [30 Qwen requests](RESULTS.md#qwen-ud-on-the-actual-workload), that gave **109.79 tokens/s** during generation and **100.73 including prompt processing** on about 3% of one scheduled CPU core. Use `--event-us 30000` to let Blood poll through ARM events for up to 30 milliseconds per wait before falling back to the blocking timeline wait. This favors throughput and consumes most of one scheduled CPU core. `--event-us 0` blocks immediately. `--native-wait` uses the PR wait loop with Blood ownership and submission. These wait options are mutually exclusive. For Qwen, `--warm-ple` reads the 10.73 GiB per-layer embedding sequentially before the first turn. This takes time and uses reclaimable page cache. It does not pin the pages.

The installed Muse template defaults to `xhigh` effort, and the Qwen templates default to `high`. To reduce time before the first answer, try `--effort low` on either model, or `--effort off` on Qwen. Muse also supports `medium`. Effort changes the prompt, which can affect quality and generation length. The primary Qwen throughput comparisons keep the template defaults. With reasoning enabled, `--reasoning-budget 512` asks the server to limit reasoning to 512 tokens within the total generation cap. This is a request to the model server. The remaining token budget may still be insufficient for a complete answer.

For repetitive text, `--draft ngram` uses llama.cpp's prompt lookup with a four-token match and up to four proposals by default. `--lookup 7` tries up to seven proposals. It needs no extra weights. It replaces MTP on Qwen. Use `--draft off` to disable drafting. The [Muse experiments](RESULTS.md#prompt-lookup-on-muse) show how much the gains depend on the prompt and reasoning effort.

For Qwen, `--fixed-draft` disables the adaptive skipping of one-token MTP proposals. With `--sampling model`, `--draft-sampling probabilistic` also samples those proposals. These options can change how many guesses the target accepts and how a seeded response unfolds. See [sampling measurements](RESULTS.md#sampling-and-the-old-100-token-comparison).

`--ctx` is the context size shared among history, new input and output. It defaults to 8,192 tokens. `--tokens` is the maximum generation length, including reasoning. It defaults to 2,048. `--kv q8_0` trades precision for a smaller key and value cache. The launcher defaults to `f16`. Larger contexts require more GPU memory.

Both clients use greedy decoding and seed 42 by default. For ordinary chat, `--sampling model` requests the [Muse](https://huggingface.co/unsloth/Muse-Glimmer-1.5-30B-GGUF) or [Qwen](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF) model card sampling settings, with the same seed. Sampling can change the text, how many proposals the verifier accepts, and the resulting speed. `--dry-run` also prints the request parameters.

| Sampling mode | Temperature | Top p | Top k | Presence penalty |
|---|---:|---:|---:|---:|
| Muse | 1.0 | 0.95 | 64 | Server default |
| Qwen, thinking | 1.0 | 0.95 | 20 | 0 |
| Qwen, `--effort off` | 0.7 | 0.80 | 20 | 1.5 |

The model presets disable the server's min-p filter. Both Qwen presets use a repetition penalty of 1.0.

## Build and test

Start a shell at the OS repository root. The scripts expect the pinned llama.cpp checkout in `src/llama.cpp`, a working AGX render node, the existing GCC toolchain and the paths in [env.sh](env.sh). The measurements use Blood 0.0.26, Clang 21.1.8, GCC 16.2 and glslang 16.6. Use a subshell if you want the environment to go away automatically.

```sh
source experiments/agx-blood/env.sh
cd "$PROJECT"
python3 -B build.py --verify
python3 -B -m unittest -v test_tools
python3 -B shapes.py --payload qwen muse
python3 -B run.py bandwidth runtime --trace --label bandwidth
python3 -B run.py queue runtime --trace --label queue
python3 -B run.py workspace runtime --trace --label workspace
python3 -B run.py order runtime --trace --label order
python3 -B run.py probe runtime --trace --label kernels
```

`build.py --verify` checks and lints each Blood package, runs its tests, generates headers and builds the private libraries and test executables. It also runs the host fault-injection tests. [test_retire.cpp](test_retire.cpp) links the real DRM teardown with a simulated ioctl. It forces timestamp and VM unbind failures and checks that the allocation, GPU address and release right survive until a successful retry. The build also sends the generated shaders through glslang without opening a GPU device. This catches errors in emitted GLSL that a Blood type check cannot detect. The Python tests cover streaming, draft settings, staging and the benchmark comparisons. Build outputs, compiler caches, test inputs and detailed logs go in `build/agx-blood` under the OS repository. Use a new `--label` to keep an earlier result.

The underlying client `python3 -B chat.py` honors the sourced driver's settings. It starts a single-slot server on a private temporary Unix socket and shuts it down on exit. It keeps chat history in memory and resubmits that history each turn. The context is 8,192 tokens. Use `--dry-run` to inspect paths and flags, `--draft q4` for the smaller Qwen proposal head, `--draft embedded` for the one in the UD file, `--draft off` to disable MTP, `--no-stream` to collect a single response, and `--baseline` to select the corresponding unmodified package for each driver. For UD Qwen, the chat baseline uses the installed fusion defaults and a 2,048-token microbatch, as in the `system-default` and `system-chat` measurements in [Results](RESULTS.md). The model can spend part of the generation cap on reasoning before emitting answer text.

| Key | File selection | Default text path |
|---|---|---|
| `qwen` | Qwen4-35B-A3B UD-Q4_K_XL, two shards in `~/models` or on T7 | Mixed experts on AGX, Blood runtime, local Q8_0 draft if present |
| `q8` | Archived Qwen4 Q8_0 on T7 | PR kernels, Blood runtime, Q8_0 draft |
| `q4` | Archived Qwen4 Q4_K_M on T7 | PR kernels, Blood runtime, Q8_0 draft |
| `muse` | Muse Glimmer 1.5 30B UD-Q4_K_XL in `~/models` or on T7 | Blood dense decode kernels on Mesa 26, Blood runtime, no draft |

Use `python3 -B shapes.py --payload qwen muse` to inspect tensor sizes without loading weights onto the GPU. The three requested files live under `/mnt/t7/artyom`. Sizes, hashes and pinned upstream URLs are in [weights.json](weights.json). The archived PR assets, including the vision projector, live under `M4Max-Weights-2026-12-11/qwen4-35b-a3b` there. Both UD models, the Q8_0 and Q4_0 draft heads, and the vision projector have verified NVMe copies in `~/models`. They can run with the external drive disconnected. To repeat the copy from the mounted T7, use `python3 -B stage.py qwen muse draft draft4 vision`. It verifies SHA-256 before publishing and refuses to replace an existing different file. The other two Qwen profiles use the archived files. Override first-shard paths with `QWEN`, `Q8`, `Q4` and `MUSE`, and the archived model directory with `PR_DIR` before sourcing the environment.

`python3 -B ple.py` hashes the three models' per-layer token embedding regions once. After verification, `chat.py` automatically uses the single-tensor NVMe shard for the archived Q8_0 and Q4_K_M models. Use `--no-local-ple` to keep those lookups on the T7, or `--local-ple` to require a verified copy. The launcher checks the saved file identities again. Re-run verification after moving or replacing files. This changes the source of page faults and preserves the experts and weights.

## Iterate without loading a full model

`--scan` asks the already-built Blood policy to generate five workgroup widths in shuffled order. It recompiles just the shader in a resident worker, checks every result, and ranks only source hashes that passed all trials. `--widths` limits the workgroup sizes. For direct Q5_K and Q6_K kernels, `--lanes` varies the number of lanes that reduce one output row. The host scales the number of workgroups accordingly. The scan leaves the inference policy unchanged. For an actual source edit, use `--dev` or `--interactive`.

```sh
python3 -B loop.py --scan --matrix gate4 --tokens 2 --repeat 3
(
    export AGX_TEST_ICD=/run/opengl-driver/share/vulkan/icd.d/aurora_icd.aarch64.json
    source ./env.sh
    python3 -B loop.py --scan --matrix gate5 --tokens 2 --lanes 8 16 32 --repeat 3
    python3 -B loop.py --scan --matrix gate5 --tokens 512 --repeat 2
)
python3 -B loop.py --scan --matrix muse-output --repeat 2
python3 -B loop.py --dev --matrix gate4 --tokens 2 --repeat 2
python3 -B loop.py --dev --matrix gate4 --tokens 3 --edge-ids --variants 1:1
python3 -B loop.py --dev --matrix gate5 --tokens 2 --repeat 3
python3 -B loop.py --dev --matrix down6 --interactive
python3 -B loop.py --dev --matrix muse --repeat 2
python3 -B loop.py --dev --matrix muse-pack --variants 1:1 1:2 --repeat 2
python3 -B loop.py --dev --matrix muse-down --variants 4:1 4:2 --repeat 2
python3 -B iteration.py -r 9 --gpu
```

`loop.py` keeps a real matrix resident. Edit [experts.blood](policy/experts.blood) or [dense.blood](policy/dense.blood), save, then press Enter in interactive mode. A new policy library is built in a temporary directory. The host checks its header and bounds, passes the shader source to an isolated worker, and measures it against the unchanged kernel. Each pair is randomly ordered. There are four warmups and 21 timed pairs. The test checks the guard regions, register budget, spills, numeric results and VM status. It never unloads a live queue or replaces the running backend. Use trusted shader edits only. These are native GPU submissions.

The Q5_K and Q6_K worker compiles [pack.blood](policy/pack.blood) with the candidate. It clears the scratch buffer before validating results. The reference uses its original activation producer. Grouped trials also compile the candidate routing shader. The worker reuses unchanged activation shader code across trials, and the source digest includes that shader. The `with_pack` field distinguishes those trials from older ones that varied just the consumer and optional router.

To save passing edits, keep a separate source tree and test one policy at a time. The following leaves the original policy and backend untouched.

```sh
trial=$(mktemp -d "$LAB/work-XXXXXXXX")
cp -R policy "$trial/policy"
echo "Edit $trial/policy"
python3 -B loop.py --dev --matrix gate5 --tokens 2 --interactive \
    --source "$trial/policy" --keep-passing --label my-edit
```

Press Enter after saving each change and `q` to finish. The worker stays open after a Blood syntax error. The compiler reads a snapshot in a stable temporary directory so that unchanged files can use its cache. The tool lists passing source directories under `$LAB/policies` and prints the path for the fastest passing shader. To test that policy as part of a model, use the path with `build.py policy --source` in the [independent copy](#try-an-edit-alongside-the-working-build). The saved package contains the top-level `.blood` files of this self-contained policy. Any new dependency outside that directory would also need to be versioned. A passing kernel still needs a full model test.

For a matched test of two edits, copy the policy directory, edit the copy and compare them in a single worker. The following example creates a new directory on every run. Both policies are frozen and built once before the shuffled measurements. Reported per-trial time includes shader compilation and GPU checks. The CSV records the shader hash. In new comparisons `snapshot_ms` is the one-time cost of freezing, building and specializing one policy directory, repeated on each row for that policy. A winning edit is never installed automatically.

```sh
trial=$(mktemp -d "$LAB/trial-XXXXXXXX")
cp -R policy "$trial/candidate"
# Edit files in "$trial/candidate" before running this command.
python3 -B loop.py --compare policy "$trial/candidate" --dev --matrix gate5 \
    --tokens 2 --widths 1 2 4 --repeat 3 --label comparison
```

| Matrix | Tensor | Reference |
|---|---|---|
| `gate4` | `blk.0.ffn_gate_exps.weight` | Native sorted Q4_K dispatch and a dequantized double-precision dot |
| `gate5` | `blk.24.ffn_gate_exps.weight` | ARM Q5_K × Q8_K and current GPU kernel |
| `down5` | `blk.0.ffn_down_exps.weight` | ARM Q5_K × Q8_K and current GPU kernel |
| `down6` | `blk.16.ffn_down_exps.weight` | ARM Q6_K × Q8_K and current GPU kernel |
| `muse`, `muse-pack` | `blk.0.ffn_up.weight` | Native planar Q4_K and double-precision dot, with or without a packed activation |
| `muse-down` | `blk.0.ffn_down.weight` | Native planar Q4_K and double-precision dot, including the packing dispatch |
| `muse-query`, `muse-output` | `blk.0.attn_q.weight`, `output.weight` | Prepared activations against the original planar kernel and a double-precision dot |

By default, the inputs are seeded synthetic activations and routing IDs. Qwen uses eight slots per token. The Q5_K and Q6_K tests support 1, 2 or 4 tokens and include activation packing. At 32, 64, 128, 256 or 512 tokens they also generate a [route table](policy/routes.blood), verify the permutation and compare against the ungrouped path. The [Q4_K verification shader](policy/q4.blood) uses the existing planar layout with 2, 3 or 4 tokens. Its `--edge-ids` test includes a skipped slot, repeated routes, expert 255 and a 256-element row stride. Muse takes one token. The sweep edits a temporary copy. An interactive edit stays in your source tree and takes effect for ordinary inference after a build.

```sh
python3 -B build.py policy --dev
python3 -B build.py runtime --dev
python3 -B build.py --verify
```

The policy build replaces the dynamic library for future processes. A runtime edit relinks the backend and reruns host tests. Both partial builds stage their artifacts in a temporary directory. A compiler error, a changed ABI or a failed host test leaves the previous build available. Fix the edit and retry the same command. An intentional ABI change needs a full build. Use release builds for published timings. `iteration.py` makes distinct edits in scratch copies and times the whole path, including a C++ control. Private runs check the artifact manifest. Avoid rebuilding a variant while one of its processes is starting.

### Edit memory, waits and submissions

Run [runtime_loop.py](runtime_loop.py) from this directory after sourcing `env.sh`. In a second terminal, edit `runtime/queue.blood` or `runtime/ownership.blood`. Press Enter after each save and type `q` to finish. To try a separate package, pass `--source DIR`.

```sh
python3 -B runtime_loop.py --interactive --keep-passing
python3 -B runtime_loop.py --interactive --gpu --workspace --label queue-edits
python3 -B runtime_loop.py --release --workspace --label queue-release
```

The first command checks the host ABI and tests failed allocations, stale handles, concurrent release, failed submission, timeouts, VM status and retirement. The second adds 807 real submissions and the recorded GEMM scratch test. A new process owns each queue. A failed GPU check stops the session. The third also runs the Blood checks, the negative ownership tests and a simulated failing unbind. GPU timings include waiting for the benchmark lock.

For GPU checks, `elapsed_ms` includes contention for the benchmark lock. `active_ms` excludes GPU lock acquisition time. The allocation editor waits for each process to exit before loading a new library.

The current inference build stays intact. The editor assembles a temporary runtime and backend on every trial. A syntax error leaves earlier saved sources available. `--keep-passing` saves each successful source snapshot under `$LAB/runtimes/<digest>`. The latest session for a label is in `$LAB/logs/<label>/runtime-edits.json`. Use `build.py runtime --verify --source "$LAB/runtimes/<digest>"` in a build copy to test a saved runtime against a model. ABI changes require a full rebuild.

### Try an edit alongside the working build

The following commands create an independent build using verified copies of the C++ objects, libraries and tools. No native compilation is required. Choose a fresh name on each run. The copy uses its own files and refuses an existing destination. The subshell keeps the default launcher on the original build.

```sh
(
    set -e
    python3 -B build.py --copy-to trial
    export AGX_BUILD_VARIANT=trial
    dir="$LAB/variants/$AGX_BUILD_VARIANT"
    cp -R policy runtime "$dir/"
    # Edit the candidate's Blood sources under "$dir", then rebuild the changed part.
    python3 -B build.py policy --dev --source "$dir/policy"
    python3 -B build.py runtime --dev --source "$dir/runtime"
    python3 -B run.py queue runtime --trace --label trial
    ./chat qwen "Give one example of a queue fence." --effort off
)
```

To exercise this workflow automatically, `python3 -B iteration.py --copy-to edit-test -r 9 --gpu` times the copy and nine edits after warm-up. It changes the two-token Q4 launch width and the threshold for the initial blocking wait. It leaves the new build and both edited packages under `$LAB/variants/edit-test`. Its final GPU queue test runs outside the edit timer. For a native interface change, set a new `AGX_BUILD_VARIANT` and use `python3 -B build.py --verify`.

### Replay inputs from the two models

The default loop uses real weights and seeded activations. To get a snapshot from a model, [capture.py](capture.py) runs a fixed passage from [parity.py](parity.py) through the selected graph and copies the inputs of named GGML operations. The scheduler can split the graph at those boundaries. Use these values to test a matrix. Time the normal graph separately.

```sh
python3 -B capture.py muse --name my-muse
python3 -B loop.py --matrix muse-pack --capture my-muse --scan --label captured

(
    set -e
    export AGX_TEST_ICD=/run/opengl-driver/share/vulkan/icd.d/aurora_icd.aarch64.json
    source ./env.sh
    python3 -B capture.py qwen --name my-qwen
    python3 -B loop.py --matrix gate4 --tokens 2 --capture my-qwen --scan \
        --widths 1 2 4 --repeat 3 --label measured
    python3 -B select_policy.py "$LAB/logs/measured-gate4-m2-capture-my-qwen-27-scan.json" \
        --copy-to gate4-experiment
    AGX_BUILD_VARIANT=gate4-experiment ./chat qwen --effort off "Give an example of a GPU barrier."
)
```

Choose fresh capture and build names. Subsequent scans reuse the same files under `$LAB/captures`. The collector compacts strided assignment tables on disk. The worker places the eight captured expert IDs in 256-entry rows and fills unused entries with invalid IDs. The runner checks the input digest, dimensions, finite activations and bounds of each expert index. `--capture` also works with `--interactive`, `--compare` and direct source edits. Keep `--edge-ids` separate to test invalid, repeated and skipped slots.

[select_policy.py](select_policy.py) takes a completed width scan, or an edit or comparison saved with `--keep-passing`. It selects the lowest median time among launches that passed every repetition. A scan changes only the workgroup count for that driver, matrix shape and token count. A change to the reduction width affects several shapes and needs a separate source edit. For `--compare DIR1 DIR2 --keep-passing`, the recorded candidate digest refers to the entire package. The selector rebuilds that package before applying any width change, then checks the new launch again. The tool verifies the rebuilt shader digest and launch geometry and saves the source under `$LAB/policies`. With `--copy-to` it also makes a verified private build. A matrix win can disappear in the full graph. Check the [whole model](#test-the-qwen-ud-chat-configuration) before adopting a change.

### Check a change on the full model

[compare_builds.py](compare_builds.py) compares either a policy selected above or a separately linked runtime. It first checks the control and candidate against the same full-vocabulary scores. For timing it runs A, B, B, A. A is the working private release unless you supply `--control NAME`. B is a named copy. Pick a fresh `--label` for each comparison.

```sh
(
    set -e
    export AGX_TEST_ICD=/run/opengl-driver/share/vulkan/icd.d/aurora_icd.aarch64.json
    source ./env.sh
    python3 -B compare_builds.py qwen gate4-experiment --chat --label gate4-full
    python3 -B compare_builds.py qwen gate4-experiment --reference gate4-full-check-a --label gate4-bench
)
```

`--chat` tests six coding requests with a Q4_0 draft and a 512-token cap. It requires identical response hashes, token lengths, stop reasons, draft attempts and acceptances in all four runs. Without it, `llama-bench` runs seven samples each of `pp2048` and `tg128`. The latter also works for `muse` on Mesa 26. Use `--dry-run` to see the steps. The first comparison creates reusable references under `"$LAB/logs"`. On this host `--reference hc27` for Qwen and `--reference packed26` for Muse can reuse the original controls. Results go under `"$LAB/comparisons/LABEL"`. Chat runs include `compare.html` with controls for the two run orders. Check the changes in both run orders before drawing conclusions from a small speed difference.

[trial.py](trial.py) reproduces the separate [Q5 matrix experiment](trials/minbest.patch) and [activation sum experiment](trials/sumport.patch) without touching the working sources. It uses a temporary source tree and a new variant directory. The commands below assume Mesa 27. To verify the sources and library fingerprints of an existing experiment, use `--check` in place of `--build`.

```sh
python3 -B trial.py minbest --build my-matrix
python3 -B compare_builds.py qwen my-matrix --label matrix-results
python3 -B trial.py sumport --build my-sums
python3 -B compare_builds.py qwen my-sums --control my-sums --pre-sums 3 \
    --chat --event-us 30000 --label sum-results
```

To reproduce the two Q5 changes together and check the inputs used to build the optional launcher, use the following commands in the experiment directory with `env.sh` sourced. The first command creates a new isolated build. Skip it if `mixed-qa` already exists on this machine.

```sh
python3 -B trial.py minbest sumport --build mixed-qa
python3 -B trial.py minbest sumport --check mixed-qa
./qwen-fast --effort low --reasoning-budget 256 --dry-run
```

`--pre-sums` sets `GGML_AGX_PRE_SUMS` only on side B. The three bits select Q5 gate/up (1), Q5 down (2) and Q6 down (4). Only the `sumport` backend reads the mask. It chooses a matching activation layout and consumer before recording the entire operation.

## Separate the effects

| Mode | Purpose |
|---|---|
| `installed` | Original system package at the start of this study, Mesa 26 |
| `system` | Current NixOS package for Aurora 27, using the system executable and kernels |
| `control` | Private build with the experiment disabled |
| `runtime` | Blood ownership, submission and waits, existing kernels |
| `stockwait` | Same ownership and submission with the native wait policy |
| `kernels` | Blood-selected kernels and scratch recording with the native device lifetime and queue |
| `both` | The runtime and the selected kernels |
| `draft` | Also enable GPU projections for the embedded UD draft head |

`-ngl 99` alone does not tell you where the mixed expert operations execute. Check model buffer types, graph splits, the number of submissions and end-to-end decode. The following commands use the same worker placement and fusion mask on both sides. Use `--trace` or `--stats` for diagnosis, then turn instrumentation off for final timing. Results in a bench row are the median of the reported samples.

```sh
(
    export GGML_AGX_W4_FUSE=42 GGML_AGX_W5_FUSE=2
    for mode in installed control runtime kernels both; do
        python3 -B run.py bench "$mode" --model qwen --label compare --pin-workers \
            --batch 2048 --ubatch 512 --kv f16 --pp 512 --tg 128 -r 5
    done
    python3 -B run.py lifecycle both --model qwen --label cycles --steps 64 -r 3 --trace
)
export OMP_PLACES='{5}:11:1' OMP_PROC_BIND=close OMP_NUM_THREADS=11
python3 -B parity.py --model qwen --mask 42 --w5 2 --ubatch 512 --label logits --trace --self-check
python3 -B parity.py --model qwen --mask 42 --w5 2 --ubatch 512 --label original --cases deep --self-check
python3 -B parity.py --model qwen --mask 42 --fixed --stable --ubatch 2048 --label repaired --cases deep long --self-check
python3 -B results.py compare cycles logits --out "$LAB/summary"
```

The parity utility dumps reference logits once per prompt. It compares each alternative on the same tokens, verifies all vocabulary entries and records any argmax changes. An exact match requires the comparator to find no positive maximum. The optional self-check repeats the reference as well. Each 512-step Qwen trace takes about 485 MiB. The `deep` case tests the sparse top-k boundary separately. The saved artifacts include test failures as well as successes.

For the installed comparison, `GGML_AGX_W5_FUSE=2` uses a dense attention mask. For the repaired comparison, `--stable` enables `GGML_AGX_STABLE_TOPK=1` to select sparse indices in a repeatable order. `--fixed` sets `GGML_AGX_FIXED_GEMM=1` to use fixed scratch allocations in the native control. Either option switches the reference to that private control. The Blood runtime always keeps these allocations at fixed addresses. See [the long-prompt investigation](RESULTS.md#what-the-ownership-experiment-caught).

To compare the native and Blood wait policies in isolation, run the same lifecycle test with `stockwait` and `runtime`. The test creates and destroys a context on each iteration, compares its outputs to the first run and explicitly tears down the compiler cache at the end. The reported CPU time is scheduled process time, including time billed to WFE. Measuring power would require a separate experiment. With mixed GPU kernels, use `server.py both` with and without `--native-wait`.

### Compare numerical results

Two tests answer different questions. [parity.py](parity.py) compares all vocabulary scores on the same tokens with a fixed batch layout. [chunks.py](chunks.py) deliberately changes the number of tokens per call while replaying the width-one reference. A `FAIL` in the latter means the scores crossed the comparator's tolerance when the width changed. Check whether the reference implementation also changes. Use fresh labels for new measurements.

```sh
(
    set -e
    export OMP_PLACES='{5}:11:1' OMP_PROC_BIND=close OMP_NUM_THREADS=11
    python3 -B parity.py --model muse --label muse-width --cases decode
    python3 -B chunks.py muse --reference muse-width-decode --label muse-replay
    export AGX_TEST_ICD=/run/opengl-driver/share/vulkan/icd.d/aurora_icd.aarch64.json
    source ./env.sh
    python3 -B parity.py --model qwen --mask 42 --w5 2 --pair --overlap --group \
        --system-reference --label qwen-stock --self-check --cases verify batch coding2 short edge4 long deep
    python3 -B parity.py --model qwen --mask 63 --stable --fixed --limit-hc --pair \
        --overlap --group --join --label qwen-width --cases decode
    python3 -B chunks.py qwen --reference qwen-width-decode --label qwen-replay
    python3 -B distribution.py --isolate --label qwen-graph
    python3 -B distribution.py --ownership --label qwen-storage
    python3 -B distribution.py --base matched --label qwen-placement
)
```

[distribution.py](distribution.py) feeds the first 16 chunks of 512 tokens from the coding and knowledge-work user messages through `llama-perplexity`. It stores a temporary compressed logit reference, scores a repeat, then compares the new graph. `--isolate` adds intermediate graphs. `--ownership` varies the fixed allocations and queue while keeping the original CPU expert path. `--base matched` uses the private build with CPU experts, stable scratch and the same graph settings as the GPU candidate. Each comparison scores 4,080 fixed next-token predictions. The reference format loses precision, so compare perplexity against the scored repeat. This test excludes the vision projector, draft model, free generation and sampling. It cannot measure answer quality.

For an answer-level check, run `python3 -B answers.py qwen --label examples --draft q4` on Mesa 27, or `python3 -B answers.py muse --label examples` on Mesa 26. Add `--baseline` to compare each one to its installed build. To give Qwen time for reasoning, add `--reasoning-budget 256` with a new label. This selects low effort and increases the output cap from 64 to 320 tokens. For a comparison with reasoning off and the same cap, omit the budget and add `--tokens 320`. For the fast configuration, run the following from the experiment directory on Aurora 27.

```sh
AGX_BUILD_VARIANT=mixed-qa GGML_AGX_PRE_SUMS=3 python3 -B answers.py qwen \
    --label examples-fast --draft q4 --reasoning-budget 256 --event-us 30000 --warm-ple
```

[answers.py](answers.py) generates 24 synthetic tasks with deterministic answers. A result counts only if it stops normally and matches the requested text exactly after trimming surrounding whitespace. It saves hashes and counts without model output.

### Check outstanding addresses before freeing memory

After changing a buffer lifetime, run [pending.py](pending.py) from this directory in the sourced environment. The first command exercises the two GEMM growth patterns and both fixed versions without a model. The optional commands also replay the long Muse or Qwen prompt using the saved references on this host. Use a fresh label for each run.

```sh
python3 -B pending.py --label check-mappings
python3 -B pending.py --label muse-mappings --model muse --reference packed26
(
    export AGX_TEST_ICD=/run/opengl-driver/share/vulkan/icd.d/aurora_icd.aarch64.json
    source ./env.sh
    python3 -B pending.py --label qwen-mappings --model qwen --reference hc27
)
```

The [checker](trials/pending.hpp) is a debugging tool compiled into a temporary backend. Each device tracks recorded arguments separately for each command stream. A successful submit transfers responsibility to the timeline. Reset and stream destruction discard the pending set. The two historical growth controls disable submission and must stop before unbinding the corresponding workspace. The fixed native and Blood cases execute three real submissions each. Unexpected failures stop the test. A new set of local controls can be made with `parity.py` using `--cases long --ubatch 2048` for Muse and `--cases deep --ubatch 2048` with the [guarded Qwen settings](#test-the-qwen-ud-chat-configuration).

Every four-byte-aligned eight-byte value in the push data is a possible GPU address. Scalar fields can cause false alarms. The check includes indirect grid addresses and offsets inside buffers. It cannot see every reference stored inside another buffer, a cached replay after its first submission, a release that races the original argument construction, or arithmetic inside a shader. It complements the Blood allocation handle and wait checks. Keep it out of throughput measurements.

### Trace allocation changes during prefill

Use the same driver and graph settings in the run that records the scores and in the replay. This example uses Aurora 27, a dense attention mask and CPU experts. Run it from the experiment directory. The first command records the installed warm reference only once. With `--self-check` a cold repeat may report a mismatch. Keep that result and use its saved reference to test fixed mappings.

```sh
(
    export AGX_TEST_ICD=/run/opengl-driver/share/vulkan/icd.d/aurora_icd.aarch64.json
    source ./env.sh
    python3 -B parity.py --model qwen --mask 42 --w5 2 --pair --overlap --group \
        --ubatch 2048 --system-reference --label warm-check --self-check --trace --cases edge4
    python3 -B workspaces.py edge4 --reference warm-check --ubatch 2048 --mode control --label trace-growth
)
```

[workspaces.py](workspaces.py) links a temporary backend under the build directory and checks its scores. The trace reconstructs the growth policy with the mappings held fixed. It reports whether the previous use of the same workspace was still waiting to be submitted. To start from a fixed native reference at width one, use `parity.py --fixed` in place of `--system-reference` and set `workspaces.py --fixed-reference`.

[stock-workspaces.patch](trials/stock-workspaces.patch) isolates the allocation fix for PR #3. To check that patch on its own, the following commands build the original backend in temporary storage and run the [GEMM test](workspace_test.cpp) without loading any model, Blood runtime or experimental kernels. Use Mesa 26 for the single-file change. With Aurora 27 the script also includes [the driver adapter](aurora27.patch). The main Blood build does not apply the standalone patch.

```sh
git -C ../../src/llama.cpp apply --check "$PROJECT/trials/stock-workspaces.patch"
python3 -B workspaces.py --mode native --label standalone
```

To run the same test followed by a real comparison, replace `--mode control` in the preceding replay command with `--mode native` and choose a new label. This check uses the saved prompt, input dimensions, driver, model files and reference digest. It leaves the original source directory alone.

## Test the Qwen UD chat configuration

Run the preparation commands in the next section once. Use this subshell for the Aurora 27 configuration. The first run checks the entire output vocabulary at each specified step against a private native control with CPU experts. The next test alternates wait policies in one temporary server. The final commands compare the installed and private backends on 30 independent requests with the vision projector. Run these sequentially. The harness shares a GPU lock with local benchmarks.

```sh
(
    export AGX_TEST_ICD=/run/opengl-driver/share/vulkan/icd.d/aurora_icd.aarch64.json
    source ./env.sh
    export OMP_PLACES='{5}:11:1' OMP_PROC_BIND=close OMP_NUM_THREADS=11
    python3 -B parity.py --model qwen --mask 63 --limit-hc --pair --join --fixed --stable --overlap --group \
        --ubatch 2048 --label checked --trace \
        --cases short verify coding2 batch decode triple edge long deep edge4 coding
    unset OMP_PLACES OMP_PROC_BIND OMP_NUM_THREADS
    python3 -B waitstudy.py --tokens 512 --limit 6 --label waits --event-us 0 2500 6000 30000
    python3 -B server.py system --model qwen --depth 1 --draft q8 --pin-workers \
        --label system-test --tokens 2048 --limit 10 --ctx 8192 --ubatch 2048 --kv f16
    export GGML_AGX_STABLE_TOPK=1 GGML_AGX_W4_FUSE=63 GGML_AGX_LIMIT_HC=1
    export GGML_AGX_JOIN_SHARED_GATE=1 GGML_AGX_PAIR_Q5=1
    export GGML_AGX_GROUP_EXPERTS=1 GGML_AGX_Q4_OVERLAP=1
    python3 -B ops.py --label cpu-tests
    python3 -B server.py both --model qwen --depth 1 --draft q8 --pin-workers \
        --label ud-test --tokens 2048 --limit 10 --ctx 8192 --ubatch 2048 --kv f16
    python3 -B results.py checked waits system-test ud-test cpu-tests --out "$LAB/ud-summary"
    python3 -B paired.py "$LAB/ud-summary/requests.csv" qwen system-test system 1 ud-test both 1
)
```

To repeat the sampled Q4_0 draft run, use the same Aurora environment and flags above. The comparison used `--limit 10` for 30 requests. Add `--effort off` to disable thinking or `--reasoning-budget 512` to limit reasoning. Each configuration needs its own label. Add `--stream` to record the time to the first non-whitespace answer text.

```sh
GGML_AGX_MTP_ADAPTIVE=0 python3 -B server.py both --model qwen --depth 1 --draft q4 --pin-workers \
    --tokens 2048 --limit 10 --ctx 8192 --ubatch 2048 --kv f16 --ple warm --event-us 30000 \
    --sampling model --draft-sampling probabilistic --label sampled-test
```

To repeat the throughput test for `qwen-fast`, use the following commands from the experiment directory with the `mixed-qa` variant built. The benchmark loads the same vision projector for the whole run. The first command inside the subshell selects the driver. The two measurement commands use different output limits and reasoning settings.

```sh
(
    set -e
    export AGX_TEST_ICD=/run/opengl-driver/share/vulkan/icd.d/aurora_icd.aarch64.json
    source ./env.sh
    export AGX_BUILD_VARIANT=mixed-qa GGML_AGX_PRE_SUMS=3
    export GGML_AGX_STABLE_TOPK=1 GGML_AGX_W4_FUSE=63 GGML_AGX_LIMIT_HC=1
    export GGML_AGX_JOIN_SHARED_GATE=1 GGML_AGX_PAIR_Q5=1
    export GGML_AGX_GROUP_EXPERTS=1 GGML_AGX_Q4_OVERLAP=1
    python3 -B server.py both --model qwen --depth 1 --draft q4 --pin-workers \
        --tokens 2048 --limit 10 --ctx 8192 --ubatch 2048 --kv f16 --ple warm --event-us 30000 \
        --label fast-throughput
    python3 -B server.py both --model qwen --depth 1 --draft q4 --pin-workers \
        --tokens 4096 --limit 10 --ctx 8192 --ubatch 2048 --kv f16 --ple warm --event-us 30000 \
        --stream --effort low --reasoning-budget 256 --label fast-answers
    python3 -B results.py fast-throughput fast-answers --out "$LAB/fast-summary"
)
```

The fast path uses a token-count guard on hyper-connection fusions, a consistent reduction for shared gates, and one packed activation for two Q5_K projections during decode. The native reference uses the same reduction and hyper-connection guard. The GPU path also uses paired projections, [grouped matrix products](policy/matrix.blood) on long prompts and the direct Q4_K path without a redundant scratch dependency. Setting mask 63 alone can change the output. Preserve all the flags when comparing builds. To isolate file caching, add `--ple warm` to the server command and choose another label. To measure prompt reuse, run `python3 -B reuse.py qwen` in the Aurora 27 subshell and `python3 -B reuse.py muse --tokens 2048` on Mesa 26.

### Compare two local runs

[report.py](report.py) builds a standalone comparison from the requests saved by `results.py`. It checks sample IDs, any available input hashes, context, microbatch, KV type and output cap. The table reports how often the response digests agree. To compare the two runs from the previous subshell, run the following from the same project shell.

```sh
python3 -B report.py "$LAB/ud-summary" --pair system-test ud-test
```

Open `$LAB/ud-summary/compare.html` in a browser. If a label covers multiple configurations, use `label/mode/depth/draft`. Repeat `--pair` to add comparisons. For the included measurements, run `python3 -B report.py --check` to check the report against the current data. There are no network or server dependencies when viewing it.

## Reproduce the PR comparison

Use the local SpecBench environment under `$LAB/spec`. If missing, install the public [specbench-cli 0.1.3](https://pypi.org/project/specbench-cli/0.1.3/) package in a private Python 3.12 virtual environment. Only preparation needs network access. The server tests use local files, no web interface and no upload. The data loaders are from [SpecBench](https://github.com/merveenoyan/specbench/tree/24f860d72f9258cf43b66277d30803b9586487ab). The harness measures decode speed and draft acceptance. It does not grade answers.

```sh
"$LAB/spec/.venv/bin/python" -B prepare_suites.py
python3 -B prepare_case.py
python3 -B parity.py --mask 42 --ubatch 512 --label chat-scores --cases coding coding2 --self-check
python3 -B server.py installed --model q8 --depth 0 --ubatch 2048 --kv f16 --label q8-stock
python3 -B server.py installed --model q8 --depth 1 --draft q8 --ubatch 2048 --kv f16 --label q8-stock
python3 -B ple.py
python3 -B server.py installed --model q8 --depth 1 --draft q8 --ubatch 2048 --kv f16 \
    --local-ple --label q8-nvme
GGML_AGX_W4_FUSE=42 GGML_AGX_STABLE_TOPK=1 python3 -B server.py both --model qwen --depth 1 --draft q8 \
    --pin-workers --ubatch 2048 --kv f16 --label ud-mtp
python3 -B results.py q8-stock q8-nvme ud-mtp chat-scores --out "$LAB/summary"
```

To compare Muse with and without prompt lookup, keep the cap, template effort, driver and sampling unchanged. The following uses Mesa 26, low effort and the first three cases in each text suite.

```sh
for width in 0 4; do
    python3 -B server.py both --model muse --depth "$width" --draft ngram \
        --suites coding knowledge_work --limit 3 --tokens 1024 --kv f16 --ubatch 512 \
        --label muse-test --effort low
done
python3 -B results.py muse-test --out "$LAB/muse-summary"
python3 -B paired.py "$LAB/muse-summary/requests.csv" muse muse-test both 0 muse-test both 4 --after-draft ngram
```

For quick screening, add `--limit 3 --tokens 512 --suites coding`. By default the harness loads the projector only when testing multimodal inputs. Use `--with-projector` to match the full run on a text-only subset. Do not extrapolate prompt processing or short, high-acceptance bursts to sustained decode.

## Driver and ownership boundaries

The baseline is pinned to the working Mesa 26.3 compiler and has a dedicated cache. Source the environment again in a subshell to exercise the system Aurora 27 driver. The private patch calibrates serializer layout, validates push offsets and isolates the binary cache. The OS tree also has a separate [Nix package patch](../../system/patches/llama-agx-mesa-aurora-27.patch). These patches target the same upstream compiler file. Apply only one to any given copy.

```sh
python3 -B abi.py
(
    export AGX_TEST_ICD=/run/opengl-driver/share/vulkan/icd.d/aurora_icd.aarch64.json
    source ./env.sh
    python3 -B abi.py
    python3 -B abi.py --system
    python3 -B run.py queue runtime --label aurora --trace
    python3 -B run.py workspace runtime --label aurora --trace
    python3 -B run.py order runtime --label aurora --trace
    python3 -B run.py probe runtime --label aurora --trace
)
```

- The native driver owns the device, four fixed bootstrap mappings, VA allocator, mmap, GEM handles, cache maintenance and actual ioctls. ggml still builds the graph. The bridge keeps the original submission mutex and checks the ABI layout at compile time.
- Blood owns generation-checked queue and allocation handles. A borrowed BO pointer is valid only while the handle is live. Importing a user pointer transfers responsibility for the mapping. The original host storage stays with its caller. C++ must obey the borrow and keep buffers alive while recording commands.
- The single compute queue advances its timeline only after successful submission. A release drains the latest committed point and checks sticky VM status before unbinding. This deliberately conservative drain can wait for unrelated work. It does not track per-buffer last use. The lease spans both wait and unbind. The fallible API permits a retry if either fails. A failure in the native void callback stops the private process before the address can be reused.
- The linear `Packed` value in [record.blood](runtime/record.blood) orders the activation pack, routing table, visibility barrier and one or two consumers. Scratch is bounded at 2,129,920 bytes per MoE runner plus 37,892 bytes when route grouping is enabled. This holds 8,192 assignments, one count and up to 1,280 tile descriptors after the packed input. The optional Muse producer uses a separate 64 KiB. C++ encodes CDM commands, replay and other graph hazards. The type system cannot establish the correctness of arbitrary native pointers, shader code or all cross-dispatch dependencies.
- `GGML_AGX_HAZARD_CHECK=1`, canaries, timestamped GPU work, exact comparisons and error injection are complementary checks. The tests cover this Apple M4 Max, one compute queue, single-slot inference, and the listed shapes. Treat this as research code.
