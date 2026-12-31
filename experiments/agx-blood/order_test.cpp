// Diagnose ordering separately from membership on the target GPU.
#include "agx-graph-shaders.h"
#include "dispatch.h"
#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <limits>
#include <numeric>
#include <random>
#include <vector>

#define CHECK(x)                                                                                               \
    do {                                                                                                       \
        if (!(x)) {                                                                                            \
            std::fprintf(stderr, "check failed at %d: %s\n", __LINE__, #x);                                    \
            std::exit(1);                                                                                      \
        }                                                                                                      \
    } while (0)
using std::vector;
int main() {
    auto *dev = agx_drm_open(0);
    CHECK(dev);
    auto *stream = agx_cdm_stream_create(dev);
    auto *compiler = agx_compiler_create(dev);
    CHECK(stream && compiler);
    agx_compile_opts opts;
    opts.is_hot_kernel = true;
    opts.strict_zero_spill = false;
    opts.push_constant_bytes = sizeof(topk_radix_push);
    const auto *old = agx_compiler_compile_glsl(compiler, "order_original", k_glsl_topk_radix, opts);
    opts.defines.push_back("AGX_STABLE_TOPK=1");
    const auto *fixed = agx_compiler_compile_glsl(compiler, "order_candidate", k_glsl_topk_radix, opts);
    CHECK(old && fixed && fixed->local_size[0] == 256 && !fixed->stats.spills && !fixed->stats.fills);
    constexpr uint32_t k = 512, rows = 33, guard = 128;
    constexpr int canary = -3456789;
    std::mt19937 rng(987432);
    std::puts("cols,k,rows,reps,original_us,stable_us,original_rows_changed,stable_rows_changed,wrong_sets");
    for (uint32_t cols : {512u, 513u, 736u, 768u, 1024u, 2049u, 8192u, 32768u}) {
        auto *src = agx_bo_alloc(dev, rows * cols * 4, AGX_BO_SLC_PIN, "scores");
        auto *dst = agx_bo_alloc(dev, (rows * k + 2 * guard) * 4, AGX_BO_SLC_PIN, "indexes");
        CHECK(src && dst);
        auto *scores = static_cast<float *>(src->cpu_ptr);
        auto *actual = static_cast<int *>(dst->cpu_ptr) + guard;
        vector<int> sets(rows * k);
        for (uint32_t row = 0; row < rows; ++row) {
            auto *a = scores + row * cols;
            for (uint32_t i = 0; i < cols; ++i) {
                if (row == 0)
                    a[i] = -std::numeric_limits<float>::infinity();
                else if (row == 1)
                    a[i] = 0.25f;
                else if (row < 8)
                    a[i] = float(int(rng() % 123) - 60);
                else if (row < 12)
                    a[i] = i <= row * 29 ? float(rng() % 500) : -std::numeric_limits<float>::infinity();
                else
                    a[i] = std::uniform_real_distribution<float>(0, 2)(rng);
                if (a[i] == 0) a[i] = 0.0f;
            }
            vector<int> order(cols);
            std::iota(order.begin(), order.end(), 0);
            // The existing radix shader resolves a boundary tie by lane
            // first, then by index within each lane's 256-column stride.
            std::partial_sort(order.begin(), order.begin() + k, order.end(), [&](int i, int j) {
                if (a[i] != a[j]) return a[i] > a[j];
                if (i % 256 != j % 256) return i % 256 < j % 256;
                return i < j;
            });
            std::sort(order.begin(), order.begin() + k);
            std::copy_n(order.begin(), k, sets.data() + row * k);
        }
        topk_radix_push pc{src->gpu_va, dst->gpu_va + guard * 4, cols, k, rows, 0};
        vector<int> first[2];
        vector<double> times[2];
        unsigned changed[2] = {}, bad = 0;
        const int repeats = 20;
        for (int rep = -2; rep < repeats; ++rep) {
            bool swap = (rng() & 1u) != 0;
            for (int pass = 0; pass < 2; ++pass) {
                int which = pass ^ int(swap);
                const auto *kernel = which ? fixed : old;
                std::fill_n(actual - guard, rows * k + guard * 2, canary);
                agx_cdm_stream_reset(stream);
                CHECK(agx_cdm_dispatch(stream, kernel, rows, 1, 1, &pc, sizeof(pc), AGX_BARRIER_MEMORY_HOST));
                uint64_t ns = 0;
                CHECK(!agx_cdm_submit(stream, true, &ns) && ns);
                if (rep >= 0) times[which].push_back(ns / 1e3);
                for (int i = 0; i < int(guard); ++i)
                    CHECK(actual[i - int(guard)] == canary && actual[rows * k + i] == canary);
                if (rep == -2) first[which].assign(actual, actual + rows * k);
                for (uint32_t row = 0; row < rows; row++) {
                    auto *a = actual + row * k;
                    if (rep >= 0 && !std::equal(a, a + k, first[which].data() + row * k)) changed[which]++;
                    std::sort(a, a + k);
                    if (!std::equal(a, a + k, sets.data() + row * k)) {
                        if (bad++ < 3)
                            std::fprintf(stderr, "set differs cols=%u row=%u kernel=%d\n", cols, row, which);
                    }
                }
            }
        }
        for (auto &t : times)
            std::sort(t.begin(), t.end());
        std::printf("%u,%u,%u,%d,%.3f,%.3f,%u,%u,%u\n", cols, k, rows, repeats, times[0][repeats / 2],
                    times[1][repeats / 2], changed[0], changed[1], bad);
        std::fflush(stdout);
        CHECK(!changed[1] && !bad);
        agx_bo_free(dev, src);
        agx_bo_free(dev, dst);
    }
    CHECK(!agx_drm_vm_error(dev));
    agx_cdm_stream_destroy(stream);
    agx_compiler_destroy(compiler);
    agx_drm_close(dev);
}
