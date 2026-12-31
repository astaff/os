// GPU timestamps for individual, interleaved variants. Independent references
// use ggml's dequantizer and a double dot for dense weights. For experts
// use the ARM CPU's quantization and exact implementation of vec_dot.
#include "dispatch.h"
#include "route_check.h"
#include "ggml-cpu.h"
#include "agx-repack.h"
#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <random>
#include <vector>

#define CHECK(x) do { if (!(x)) { std::fprintf(stderr, "check failed at %d: %s\n", __LINE__, #x); std::exit(1); } } while (0)
using Clock = std::chrono::steady_clock;
extern "C" void ggml_vec_swiglu_f32(int n, float *y, const float *x, const float *g);

// Call the same NEON implementation as the fallback. In particular, changing
// where the polynomial is rounded can affect downstream routing decisions.
static void swiglu_test(agx_backend_context &ctx) {
    constexpr int n = 512 * 512, guard = 128;
    constexpr float canary = -132478.0f;
    auto *g = agx_bo_alloc(ctx.drm, 4 * n, AGX_BO_SLC_PIN, "gate");
    auto *u = agx_bo_alloc(ctx.drm, 4 * n, AGX_BO_SLC_PIN, "up");
    auto *y = agx_bo_alloc(ctx.drm, 4 * (n + 2 * guard), AGX_BO_SLC_PIN, "output");
    CHECK(g && u && y);
    auto *gate = static_cast<float *>(g->cpu_ptr);
    auto *up = static_cast<float *>(u->cpu_ptr);
    auto *out = static_cast<float *>(y->cpu_ptr) + guard;
    std::vector<float> ref(n);
    std::mt19937 gen(4512);
    for (int i = 0; i < n; ++i) {
        float range = i < n / 2 ? 4.0f : 60.0f;
        gate[i] = std::uniform_real_distribution<float>(-range, range)(gen);
        up[i] = std::uniform_real_distribution<float>(-1, 1)(gen);
    }
    gate[0] = 0.0f;
    gate[1] = -0.0f;
    ggml_vec_swiglu_f32(n, ref.data(), gate, up);
    std::fill_n(out - guard, n + 2 * guard, canary);
    agb::Push args{g->gpu_va, u->gpu_va, y->gpu_va + 4 * guard, 0, 512, 0, 0, 0, 0};
    agx_cdm_stream_reset(ctx.stream);
    CHECK(agb::swiglu(ctx.compiler, ctx.stream, args, n / 512));
    CHECK(!agx_cdm_submit(ctx.stream, true, nullptr));
    for (int i = 0; i < guard; ++i) CHECK(out[i - guard] == canary && out[n + i] == canary);
    int errors = 0;
    for (int i = 0; i < n; ++i) {
        if (out[i] != ref[i] && ++errors < 4) {
            std::fprintf(stderr, "SwiGLU gate=%a up=%a CPU=%a GPU=%a\n", gate[i], up[i], ref[i], out[i]);
        }
    }
    std::fprintf(stderr, "SwiGLU differences vs ARM %d/%d\n", errors, n);
    CHECK(!errors);
    for (auto *bo : {g,u,y}) agx_bo_free(ctx.drm, bo);
}

