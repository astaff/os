// Reproduce the two scratch growth patterns without a model. Every dispatch
// in a pass is recorded before the first submit, including the smaller ones.
#include "agx-gemm.h"
#ifndef AGX_NATIVE_FIXED_WORKSPACES
#include "bridge.h"
#endif
#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <cstring>

#define CHECK(x) do { if (!(x)) { std::fprintf(stderr, "check failed at %d: %s\n", __LINE__, #x); std::exit(1); } } while (0)

static constexpr size_t guard = 64;
static constexpr float sentinel = -10000.0f;
struct Case {
    unsigned m, n, k;
    agx_bo *w{}, *x{}, *y{};
};

static uint64_t resident(agx_drm_device *dev) {
    agx_drm_memory_stats stats{};
    agx_drm_get_memory_stats(dev, &stats);
    return stats.total_allocated_bytes;
}

int main() {
#ifdef AGX_NATIVE_FIXED_WORKSPACES
    constexpr bool runtime = false;
#else
    CHECK(agb::runtime || agb::enabled("GGML_AGX_FIXED_GEMM"));
    const bool runtime = agb::runtime;
#endif
    agx_backend_context ctx{};
    ctx.drm = agx_drm_open(0);
    CHECK(ctx.drm);
    ctx.compiler = agx_compiler_create(ctx.drm);
    ctx.stream = agx_cdm_stream_create(ctx.drm);
    CHECK(ctx.compiler && ctx.stream && agx_gemm_init(&ctx));
    // Split-K uses 4 * M * N floats for these two shapes, growing from
    // 2,129,920 to 3,162,112 bytes. Conversion uses 256 KiB, 2 MiB, 4 MiB.
    Case cases[] = {{512, 260, 2048}, {64, 2048, 2048}, {512, 2048, 2048},
                    {512, 2048, 4096}, {386, 512, 2048}};
    for (auto &c : cases) {
        c.w = agx_bo_alloc(ctx.drm, 2 * c.n * c.k, AGX_BO_SLC_PIN, "test-bf16");
        c.x = agx_bo_alloc(ctx.drm, 4 * c.m * c.k, AGX_BO_SLC_PIN, "test-f32");
        c.y = agx_bo_alloc(ctx.drm, 4 * (c.m * c.n + 2 * guard), AGX_BO_SLC_PIN, "test-result");
        CHECK(c.w && c.x && c.y);
        auto *w = static_cast<ggml_bf16_t *>(c.w->cpu_ptr);
        std::memset(w, 0, 2 * c.n * c.k);
        for (unsigned r = 0; r < c.n; ++r) {
            for (unsigned j = 0; j < c.k; j += 256) {
                w[r * c.k + j] = ggml_fp32_to_bf16((int(r % 5) - 2) * 0.5f);
            }
        }
    }
    uint64_t checked = 0;
    for (int pass = 0; pass < 3; ++pass) {
        agx_cdm_stream_reset(ctx.stream);
        for (const auto &c : cases) {
            auto *x = static_cast<float *>(c.x->cpu_ptr);
            for (unsigned t = 0; t < c.m; ++t) {
                std::fill_n(x + t * c.k, c.k, (int((t + pass) % 9) - 4) * 0.125f);
            }
            std::fill_n(static_cast<float *>(c.y->cpu_ptr), c.m * c.n + 2 * guard, sentinel);
            agx_gemm_desc d{};
            d.M = c.m;
            d.N = c.n;
            d.K = c.k;
            d.layout = AGX_WEIGHT_BF16;
            d.w_va = c.w->gpu_va;
            d.x_va = c.x->gpu_va;
            d.y_va = c.y->gpu_va + 4 * guard;
            CHECK(agx_gemm_dispatch(&ctx, ctx.stream, d));
        }
        CHECK(!agx_cdm_submit(ctx.stream, true, nullptr));
        CHECK(!agx_drm_vm_error(ctx.drm));
        for (const auto &c : cases) {
            const float *raw = static_cast<const float *>(c.y->cpu_ptr);
            for (size_t i = 0; i < guard; ++i) {
                CHECK(raw[i] == sentinel && raw[guard + c.m * c.n + i] == sentinel);
            }
            for (unsigned t = 0; t < c.m; ++t) {
                for (unsigned r = 0; r < c.n; ++r) {
                    const int exact = (int(r % 5) - 2) * (int((t + pass) % 9) - 4) * int(c.k / 256);
                    CHECK(raw[guard + t * c.n + r] == exact * 0.0625f);
                    ++checked;
                }
            }
        }
    }
    const uint64_t before = resident(ctx.drm);
    agx_gemm_cleanup(&ctx);
    const uint64_t released = before - resident(ctx.drm);
    CHECK(released == (40ull << 20));
    for (const auto &c : cases) {
        for (auto *bo : {c.w, c.x, c.y}) agx_bo_free(ctx.drm, bo);
    }
    agx_cdm_stream_destroy(ctx.stream);
    agx_compiler_destroy(ctx.compiler);
    agx_drm_close(ctx.drm);
    std::printf("PASS runtime=%d outputs=%llu scratch_bytes=%llu\n", runtime,
                (unsigned long long)checked, (unsigned long long)released);
}
