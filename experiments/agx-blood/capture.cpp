// Capture the inputs to a few named GGML operations, using the public
// scheduler callback. This can split the graph. Never time this as decoding.
#include "llama.h"
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <string>
#include <vector>

#define CHECK(x) do { if (!(x)) { std::fprintf(stderr, "check failed at %d: %s\n", __LINE__, #x); std::exit(1); } } while (0)

struct Projection {
    const char *weight, *matrix;
    uint32_t k;
    bool dense;
};

static constexpr Projection selected[] = {
    {"blk.0.ffn_up.weight", "muse", 6656, true},
    {"blk.0.ffn_down.weight", "muse-down", 19968, true},
    {"blk.0.attn_q.weight", "muse-query", 6656, true},
    {"output.weight", "muse-output", 6656, true},
    {"blk.0.ffn_gate_exps.weight", "gate4", 2048, false},
    {"blk.24.ffn_gate_exps.weight", "gate5", 2048, false},
    {"blk.0.ffn_down_exps.weight", "down5", 512, false},
    {"blk.16.ffn_down_exps.weight", "down6", 512, false},
};

struct Tracker {
    std::string root;
    bool muse;
    uint32_t width = 0, saved = 0;
};

// Some router views are the first 8 entries of a 256-element row.
// Compact the views without interpreting unused slots as expert IDs.
template<typename T>
static std::vector<T> rows(ggml_tensor *src, ggml_type type, uint32_t k, uint32_t count) {
    CHECK(src && src->type == type && src->ne[0] == k && src->nb[0] == sizeof(T));
    CHECK(ggml_nrows(src) == count);
    const size_t size = ggml_nbytes(src);
    CHECK(size >= size_t(count) * k * sizeof(T) && size <= (128u << 20));
    std::vector<uint8_t> bytes(size);
    ggml_backend_tensor_get(src, bytes.data(), 0, size);
    std::vector<T> values(count * k);
    uint32_t index = 0;
    for (int64_t z = 0; z < src->ne[3]; ++z)
        for (int64_t y = 0; y < src->ne[2]; ++y)
            for (int64_t x = 0; x < src->ne[1]; ++x) {
                size_t off = z * src->nb[3] + y * src->nb[2] + x * src->nb[1];
                CHECK(off <= size - k * sizeof(T));
                std::memcpy(values.data() + index * k, bytes.data() + off, k * sizeof(T));
                ++index;
            }
    return values;
}

static bool observe(ggml_tensor *t, bool ask, void *user) {
    auto &state = *static_cast<Tracker *>(user);
    const auto m = state.width;
    if (!m || t->op != (state.muse ? GGML_OP_MUL_MAT : GGML_OP_MUL_MAT_ID)) return false;
    for (const auto &p : selected) {
        if (state.muse != p.dense || std::strcmp(t->src[0]->name, p.weight)) continue;
        const bool gate4 = !std::strcmp(p.matrix, "gate4");
        if (gate4 ? (m < 2 || m > 4) : m == 3) continue;
        if (ask) return true;
        const uint32_t slots = p.dense ? 0 : 8, xslots = p.k == 512 ? 8 : 1;
        std::fprintf(stderr, "capturing %s m=%u\n", p.matrix, m);
        const auto x = rows<float>(t->src[1], GGML_TYPE_F32, p.k, m * xslots);
        for (float v : x) CHECK(std::isfinite(v));
        const uint32_t header[] = {0x31424741, p.k, xslots, m, slots};
        std::ofstream out(state.root + "/" + p.matrix + "-m" + std::to_string(m) + ".bin", std::ios::binary);
        out.write(reinterpret_cast<const char *>(header), sizeof(header));
        out.write(reinterpret_cast<const char *>(x.data()), x.size() * sizeof(float));
        if (slots) {
            const auto ids = rows<uint32_t>(t->src[2], GGML_TYPE_I32, slots, m);
            for (auto id : ids) CHECK(id < 256);
            out.write(reinterpret_cast<const char *>(ids.data()), ids.size() * sizeof(uint32_t));
        }
        out.close();
        CHECK(out.good());
        ++state.saved;
        return true;
    }
    return false;
}

int main(int argc, char **argv) {
    CHECK(argc == 5 && (!std::strcmp(argv[2], "muse") || !std::strcmp(argv[2], "qwen")));
    Tracker state{argv[3], !std::strcmp(argv[2], "muse")};
    llama_backend_init();
    auto mp = llama_model_default_params();
    mp.n_gpu_layers = 99;
    auto *model = llama_model_load_from_file(argv[1], mp);
    CHECK(model);
    auto cp = llama_context_default_params();
    cp.n_ctx = 2048;
    cp.n_batch = cp.n_ubatch = 512;
    cp.n_threads = cp.n_threads_batch = 11;
    cp.type_k = cp.type_v = GGML_TYPE_F16;
    cp.flash_attn_type = LLAMA_FLASH_ATTN_TYPE_ENABLED;
    cp.cb_eval = observe;
    cp.cb_eval_user_data = &state;
    auto *ctx = llama_init_from_model(model, cp);
    CHECK(ctx);
    auto *batch = llama_batch_ext_init(ctx);
    CHECK(batch);
    const auto *text = argv[4];
    std::vector<llama_token> tokens(std::strlen(text) + 8);
    const int n = llama_tokenize(llama_model_get_vocab(model), text, std::strlen(text), tokens.data(), tokens.size(), true, true);
    int pos = 0;
    auto run = [&](uint32_t width, unsigned expected) {
        state.width = expected ? width : 0;
        state.saved = 0;
        CHECK(n >= pos + int(width));
        llama_batch_ext_clear(batch);
        for (uint32_t j = 0; j < width; ++j) {
            llama_pos p = pos++;
            CHECK(llama_batch_ext_add_token(batch, 0, tokens[p]) == int(j));
            CHECK(llama_batch_ext_set_pos(batch, j, &p));
            CHECK(llama_batch_ext_set_output_logits(batch, j, j + 1 == width));
        }
        CHECK(!llama_process(ctx, LLAMA_PROCESS_TYPE_DECODE, batch));
        llama_synchronize(ctx);
        CHECK(state.saved == expected);
    };
    if (state.muse) {
        run(128, 0);
        run(1, 4);
    } else {
        for (auto m : {512, 256, 128, 64, 32, 4, 3, 2, 1})
            run(m, m == 3 ? 1 : (m == 2 || m == 4) ? 4 : 3);
    }
    llama_batch_ext_free(batch);
    llama_free(ctx);
    llama_model_free(model);
    llama_backend_free();
}
