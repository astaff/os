// Single client only. Keep model weights resident across context rebuilds,
// then destroy the global compiler cache explicitly before checking the queue.
#include "llama.h"
#include "bridge.h"
#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <vector>
#include <ctime>

extern "C" uint64_t agb_test_resident(bool shutdown);
#define CHECK(x) do { if (!(x)) { std::fprintf(stderr, "check failed at %d: %s\n", __LINE__, #x); std::exit(1); } } while (0)
using Clock = std::chrono::steady_clock;
static double ms(Clock::time_point start) {
    return std::chrono::duration<double, std::milli>(Clock::now() - start).count();
}

static double cpu_ms(clockid_t id) {
    timespec t{};
    CHECK(!clock_gettime(id, &t));
    return t.tv_sec * 1000.0 + t.tv_nsec / 1e6;
}

int main(int argc, char **argv) {
    CHECK(argc == 4 && std::atoi(argv[2]) > 0);
    const int runs = std::atoi(argv[2]);
    const int steps = std::atoi(argv[3]);
    CHECK(steps >= 0 && steps <= 256);
    llama_backend_init();
    auto mp = llama_model_default_params();
    mp.n_gpu_layers = 99;
    auto start = Clock::now();
    auto *model = llama_model_load_from_file(argv[1], mp);
    CHECK(model);
    auto *vocab = llama_model_get_vocab(model);
    int nv = llama_vocab_n_tokens(vocab);
    std::printf("model_ms=%.2f resident_bytes=%llu\n", ms(start), (unsigned long long)agb_test_resident(false));
    const char *prompt = "Explain how a GPU timeline semaphore works.";
    std::vector<llama_token> tokens(128);
    int n = llama_tokenize(vocab, prompt, std::strlen(prompt), tokens.data(), tokens.size(), true, true);
    CHECK(n > 1 && n < 120);
    std::vector<float> ref;
    uint64_t stable_bytes = 0;
    for (int i = 0; i < runs; ++i) {
        start = Clock::now();
        auto cp = llama_context_default_params();
        cp.n_ctx = cp.n_batch = cp.n_ubatch = 512;
        cp.n_threads = cp.n_threads_batch = 11;
        cp.type_k = cp.type_v = GGML_TYPE_Q8_0;
        cp.flash_attn_type = LLAMA_FLASH_ATTN_TYPE_ENABLED;
        auto *ctx = llama_init_from_model(model, cp);
        CHECK(ctx);
        auto *batch = llama_batch_ext_init(ctx);
        CHECK(batch);
        auto init_ms = ms(start);
        int pos = 0;
        auto run = [&](int count) {
            llama_batch_ext_clear(batch);
            for (int j = 0; j < count; ++j) {
                llama_pos p = pos++;
                CHECK(llama_batch_ext_add_token(batch, 0, tokens[p]) == j);
                CHECK(llama_batch_ext_set_pos(batch, j, &p));
                CHECK(llama_batch_ext_set_output_logits(batch, j, j + 1 == count));
            }
            CHECK(!llama_process(ctx, LLAMA_PROCESS_TYPE_DECODE, batch));
            const float *y = llama_get_logits_ith(ctx, -1);
            CHECK(y);
            for (int j = 0; j < nv; ++j) CHECK(std::isfinite(y[j]));
            tokens[pos] = std::max_element(y, y + nv) - y;
            if (!i) ref.insert(ref.end(), y, y + nv);
            else CHECK(std::equal(y, y + nv, ref.begin() + size_t(pos - n)*nv));
        };
        run(n);
        for (int j = 0; j < 4; ++j) run(1);
        // Single-token synchronization as in llama-bench. Use the same
        // deterministic token stream in every process, regardless of logits.
        auto decode = Clock::now();
        double cpu = cpu_ms(CLOCK_PROCESS_CPUTIME_ID);
        double thread = cpu_ms(CLOCK_THREAD_CPUTIME_ID);
        for (int j = 0; j < steps; ++j) {
            llama_batch_ext_clear(batch);
            llama_pos p = pos++;
            CHECK(!llama_batch_ext_add_token(batch, 0, (j * 1543 + 7) % nv));
            CHECK(llama_batch_ext_set_pos(batch, 0, &p));
            CHECK(llama_batch_ext_set_output_logits(batch, 0, true));
            CHECK(!llama_process(ctx, LLAMA_PROCESS_TYPE_DECODE, batch));
            llama_synchronize(ctx);
        }
        thread = cpu_ms(CLOCK_THREAD_CPUTIME_ID) - thread;
        cpu = cpu_ms(CLOCK_PROCESS_CPUTIME_ID) - cpu;
        double wall = ms(decode);
        if (steps) std::printf("decode=%d steps=%d wall_ms=%.3f process_ms=%.3f thread_ms=%.3f tps=%.3f\n",
                               i + 1, steps, wall, cpu, thread, steps * 1000.0 / wall);
        llama_batch_ext_free(batch);
        llama_free(ctx);
        const auto resident = agb_test_resident(false);
        if (!i) stable_bytes = resident;
        CHECK(stable_bytes == resident);
        std::printf("context=%d init_ms=%.2f cycle_ms=%.2f after_free_bytes=%llu\n",
                    i + 1, init_ms, ms(start), (unsigned long long)resident);
        std::fflush(stdout);
    }
    llama_model_free(model);
    llama_backend_free();
    const auto cached = agb_test_resident(false);
    CHECK(!agb_test_resident(true));
    std::printf("PASS cycles=%d cached_bytes=%llu final_bytes=0\n", runs, (unsigned long long)cached);
}
