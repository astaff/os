// Combine adjacent routed Q5_K operations sharing the input and route
// table, and fuse routed Q4_K / Q5_K gate + up + SwiGLU into a single
// dispatch with zero intermediate DRAM traffic.
static const bool pair_enabled = agb::enabled("GGML_AGX_PAIR_Q5");
const auto pair_projections = [&](auto &ops) {
    if (ops.size() < 2) return;
    auto &a = ops[ops.size() - 2], &b = ops.back();
    if (a.kind != ITEM_GENERIC_NODE || b.kind != ITEM_GENERIC_NODE || a.paired || b.paired ||
        a.nodes_covered != 1 || b.nodes_covered != 1 || !a.uses_moe_scratch || !b.uses_moe_scratch ||
        a.n_writes != 1 || b.n_writes != 1 || a.n_reads != 3 || b.n_reads != 3) return;
    const auto *g = a.node, *u = b.node;
    if (!g || !u || g->op != GGML_OP_MUL_MAT_ID || u->op != GGML_OP_MUL_MAT_ID ||
        g->src[1] != u->src[1] || g->src[2] != u->src[2] || !g->src[0] || !u->src[0] ||
        g->src[0]->type != GGML_TYPE_Q5_K || u->src[0]->type != GGML_TYPE_Q5_K ||
        !g->src[1] || g->src[1]->ne[1] != 1 || g->ne[0] != 512 || g->ne[2] > 8 || !ggml_are_same_shape(g, u) ||
        !ggml_are_same_shape(g->src[0], u->src[0]) || !agb::expert_groups(g) || !agb::expert_groups(u) ||
        va_range_overlap(a.writes[0], b.writes[0])) return;
    for (unsigned j = 0; j < 3; ++j) {
        for (auto out : {a.writes[0], b.writes[0]}) {
            if (va_range_overlap(out, a.reads[j]) || va_range_overlap(out, b.reads[j])) return;
        }
    }
    a.paired = b.node;
    a.add_read(tensor_va_range(u->src[0]));
    a.add_write(b.writes[0]);
    ++a.nodes_covered;
    ops.pop_back();
    if (agb::trace) ++agb::stats.paired;
};

