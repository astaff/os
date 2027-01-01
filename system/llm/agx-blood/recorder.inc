#include <cerrno>
// Included once from agx-moe.cpp. The encoder is borrowed by Blood only for
// the duration of agb_record. Native code owns the backing command stream.
namespace {
struct Recording {
    agx_compiler *compiler;
    agx_cdm_stream *stream;
    agx_barrier_mode barrier;
    const agb::Push &src;
    const agx_kernel *pack;
    agx_bo *scratch;
    uint32_t bits, k, m, groups;
    uint64_t second_w, second_y;
    const agx_kernel *routes = nullptr;
    uint64_t route_offset = 0;
};
} // namespace

extern "C" int32_t agb_emit_barrier(uint64_t enc) {
    return agx_cdm_barrier_usc(reinterpret_cast<Recording *>(enc)->stream) ? 0 : -EIO;
}

extern "C" int32_t agb_emit_route(uint64_t enc, uint32_t first, uint32_t count, uint64_t offset) {
    auto &r = *reinterpret_cast<Recording *>(enc);
    if (!r.routes || !count || count > 2048 || first >= r.m || count > r.m - first ||
        (offset & 3) || !offset || offset >= r.scratch->size || 4ull * (8 * count + 1 + (count >> 1) + 256) > r.scratch->size - offset ||
        count * 260ull * r.src.xslots * (r.k / 256) > offset) return -EINVAL;
    auto args = r.src;
    args.ids += 4ull * first * args.stride;
    args.y = r.scratch->gpu_va + offset;
    args.n = count * 8;
    r.route_offset = offset;
    if (agb::trace) ++agb::stats.grouped;
    return agx_cdm_dispatch(r.stream, r.routes, 1, 1, 1, &args, sizeof(args), AGX_BARRIER_NONE) ? 0 : -EIO;
}

extern "C" int32_t agb_emit_pack(uint64_t enc, uint32_t first, uint32_t blocks) {
    const auto &r = *reinterpret_cast<Recording *>(enc);
    if (r.bits == 47) return 0; // Fused Q4_K prefill MMA reads FP32 x directly (no Q8_K pack).
    if (r.bits == 14) {
        if (first || r.m != 1 || blocks != r.k / 32 || blocks * 68ull > r.scratch->size) return -EINVAL;
        auto args = r.src;
        args.y = r.scratch->gpu_va;
        return agx_cdm_dispatch(r.stream, r.pack, (blocks + 127) / 128, 1, 1, &args, sizeof(args),
                                AGX_BARRIER_NONE) ? 0 : -EIO;
    }
    if ((r.bits == 25 || r.bits == 26 || r.bits == 55 || r.bits == 65 || r.bits == 66) &&
        (first || blocks > 128 || r.scratch->size < 128 * (260 + 32))) return -EINVAL;
    const unsigned per = r.src.xslots * (r.k / 256);
    if (first >= r.m || !blocks || blocks % per || blocks / per > r.m - first ||
        blocks * 260ull > (r.routes ? r.route_offset : r.scratch->size)) return -EINVAL;
    agb::Push args{};
    args.x = r.src.x + 4ull * first * r.k * r.src.xslots;
    args.y = r.scratch->gpu_va;
    args.n = blocks;
    return agx_cdm_dispatch(r.stream, r.pack, (blocks + 3) / 4, 1, 1, &args, sizeof(args),
                            AGX_BARRIER_NONE) ? 0 : -EIO;
}

extern "C" int32_t agb_emit_dot(uint64_t enc, uint32_t first, uint32_t count, uint32_t index) {
    const auto &r = *reinterpret_cast<Recording *>(enc);
    const auto bytes = r.bits == 14 ? 68ull * (r.k / 32) : 260ull * count * r.src.xslots * (r.k / 256);
    if (first >= r.m || !count || count > r.m - first || bytes > r.scratch->size) return -EINVAL;
    if (index > 1 || (index && (!r.second_w || !r.second_y))) return -EINVAL;
    auto args = r.src;
    if (index) {
        args.w = r.second_w;
        args.y = r.second_y;
    }
    args.x = r.bits == 47 ? (r.src.x + 4ull * first * r.k * r.src.xslots) : r.scratch->gpu_va;
    args.y += 4ull * first * args.slots * args.n;
    args.ids += 4ull * first * args.stride;
    if (r.routes) {
        if (!r.route_offset || bytes > r.route_offset) return -EINVAL;
        args.ids = r.scratch->gpu_va + r.route_offset;
        args.stride = 8 * count; // word offset of descriptor count
    }
    auto post = first + count == r.m && (!r.second_w || index) ? r.barrier : AGX_BARRIER_NONE;
    return agb::launch(r.compiler, r.stream, post, args, r.bits, r.k, count, r.groups) ? 0 : -EIO;
}

agx_bo *agb::scratch(agx_drm_device *dev) {
    const auto size = group_experts ? agb_grouped_bytes() : agb_scratch_bytes();
    check_runtime();
    if (!size) return nullptr;
    if (runtime) return agb_alloc_tensor(dev, size, 3);
    return agx_bo_alloc(dev, size, AGX_BO_SLC_PIN, "agb_codes");
}