// Two distinct Q5_K weights share x and ids. Swap adjacent rows in the
// second weight so an accidental duplicate of either dispatch is visible.
// The independently computed ARM reference for output i is now ref[i ^ 1].
static void paired_test(agx_backend_context &ctx, const agb::Push &p, agx_bo *tmp,
                        const std::vector<uint8_t> &raw, const std::vector<double> &ref, float *out) {
    constexpr unsigned k = 2048, n = 512, stride = 8 * n, guard = 128;
    constexpr float canary = -132478.0f;
    CHECK(p.n == n && p.slots == 8 && p.stride == 256 && p.xslots == 1);
    CHECK(ref.size() >= 4 * stride && tmp->size >= 4 * 8 * 260);
    auto *w = agx_bo_alloc(ctx.drm, raw.size(), AGX_BO_SLC_STREAM | AGX_BO_READONLY, "probe_w2");
    auto *y = agx_bo_alloc(ctx.drm, 4 * (4 * stride + 2 * guard), AGX_BO_SLC_PIN, "probe_y2");
    CHECK(w && y);
    const size_t bytes = ggml_row_size(GGML_TYPE_Q5_K, k);
    CHECK(raw.size() == bytes * n * 256);
    for (size_t i = 0; i < raw.size() / bytes; ++i) {
        std::memcpy(static_cast<uint8_t *>(w->cpu_ptr) + bytes * i, raw.data() + bytes * (i ^ 1), bytes);
    }
    auto *peer = static_cast<float *>(y->cpu_ptr) + guard;
    auto p2 = p;
    p2.w = w->gpu_va;
    p2.y = y->gpu_va + 4 * guard;
    std::mt19937 rng(2329);
    for (uint32_t m : {1u, 2u, 3u, 4u}) {
        const uint32_t outputs = m * stride;
        const auto groups = agb::plan(5, k, n, m);
        CHECK(groups);
        std::vector<uint64_t> separate, fused;
        // This non-owning descriptor restricts the producer and both readers
        // to the first token of the page, forcing scratch reuse after each.
        agx_bo page{};
        page.gpu_va = tmp->gpu_va;
        page.size = 8 * 260;
        for (int i = -3; i < 21; ++i) {
            bool paired = (rng() & 1) != 0;
            for (int turn = 0; turn < 2; ++turn, paired = !paired) {
                for (auto *ptr : {out, peer}) std::fill_n(ptr - guard, outputs + 2 * guard, canary);
                auto *buf = i == -3 ? &page : tmp;
                agx_cdm_stream_reset(ctx.stream);
                if (paired) {
                    CHECK(agb::record(ctx.compiler, ctx.stream, AGX_BARRIER_MEMORY_HOST, p, 5, k, m,
                                      groups, buf, p2.w, p2.y));
                } else {
                    CHECK(agb::record(ctx.compiler, ctx.stream, AGX_BARRIER_NONE, p, 5, k, m, groups, buf));
                    CHECK(agb::record(ctx.compiler, ctx.stream, AGX_BARRIER_MEMORY_HOST, p2, 5, k, m, groups, buf));
                }
                uint64_t ns = 0;
                CHECK(!agx_cdm_submit(ctx.stream, true, &ns) && ns);
                if (i >= 0) (paired ? fused : separate).push_back(ns);
                for (unsigned j = 0; j < guard; ++j) {
                    for (auto *ptr : {out, peer}) CHECK(ptr[int(j) - int(guard)] == canary && ptr[outputs+j] == canary);
                }
                for (unsigned j = 0; j < outputs; ++j) {
                    CHECK(out[j] == ref[j] && peer[j] == ref[j ^ 1]);
                }
            }
        }
        std::sort(separate.begin(), separate.end());
        std::sort(fused.begin(), fused.end());
        std::fprintf(stderr, "PAIR m=%u outputs=%u trials=24 separate_us=%.3f paired_us=%.3f\n",
                     m, 2 * outputs, separate[10] / 1000., fused[10] / 1000.);
    }
    agx_bo_free(ctx.drm, w);
    agx_bo_free(ctx.drm, y);
}

struct Shape { uint32_t bits, k, n, m; bool projection = false; };
struct Variant {
    uint32_t groups;
    std::vector<double> samples;
    double compile_us{}, rel{}, cosine{}, max_abs{};
    int gprs{};
    double max_stock{}, rel_stock{};
};