const auto fuse_moe_glu = [&](auto &ops) {
    if (ops.size() < 2) return;
    auto &glu_it = ops.back();
    const auto *glu = glu_it.node;
    if (glu_it.kind != ITEM_GENERIC_NODE || glu_it.paired || glu_it.nodes_covered != 1 ||
        !glu || glu->op != GGML_OP_GLU || ggml_get_glu_op(glu) != GGML_GLU_OP_SWIGLU ||
        ggml_get_op_params_i32(glu, 1) != 0 || !glu->src[0] || !glu->src[1] ||
        glu->type != GGML_TYPE_F32 || glu->ne[0] != 512 || !ggml_is_contiguous(glu)) return;
    const auto *g = glu->src[0];
    const auto *u = glu->src[1];
    if ((g->flags & GGML_TENSOR_FLAG_OUTPUT) || (u->flags & GGML_TENSOR_FLAG_OUTPUT) ||
        st->use_map.get(g) != 1 || st->use_map.get(u) != 1 ||
        !ggml_are_same_shape(glu, g) || !ggml_are_same_shape(glu, u) ||
        g->type != GGML_TYPE_F32 || u->type != GGML_TYPE_F32) return;

    const auto glu_w = tensor_va_range(glu);

    // Case 1: Paired Q5_K gate + up immediately followed by SwiGLU (M <= 8, Mesa 27).
    auto &prev = ops[ops.size() - 2];
    if (prev.kind == ITEM_GENERIC_NODE && prev.paired && prev.uses_moe_scratch &&
        agb::mesa == 27 &&
        ((prev.node == g && prev.paired == u) || (prev.node == u && prev.paired == g)) &&
        g->src[0] && u->src[0] && g->src[0]->type == GGML_TYPE_Q5_K && u->src[0]->type == GGML_TYPE_Q5_K &&
        g->ne[2] >= 1 && g->ne[2] <= 8 && agb::plan(55, 2048, 512, uint32_t(g->ne[2]))) {
        for (uint8_t r = 0; r < prev.n_reads; ++r) {
            if (va_range_overlap(glu_w, prev.reads[r])) return;
        }
        prev.node = glu_it.node;
        prev.paired = g;
        prev.va0 = agx_tensor_gpu_va(u->src[0]);
        prev.n_writes = 1;
        prev.writes[0] = glu_w;
        prev.nodes_covered += 1;
        ops.pop_back();
        return;
    }

    // Case 2: Two direct planar Q4_K (M=1..8) OR grouped Q4_K / Q5_K prefill (M>=64) projections followed by SwiGLU.
    if (ops.size() >= 3) {
        auto &a = ops[ops.size() - 3];
        auto &b = ops[ops.size() - 2];
        if (a.kind == ITEM_GENERIC_NODE && b.kind == ITEM_GENERIC_NODE &&
            !a.paired && !b.paired && a.nodes_covered == 1 && b.nodes_covered == 1 &&
            ((a.node == g && b.node == u) || (a.node == u && b.node == g)) &&
            g->src[1] == u->src[1] && g->src[2] == u->src[2]) {
            const uint32_t m = uint32_t(g->ne[2]);
            const bool is_q4_dec = agb::direct_q4(g) && agb::direct_q4(u) && agb::plan(44, 2048, 512, m);
            const bool is_q4_pf  = agb::group_experts && agb::grouped_q4_glu(g) && agb::grouped_q4_glu(u);
            const bool is_q5_pf  = agb::group_experts && agb::mesa == 27 && m >= 64 &&
                                   g->src[0] && u->src[0] &&
                                   g->src[0]->type == GGML_TYPE_Q5_K && u->src[0]->type == GGML_TYPE_Q5_K &&
                                   g->src[1] && g->src[1]->ne[1] == 1 &&
                                   agb::expert_groups(g) && agb::expert_groups(u) &&
                                   agb::plan(49, 2048, 512, m);
            if (is_q4_dec || is_q4_pf || is_q5_pf) {
                for (uint8_t r = 0; r < a.n_reads; ++r) {
                    if (va_range_overlap(glu_w, a.reads[r])) return;
                }
                for (uint8_t r = 0; r < b.n_reads; ++r) {
                    if (va_range_overlap(glu_w, b.reads[r])) return;
                }
                a.node = glu_it.node;
                a.paired = g;
                a.va0 = agx_tensor_gpu_va(u->src[0]);
                a.uses_moe_scratch = (is_q4_pf || is_q5_pf);
                a.n_reads = 0;
                a.add_read(tensor_va_range(g->src[0]));
                a.add_read(tensor_va_range(u->src[0]));
                a.add_read(tensor_va_range(g->src[1]));
                a.add_read(tensor_va_range(g->src[2]));
                a.n_writes = 1;
                a.writes[0] = glu_w;
                a.nodes_covered = 3;
                ops.pop_back();
                ops.pop_back();
                if (agb::trace) ++agb::stats.paired;
            }
        }
    }
};

