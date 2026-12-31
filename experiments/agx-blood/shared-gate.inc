// The mixed GGUF changes the ggml split boundaries. Some layers lose the
// scalar workgroup of the shared gate/up shader. Its standalone GEMM has a
// different reduction order. Rejoin it only when the three dispatches are
// consecutive, the sigmoid has already been folded into down, and no
// dependency changes. Keep the scalar address and all scheduler ranges.
static const bool join_enabled = agb::enabled("GGML_AGX_JOIN_SHARED_GATE");
const auto join_shared_gate = [&](auto &ops) {
    if (ops.size() < 3) return;
    auto &gu = ops[ops.size() - 3], &sg = ops[ops.size() - 2], &down = ops.back();
    const auto *out = sg.node;
    if (gu.kind != ITEM_SHEXP_GU_SILU || sg.kind != ITEM_GENERIC_NODE ||
        !out || out->op != GGML_OP_MUL_MAT || (out->flags & GGML_TENSOR_FLAG_OUTPUT) ||
        st->use_map.get(out) != 1 || !out->src[0] || !out->src[1] ||
        sg.n_writes != 1 || sg.n_reads != 2 || gu.n_reads >= 12 || gu.n_writes >= 6 ||
        sg.nodes_covered != 1 || down.nodes_covered < 3) return;
    const auto *w = out->src[0], *x = out->src[1];
    shexp_gu_silu_push g{};
    shexp_down_gated_push d{};
    std::memcpy(&g, gu.push, sizeof(g));
    std::memcpy(&d, down.push, sizeof(d));
    const auto wva = agx_tensor_gpu_va(w), yva = agx_tensor_gpu_va(out);
    if (g.wsg_va || g.sg_dst_va || gu.gx != g.n_gu_wgs || !d.sg_is_raw || d.sg_va != yva ||
        d.act_va != g.act_va || g.N != 512 || g.K != 2048 || g.M != d.M || g.M < 1 || g.M > 4 ||
        g.x_va != agx_tensor_gpu_va(x) || g.x_nb1_v4 * 16ull != x->nb[1] ||
        out->type != GGML_TYPE_F32 || x->type != GGML_TYPE_F32 || w->type != GGML_TYPE_F32 ||
        !ggml_is_contiguous(out) || !ggml_is_contiguous(w) || !ggml_is_contiguous(x) ||
        agx_tensor_is_repacked(w) || !wva || !yva || (wva & 15u) || (g.x_va & 15u) ||
        out->ne[0] != 1 || ggml_nrows(out) != g.M || w->ne[0] != g.K || ggml_nrows(w) != 1 ||
        x->ne[0] != g.K || ggml_nrows(x) != g.M || !va_disjoint(out, w) || !va_disjoint(out, x) ||
        sg.writes[0].beg != yva || sg.writes[0].end != yva + 4ull * g.M) return;
    for (unsigned i = 0; i < gu.n_reads; ++i) {
        if (va_range_overlap(gu.reads[i], sg.writes[0])) return;
    }
    for (unsigned i = 0; i < gu.n_writes; ++i) {
        if (va_range_overlap(gu.writes[i], sg.writes[0])) return;
        for (unsigned j = 0; j < sg.n_reads; ++j) {
            if (va_range_overlap(gu.writes[i], sg.reads[j])) return;
        }
    }
    g.wsg_va = wva;
    g.sg_dst_va = yva;
    g.wsg_mode = 0;
    gu.set_push(g);
    ++gu.gx;
    gu.nodes_covered += 2;
    gu.add_read(tensor_va_range(w));
    gu.add_write(sg.writes[0]);
    d.sg_is_raw = 0;
    down.set_push(d);
    --down.nodes_covered;
    sg = down;
    ops.pop_back();
    if (agb::trace) ++agb::stats.gate_joins;
};
