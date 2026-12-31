// Measure the effective payload read rate through the same allocator, queue
// and cache policies as inference. The timestamps do not count DRAM bytes.
#include "agx-gemm.h"
#include "bridge.h"
#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <vector>

#define CHECK(x) do { if (!(x)) { std::fprintf(stderr, "check failed at %d: %s\n", __LINE__, #x); std::exit(1); } } while (0)

constexpr unsigned threads = 131072;
constexpr unsigned outputs = threads / 32;
static const char *source = R"(
#version 450
#extension GL_EXT_buffer_reference : require
#extension GL_EXT_shader_explicit_arithmetic_types_int64 : require
#extension GL_KHR_shader_subgroup_arithmetic : require
layout(local_size_x = 256) in;
layout(buffer_reference, std430, buffer_reference_align = 16) readonly buffer Weights { uvec4 v[]; };
layout(buffer_reference, std430, buffer_reference_align = 4) writeonly buffer Out { uint v[]; };
layout(push_constant) uniform Args { uint64_t x, y; uint n, stride; } pc;
void main() {
    uint t = gl_GlobalInvocationID.x;
    Weights w = Weights(pc.x);
    uvec4 a = uvec4(0), b = uvec4(0), c = uvec4(0), d = uvec4(0);
    for (uint i = t; i < pc.n; i += 4u * pc.stride) {
        a ^= w.v[i];
        b ^= w.v[i + pc.stride];
        c ^= w.v[i + 2u * pc.stride];
        d ^= w.v[i + 3u * pc.stride];
    }
    uvec4 s = a ^ b ^ c ^ d;
    uint z = subgroupXor(s.x ^ s.y ^ s.z ^ s.w);
    if (gl_SubgroupInvocationID == 0u) Out(pc.y).v[t / 32u] = z;
}
)";

int main() {
    auto *dev = agx_drm_open(0);
    CHECK(dev);
    auto *compiler = agx_compiler_create(dev);
    auto *stream = agx_cdm_stream_create(dev);
    CHECK(compiler && stream);
    struct Args { uint64_t x, y; uint32_t n, stride; };
    agx_compile_opts opts;
    opts.push_constant_bytes = sizeof(Args);
    const auto *kernel = agx_compiler_compile_glsl(compiler, "agb_checked_read", source, opts);
    CHECK(kernel && kernel->local_size[0] == 256 && !kernel->stats.spills);
    auto *dst = agx_bo_alloc(dev, outputs * 4 + 128, AGX_BO_SLC_PIN | AGX_BO_WRITEBACK, "checksums");
    CHECK(dst && dst->cpu_ptr);
    auto *result = reinterpret_cast<uint32_t *>(dst->cpu_ptr);
    std::puts("policy,mib,trials,median_ns,gb_s,checksums");
    for (auto mib : {64u, 256u, 768u}) {
        for (bool stream_cache : {true, false}) {
            const unsigned bytes = mib << 20;
            const auto flags = (stream_cache ? AGX_BO_SLC_STREAM : AGX_BO_SLC_PIN | AGX_BO_WRITEBACK)
                               | AGX_BO_READONLY;
            auto *bo = agx_bo_alloc(dev, bytes, flags, "read-bench");
            CHECK(bo && bo->cpu_ptr && bool(bo->blood_owner) == agb::runtime);
            auto *input = static_cast<uint32_t *>(bo->cpu_ptr);
            std::vector<uint32_t> expected(outputs);
            uint32_t x = 0x12a67d75u;
            for (unsigned i = 0; i < bytes / 4; ++i) {
                x ^= x << 13; x ^= x >> 17; x ^= x << 5;
                input[i] = x;
                expected[(i / 128) % outputs] ^= x;
            }
            Args args{bo->gpu_va, dst->gpu_va + 64, bytes / 16, threads};
            CHECK(args.n % (4 * threads) == 0);
            std::vector<uint64_t> ns;
            for (int trial = -5; trial < 25; ++trial) {
                for (unsigned i = 0; i < outputs; ++i) result[16 + i] = ~expected[i];
                std::fill_n(result, 16, 0x67c01234u);
                std::fill_n(result + outputs + 16, 16, 0x67c01234u);
                agx_cdm_stream_reset(stream);
                CHECK(agx_cdm_dispatch(stream, kernel, threads / 256, 1, 1, &args, sizeof(args),
                                       AGX_BARRIER_MEMORY_HOST));
                uint64_t gpu_ns = 0;
                CHECK(!agx_cdm_submit(stream, true, &gpu_ns) && gpu_ns);
                CHECK(std::equal(expected.begin(), expected.end(), result + 16));
                for (int i = 0; i < 16; ++i)
                    CHECK(result[i] == 0x67c01234u && result[16 + outputs + i] == 0x67c01234u);
                if (trial >= 0) ns.push_back(gpu_ns);
            }
            std::sort(ns.begin(), ns.end());
            auto median = ns[ns.size() / 2];
            std::printf("%s,%u,%zu,%llu,%.3f,%u\n", stream_cache ? "stream" : "pin", mib, ns.size(),
                        static_cast<unsigned long long>(median), double(bytes) / median, outputs * 30);
            std::fflush(stdout);
            agx_bo_free(dev, bo);
        }
    }
    CHECK(!agx_drm_vm_error(dev));
    agx_bo_free(dev, dst);
    agx_cdm_stream_destroy(stream);
    agx_compiler_destroy(compiler);
    agx_drm_close(dev);
}