// Fuse routed Q5_K/Q6_K down projection + ITEM_MOE_WSUM for M=1..4 (Mesa 27),
// scanning back past independent interleaved ops (e.g. shared-expert GEMVs)
// to eliminate the intermediate [2048, 8, M] down buffer, MOE_WSUM dispatch, and barrier.
const auto fuse_moe_down_wsum = [&](auto &ops) {
    if (ops.size() < 2 || agb::mesa != 27) return;
    auto &wsum_it = ops.back();
    if (wsum_it.kind != ITEM_MOE_WSUM || wsum_it.paired || wsum_it.n_reads != 2 || wsum_it.n_writes != 1) return;
    moe_wsum_push mpc{};
    std::memcpy(&mpc, wsum_it.push, sizeof(mpc));
    if (mpc.D != 2048u || mpc.n_exp != 8u || mpc.n_tokens == 0u || mpc.n_tokens > 4u ||
        !mpc.exp_va || !mpc.w_va || !mpc.out_va) return;
    const auto out_r = wsum_it.writes[0];
    const auto w_range = wsum_it.reads[1];
    if (va_range_overlap(out_r, w_range)) return;
    const size_t min_i = ops.size() > 16 ? ops.size() - 16 : 0;
    for (size_t i = ops.size() - 1; i-- > min_i; ) {
        auto &cand = ops[i];
        if (cand.kind == ITEM_GENERIC_NODE && !cand.paired && cand.nodes_covered == 1 &&
            cand.uses_moe_scratch && cand.n_reads == 3 && cand.n_writes == 1 && cand.node &&
            agx_tensor_gpu_va(cand.node) == mpc.exp_va) {
            const auto *d = cand.node;
            if (d->op != GGML_OP_MUL_MAT_ID || (d->flags & GGML_TENSOR_FLAG_OUTPUT) ||
                st->use_map.get(d) != 1 || !d->src[0] || !d->src[1] || !d->src[2] ||
                (d->src[0]->type != GGML_TYPE_Q5_K && d->src[0]->type != GGML_TYPE_Q6_K) ||
                d->src[0]->ne[0] != 512 || d->src[0]->ne[1] != 2048 ||
                d->src[1]->ne[1] != 8 || d->ne[0] != 2048 || d->ne[1] != 8 ||
                d->ne[2] != (int64_t) mpc.n_tokens || !agb::expert_groups(d)) return;
            const uint32_t bits = (d->src[0]->type == GGML_TYPE_Q5_K) ? 65u : 66u;
            if (!agb::plan(bits, 512, 2048, mpc.n_tokens)) return;
            // Note: cand.reads[1] is d->src[1] (F32 SwiGLU), which pack reads into moe_scratch
            // BEFORE experts_down_wsum writes out_r; only weights (0) and ids (2) must not alias out_r.
            if (va_range_overlap(out_r, cand.reads[0]) || va_range_overlap(out_r, cand.reads[2])) return;

            bool can_place_back = true;
            bool can_place_early = true;
            for (size_t j = i + 1; j + 1 < ops.size(); ++j) {
                const auto &mid = ops[j];
                if (mid.uses_moe_scratch) can_place_back = false;
                for (uint8_t w = 0; w < mid.n_writes; ++w) {
                    if (va_range_overlap(mid.writes[w], out_r) || va_range_overlap(mid.writes[w], w_range)) {
                        can_place_back = false;
                        can_place_early = false;
                    }
                    for (uint8_t r = 0; r < cand.n_reads; ++r) {
                        if (va_range_overlap(mid.writes[w], cand.reads[r])) can_place_back = false;
                    }
                }
                for (uint8_t r = 0; r < mid.n_reads; ++r) {
                    if (va_range_overlap(mid.reads[r], out_r) || va_range_overlap(mid.reads[r], cand.writes[0])) {
                        can_place_back = false;
                        can_place_early = false;
                    }
                }
            }
            if (!can_place_back && !can_place_early) return;
            wsum_it.paired = d;
            wsum_it.va1 = 0ull;
            wsum_it.uses_moe_scratch = true;
            wsum_it.n_reads = 0;
            for (uint8_t r = 0; r < cand.n_reads; ++r) wsum_it.add_read(cand.reads[r]);
            wsum_it.add_read(w_range);
            wsum_it.nodes_covered += cand.nodes_covered;
            if (can_place_back) {
                ops.erase(ops.begin() + (ptrdiff_t) i);
            } else {
                ops[i] = wsum_it;
                ops.pop_back();
            }
            if (agb::trace) ++agb::stats.paired;
            return;
        }
    }
};

