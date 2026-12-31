// Keep one unmodified GGUF matrix and both references resident. Receive
// trusted, local shader source through a pipe. This is a lab tool, not a server.
#include "dispatch.h"
#include "route_check.h"
#include "agx-repack.h"
#include "agx-moe.h"
#include "gguf.h"
#include "ggml-cpu.h"
#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iostream>
#include <random>
#include <string>
#include <vector>

#define CHECK(x) do { if (!(x)) { std::fprintf(stderr, "check failed at %d: %s\n", __LINE__, #x); std::exit(1); } } while (0)
using Clock = std::chrono::steady_clock;

int main(int argc, char **argv) {
    CHECK(argc == 4 && !agb::kernels && agb::runtime);
    const std::string shape = argv[2];
    const bool output = shape == "muse-output";
    const bool query = shape == "muse-query";
    const bool prepared = shape == "muse-pack" || shape == "muse-down" || output || query;
    const bool down = shape == "muse-down";
    const bool dense = shape == "muse" || prepared;
    const bool q4 = shape == "gate4";
    CHECK(dense || q4 || shape == "gate5" || shape == "down5" || shape == "down6");
    const uint32_t m = std::atoi(argv[3]);
    const bool grouped = !dense && !q4 && m >= 32 && m <= 512;
    CHECK(q4 ? (m >= 2 && m <= 4) : (m == 1 || (!dense && (m == 2 || m == 4)) || grouped));
    CHECK(!grouped || !agb::group_experts); // compare against the direct expert path
    const uint32_t bits = (dense || q4) ? 4 : shape == "down6" ? 6 : 5;
    const uint32_t k = dense ? (down ? 19968 : 6656) : (shape == "gate5" || q4) ? 2048 : 512;
    const uint32_t n = output ? 202048 : query ? 4096 : dense ? (down ? 6656 : 19968) : k == 2048 ? 512 : 2048;
    const uint32_t experts = dense ? 1 : 256, slots = dense ? 1 : 8;
    const uint32_t xslots = k == 512 ? slots : 1;
    const uint32_t nx = m * xslots * k, ny = m * slots * n;
    constexpr int guard = 128;
    constexpr float canary = -327680.0f;
    const auto type = (dense || q4) ? GGML_TYPE_Q4_K : bits == 5 ? GGML_TYPE_Q5_K : GGML_TYPE_Q6_K;
    const auto row_bytes = ggml_row_size(type, k);
    const auto bytes = n * row_bytes * experts;
    auto *file = gguf_init_from_file(argv[1], {true, nullptr});
    CHECK(file);
    const char *tensor = output ? "output.weight" : query ? "blk.0.attn_q.weight" :
            dense ? (down ? "blk.0.ffn_down.weight" : "blk.0.ffn_up.weight") :
            q4 ? "blk.0.ffn_gate_exps.weight" :
            shape == "gate5" ? "blk.24.ffn_gate_exps.weight" :
            shape == "down5" ? "blk.0.ffn_down_exps.weight" : "blk.16.ffn_down_exps.weight";
    auto idx = gguf_find_tensor(file, tensor);
    CHECK(idx >= 0 && gguf_get_tensor_type(file, idx) == type && gguf_get_tensor_size(file, idx) == bytes);
    const auto *dims = gguf_get_tensor_ne(file, idx);
    CHECK(dims[0] == k && dims[1] == n && dims[2] == experts && dims[3] == 1);
    std::ifstream input(argv[1], std::ios::binary);
    input.seekg(gguf_get_data_offset(file) + gguf_get_tensor_offset(file, idx));
    std::vector<uint8_t> raw(bytes);
    CHECK(input.read(reinterpret_cast<char *>(raw.data()), bytes));
    gguf_free(file);

    agx_backend_context ctx{};
    ctx.drm = agx_drm_open(0);
    CHECK(ctx.drm);
    ctx.compiler = agx_compiler_create(ctx.drm);
    ctx.stream = agx_cdm_stream_create(ctx.drm);
    CHECK(ctx.compiler && ctx.stream && agx_gemm_init(&ctx));
    auto *w = agx_bo_alloc(ctx.drm, bytes, AGX_BO_SLC_STREAM | AGX_BO_READONLY, "live_w");
    auto *x = agx_bo_alloc(ctx.drm, nx * 4, AGX_BO_SLC_PIN, "live_x");
    auto *y = agx_bo_alloc(ctx.drm, (ny + 2 * guard) * 4, AGX_BO_SLC_PIN, "live_y");
    const bool edge = q4 && std::getenv("AGB_EDGE_IDS");
    const char *fixture = std::getenv("AGB_INPUTS");
    // The Qwen router exposes 8 winners in a view of a 256-column table.
    // Replay that stride and poison the padding so a contiguous read fails.
    const uint32_t stride = (edge || (fixture && !dense)) ? 256 : slots;
    auto *ids = dense ? nullptr : agx_bo_alloc(ctx.drm, m * stride * 4, AGX_BO_SLC_PIN, "live_ids");
    if (ids) std::fill_n(static_cast<uint32_t *>(ids->cpu_ptr), m * stride, UINT32_MAX);
    auto *tmp = prepared ? agb_alloc_tensor(ctx.drm, 65536, 3) : (dense || q4) ? nullptr : agb::scratch(ctx.drm);
    auto *order = grouped ? agb_alloc_tensor(ctx.drm, 32768, 3) : nullptr;
    if (grouped) CHECK(order && (m * slots + m + 258) * 4 <= order->size);
    if (prepared) CHECK(tmp && tmp->size >= (k / 32) * 68);
    const agx_kernel *prepare = nullptr;
    CHECK(w && x && y && (dense || (ids && (tmp || q4))));
    auto *xp = static_cast<float *>(x->cpu_ptr);
    auto *yp = static_cast<float *>(y->cpu_ptr) + guard;
    std::mt19937 rng(4581);
    // Python verifies the digest. Recheck the complete layout and all IDs
    // here before the CPU dot product or the GPU can index model data.
    std::vector<uint32_t> saved_ids;
    if (fixture) {
        CHECK(!edge);
        std::ifstream file(fixture, std::ios::binary);
        uint32_t header[5] = {};
        CHECK(file.read(reinterpret_cast<char *>(header), sizeof(header)));
        CHECK(header[0] == 0x31424741 && header[1] == k && header[2] == xslots &&
              header[3] == m && header[4] == (dense ? 0 : slots));
        CHECK(file.read(reinterpret_cast<char *>(xp), nx * sizeof(float)));
        for (uint32_t i = 0; i < nx; ++i) CHECK(std::isfinite(xp[i]));
        if (!dense) {
            saved_ids.resize(slots * m);
            CHECK(file.read(reinterpret_cast<char *>(saved_ids.data()), slots * m * sizeof(uint32_t)));
            for (auto id : saved_ids) CHECK(id < experts);
        }
        CHECK(file.peek() == std::char_traits<char>::eof() && file.eof());
    } else {
        for (uint32_t i = 0; i < nx; ++i) xp[i] = std::uniform_real_distribution<float>(-1, 1)(rng);
    }
    std::vector<double> ref(ny, 0.0);
    if (q4) {
        CHECK(agx_repack_q4_k_pack(raw.data(), w->cpu_ptr, k, n, experts));
        auto *route = static_cast<uint32_t *>(ids->cpu_ptr);
        std::vector<float> row(k);
        for (uint32_t r = 0; r < slots * m; ++r) {
            auto &id = route[(r / slots) * stride + r % slots];
            id = fixture ? saved_ids[r] : (r * 37 + 17) % experts;
            if (edge) {
                id = r % slots == 0 ? UINT32_MAX : r % slots == 1 ? 255 : r % slots;
                if (id == UINT32_MAX) continue;
            }
            const auto *a = xp + (r / slots) * k;
            for (uint32_t i = 0; i < n; ++i) {
                ggml_get_type_traits(type)->to_float(raw.data() + (id * n + i) * row_bytes, row.data(), k);
                for (uint32_t j = 0; j < k; ++j) ref[r * n + i] += double(row[j]) * a[j];
            }
        }
    } else if (dense) {
        CHECK(agx_repack_q4_k_pack(raw.data(), w->cpu_ptr, k, n, 1));
        std::vector<float> row(k);
        for (uint32_t i = 0; i < n; ++i) {
            ggml_get_type_traits(type)->to_float(raw.data() + i * row_bytes, row.data(), k);
            for (uint32_t j = 0; j < k; ++j) ref[i] += double(row[j]) * xp[j];
        }
    } else {
        std::memcpy(w->cpu_ptr, raw.data(), bytes);
        auto *route = static_cast<uint32_t *>(ids->cpu_ptr);
        auto *cpu = ggml_get_type_traits_cpu(type);
        CHECK(cpu && cpu->vec_dot);
        auto *q8 = ggml_get_type_traits_cpu(cpu->vec_dot_type);
        CHECK(q8 && q8->from_float);
        std::vector<uint8_t> q(ggml_row_size(cpu->vec_dot_type, k));
        for (uint32_t r = 0; r < slots * m; ++r) {
            auto &id = route[(r / slots) * stride + r % slots];
            id = fixture ? saved_ids[r] : grouped ? rng() % experts : (r * 37 + 17) % experts;
            auto start = xp + (r / slots * xslots + r % xslots) * k;
            q8->from_float(start, q.data(), k);
            for (uint32_t i = 0; i < n; ++i) {
                float value = 0;
                cpu->vec_dot(k, &value, 0, raw.data() + (id * n + i) * row_bytes, 0, q.data(), 0, 1);
                ref[r * n + i] = value;
            }
        }
    }
    double norm = 0;
    for (double v : ref) norm += v * v;
    CHECK(norm > 0);
    agb::Push args{w->gpu_va, x->gpu_va, y->gpu_va + 4 * guard, ids ? ids->gpu_va : 0,
                   n, experts, slots, stride, xslots};
    agx_gemm_desc d{};
    d.w_va = args.w; d.x_va = args.x; d.y_va = args.y; d.K = k; d.N = n;
    d.layout = AGX_WEIGHT_Q4_K_PLANAR;
    d.post_barrier = AGX_BARRIER_MEMORY_HOST;
    ggml_backend_buffer buffers[4]{};
    agx_buffer_ctx bindings[4]{};
    auto bind = [&](int i, ggml_tensor *tensor, agx_bo *bo, size_t off) {
        auto &b = bindings[i];
        b.dev = ctx.drm;
        b.bo = bo;
        b.cpu_ptr = bo->cpu_ptr;
        b.gpu_va = bo->gpu_va;
        b.size = bo->size;
        b.is_repacked = i == 0;
        CHECK(ggml_nbytes(tensor) + off <= b.size);
        buffers[i].context = &b;
        buffers[i].size = b.size;
        tensor->buffer = &buffers[i];
        tensor->data = static_cast<char *>(b.cpu_ptr) + off;
    };
    agx_moe_runner *moe = nullptr;
    ggml_context *holder = nullptr;
    ggml_tensor *dst = nullptr;
    if (q4) {
        moe = agx_moe_create(ctx.drm, ctx.compiler);
        holder = ggml_init({65536, nullptr, true});
        CHECK(moe && holder);
        auto *wt = ggml_new_tensor_3d(holder, type, k, n, experts);
        auto *xt = ggml_new_tensor_3d(holder, GGML_TYPE_F32, k, 1, m);
        auto *it = ggml_new_tensor_2d(holder, GGML_TYPE_I32, stride, m);
        if (stride != slots) it = ggml_view_2d(holder, it, slots, m, stride * 4, 0);
        dst = ggml_mul_mat_id(holder, wt, xt, it);
        bind(0, wt, w, 0);
        bind(1, xt, x, 0);
        bind(2, it, ids, 0);
        bind(3, dst, y, 4 * guard);
    }
    // The reference recorder uses the installed policy in this process.
    // A candidate can change activation packing and its consumers together.
    const bool needs_pack = !dense && !q4;
    const agx_kernel *pack = nullptr;
    std::string cached_pack;
    const int repeats = dense || grouped ? 1 : 8;
    unsigned rows = 0;
    auto measure = [&](const agx_kernel *kernel) {
        agx_cdm_stream_reset(ctx.stream);
        for (int step = 0; step < repeats; ++step) {
            auto post = step + 1 == repeats ? AGX_BARRIER_MEMORY_HOST : AGX_BARRIER_WEAK_WFI;
            if (dense) {
                if (kernel) {
                    auto dot = args;
                    if (prepared) {
                        auto prep = args;
                        prep.y = tmp->gpu_va;
                        CHECK(agx_cdm_barrier_usc(ctx.stream));
                        CHECK(agx_cdm_dispatch(ctx.stream, prepare, (k / 32 + 127) / 128, 1, 1,
                                               &prep, sizeof(prep), AGX_BARRIER_NONE));
                        CHECK(agx_cdm_barrier_usc(ctx.stream));
                        dot.x = prep.y;
                    }
                    CHECK(agx_cdm_dispatch(ctx.stream, kernel, n / 32, 1, 1, &dot, sizeof(dot), post));
                } else {
                    CHECK(agx_gemm_dispatch(&ctx, ctx.stream, d));
                }
            } else if (q4) {
                if (kernel) {
                    CHECK(n % rows == 0);
                    CHECK(agx_cdm_dispatch(ctx.stream, kernel, n / rows, slots, m, &args, sizeof(args), post));
                } else {
                    CHECK(agx_moe_dispatch_mul_mat_id(moe, ctx.stream, dst, post));
                }
            } else if (kernel) {
                // Same read/write and visibility edges as the production recorder.
                agb::Push prep{};
                prep.x = x->gpu_va;
                prep.y = tmp->gpu_va;
                prep.n = nx / 256;
                CHECK(prep.n * 260 <= tmp->size && agx_cdm_barrier_usc(ctx.stream));
                if (grouped) {
                    auto keys = args;
                    keys.y = order->gpu_va;
                    keys.n = m * slots;
                    CHECK(agx_cdm_dispatch(ctx.stream, prepare, 1, 1, 1, &keys, sizeof(keys), AGX_BARRIER_NONE));
                }
                CHECK(agx_cdm_dispatch(ctx.stream, pack, (prep.n + 3) / 4, 1, 1,
                                       &prep, sizeof(prep), AGX_BARRIER_NONE));
                CHECK(agx_cdm_barrier_usc(ctx.stream));
                auto dot = args;
                dot.x = tmp->gpu_va;
                if (grouped) {
                    dot.ids = order->gpu_va;
                    dot.stride = m * slots;
                }
                CHECK(agx_cdm_dispatch(ctx.stream, kernel, (n + rows - 1) / rows,
                                       grouped ? m + 256 : slots, grouped ? 1 : m, &dot, sizeof(dot), post));
            } else {
                CHECK(agb::record(ctx.compiler, ctx.stream, post, args, bits, k, m, 4, tmp));
            }
        }
        uint64_t ns = 0;
        const int submit = agx_cdm_submit(ctx.stream, true, &ns);
        if (submit) std::fprintf(stderr, "GPU submit or wait error %d\n", submit);
        CHECK(!submit);
        if (!ns) {
            CHECK(!agx_drm_vm_error(ctx.drm));
            std::fprintf(stderr, "No timestamp for completed %s submission\n", kernel ? "candidate" : "stock");
        }
        return ns / (1000.0 * repeats);
    };
    measure(nullptr);
    std::vector<float> stock(yp, yp + ny);
    if (!dense && !q4) for (uint32_t i = 0; i < ny; ++i) CHECK(stock[i] == ref[i]);
    std::cout << (!fixture ? "READY" : dense ? "CAPTURED" : "STRIDED")
              << (needs_pack ? "+PACK" : "") << std::endl;
    size_t len;
    unsigned groups, serial = 0;
    // Bound code-cache lifetime even in an interactive session.
    while (serial < 64 && std::cin >> groups >> rows >> len) {
        CHECK(groups && groups <= 16 && rows && rows <= 128);
        if (dense) CHECK(rows == 32);
        else if (grouped) CHECK(rows == 8 * groups);
        else if (q4) CHECK(rows == groups || rows == 2 * groups);
        else CHECK(rows == groups || rows == 2 * groups || rows == 4 * groups);
        CHECK(len > 0 && len < (needs_pack ? 32768u : 16384u) && std::cin.get() == '\n');
        std::string source(len, ' ');
        CHECK(std::cin.read(source.data(), len));
        char name[64];
        std::snprintf(name, sizeof(name), "blood_live_%u_g%u", ++serial, groups);
        agx_compile_opts opts;
        opts.push_constant_bytes = sizeof(args);
        auto begin = Clock::now();
        if (needs_pack) {
            const std::string marker = "\n// end activation pack\n";
            auto pos = source.find(marker);
            CHECK(pos > 0 && pos < 16384 && source.size() > pos + marker.size());
            auto code = source.substr(0, pos);
            source.erase(0, pos + marker.size());
            CHECK(source.size() < 16384);
            if (code != cached_pack) {
                const auto *next = agx_compiler_compile_glsl(ctx.compiler, (std::string(name) + "_pack").c_str(),
                                                             code.c_str(), opts);
                if (!next || next->local_size[0] != 128 || next->local_size[1] != 1 ||
                    next->local_size[2] != 1 || next->stats.spills || next->stats.fills ||
                    next->stats.nr_gprs_32 > AGX_HOT_GPR32_BUDGET) {
                    std::cout << "REJECT" << std::endl;
                    continue;
                }
                pack = next;
                cached_pack = code;
            }
        }
        if (prepared || grouped) {
            const std::string marker = "\n// end producer\n";
            auto pos = source.find(marker);
            CHECK(pos != std::string::npos);
            prepare = agx_compiler_compile_glsl(ctx.compiler, (std::string(name) + "_prepare").c_str(),
                                                source.substr(0, pos).c_str(), opts);
            source.erase(0, pos + marker.size());
            if (!prepare || prepare->local_size[0] != (grouped ? 256u : 128u) || prepare->local_size[1] != 1 ||
                prepare->local_size[2] != 1 || prepare->stats.spills || prepare->stats.fills ||
                prepare->stats.nr_gprs_32 > AGX_HOT_GPR32_BUDGET) {
                std::cout << "REJECT" << std::endl;
                continue;
            }
        }
        const auto *kernel = agx_compiler_compile_glsl(ctx.compiler, name, source.c_str(), opts);
        auto compile_ms = std::chrono::duration<double, std::milli>(Clock::now() - begin).count();
        if (!kernel || kernel->local_size[0] != 32 * groups || kernel->local_size[1] != 1 ||
            kernel->local_size[2] != 1 || kernel->stats.spills || kernel->stats.fills ||
            kernel->stats.nr_gprs_32 > AGX_HOT_GPR32_BUDGET) {
            std::cout << "REJECT" << std::endl;
            continue;
        }
        std::fill_n(yp - guard, ny + 2 * guard, canary);
        // A missing producer write must not inherit the preceding reference.
        if (needs_pack) {
            CHECK(tmp && tmp->cpu_ptr);
            std::memset(tmp->cpu_ptr, 0xa5, tmp->size);
        }
        if (grouped) std::fill_n(static_cast<uint32_t *>(order->cpu_ptr), m * slots + m + 258, UINT32_MAX);
        measure(kernel);
        if (grouped) {
            const auto *codes = static_cast<uint32_t *>(order->cpu_ptr);
            const auto *route = static_cast<uint32_t *>(ids->cpu_ptr);
            CHECK(check_routes(codes, route, stride, m));
            CHECK(codes[m * slots + 1 + codes[m * slots]] == UINT32_MAX);
        }
        for (int i = 0; i < guard; ++i) CHECK(yp[i - guard] == canary && yp[ny + i] == canary);
        int diffs = 0;
        double error = 0, worst = 0;
        for (uint32_t i = 0; i < ny; ++i) {
            CHECK(std::isfinite(yp[i]) && yp[i] != canary);
            diffs += yp[i] != stock[i];
            worst = std::max(worst, std::abs(double(yp[i]) - stock[i]));
            error += (yp[i] - ref[i]) * (yp[i] - ref[i]);
        }
        std::vector<double> a, b;
        // Only complete pairs can enter the timing sample. Missing firmware
        // timestamps do not excuse a failed submit, wait, VM or data check.
        unsigned missing = 0;
        for (int i = -4; i < 21;) {
            bool swap = (rng() & 1) == 0;
            double t0 = measure(swap ? kernel : nullptr);
            double t1 = measure(swap ? nullptr : kernel);
            if (!t0 || !t1) {
                CHECK(++missing <= 3);
                continue;
            }
            if (i++ < 0) continue;
            a.push_back(swap ? t1 : t0);
            b.push_back(swap ? t0 : t1);
        }
        std::sort(a.begin(), a.end());
        std::sort(b.begin(), b.end());
        std::printf("RESULT %.3f %.3f %.3f %u %d %.9g %.9g %u\n", compile_ms, a[10], b[10],
                    unsigned(kernel->stats.nr_gprs_32), diffs, worst, std::sqrt(error / norm), missing);
        std::fflush(stdout);
    }
    CHECK(!agx_drm_vm_error(ctx.drm));
    for (auto *bo : {w, x, y, ids, tmp, order}) if (bo) agx_bo_free(ctx.drm, bo);
    if (holder) ggml_free(holder);
    if (moe) agx_moe_destroy(moe);
    agx_gemm_cleanup(&ctx);
    agx_cdm_stream_destroy(ctx.stream);
    agx_compiler_destroy(ctx.compiler);
    agx_drm_close(ctx.drm);
}
