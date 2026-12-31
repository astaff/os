#include "ggml-agx.h"
#include "agx-gemm.h"
#include "bridge.h"

#include <algorithm>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <vector>
#include <thread>

#define CHECK(x) do { if (!(x)) { std::fprintf(stderr, "check failed at %d: %s\n", __LINE__, #x); std::exit(1); } } while (0)

static const char *fill = R"(
#version 450
#extension GL_EXT_buffer_reference : require
#extension GL_EXT_shader_explicit_arithmetic_types_int64 : require
layout(local_size_x = 32) in;
layout(buffer_reference, std430, buffer_reference_align = 4) buffer Out { uint v[]; };
layout(push_constant) uniform Args { uint64_t address; uint step; } pc;
void main() {
    uint i = gl_GlobalInvocationID.x;
    Out(pc.address).v[i] = pc.step * 4099u + i;
}
)";

int main() {
    auto *type = ggml_backend_agx_buffer_type(0);
    CHECK(type);
    auto *buf = ggml_backend_buft_alloc_buffer(type, 4096);
    CHECK(buf && buf->context);
    auto *ctx = static_cast<agx_buffer_ctx *>(buf->context);
    CHECK(bool(ctx->bo->blood_owner) == agb::runtime);
    auto *dev = ctx->dev;
    auto *compiler = agx_compiler_create(dev);
    auto *stream = agx_cdm_stream_create(dev);
    CHECK(stream && compiler);
    agx_compile_opts opts;
    opts.push_constant_bytes = 16;
    const auto *kernel = agx_compiler_compile_glsl(compiler, "agb_test_fill", fill, opts);
    CHECK(kernel && kernel->local_size[0] == 32);
    uint64_t prev = 0;
    std::vector<double> wall;
    for (uint32_t i = 1; i <= 550; ++i) {
        struct { uint64_t address; uint32_t step, pad; } p{ctx->gpu_va, i, 0};
        agx_cdm_stream_reset(stream);
        CHECK(agx_cdm_dispatch(stream, kernel, 32, 1, 1, &p, sizeof(p), AGX_BARRIER_MEMORY_HOST));
        const auto start = std::chrono::steady_clock::now();
        CHECK(!agx_cdm_submit(stream, false, nullptr));
        uint64_t pt = agx_cdm_in_flight_point(stream);
        CHECK(pt > prev);
        prev = pt;
        if (i == 1) {
            agx_drm_sync_all(dev);
            CHECK(!agx_drm_wait_timeline(dev, pt, 0));
            if (agb::runtime && agb::trace) CHECK(agb::stats.host_syncs.load() >= 1);
        }
        CHECK(!agx_cdm_wait(stream));
        const auto stop = std::chrono::steady_clock::now();
        if (i > 50) wall.push_back(std::chrono::duration<double, std::micro>(stop - start).count());
        CHECK(!agx_cdm_in_flight_point(stream));
        auto *data = static_cast<const uint32_t *>(ctx->cpu_ptr);
        for (uint32_t j = 0; j < 1024; ++j) CHECK(data[j] == i * 4099 + j);
    }
    std::sort(wall.begin(), wall.end());
    // Force ring rotation and a dependency on the prior CDM submission.
    // Eight slices of one buffer must survive reuse of the two command rings.
    for (uint32_t burst = 0; burst < 32; ++burst) {
        for (uint32_t slice = 0; slice < 8; ++slice) {
            struct { uint64_t address; uint32_t step, pad; } p{
                ctx->gpu_va + 512 * slice, 551 + 8 * burst + slice, 0};
            agx_cdm_stream_reset(stream);
            CHECK(agx_cdm_dispatch(stream, kernel, 4, 1, 1, &p, sizeof(p), AGX_BARRIER_MEMORY_HOST));
            CHECK(!agx_cdm_submit(stream, false, nullptr));
            CHECK(agx_cdm_in_flight_point(stream) > prev);
            prev = agx_cdm_in_flight_point(stream);
        }
        CHECK(!agx_cdm_wait(stream));
        auto *data = static_cast<const uint32_t *>(ctx->cpu_ptr);
        for (uint32_t j = 0; j < 1024; ++j) {
            CHECK(data[j] == (551 + 8 * burst + j / 128) * 4099 + j % 128);
        }
    }
    // Retire a buffer with outstanding GPU writes. The owner must drain the
    // queue before unbinding it, even when the caller omits an explicit wait.
    CHECK(!agx_cdm_submit_recorded(stream, false, nullptr));
    CHECK(agx_cdm_in_flight_point(stream) > prev);
    std::thread retire([&] { ggml_backend_buffer_free(buf); });
    retire.join();
    CHECK(!agx_drm_wait_timeline(dev, agx_cdm_in_flight_point(stream), 0));
    CHECK(!agx_cdm_wait(stream));
    CHECK(!agx_drm_vm_error(dev));
    agx_cdm_stream_destroy(stream);
    agx_compiler_destroy(compiler);
    std::printf("PASS runtime=%d samples=%zu median_us=%.3f p95_us=%.3f\n",
                agb::runtime, wall.size(), wall[wall.size()/2], wall[wall.size()*95/100]);
}