static void run(agx_backend_context &ctx, Shape shape) {
    const auto [bits, k, n, m, projection] = shape;
    const bool dense = bits == 4;
    const uint32_t experts = dense || projection ? 1 : 256, slots = dense || projection ? 1 : 8;
    const uint32_t xslots = !dense && k == 512 ? slots : 1;
    const uint32_t stride = m == 1 ? slots : 256;
    const auto type = dense ? GGML_TYPE_Q4_K : bits == 5 ? GGML_TYPE_Q5_K : GGML_TYPE_Q6_K;
    const auto *traits = ggml_get_type_traits(type);
    const size_t row_bytes = ggml_row_size(type, k), weight_bytes = row_bytes * n * experts;
    const size_t nx = k * m * xslots, ny = n * m * slots;
    const size_t guard = 128;
    std::vector<uint8_t> raw(weight_bytes);
    std::mt19937 gen(40192);
    for (size_t i = 0; i < raw.size(); i += 4) {
        uint32_t word = gen();
        std::memcpy(raw.data() + i, &word, 4);
    }
    for (size_t offset = 0; offset < weight_bytes; offset += ggml_type_size(type)) {
        auto *block = raw.data() + offset;
        auto d = ggml_fp32_to_fp16((1 + gen()%127) * (bits == 6 ? 0.000001f : 0.000004f));
        if (bits == 6 && (gen() & 1)) d ^= 0x8000;
        std::memcpy(block + (bits == 6 ? 208 : 0), &d, 2);
        if (bits != 6) {
            auto dm = ggml_fp32_to_fp16((1 + gen()%127) * 0.00003f);
            if (std::getenv("PROBE_DOT_ONLY")) dm = 0;
            if (std::getenv("PROBE_BIAS_ONLY")) std::memset(block, 0, 2);
            std::memcpy(block + 2, &dm, 2);
        }
    }
    auto *w = agx_bo_alloc(ctx.drm, weight_bytes, AGX_BO_SLC_STREAM | AGX_BO_READONLY, "probe_w");
    auto *x = agx_bo_alloc(ctx.drm, nx * 4, AGX_BO_SLC_PIN, "probe_x");
    auto *y = agx_bo_alloc(ctx.drm, (ny + guard * 2) * 4, AGX_BO_SLC_PIN, "probe_y");
    auto *ids = agx_bo_alloc(ctx.drm, m * stride * 4, AGX_BO_SLC_PIN, "probe_ids");
    // Force the last two expert cases to recycle their scratch VA and
    // execute short final chunks. A 16 KiB page holds 7 gate or 3 down tokens.
    const bool grouped = !dense && !projection && m >= 64;
    const bool chunked = !dense && m > 3 && !grouped;
    auto *tmp = dense ? nullptr : chunked
        ? agx_bo_alloc(ctx.drm, 16384, AGX_BO_SLC_PIN, "probe_page") : agb::scratch(ctx.drm);
    CHECK(w && x && y && ids && (dense || tmp));
    if (chunked) CHECK(tmp->size == 16384);
    if (dense) {
        agx_repack_tensor_info desc{};
        agx_repack_describe(type, k, n, 1, 1, &desc);
        CHECK(desc.total_bytes == weight_bytes);
        CHECK(agx_repack_q4_k_pack(raw.data(), w->cpu_ptr, k, n, 1));
    } else {
        std::memcpy(w->cpu_ptr, raw.data(), weight_bytes);
    }
    auto *xp = static_cast<float *>(x->cpu_ptr);
    auto *yp = static_cast<float *>(y->cpu_ptr) + guard;
    auto *route = static_cast<uint32_t *>(ids->cpu_ptr);
    for (size_t i = 0; i < nx; ++i) xp[i] = std::uniform_real_distribution<float>(-1, 1)(gen);
    if (!dense && m > 1) {
        std::fill_n(xp, 256, 0.0f);
        xp[256] = 2.2230098247528076f;
        xp[257] = -0.0962720736861229f; // rounds differently if ARM FMLA is split
        xp[258] = -xp[256];
    }
    std::fill_n(route, m * stride, 191);
    for (uint32_t i = 0; i < m; ++i) {
        for (uint32_t s = 0; s < slots; ++s) route[i * stride + s] = (s * 37 + 51 * i) % experts;
    }
    if (experts > 1) route[slots - 1] = 255;
    if (m > 1 && experts > 1) {
        route[stride] = UINT32_MAX;
        route[stride + 2] = 256;
        route[stride + 3] = route[stride + 4];
    }
    if (grouped) {
        // Exercise a skipped slot, duplicate and the last legal expert in
        // the final short chunk as well as the first full one.
        auto *last = route + (m - 1) * stride;
        last[0] = UINT32_MAX;
        last[1] = 256;
        last[2] = last[3] = 255;
        // Force a long run of one valid and one skipped expert. Make a
        // second full chunk all-invalid to exercise an empty valid prefix.
        for (uint32_t i = 3; i < 50; ++i) {
            std::fill_n(route + i * stride, slots, i < 40 ? 255u : UINT32_MAX);
        }
        if (k == 512 && m > 1024) {
            for (uint32_t i = 512; i < 1024; ++i) std::fill_n(route + i * stride, slots, UINT32_MAX);
        }
    }
    std::vector<double> ref(ny);
    std::vector<float> row(k);
    auto *cpu = ggml_get_type_traits_cpu(type);
    CHECK(cpu && cpu->vec_dot);
    auto *q8 = ggml_get_type_traits_cpu(cpu->vec_dot_type);
    CHECK(q8 && q8->from_float);
    std::vector<uint8_t> quant(ggml_row_size(cpu->vec_dot_type, k));
    for (uint32_t i = 0; i < m; ++i) {
        for (uint32_t s = 0; s < slots; ++s) {
            auto id = route[i * stride + s];
            if (id >= experts) continue;
            auto *activation = xp + (i * xslots + s % xslots) * k;
            if (!dense) q8->from_float(activation, quant.data(), k);
            for (uint32_t r = 0; r < n; ++r) {
                const auto *block = raw.data() + (id * n + r) * row_bytes;
                if (!dense) {
                    float value = 0;
                    cpu->vec_dot(k, &value, 0, block, 0, quant.data(), 0, 1);
                    ref[(i * slots + s) * n + r] = value;
                    continue;
                }
                traits->to_float(block, row.data(), k);
                double sum = 0;
                for (uint32_t j = 0; j < k; ++j) sum += double(row[j]) * activation[j];
                ref[(i * slots + s) * n + r] = sum;
            }
        }
    }
    agb::Push p{w->gpu_va, x->gpu_va, y->gpu_va + guard * 4, ids->gpu_va, n, experts, slots, stride, xslots};
    if (projection) {
        p.ids = 0;
        p.stride = 0;
        CHECK(agb::projection(p, bits) && agb::plan(bits, k, n, m));
    }
    if (!projection && bits == 5 && k == 2048 && m == 9) paired_test(ctx, p, tmp, raw, ref, yp);
    if (grouped) {
        const auto width = agb::plan(40 + bits, k, n, m);
        const uint32_t limit = k == 512 ? 512 : 1024;
        CHECK(width && agb::group_experts && tmp->size >= agb_grouped_bytes() && m > limit);
        const uint32_t first = (m - 1) / limit * limit;
        const uint32_t tail = m - first;
        auto *indices = reinterpret_cast<uint32_t *>(static_cast<uint8_t *>(tmp->cpu_ptr) + agb_scratch_bytes());
        constexpr float sentinel = -132478.0f;
        for (unsigned trial = 0; trial < 3; ++trial) {
            std::fill_n(yp - guard, ny + 2 * guard, sentinel);
            agx_cdm_stream_reset(ctx.stream);
            CHECK(agb::record(ctx.compiler, ctx.stream, AGX_BARRIER_MEMORY_HOST, p, bits, k, m, width, tmp));
            CHECK(!agx_cdm_submit(ctx.stream, true, nullptr));
            for (size_t i = 0; i < guard; ++i) CHECK((yp - guard)[i] == sentinel && yp[ny + i] == sentinel);
            for (size_t i = 0; i < ny; ++i) CHECK(yp[i] != sentinel && double(yp[i]) == ref[i]);
            CHECK(check_routes(indices, route + first * stride, stride, tail));
        }
        std::fprintf(stderr, "GROUP bits=%u k=%u n=%u m=%u chunks=%u outputs=%zu trials=3\n",
                     bits, k, n, m, first / limit + 1, ny);
        for (auto *bo : {tmp,w,x,y,ids}) agx_bo_free(ctx.drm, bo);
        return;
    }
    std::vector<Variant> variants;
    if (dense) variants.push_back({0, {}});
    for (uint32_t groups : {1u, 2u, 4u, 8u, 16u}) {
        if (!dense && groups > 8) continue;
        auto start = Clock::now();
        auto *kernel = agb::compile(ctx.compiler, bits, k, groups);
        CHECK(kernel);
        auto us = std::chrono::duration<double, std::micro>(Clock::now() - start).count();
        variants.push_back({groups, {}, us, 0, 0, 0, int(kernel->stats.nr_gprs_32)});
    }
    const uint32_t repeats = chunked ? 2 : dense && weight_bytes > 100000000 ? 1 : dense && weight_bytes > 50000000 ? 4 : 16;
    const float canary = -132478.0f;
    std::vector<float> stock(ny);
    for (int round = -4; round < 21; ++round) {
        if (round != -4) std::shuffle(variants.begin(), variants.end(), gen);
        for (auto &v : variants) {
            if (round == -4) std::fill_n(yp - guard, ny + guard * 2, canary);
            agx_cdm_stream_reset(ctx.stream);
            for (uint32_t i = 0; i < repeats; ++i) {
                auto post = i + 1 == repeats ? AGX_BARRIER_MEMORY_HOST : AGX_BARRIER_WEAK_WFI;
                if (v.groups) {
                    if (dense) {
                        CHECK(agb::launch(ctx.compiler, ctx.stream, post, p, bits, k, m, v.groups));
                    } else {
                        CHECK(agb::record(ctx.compiler, ctx.stream, post, p, bits, k, m, v.groups, tmp));
                    }
                } else {
                    agx_gemm_desc d{};
                    d.w_va = p.w; d.x_va = p.x; d.y_va = p.y;
                    d.K = k; d.N = n; d.layout = AGX_WEIGHT_Q4_K_PLANAR; d.post_barrier = post;
                    CHECK(agx_gemm_dispatch(&ctx, ctx.stream, d));
                }
            }
            uint64_t ns = 0;
            CHECK(!agx_cdm_submit(ctx.stream, true, &ns) && ns);
            if (round >= 0) v.samples.push_back(double(ns) / repeats);
            if (round != -4 && !chunked) continue;
            for (size_t i = 0; i < guard; ++i) CHECK(yp[ptrdiff_t(i) - ptrdiff_t(guard)] == canary && yp[ny + i] == canary);
            double err = 0, rr = 0, yy = 0, ry = 0, stock_err = 0;
            if (!v.groups) std::copy_n(yp, ny, stock.begin());
            for (size_t i = 0; i < ny; ++i) {
                CHECK(std::isfinite(yp[i]) && yp[i] != canary);
                if (route[(i/n/slots)*stride + (i/n%slots)] >= experts) CHECK(yp[i] == 0);
                double delta = yp[i] - ref[i];
                err += delta * delta;
                if (dense) {
                    double diff = double(yp[i]) - stock[i];
                    stock_err += diff * diff;
                    v.max_stock = std::max(v.max_stock, std::abs(diff));
                }
                rr += ref[i] * ref[i];
                yy += double(yp[i]) * yp[i];
                ry += ref[i] * yp[i];
                v.max_abs = std::max(v.max_abs, std::abs(delta));
            }
            v.rel_stock = std::sqrt(stock_err / rr);
            v.rel = std::sqrt(err / rr);
            v.cosine = ry / std::sqrt(rr * yy);
            CHECK(rr > 0 && yy > 0 && std::isfinite(v.rel));
            if (v.rel > (dense ? 0.005 : 0.0)) {
                std::fprintf(stderr, "Q%u K=%u N=%u M=%u g=%u rel=%.6g cos=%.9g max=%.6g stock=%.6g rel_stock=%.6g\n",
                             bits,k,n,m,v.groups,v.rel,v.cosine,v.max_abs,v.max_stock,v.rel_stock);
                std::exit(2);
            }
        }
    }
    std::sort(variants.begin(), variants.end(), [](const auto &a, const auto &b) { return a.groups < b.groups; });
    for (auto &v : variants) {
        std::sort(v.samples.begin(), v.samples.end());
        double ns = v.samples[10];
        std::printf("%u,%u,%u,%u,%u,%u,%d,%.2f,%.3f,%.3f,%.3f,%.2f,%.6g,%.10f,%.6g,%.6g,%.6g,%u\n",
                    bits,k,n,m,v.groups,repeats,v.gprs,v.compile_us,
                    v.samples[2]/1000,ns/1000,v.samples[18]/1000,
                    double(row_bytes*n*slots*m)/ns,v.rel,v.cosine,v.max_abs,v.max_stock,v.rel_stock,slots);
    }
    std::fflush(stdout);
    if (tmp) agx_bo_free(ctx.drm, tmp);
    for (auto *bo : {w,x,y,ids}) agx_bo_free(ctx.drm, bo);
}

