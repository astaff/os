// Combine adjacent routed Q5_K operations sharing the input and route
// table. Retain both weights, both output ranges, and the scratch edge.
// Neither output may alias any input, including the other weight.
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
        !g->src[1] || g->src[1]->ne[1] != 1 || g->ne[0] != 512 || g->ne[2] > 4 || !ggml_are_same_shape(g, u) ||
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
