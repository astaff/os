// No Blood headers or objects. Link to the installed backend with the
// optional replacement compiler translation unit from aurora27.patch.
#include "agx-cdm.h"
#include "agx-compiler.h"
#include <algorithm>
#include <array>
#include <cstdio>
#include <cstdlib>
#include <string>

static bool test(agx_drm_device *dev, agx_compiler *compiler, agx_cdm_stream *stream,
                 agx_bo *bo, unsigned offset, unsigned words) {
    std::string source = R"(
#version 450
#extension GL_EXT_buffer_reference : require
#extension GL_EXT_shader_explicit_arithmetic_types_int64 : require
layout(local_size_x = 32) in;
layout(buffer_reference, std430, buffer_reference_align = 4) buffer Out { uint v[]; };
layout(push_constant, std430) uniform PC { uint64_t out_addr;
)";
    if (words > 2) source += "uint data[" + std::to_string(words - 2) + "];\n";
    source += "} pc;\nvoid main() { uint i = gl_GlobalInvocationID.x; Out(pc.out_addr).v[i] = i";
    if (words > 2) source += " + pc.data[0] + pc.data[" + std::to_string(words - 3) + "]";
    source += "; }\n";
    agx_compile_opts opts;
    opts.push_constant_bytes = words * 4;
    auto name = "abi_fill_" + std::to_string(words);
    auto *k = agx_compiler_compile_glsl(compiler, name.c_str(), source.c_str(), opts);
    if (!k) {
        std::fprintf(stderr, "Compile failed for %u-byte arguments\n", words * 4);
        return false;
    }
    if (k->push_offset_bytes != offset || k->local_size[0] != 32 ||
        k->local_size[1] != 1 || k->local_size[2] != 1) {
        std::fprintf(stderr, "Unexpected push offset %u (wanted %u) or geometry. Skipped dispatch.\n",
                     k->push_offset_bytes, offset);
        return false;
    }
    constexpr unsigned count = 1024, guard = 128;
    auto *data = static_cast<uint32_t *>(bo->cpu_ptr);
    for (unsigned i = 1; i <= 64; ++i) {
        std::fill_n(data, count + 2 * guard, 0xffffffffu);
        const uint64_t addr = bo->gpu_va + 4 * guard;
        std::array<uint32_t, 16> args{};
        args[0] = uint32_t(addr);
        args[1] = uint32_t(addr >> 32);
        if (words > 2) {
            args[2] = i * 128;
            args[words - 1] = 331 + i;
        }
        agx_cdm_stream_reset(stream);
        if (!agx_cdm_dispatch(stream, k, count / 32, 1, 1, args.data(), words * 4, AGX_BARRIER_MEMORY_HOST) ||
            agx_cdm_submit(stream, true) || agx_drm_vm_error(dev)) return false;
        for (unsigned j = 0; j < count + 2 * guard; ++j) {
            uint32_t want = j < guard || j >= guard + count ? 0xffffffffu
                : j - guard + (words > 2 ? i * 129 + 331 : 0);
            if (data[j] != want) {
                std::fprintf(stderr, "GPU write mismatch at %u, got %u expected %u\n", j, data[j], want);
                return false;
            }
        }
    }
    std::printf("PASS push_bytes=%u offset=%u submits=64 words=%u guards=%u\n",
                words * 4, offset, count, 2 * guard);
    return true;
}

int main(int argc, char **argv) {
    if (argc != 2) return 2;
    unsigned offset = std::atoi(argv[1]);
    auto *dev = agx_drm_open(0);
    if (!dev) return 2;
    auto *compiler = agx_compiler_create(dev);
    auto *stream = agx_cdm_stream_create(dev);
    auto *bo = agx_bo_alloc(dev, 16384, AGX_BO_SLC_PIN, "abi_fill");
    bool ok = compiler && stream && bo;
    for (unsigned words : {2u, 4u, 14u}) {
        if (ok) ok = test(dev, compiler, stream, bo, offset, words);
    }
    if (bo) agx_bo_free(dev, bo);
    if (stream) agx_cdm_stream_destroy(stream);
    if (compiler) agx_compiler_destroy(compiler);
    agx_drm_close(dev);
    return ok ? 0 : 1;
}