int main(int argc, char **argv) {
    ggml_cpu_init();
    CHECK(!agb::kernels);
    agx_backend_context ctx{};
    ctx.drm = agx_drm_open(0);
    CHECK(ctx.drm);
    ctx.compiler = agx_compiler_create(ctx.drm);
    ctx.stream = agx_cdm_stream_create(ctx.drm);
    CHECK(ctx.compiler && ctx.stream && agx_gemm_init(&ctx));
    if (argc == 1 || atoi(argv[1]) == 32) swiglu_test(ctx);
    puts("bits,K,N,M,groups,repeats,gprs,compile_us,p10_us,median_us,p90_us,logical_GBs,rel_l2,cosine,max_abs,max_vs_stock,rel_vs_stock,slots");
    for (Shape shape : std::vector<Shape>{
        {5,2048,512,1}, {5,512,2048,1}, {6,512,2048,1},
        {5,2048,512,3}, {5,512,2048,3}, {6,512,2048,3},
        {5,2048,512,9}, {6,512,2048,7},
        {5,256,8192,1,true}, {5,512,2048,1,true}, {5,2048,512,1,true},
        {5,2048,8192,1,true}, {5,4096,2048,1,true}, {5,8192,256,1,true},
        {5,8192,260,1,true}, {5,8192,260,3,true}, {5,8192,260,9,true},
        {4,6656,256,1}, {4,6656,4096,1}, {4,4096,6656,1},
        {4,6656,19968,1}, {4,19968,6656,1}, {4,6656,202048,1}}) {
        if ((argc == 1 || atoi(argv[1]) == int(shape.bits)) && (argc < 3 || atoi(argv[2]) == int(shape.n))) run(ctx, shape);
    }
    if (agb::group_experts && agb::mesa == 27 && argc == 1) {
        run(ctx, {5, 2048, 512, 1057});
        run(ctx, {5, 512, 2048, 529});
        run(ctx, {6, 512, 2048, 1025});
    }
    CHECK(!agx_drm_vm_error(ctx.drm));
    agx_gemm_cleanup(&ctx);
    agx_cdm_stream_destroy(ctx.stream);
    agx_compiler_destroy(ctx.compiler);
    agx_drm_close(ctx.drm);
}
