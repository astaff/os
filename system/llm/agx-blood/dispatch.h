#pragma once
#include "bridge.h"
#include "agx-gemm.h"
#include <array>

struct agx_moe_runner;

namespace agb {
inline const uint32_t mesa = enabled("GGML_AGX_AURORA27") ? 27 : 26;
inline const bool q4_overlap = kernels && enabled("GGML_AGX_Q4_OVERLAP");
inline const bool group_experts = enabled("GGML_AGX_GROUP_EXPERTS");
uint32_t direct_q4(const ggml_tensor *dst);
uint32_t grouped_q4_glu(const ggml_tensor *dst);

struct Push {
    uint64_t w, x, y, ids;
    uint32_t n, experts, slots, stride, xslots, tokens = 0;
    uint64_t w2 = 0, res = 0;
};
static_assert(sizeof(Push) == 72 && offsetof(Push, n) == 32 && offsetof(Push, xslots) == 48 && offsetof(Push, w2) == 56 && offsetof(Push, res) == 64);

agx_bo *scratch(agx_drm_device *dev);
bool record(agx_compiler *compiler, agx_cdm_stream *stream, agx_barrier_mode barrier, const Push &p,
            uint32_t bits, uint32_t k, uint32_t m, uint32_t groups, agx_bo *tmp,
            uint64_t second_w = 0, uint64_t second_y = 0);
bool pair(agx_moe_runner *runner, agx_cdm_stream *stream, const ggml_tensor *a, const ggml_tensor *b);
bool fuse_glu(agx_moe_runner *runner, agx_cdm_stream *stream, const ggml_tensor *glu, const ggml_tensor *gate, uint64_t w_up_va);
bool fuse_down_wsum(agx_moe_runner *runner, agx_cdm_stream *stream, const ggml_tensor *down, uint64_t topk_w_va, uint64_t out_va, uint64_t res_va = 0);
bool project(agx_moe_runner *runner, agx_cdm_stream *stream, const ggml_tensor *node, uint32_t groups);

inline bool projection(const Push &p, uint32_t bits) {
    return bits == 5 && !p.ids && p.experts == 1 && p.slots == 1 && p.xslots == 1 && !p.stride;
}

inline uint32_t plan(uint32_t bits, uint32_t k, uint32_t n, uint32_t m) {
    auto groups = agb_plan(mesa, bits, k, n, m);
    if (blood_last_trap_code()) std::abort();
    return groups;
}

inline bool hc(uint32_t bit, int64_t tokens) {
    static const bool limited = enabled("GGML_AGX_LIMIT_HC");
    if (!limited) return true;
    if (tokens < 1 || tokens > UINT32_MAX) return false;
    auto mask = agb_hc(mesa, uint32_t(tokens));
    if (blood_last_trap_code()) std::abort();
    return (mask & bit) != 0;
}

inline const agx_kernel *compile_gdn_prefill(agx_compiler *compiler, uint32_t groups, uint32_t push_bytes) {
    char name[80];
    std::snprintf(name, sizeof(name), "blood_gdn_s128_g%u_t16", groups);
    if (auto *kernel = agx_compiler_get(compiler, name)) return kernel;
    std::array<uint8_t, 32768> src;
    auto len = agb_gdn_source(mesa, 128, groups, 16, src.data(), src.size());
    if (blood_last_trap_code() || !len || len >= src.size() || src[len]) return nullptr;
    agx_compile_opts opts;
    opts.push_constant_bytes = push_bytes;
    opts.is_hot_kernel = true;
    opts.strict_zero_spill = true;
    auto *kernel = agx_compiler_compile_glsl(compiler, name, reinterpret_cast<const char *>(src.data()), opts);
    if (!kernel || kernel->local_size[0] != 32 || kernel->local_size[1] != groups ||
        kernel->local_size[2] != 1 || kernel->stats.spills || kernel->stats.fills ||
        kernel->stats.nr_gprs_32 > AGX_HOT_GPR32_BUDGET) return nullptr;
    return kernel;
}

inline uint32_t gdn_prefill_groups(uint32_t state_dim, uint32_t n_tokens, uint32_t flags) {
    if (!kernels) return 0;
    auto groups = agb_gdn_plan(mesa, state_dim, n_tokens, flags);
    if (blood_last_trap_code()) std::abort();
    return groups;
}

inline const agx_kernel *compile(agx_compiler *compiler, uint32_t bits, uint32_t k, uint32_t groups) {
    char name[80];
    std::snprintf(name, sizeof(name), "blood_q%u_k%u_g%u", bits, k, groups);
    if (auto *kernel = agx_compiler_get(compiler, name)) return kernel;
    std::array<uint8_t, 16384> src;
    auto len = agb_source(mesa, bits, k, groups, src.data(), src.size());
    if (blood_last_trap_code() || !len || len >= src.size() || src[len]) return nullptr;
    agx_compile_opts opts;
    opts.push_constant_bytes = sizeof(Push);
    return agx_compiler_compile_glsl(compiler, name, reinterpret_cast<const char *>(src.data()), opts);
}

inline bool launch(agx_compiler *compiler, agx_cdm_stream *stream, agx_barrier_mode barrier,
                   const Push &p, uint32_t bits, uint32_t k, uint32_t m, uint32_t groups) {
    if (!p.w || !p.x || !p.y || (bits != 4 && bits != 14 && !p.ids && !projection(p, bits)) || !groups) return false;
    if (bits == 14 && (p.ids || p.slots != 1 || p.xslots != 1 || m != 1 ||
                       plan(14, k, p.n, m) != groups || (p.x & 15))) return false;
    if ((bits == 25 || bits == 26 || bits == 55) && (!p.ids || p.experts != 256 || p.slots != 8 ||
        !m || m > 8 || p.stride < 8 || plan(bits, k, p.n, m) != groups ||
        (bits == 55 && !p.w2) ||
        !((k == 512 && p.xslots == 8) || (k == 2048 && p.xslots == 1)))) return false;
    const bool down_wsum = (bits == 65 || bits == 66);
    if (down_wsum && (!p.ids || !p.w2 || p.experts != 256 || p.slots != 8 || !m || m > 4 ||
        p.stride < 8 || k != 512 || p.n != 2048 || p.xslots != 8 || plan(bits, k, p.n, m) != groups)) return false;
    const bool planar_gate = (bits == 4 || bits == 44) && k == 2048;
    const bool grouped = bits == 45 || bits == 46 || bits == 47 || bits == 49;
    if (grouped && (!p.ids || (p.ids & 3) || p.experts != 256 || p.slots != 8 ||
            p.stride != 8 * m || !m || m > 2048 ||
            ((bits == 47 || bits == 49) && !p.w2) ||
            !(((bits == 45 || bits == 47 || bits == 49) && k == 2048 && p.n == 512 && p.xslots == 1) ||
              (m <= 2048 && (bits == 45 || bits == 46) && k == 512 && p.n == 2048 && p.xslots == 8)))) return false;
    if (planar_gate && (!p.ids || p.slots != 8 || p.xslots != 1 || p.experts != 256 ||
                        p.n != 512 || m < 1 || m > 8 || p.stride < 8 || p.stride > UINT32_MAX / 8 ||
                        (bits == 44 && !p.w2))) return false;
    auto *kernel = compile(compiler, bits, k, groups);
    if (!kernel || kernel->local_size[0] != 32 * groups || kernel->local_size[1] != 1 ||
        kernel->local_size[2] != 1 || kernel->stats.spills || kernel->stats.fills ||
        kernel->stats.nr_gprs_32 > AGX_HOT_GPR32_BUDGET) return false;
    const bool dense = (bits == 4 && !planar_gate) || bits == 14;
    const uint32_t rows = agb_rows(mesa, bits, k, groups);
    if (blood_last_trap_code() || !rows || rows > 128) return false;
    if (dense ? rows != 32 : grouped ? rows != 16 * groups : down_wsum ? rows != 4 :
        planar_gate ? rows != 32 : (rows != groups && rows != 2 * groups && rows != 4 * groups)) return false;
    if (trace) ++(bits == 4 || bits == 14 || bits == 44 || bits == 47 ? stats.q4 : bits == 5 || bits == 25 || bits == 45 || bits == 49 || bits == 55 || bits == 65 ? stats.q5 : stats.q6);
    Push lp = p;
    lp.tokens = m;
    return agx_cdm_dispatch(stream, kernel, (p.n + rows - 1) / rows,
                            grouped ? (m >> 1) + 257 : down_wsum ? 1 : p.slots, (grouped || down_wsum) ? 1 : m, &lp, sizeof(lp), barrier);
}

// The CPU fallback also includes SwiGLU between the two Q5_K expert
// projections and Q6_K down. Match its ARM arithmetic on the GPU.
inline bool swiglu(agx_compiler *compiler, agx_cdm_stream *stream, const Push &p, uint32_t rows) {
    if (!p.w || !p.x || !p.y || p.n != 512 || p.stride || !rows || rows > 65536) return false;
    auto *kernel = compile(compiler, 32, 512, 4);
    if (!kernel || kernel->local_size[0] != 128 || kernel->local_size[1] != 1 ||
        kernel->local_size[2] != 1 || kernel->stats.spills || kernel->stats.fills ||
        kernel->stats.nr_gprs_32 > AGX_HOT_GPR32_BUDGET) return false;
    return agx_cdm_dispatch(stream, kernel, 4, rows, 1, &p, sizeof(p), AGX_BARRIER_NONE);
}

// Keep the mixed expert formats out of existing fused shader paths. They
// deliberately remain unknown to agx_gemm_infer_weight_layout.
inline uint32_t expert_groups(const ggml_tensor *dst) {
    const ggml_tensor *w = dst->src[0], *x = dst->src[1], *ids = dst->src[2];
    if (!w || !x || !ids || dst->op != GGML_OP_MUL_MAT_ID ||
        ids->type != GGML_TYPE_I32 || x->type != GGML_TYPE_F32 || dst->type != GGML_TYPE_F32 ||
        !ggml_is_contiguous(x) || !ggml_is_contiguous(dst) || x->ne[3] != 1 || dst->ne[3] != 1 ||
        (x->ne[1] != 1 && x->ne[1] != 8) || ids->ne[2] != 1 || ids->ne[3] != 1 ||
        ids->nb[0] != 4 || ids->nb[1] % 4 || ids->nb[1] < 32 ||
        (w->type != GGML_TYPE_Q5_K && w->type != GGML_TYPE_Q6_K) ||
        !ggml_is_contiguous(w) || w->ne[2] != 256 || w->ne[3] != 1 ||
        w->ne[0] != x->ne[0] || w->ne[0] > 2048 || w->ne[1] > 2048 ||
        ids->ne[0] != 8 || ids->ne[1] != x->ne[2] || ids->ne[1] < 1 || ids->ne[1] > 8192 ||
        ids->nb[1] / 4 > UINT32_MAX / 8192 ||
        dst->ne[0] != w->ne[1] || dst->ne[1] != ids->ne[0] || dst->ne[2] != ids->ne[1]) return 0;
    return plan(w->type == GGML_TYPE_Q5_K ? 5 : 6, w->ne[0], w->ne[1], ids->ne[1]);
}

inline uint32_t projection_groups(const ggml_tensor *dst) {
    if (!draft || dst->op != GGML_OP_MUL_MAT) return 0;
    const auto *w = dst->src[0], *x = dst->src[1];
    if (!w || !x || w->type != GGML_TYPE_Q5_K || x->type != GGML_TYPE_F32 ||
        dst->type != GGML_TYPE_F32 || !ggml_is_contiguous(w) || !ggml_is_contiguous(x) ||
        !ggml_is_contiguous(dst) || !ggml_is_matrix(w) || !ggml_is_matrix(x) || !ggml_is_matrix(dst) ||
        w->ne[0] != x->ne[0] || w->ne[1] != dst->ne[0] || x->ne[1] != dst->ne[1] ||
        w->ne[0] < 1 || w->ne[0] > 8192 || w->ne[1] < 1 || w->ne[1] > 8192 ||
        x->ne[1] < 1 || x->ne[1] > 8192 || dst->op_params[0] != GGML_PREC_UNDEFINED ||
        dst->op_params[1] != 0) return 0;
    return plan(5, w->ne[0], w->ne[1], x->ne[1]);
}
} // namespace agb