// Fuse trailing ADD(moe_out, shexp_out) directly into fused ITEM_MOE_WSUM (M=1..4)
// to eliminate 40 ADD dispatches and 40 STRONG_USC barriers per token.
const auto fuse_moe_wsum_add = [&](auto &ops) {
    if (ops.size() < 2 || agb::mesa != 27) return;
    auto &add_it = ops.back();
    const auto *add = add_it.node;
    if (add_it.kind != ITEM_GENERIC_NODE || add_it.paired || add_it.nodes_covered != 1 ||
        !add || add->op != GGML_OP_ADD || add->type != GGML_TYPE_F32 ||
        !ggml_is_contiguous(add) || add->ne[0] != 2048 || add->ne[1] < 1 || add->ne[1] > 4 ||
        add->ne[2] != 1 || add->ne[3] != 1 || !add->src[0] || !add->src[1] ||
        !ggml_are_same_shape(add, add->src[0]) || !ggml_are_same_shape(add, add->src[1]) ||
        add->src[0]->type != GGML_TYPE_F32 || add->src[1]->type != GGML_TYPE_F32 ||
        !ggml_is_contiguous(add->src[0]) || !ggml_is_contiguous(add->src[1])) return;

    const auto dst_r = tensor_va_range(add);
    const size_t min_i = ops.size() > 12 ? ops.size() - 12 : 0;
    for (size_t i = ops.size() - 1; i-- > min_i; ) {
        auto &ws = ops[i];
        if (ws.kind != ITEM_MOE_WSUM || !ws.paired || ws.va1 != 0ull || ws.n_writes != 1 || ws.n_reads != 4) continue;
        moe_wsum_push mpc{};
        std::memcpy(&mpc, ws.push, sizeof(mpc));
        if (mpc.n_tokens != (uint32_t) add->ne[1]) continue;
        const struct ggml_tensor *moe_t = nullptr, *res_t = nullptr;
        if (agx_tensor_gpu_va(add->src[0]) == mpc.out_va &&
            tensor_va_range(add->src[0]).end == ws.writes[0].end) {
            moe_t = add->src[0]; res_t = add->src[1];
        } else if (agx_tensor_gpu_va(add->src[1]) == mpc.out_va &&
                   tensor_va_range(add->src[1]).end == ws.writes[0].end) {
            moe_t = add->src[1]; res_t = add->src[0];
        } else {
            continue;
        }
        if ((moe_t->flags & GGML_TENSOR_FLAG_OUTPUT) || st->use_map.get(moe_t) != 1) return;
        const auto res_r = tensor_va_range(res_t);
        const uint64_t res_va = agx_tensor_gpu_va(res_t);
        const uint64_t dst_va = agx_tensor_gpu_va(add);
        if (!res_va || !dst_va) return;
        // dst_r may equal res_r (exact in-place elementwise write) or be disjoint from res_r.
        if (va_range_overlap(dst_r, res_r) && !(dst_r.beg == res_r.beg && dst_r.end == res_r.end)) return;
        // dst_r must not overlap weights(0), ids(2), or router_w(3); overlap with d->src[1](1) is safe.
        if (va_range_overlap(dst_r, ws.reads[0]) || va_range_overlap(dst_r, ws.reads[2]) ||
            va_range_overlap(dst_r, ws.reads[3])) return;
        // Moving ws to ops.back(): verify no intervening op uses moe_scratch, overwrites ws.reads, or reads/writes moe_t.
        for (size_t j = i + 1; j + 1 < ops.size(); ++j) {
            const auto &mid = ops[j];
            if (mid.uses_moe_scratch) return;
            for (uint8_t w = 0; w < mid.n_writes; ++w) {
                if (va_range_overlap(mid.writes[w], ws.writes[0])) return;
                for (uint8_t r = 0; r < ws.n_reads; ++r) {
                    if (va_range_overlap(mid.writes[w], ws.reads[r])) return;
                }
            }
            for (uint8_t r = 0; r < mid.n_reads; ++r) {
                if (va_range_overlap(mid.reads[r], ws.writes[0])) return;
            }
        }
        mpc.out_va = dst_va;
        ws.set_push(mpc);
        ws.va1 = res_va;
        ws.add_read(res_r);
        ws.writes[0] = dst_r;
        ws.nodes_covered += 1;
        add_it = ws;
        ops.erase(ops.begin() + (ptrdiff_t) i);
        if (agb::trace) ++agb::stats.paired;
        return;
    }
};