bool agb::record(agx_compiler *compiler, agx_cdm_stream *stream, agx_barrier_mode barrier, const Push &p,
                 uint32_t bits, uint32_t k, uint32_t m, uint32_t groups, agx_bo *tmp,
                 uint64_t second_w, uint64_t second_y) {
    if (!tmp || !p.w || !p.x || !p.y || !groups || !stream || !compiler) return false;
    if (bits == 14) {
        if (p.ids || p.slots != 1 || p.xslots != 1 || (p.x & 15) || (p.w & 127) ||
            plan(14, k, p.n, m) != groups) return false;
    } else if ((bits != 5 && bits != 6 && bits != 47 && bits != 49 && bits != 55 && bits != 65 && bits != 66) || (!p.ids && !projection(p, bits))) return false;
    const agx_kernel *routes = nullptr;
    if (group_experts && (bits == 47 || bits == 49) && !second_w && p.w2 && p.experts == 256 && p.slots == 8 &&
        p.ids && !(p.ids & 3) && p.stride >= 8 && p.stride <= UINT32_MAX / 8192 &&
        k == 2048 && p.n == 512 && p.xslots == 1 && plan(bits, k, p.n, m) == groups) {
        routes = compile(compiler, 48, 256, 8);
        if (!routes || routes->local_size[0] != 256 || routes->local_size[1] != 1 ||
            routes->local_size[2] != 1 || routes->stats.spills || routes->stats.fills ||
            routes->stats.nr_gprs_32 > AGX_HOT_GPR32_BUDGET) return false;
    } else if (group_experts && (bits == 5 || bits == 6) && !second_w && p.experts == 256 && p.slots == 8 &&
        p.ids && !(p.ids & 3) && p.stride >= 8 && p.stride <= UINT32_MAX / 8192 &&
        ((k == 512 && p.xslots == 8) || (k == 2048 && p.xslots == 1))) {
        if (auto width = plan(bits + 40, k, p.n, m)) {
            routes = compile(compiler, 48, 256, 8);
            if (!routes || routes->local_size[0] != 256 || routes->local_size[1] != 1 ||
                routes->local_size[2] != 1 || routes->stats.spills || routes->stats.fills ||
                routes->stats.nr_gprs_32 > AGX_HOT_GPR32_BUDGET) return false;
            bits += 40;
            groups = width;
        }
    }
    if ((bits == 47 || bits == 49) && !routes) return false;
    // Select the pair once for the entire recording. Never infer a
    // short producer from the tail of a long split recording.
    uint32_t pack_id = 8;
    static const unsigned use_sums = []() {
        const char *s = std::getenv("GGML_AGX_PRE_SUMS");
        return s ? unsigned(std::strtoul(s, nullptr, 0)) : 0u;
    }();
    const unsigned use = k == 2048 ? 1u : (bits == 5 ? 2u : 4u);
    if (bits == 55) {
        if (!m || m > 8 || tmp->size < 128 * (260 + 32) || !p.w2 || !p.ids || (p.ids & 3) ||
            p.stride < 8 || p.experts != 256 || p.slots != 8 || k != 2048 || p.xslots != 1) return false;
        pack_id = 35;
    } else if (bits == 65 || bits == 66) {
        if (!m || m > 4 || tmp->size < 128 * (260 + 32) || !p.w2 || !p.ids || (p.ids & 3) ||
            p.stride < 8 || p.experts != 256 || p.slots != 8 || k != 512 || p.n != 2048 || p.xslots != 8) return false;
        pack_id = bits - 30;
    } else if ((use_sums & use) && !routes && (bits == 5 || bits == 6) && m && m <= 8 &&
        tmp->size >= 128 * (260 + 32) && p.ids && !(p.ids & 3) && p.stride >= 8 &&
        p.stride <= UINT32_MAX / 8192 && p.experts == 256 && p.slots == 8 &&
        ((k == 512 && p.xslots == 8) || (k == 2048 && p.xslots == 1))) {
        if (auto width = plan(bits + 20, k, p.n, m)) {
            pack_id = bits + 30;
            bits += 20;
            groups = width;
        }
    }
    if (!compile(compiler, bits, k, groups)) return false;
    const auto *pack = bits == 14 ? compile(compiler, 16, k, 4) : compile(compiler, pack_id, 256, 4);
    if (!pack || pack->local_size[0] != 128 || pack->local_size[1] != 1 || pack->local_size[2] != 1 ||
        pack->stats.spills || pack->stats.fills || pack->stats.nr_gprs_32 > AGX_HOT_GPR32_BUDGET) return false;
    if ((second_w || second_y) && (!second_w || !second_y || (bits != 5 && bits != 25) || k != 2048 || m > 8 ||
            !p.ids || p.slots != 8 || p.xslots != 1 || p.experts != 256 || p.n != 512)) return false;
    Recording r{compiler, stream, barrier, p, pack, tmp, bits, k, m, groups, second_w, second_y, routes};
    const auto enc = reinterpret_cast<uint64_t>(&r);
    const auto rc = routes ? agb_record_grouped(enc, tmp->size, k, p.xslots, m) :
                    second_w ? agb_record_pair(enc, tmp->size, m) : agb_record(enc, tmp->size, k, p.xslots, m);
    check_runtime();
    return rc == 1;
}
