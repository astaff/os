#define _GNU_SOURCE

#include "neon_conv_f16.h"
#include "bundle_format.h"

#include <arm_neon.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/futex.h>
#include <math.h>
#include <pthread.h>
#include <sched.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>

#define NR_TILE 16u
#define MR_TILE 8u
#define MAX_WORKERS 12

static inline size_t align_up_sz(size_t v, size_t a) {
    return (v + a - 1u) & ~(a - 1u);
}

static inline uint32_t align_up_u32(uint32_t v, uint32_t a) {
    return (v + a - 1u) & ~(a - 1u);
}

static void *alloc_aligned64(size_t bytes) {
    void *p = NULL;
    if (bytes == 0) bytes = 64;
    size_t sz = align_up_sz(bytes, 64);
    if (posix_memalign(&p, 64, sz) != 0) return NULL;
    memset(p, 0, sz);
    return p;
}

static inline int futex_wait(volatile uint32_t *addr, uint32_t expected) {
    return (int)syscall(SYS_futex, addr, FUTEX_WAIT_PRIVATE, expected, NULL, NULL, 0);
}

static inline int futex_wake_all(volatile uint32_t *addr) {
    return (int)syscall(SYS_futex, addr, FUTEX_WAKE_PRIVATE, INT32_MAX, NULL, NULL, 0);
}

/* -------------------------------------------------------------------------
 * Fast Vectorized NEON FP32 expf & SiLU (accurate to < 1e-6)
 * ------------------------------------------------------------------------- */
static inline float32x4_t neon_exp_f32(float32x4_t x) {
    const float32x4_t vmax = vdupq_n_f32(88.0f);
    const float32x4_t vmin = vdupq_n_f32(-88.0f);
    x = vmaxq_f32(vmin, vminq_f32(vmax, x));

    const float32x4_t log2e = vdupq_n_f32(1.44269504088896341f);
    const float32x4_t ln2_hi = vdupq_n_f32(0.693359375f);
    const float32x4_t ln2_lo = vdupq_n_f32(-2.12194440e-4f);

    float32x4_t fx = vrndnq_f32(vmulq_f32(x, log2e));
    float32x4_t r  = vfmsq_f32(x, fx, ln2_hi);
    r              = vfmsq_f32(r, fx, ln2_lo);

    /* Degree-5 minimax polynomial for exp(r) on [-ln2/2, ln2/2] */
    const float32x4_t c5 = vdupq_n_f32(1.9875691500e-4f);
    const float32x4_t c4 = vdupq_n_f32(1.3981999507e-3f);
    const float32x4_t c3 = vdupq_n_f32(8.3334519073e-3f);
    const float32x4_t c2 = vdupq_n_f32(4.1665795894e-2f);
    const float32x4_t c1 = vdupq_n_f32(1.6666665459e-1f);
    const float32x4_t c0 = vdupq_n_f32(5.0000001201e-1f);
    const float32x4_t one = vdupq_n_f32(1.0f);

    float32x4_t p = vfmaq_f32(c4, c5, r);
    p = vfmaq_f32(c3, p, r);
    p = vfmaq_f32(c2, p, r);
    p = vfmaq_f32(c1, p, r);
    p = vfmaq_f32(c0, p, r);
    p = vfmaq_f32(one, p, vmulq_f32(r, r));
    p = vaddq_f32(p, r);

    int32x4_t n = vcvtq_s32_f32(fx);
    int32x4_t pow2n = vshlq_n_s32(vaddq_s32(n, vdupq_n_s32(127)), 23);
    return vmulq_f32(p, vreinterpretq_f32_s32(pow2n));
}

static inline float32x4_t neon_silu_f32(float32x4_t x) {
    float32x4_t e = neon_exp_f32(vnegq_f32(x));
    return vdivq_f32(x, vaddq_f32(vdupq_n_f32(1.0f), e));
}

static inline float16x8_t neon_silu_f16x8(float16x8_t x) {
    float32x4_t lo = neon_silu_f32(vcvt_f32_f16(vget_low_f16(x)));
    float32x4_t hi = neon_silu_f32(vcvt_f32_f16(vget_high_f16(x)));
    return vcombine_f16(vcvt_f16_f32(lo), vcvt_f16_f32(hi));
}

/* -------------------------------------------------------------------------
 * Persistent Low-Latency Worker Thread Pool (P-core pinned)
 * ------------------------------------------------------------------------- */
typedef void (*ParallelFn)(void *arg, int tid, int nthreads);

struct NeonConvCtx {
    int        num_threads;
    int        use_fp16_acc;
    uint32_t   max_img_size;

    /* Pre-allocated B_pack buffer: max [N_tiles, K, NR_TILE] */
    __fp16    *b_pack;
    size_t     b_pack_elems;

    /* Per-thread scratch for im2col (pad_plane + col1) */
    __fp16    *t_pad[MAX_WORKERS];
    __fp16    *t_col[MAX_WORKERS];
    size_t     t_pad_elems;
    size_t     t_col_elems;

    /* Worker pool state */
    pthread_t          threads[MAX_WORKERS];
    _Atomic uint32_t   gen;
    _Atomic uint32_t   done_cnt;
    _Atomic uint32_t   sleeping;
    _Atomic int        stop;
    ParallelFn         cur_fn;
    void              *cur_arg;
    int                cur_nthreads;
};

static int discover_p_cores(int *out_cpus, int max_out) {
    int max_freq = 0;
    int freqs[64];
    int n_cpus = (int)sysconf(_SC_NPROCESSORS_ONLN);
    if (n_cpus > 64) n_cpus = 64;
    for (int i = 0; i < n_cpus; ++i) {
        char path[128];
        snprintf(path, sizeof(path),
                 "/sys/devices/system/cpu/cpu%d/cpufreq/cpuinfo_max_freq", i);
        FILE *fp = fopen(path, "r");
        int f = 0;
        if (fp) {
            if (fscanf(fp, "%d", &f) != 1) f = 0;
            fclose(fp);
        }
        freqs[i] = f;
        if (f > max_freq) max_freq = f;
    }
    int cnt = 0;
    for (int i = 0; i < n_cpus && cnt < max_out; ++i) {
        if (max_freq == 0 || freqs[i] >= (int)(max_freq * 0.9)) {
            out_cpus[cnt++] = i;
        }
    }
    return cnt;
}

typedef struct {
    NeonConvCtx *ctx;
    int          tid;
    int          cpu_id;
} WorkerInit;

static void *worker_main(void *arg) {
    WorkerInit *wi = (WorkerInit *)arg;
    NeonConvCtx *ctx = wi->ctx;
    const int tid = wi->tid;
    const int cpu_id = wi->cpu_id;
    free(wi);

    if (cpu_id >= 0) {
        cpu_set_t set;
        CPU_ZERO(&set);
        CPU_SET(cpu_id, &set);
        (void)pthread_setaffinity_np(pthread_self(), sizeof(set), &set);
    }

    uint32_t seen = 0u;
    for (;;) {
        /* Short spin (~25-40 us on M4 Max) before sleeping on futex */
        uint32_t cur = seen;
        for (int spin = 0; spin < 40000; ++spin) {
            cur = atomic_load_explicit(&ctx->gen, memory_order_acquire);
            if (cur != seen) break;
            __asm__ volatile("yield" ::: "memory");
        }
        while (cur == seen) {
            atomic_fetch_add_explicit(&ctx->sleeping, 1u, memory_order_seq_cst);
            cur = atomic_load_explicit(&ctx->gen, memory_order_seq_cst);
            if (cur == seen) {
                futex_wait((volatile uint32_t *)&ctx->gen, seen);
                cur = atomic_load_explicit(&ctx->gen, memory_order_acquire);
            }
            atomic_fetch_sub_explicit(&ctx->sleeping, 1u, memory_order_relaxed);
        }
        seen = cur;
        if (atomic_load_explicit(&ctx->stop, memory_order_acquire)) break;

        if (tid < ctx->cur_nthreads) {
            ctx->cur_fn(ctx->cur_arg, tid, ctx->cur_nthreads);
        }
        atomic_fetch_add_explicit(&ctx->done_cnt, 1u, memory_order_release);
    }
    return NULL;
}

static void parallel_for(NeonConvCtx *ctx, int nthreads, ParallelFn fn, void *arg) {
    if (nthreads <= 1 || ctx->num_threads <= 1) {
        fn(arg, 0, 1);
        return;
    }
    if (nthreads > ctx->num_threads) nthreads = ctx->num_threads;

    ctx->cur_fn       = fn;
    ctx->cur_arg      = arg;
    ctx->cur_nthreads = nthreads;
    atomic_store_explicit(&ctx->done_cnt, 0u, memory_order_relaxed);

    /* Release work to workers (zero syscall if all workers are spinning) */
    atomic_fetch_add_explicit(&ctx->gen, 1u, memory_order_seq_cst);
    if (atomic_load_explicit(&ctx->sleeping, memory_order_seq_cst) > 0u) {
        futex_wake_all((volatile uint32_t *)&ctx->gen);
    }

    /* Main thread executes tid = 0 */
    fn(arg, 0, nthreads);

    /* Spin until all (ctx->num_threads - 1) workers finish */
    const uint32_t expected = (uint32_t)(ctx->num_threads - 1);
    while (atomic_load_explicit(&ctx->done_cnt, memory_order_acquire) < expected) {
        __asm__ volatile("yield" ::: "memory");
    }
}

NeonConvCtx *neon_conv_ctx_create(int num_threads, uint32_t max_img_size) {
    if (num_threads < 1) num_threads = 1;
    if (num_threads > MAX_WORKERS) num_threads = MAX_WORKERS;
    if (max_img_size < 256) max_img_size = 256;

    NeonConvCtx *ctx = (NeonConvCtx *)calloc(1, sizeof(*ctx));
    if (!ctx) return NULL;

    ctx->num_threads  = num_threads;
    ctx->use_fp16_acc = 0; /* default: exact FP32 accumulation via FP16FML */
    ctx->max_img_size = max_img_size;

    /* Max B_pack: e.g. o2o_cv4.0.1 at S: K=85*9=765, N=(S/8)^2; or model.3: K=576, N=(S/8)^2
     * Also model.1: K=144, N=(S/4)^2; model.0: K=27, N=(S/2)^2. */
    const size_t s8  = (size_t)(max_img_size / 8u);
    const size_t s4  = (size_t)(max_img_size / 4u);
    const size_t s2  = (size_t)(max_img_size / 2u);
    const size_t e1  = align_up_sz(s8 * s8, NR_TILE) * 768u;
    const size_t e2  = align_up_sz(s4 * s4, NR_TILE) * 160u;
    const size_t e3  = align_up_sz(s2 * s2, NR_TILE) * 32u;
    size_t max_b     = e1;
    if (e2 > max_b) max_b = e2;
    if (e3 > max_b) max_b = e3;
    ctx->b_pack_elems = max_b + 1024u;
    ctx->b_pack = (__fp16 *)alloc_aligned64(ctx->b_pack_elems * sizeof(__fp16));
    if (!ctx->b_pack) {
        neon_conv_ctx_destroy(ctx);
        return NULL;
    }

    /* Per-thread scratch for 1 padded channel (max in_h/w for 3x3s1 is S/4) and 1 tap col1 (max S/2 * S/2) */
    ctx->t_pad_elems = (s4 + 4u) * (s4 + 4u) + 64u;
    ctx->t_col_elems = align_up_sz(s2 * s2, NR_TILE) + 64u;
    for (int t = 0; t < num_threads; ++t) {
        ctx->t_pad[t] = (__fp16 *)alloc_aligned64(ctx->t_pad_elems * sizeof(__fp16));
        ctx->t_col[t] = (__fp16 *)alloc_aligned64(ctx->t_col_elems * sizeof(__fp16));
        if (!ctx->t_pad[t] || !ctx->t_col[t]) {
            neon_conv_ctx_destroy(ctx);
            return NULL;
        }
    }

    int p_cores[MAX_WORKERS];
    int n_p = discover_p_cores(p_cores, MAX_WORKERS);
    /* Pin main thread to first P-core when running multi-threaded (optional & helpful!) */
    if (n_p > 0) {
        cpu_set_t set;
        CPU_ZERO(&set);
        CPU_SET(p_cores[0], &set);
        (void)pthread_setaffinity_np(pthread_self(), sizeof(set), &set);
    }

    atomic_init(&ctx->gen, 0u);
    atomic_init(&ctx->done_cnt, 0u);
    atomic_init(&ctx->sleeping, 0u);
    atomic_init(&ctx->stop, 0);

    for (int t = 1; t < num_threads; ++t) {
        WorkerInit *wi = (WorkerInit *)malloc(sizeof(*wi));
        wi->ctx = ctx;
        wi->tid = t;
        wi->cpu_id = (t < n_p) ? p_cores[t] : -1;
        if (pthread_create(&ctx->threads[t], NULL, worker_main, wi) != 0) {
            free(wi);
            ctx->num_threads = t;
            break;
        }
    }
    return ctx;
}

void neon_conv_ctx_destroy(NeonConvCtx *ctx) {
    if (!ctx) return;
    if (ctx->num_threads > 1) {
        atomic_store_explicit(&ctx->stop, 1, memory_order_release);
        atomic_fetch_add_explicit(&ctx->gen, 1u, memory_order_release);
        futex_wake_all((volatile uint32_t *)&ctx->gen);
        for (int t = 1; t < ctx->num_threads; ++t) {
            if (ctx->threads[t]) pthread_join(ctx->threads[t], NULL);
        }
    }
    free(ctx->b_pack);
    for (int t = 0; t < MAX_WORKERS; ++t) {
        free(ctx->t_pad[t]);
        free(ctx->t_col[t]);
    }
    free(ctx);
}

int neon_conv_ctx_threads(const NeonConvCtx *ctx) {
    return ctx ? ctx->num_threads : 0;
}

void neon_conv_ctx_set_fp16_acc(NeonConvCtx *ctx, int use_fp16_acc) {
    if (ctx) ctx->use_fp16_acc = use_fp16_acc ? 1 : 0;
}

/* -------------------------------------------------------------------------
 * Sidecar Weight Loader & Pre-Packer
 * ------------------------------------------------------------------------- */
NeonConvOp *neon_conv_load_weights(const char *weights_path, uint32_t *out_num_ops) {
    if (!weights_path || !out_num_ops) return NULL;
    *out_num_ops = 0;

    int fd = open(weights_path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        fprintf(stderr, "neon_conv: open('%s') failed: %s\n", weights_path, strerror(errno));
        return NULL;
    }
    struct stat st;
    if (fstat(fd, &st) < 0 || (size_t)st.st_size < sizeof(Fp16WeightsHeader)) {
        close(fd);
        return NULL;
    }
    const size_t file_size = (size_t)st.st_size;
    const uint8_t *base = (const uint8_t *)mmap(NULL, file_size, PROT_READ, MAP_PRIVATE, fd, 0);
    close(fd);
    if (base == MAP_FAILED) return NULL;

    Fp16WeightsHeader hdr;
    memcpy(&hdr, base, sizeof(hdr));
    if (hdr.magic != FP16W_MAGIC || hdr.version != FP16W_VERSION || hdr.num_ops == 0u) {
        fprintf(stderr, "neon_conv: bad weights header in '%s'\n", weights_path);
        munmap((void *)base, file_size);
        return NULL;
    }

    const Fp16WeightOpEntry *ents = (const Fp16WeightOpEntry *)(base + sizeof(Fp16WeightsHeader));
    NeonConvOp *ops = (NeonConvOp *)calloc(hdr.num_ops, sizeof(NeonConvOp));
    if (!ops) {
        munmap((void *)base, file_size);
        return NULL;
    }

    for (uint32_t i = 0; i < hdr.num_ops; ++i) {
        const Fp16WeightOpEntry *e = &ents[i];
        NeonConvOp *op = &ops[i];
        memcpy(op->name, e->name, sizeof(op->name));
        op->name[sizeof(op->name) - 1] = '\0';
        op->op_kind   = e->op_kind;
        op->cin       = e->cin;
        op->cout      = e->cout;
        op->cout_pad8 = align_up_u32(e->cout, MR_TILE);
        op->kh        = e->kh;
        op->kw        = e->kw;
        op->stride    = e->stride;
        op->pad       = e->pad;
        op->groups    = e->groups;
        op->act_silu  = e->act_silu;

        const __fp16 *w_src = (const __fp16 *)(base + e->weight_off);
        const float  *b_src = (const float *)(base + e->bias_off);

        op->bias = (float *)alloc_aligned64((size_t)op->cout_pad8 * sizeof(float));
        memcpy(op->bias, b_src, (size_t)e->cout * sizeof(float));

        if (e->op_kind == ANEB_OP_DWCONV3X3_S1) {
            op->k_dim = 9u;
            op->w_packed = (__fp16 *)alloc_aligned64((size_t)e->cout * 9u * sizeof(__fp16));
            memcpy(op->w_packed, w_src, (size_t)e->cout * 9u * sizeof(__fp16));
        } else {
            const uint32_t K = e->cin * e->kh * e->kw;
            op->k_dim = K;
            /* Pack W[cout, K] -> W_packed[cout_pad8 / 8, K, 8] */
            op->w_packed = (__fp16 *)alloc_aligned64((size_t)op->cout_pad8 * K * sizeof(__fp16));
            const uint32_t m_tiles = op->cout_pad8 / MR_TILE;
            for (uint32_t mt = 0; mt < m_tiles; ++mt) {
                const uint32_t m0 = mt * MR_TILE;
                __fp16 *dst_tile = op->w_packed + (size_t)mt * K * MR_TILE;
                for (uint32_t k = 0; k < K; ++k) {
                    __fp16 *dk = dst_tile + (size_t)k * MR_TILE;
                    for (uint32_t r = 0; r < MR_TILE; ++r) {
                        const uint32_t oc = m0 + r;
                        dk[r] = (oc < e->cout) ? w_src[(size_t)oc * K + k] : (__fp16)0.0f;
                    }
                }
            }
        }
    }

    munmap((void *)base, file_size);
    *out_num_ops = hdr.num_ops;
    return ops;
}

void neon_conv_free_weights(NeonConvOp *ops, uint32_t num_ops) {
    if (!ops) return;
    for (uint32_t i = 0; i < num_ops; ++i) {
        free(ops[i].w_packed);
        free(ops[i].bias);
    }
    free(ops);
}

const NeonConvOp *neon_conv_find_op(const NeonConvOp *ops, uint32_t num_ops, const char *name) {
    for (uint32_t i = 0; i < num_ops; ++i) {
        if (strcmp(ops[i].name, name) == 0) return &ops[i];
    }
    return NULL;
}

/* -------------------------------------------------------------------------
 * Input Packing (to B_pack[N_tiles, K, 16])
 * ------------------------------------------------------------------------- */
typedef struct {
    NeonConvCtx   *ctx;
    const __fp16  *src;
    uint32_t       cin;
    uint32_t       in_h;
    uint32_t       in_w;
    uint32_t       src_row_el;
    uint32_t       out_h;
    uint32_t       out_w;
    uint32_t       k_dim;
    uint32_t       n_tiles;
    uint32_t       op_kind;
} PackJob;

/* Pack 1x1 (or pre-im2col'd [K, out_h, out_w]) into B_pack[n_tiles, K, 16] */
static void pack_1x1_worker(void *arg, int tid, int nthreads) {
    const PackJob *j = (const PackJob *)arg;
    const uint32_t K = j->k_dim;
    const uint32_t H = j->out_h;
    const uint32_t W = j->out_w;
    const uint32_t N = H * W;
    const uint32_t n_tiles = j->n_tiles;
    const uint32_t src_row_el = j->src_row_el;
    const size_t   tile_stride = (size_t)K * NR_TILE;
    __fp16 *b_pack = j->ctx->b_pack;
    __fp16 *col1   = j->ctx->t_col[tid];

    const uint32_t k0 = (K * (uint32_t)tid) / (uint32_t)nthreads;
    const uint32_t k1 = (K * (uint32_t)(tid + 1)) / (uint32_t)nthreads;

    if (src_row_el == W) {
        const uint32_t full_tiles = N / NR_TILE;
        const uint32_t rem = N - full_tiles * NR_TILE;
        for (uint32_t k = k0; k < k1; ++k) {
            const __fp16 *sp = j->src + (size_t)k * N;
            __fp16 *dp = b_pack + (size_t)k * NR_TILE;
            for (uint32_t nt = 0; nt < full_tiles; ++nt) {
                vst1q_f16(dp + 0, vld1q_f16(sp + 0));
                vst1q_f16(dp + 8, vld1q_f16(sp + 8));
                sp += NR_TILE;
                dp += tile_stride;
            }
            if (rem) {
                for (uint32_t r = 0; r < rem; ++r) dp[r] = sp[r];
                for (uint32_t r = rem; r < NR_TILE; ++r) dp[r] = (__fp16)0.0f;
            }
        }
    } else {
        const uint32_t N_pad = n_tiles * NR_TILE;
        const size_t row_bytes = (size_t)W * sizeof(__fp16);
        for (uint32_t k = k0; k < k1; ++k) {
            const __fp16 *sp = j->src + (size_t)k * H * src_row_el;
            __fp16 *cp = col1;
            for (uint32_t y = 0; y < H; ++y) {
                memcpy(cp, sp, row_bytes);
                sp += src_row_el;
                cp += W;
            }
            if (N_pad > N) memset(col1 + N, 0, (size_t)(N_pad - N) * sizeof(__fp16));

            const __fp16 *src_c = col1;
            __fp16 *dp = b_pack + (size_t)k * NR_TILE;
            for (uint32_t nt = 0; nt < n_tiles; ++nt) {
                vst1q_f16(dp + 0, vld1q_f16(src_c + 0));
                vst1q_f16(dp + 8, vld1q_f16(src_c + 8));
                src_c += NR_TILE;
                dp += tile_stride;
            }
        }
    }
}

/* Fused im2col(3x3, s=1, p=1) + pack into B_pack[n_tiles, Cin*9, 16] */
static void pack_3x3_s1_worker(void *arg, int tid, int nthreads) {
    const PackJob *j = (const PackJob *)arg;
    const uint32_t C = j->cin;
    const uint32_t H = j->in_h;
    const uint32_t W = j->in_w;
    const uint32_t N = H * W;
    const uint32_t n_tiles = j->n_tiles;
    const uint32_t N_pad = n_tiles * NR_TILE;
    const uint32_t K = j->k_dim;
    const size_t   tile_stride = (size_t)K * NR_TILE;
    const uint32_t Wp = W + 2u;
    const size_t   row_bytes = (size_t)W * sizeof(__fp16);

    __fp16 *b_pack = j->ctx->b_pack;
    __fp16 *pad_p  = j->ctx->t_pad[tid];
    __fp16 *col1   = j->ctx->t_col[tid];

    const uint32_t c0 = (C * (uint32_t)tid) / (uint32_t)nthreads;
    const uint32_t c1 = (C * (uint32_t)(tid + 1)) / (uint32_t)nthreads;

    /* Zero top & bottom rows of pad_p once */
    memset(pad_p, 0, (size_t)Wp * sizeof(__fp16));
    memset(pad_p + (size_t)(H + 1u) * Wp, 0, (size_t)Wp * sizeof(__fp16));
    if (N_pad > N) memset(col1 + N, 0, (size_t)(N_pad - N) * sizeof(__fp16));

    for (uint32_t c = c0; c < c1; ++c) {
        const __fp16 *sc = j->src + (size_t)c * H * j->src_row_el;
        for (uint32_t y = 0; y < H; ++y) {
            __fp16 *pr = pad_p + (size_t)(y + 1u) * Wp;
            pr[0] = (__fp16)0.0f;
            memcpy(pr + 1, sc + (size_t)y * j->src_row_el, row_bytes);
            pr[W + 1u] = (__fp16)0.0f;
        }

        for (uint32_t ky = 0; ky < 3u; ++ky) {
            for (uint32_t kx = 0; kx < 3u; ++kx) {
                const uint32_t k = c * 9u + ky * 3u + kx;
                __fp16 *cp = col1;
                const __fp16 *pr = pad_p + (size_t)ky * Wp + kx;
                for (uint32_t y = 0; y < H; ++y) {
                    memcpy(cp, pr, row_bytes);
                    pr += Wp;
                    cp += W;
                }
                const __fp16 *src_c = col1;
                __fp16 *dp = b_pack + (size_t)k * NR_TILE;
                for (uint32_t nt = 0; nt < n_tiles; ++nt) {
                    vst1q_f16(dp + 0, vld1q_f16(src_c + 0));
                    vst1q_f16(dp + 8, vld1q_f16(src_c + 8));
                    src_c += NR_TILE;
                    dp += tile_stride;
                }
            }
        }
    }
}

/* Fused im2col(3x3, s=2, p=1) + pack into B_pack[n_tiles, Cin*9, 16] */
static void pack_3x3_s2_worker(void *arg, int tid, int nthreads) {
    const PackJob *j = (const PackJob *)arg;
    const uint32_t C  = j->cin;
    const uint32_t h2 = j->in_h;
    const uint32_t ho = j->out_h;
    const uint32_t wo = j->out_w;
    const uint32_t N  = ho * wo;
    const uint32_t n_tiles = j->n_tiles;
    const uint32_t N_pad = n_tiles * NR_TILE;
    const uint32_t K = j->k_dim;
    const size_t   tile_stride = (size_t)K * NR_TILE;
    const uint32_t src_row_el = j->src_row_el;
    const uint32_t wo_vec = wo & ~7u;
    const float16x8_t vzero = vdupq_n_f16((__fp16)0.0f);

    __fp16 *b_pack = j->ctx->b_pack;
    /* Use col1 as 3 tap rows at a time? Simpler: write 9 taps per channel into b_pack directly via col1 */
    __fp16 *col1 = j->ctx->t_col[tid];
    if (N_pad > N) memset(col1 + N, 0, (size_t)(N_pad - N) * sizeof(__fp16));

    const uint32_t c0 = (C * (uint32_t)tid) / (uint32_t)nthreads;
    const uint32_t c1 = (C * (uint32_t)(tid + 1)) / (uint32_t)nthreads;

    for (uint32_t c = c0; c < c1; ++c) {
        const __fp16 *sc = j->src + (size_t)c * h2 * src_row_el;
        for (uint32_t ky = 0; ky < 3u; ++ky) {
            for (uint32_t kx = 0; kx < 3u; ++kx) {
                const uint32_t k = c * 9u + ky * 3u + kx;
                for (uint32_t oy = 0; oy < ho; ++oy) {
                    const int sy = (int)(2u * oy + ky) - 1;
                    __fp16 *drow = col1 + (size_t)oy * wo;
                    if (sy < 0 || sy >= (int)h2) {
                        memset(drow, 0, (size_t)wo * sizeof(__fp16));
                        continue;
                    }
                    const __fp16 *srow = sc + (size_t)sy * src_row_el;
                    if (kx == 0u) {
                        float16x8_t prev_odd = vzero;
                        for (uint32_t ox = 0; ox < wo_vec; ox += 8u) {
                            float16x8x2_t de = vld2q_f16(srow + 2u * ox);
                            vst1q_f16(drow + ox, vextq_f16(prev_odd, de.val[1], 7));
                            prev_odd = de.val[1];
                        }
                        for (uint32_t ox = wo_vec; ox < wo; ++ox) {
                            drow[ox] = (ox == 0u) ? (__fp16)0.0f : srow[2u * ox - 1u];
                        }
                    } else if (kx == 1u) {
                        for (uint32_t ox = 0; ox < wo_vec; ox += 8u) {
                            float16x8x2_t de = vld2q_f16(srow + 2u * ox);
                            vst1q_f16(drow + ox, de.val[0]);
                        }
                        for (uint32_t ox = wo_vec; ox < wo; ++ox) drow[ox] = srow[2u * ox];
                    } else {
                        for (uint32_t ox = 0; ox < wo_vec; ox += 8u) {
                            float16x8x2_t de = vld2q_f16(srow + 2u * ox);
                            vst1q_f16(drow + ox, de.val[1]);
                        }
                        for (uint32_t ox = wo_vec; ox < wo; ++ox) drow[ox] = srow[2u * ox + 1u];
                    }
                }
                const __fp16 *src_c = col1;
                __fp16 *dp = b_pack + (size_t)k * NR_TILE;
                for (uint32_t nt = 0; nt < n_tiles; ++nt) {
                    vst1q_f16(dp + 0, vld1q_f16(src_c + 0));
                    vst1q_f16(dp + 8, vld1q_f16(src_c + 8));
                    src_c += NR_TILE;
                    dp += tile_stride;
                }
            }
        }
    }
}

/* -------------------------------------------------------------------------
 * GEMM Microkernels:
 *   1) FP32-acc 8x8 via ARMv8.2 FP16FML (vfmlalq_laneq_low/high_f16)
 *   2) FP16-acc 8x16 via NEON FP16 FMA (vfmaq_laneq_f16)
 * ------------------------------------------------------------------------- */

/* Write 8 output channels x n_valid (<=16) pixels into [Cout, H, dst_row_el] */
static inline void store_tile_8x16_f16(__fp16 *dst,
                                       uint32_t m0,
                                       uint32_t cout,
                                       uint32_t n0,
                                       uint32_t N,
                                       uint32_t H,
                                       uint32_t W,
                                       uint32_t dst_row_el,
                                       const float16x8_t out_lo[8],
                                       const float16x8_t out_hi[8]) {
    const uint32_t m_lim = (m0 + MR_TILE <= cout) ? MR_TILE : (cout - m0);
    const size_t plane = (size_t)H * dst_row_el;
    const uint32_t n_valid = (n0 + NR_TILE <= N) ? NR_TILE : (N - n0);

    if (dst_row_el == W) {
        if (n_valid == NR_TILE) {
            for (uint32_t r = 0; r < m_lim; ++r) {
                __fp16 *dp = dst + (size_t)(m0 + r) * plane + n0;
                vst1q_f16(dp + 0, out_lo[r]);
                vst1q_f16(dp + 8, out_hi[r]);
            }
            return;
        }
        __fp16 tmp[16];
        for (uint32_t r = 0; r < m_lim; ++r) {
            vst1q_f16(tmp + 0, out_lo[r]);
            vst1q_f16(tmp + 8, out_hi[r]);
            __fp16 *dp = dst + (size_t)(m0 + r) * plane + n0;
            memcpy(dp, tmp, (size_t)n_valid * sizeof(__fp16));
        }
        return;
    }

    /* Row-padded output: fast path if all n_valid pixels fall in the same row y */
    const uint32_t y0 = n0 / W;
    const uint32_t x0 = n0 - y0 * W;
    if (x0 + n_valid <= W) {
        if (n_valid == NR_TILE) {
            for (uint32_t r = 0; r < m_lim; ++r) {
                __fp16 *dp = dst + (size_t)(m0 + r) * plane + (size_t)y0 * dst_row_el + x0;
                vst1q_f16(dp + 0, out_lo[r]);
                vst1q_f16(dp + 8, out_hi[r]);
            }
        } else {
            __fp16 tmp[16];
            for (uint32_t r = 0; r < m_lim; ++r) {
                vst1q_f16(tmp + 0, out_lo[r]);
                vst1q_f16(tmp + 8, out_hi[r]);
                __fp16 *dp = dst + (size_t)(m0 + r) * plane + (size_t)y0 * dst_row_el + x0;
                memcpy(dp, tmp, (size_t)n_valid * sizeof(__fp16));
            }
        }
    } else {
        /* Spans row boundary (e.g. W=10, 20, 40) */
        const uint32_t first = W - x0;
        const uint32_t rest  = n_valid - first;
        __fp16 tmp[16];
        for (uint32_t r = 0; r < m_lim; ++r) {
            vst1q_f16(tmp + 0, out_lo[r]);
            vst1q_f16(tmp + 8, out_hi[r]);
            __fp16 *base_c = dst + (size_t)(m0 + r) * plane;
            memcpy(base_c + (size_t)y0 * dst_row_el + x0, tmp, (size_t)first * sizeof(__fp16));
            uint32_t rem = rest;
            uint32_t off = first;
            uint32_t yy  = y0 + 1u;
            while (rem > 0u) {
                uint32_t take = (rem < W) ? rem : W;
                memcpy(base_c + (size_t)yy * dst_row_el, tmp + off, (size_t)take * sizeof(__fp16));
                rem -= take;
                off += take;
                yy++;
            }
        }
    }
}

/* Exact FP32-accumulated 8x16 tile using ARMv8.2 FP16FML (two 8x8 passes) */
static inline void gemm_tile_8x16_fp32acc(const __fp16 *w_tile,
                                          const __fp16 *b_tile,
                                          const float  *bias8,
                                          uint32_t K,
                                          int act_silu,
                                          float16x8_t out_lo[8],
                                          float16x8_t out_hi[8]) {
    /* Half 0: pixels [0..7] */
    {
        float32x4_t c0_l = vdupq_n_f32(bias8[0]), c0_h = c0_l;
        float32x4_t c1_l = vdupq_n_f32(bias8[1]), c1_h = c1_l;
        float32x4_t c2_l = vdupq_n_f32(bias8[2]), c2_h = c2_l;
        float32x4_t c3_l = vdupq_n_f32(bias8[3]), c3_h = c3_l;
        float32x4_t c4_l = vdupq_n_f32(bias8[4]), c4_h = c4_l;
        float32x4_t c5_l = vdupq_n_f32(bias8[5]), c5_h = c5_l;
        float32x4_t c6_l = vdupq_n_f32(bias8[6]), c6_h = c6_l;
        float32x4_t c7_l = vdupq_n_f32(bias8[7]), c7_h = c7_l;

        const __fp16 *wp = w_tile;
        const __fp16 *bp = b_tile;
        uint32_t k = 0;
        for (; k + 2u <= K; k += 2u) {
            float16x8_t a0 = vld1q_f16(wp + 0);
            float16x8_t b0 = vld1q_f16(bp + 0);
            float16x8_t a1 = vld1q_f16(wp + 8);
            float16x8_t b1 = vld1q_f16(bp + 16);
            wp += 16;
            bp += 32;

            c0_l = vfmlalq_laneq_low_f16(c0_l, b0, a0, 0);
            c0_h = vfmlalq_laneq_high_f16(c0_h, b0, a0, 0);
            c1_l = vfmlalq_laneq_low_f16(c1_l, b0, a0, 1);
            c1_h = vfmlalq_laneq_high_f16(c1_h, b0, a0, 1);
            c2_l = vfmlalq_laneq_low_f16(c2_l, b0, a0, 2);
            c2_h = vfmlalq_laneq_high_f16(c2_h, b0, a0, 2);
            c3_l = vfmlalq_laneq_low_f16(c3_l, b0, a0, 3);
            c3_h = vfmlalq_laneq_high_f16(c3_h, b0, a0, 3);
            c4_l = vfmlalq_laneq_low_f16(c4_l, b0, a0, 4);
            c4_h = vfmlalq_laneq_high_f16(c4_h, b0, a0, 4);
            c5_l = vfmlalq_laneq_low_f16(c5_l, b0, a0, 5);
            c5_h = vfmlalq_laneq_high_f16(c5_h, b0, a0, 5);
            c6_l = vfmlalq_laneq_low_f16(c6_l, b0, a0, 6);
            c6_h = vfmlalq_laneq_high_f16(c6_h, b0, a0, 6);
            c7_l = vfmlalq_laneq_low_f16(c7_l, b0, a0, 7);
            c7_h = vfmlalq_laneq_high_f16(c7_h, b0, a0, 7);

            c0_l = vfmlalq_laneq_low_f16(c0_l, b1, a1, 0);
            c0_h = vfmlalq_laneq_high_f16(c0_h, b1, a1, 0);
            c1_l = vfmlalq_laneq_low_f16(c1_l, b1, a1, 1);
            c1_h = vfmlalq_laneq_high_f16(c1_h, b1, a1, 1);
            c2_l = vfmlalq_laneq_low_f16(c2_l, b1, a1, 2);
            c2_h = vfmlalq_laneq_high_f16(c2_h, b1, a1, 2);
            c3_l = vfmlalq_laneq_low_f16(c3_l, b1, a1, 3);
            c3_h = vfmlalq_laneq_high_f16(c3_h, b1, a1, 3);
            c4_l = vfmlalq_laneq_low_f16(c4_l, b1, a1, 4);
            c4_h = vfmlalq_laneq_high_f16(c4_h, b1, a1, 4);
            c5_l = vfmlalq_laneq_low_f16(c5_l, b1, a1, 5);
            c5_h = vfmlalq_laneq_high_f16(c5_h, b1, a1, 5);
            c6_l = vfmlalq_laneq_low_f16(c6_l, b1, a1, 6);
            c6_h = vfmlalq_laneq_high_f16(c6_h, b1, a1, 6);
            c7_l = vfmlalq_laneq_low_f16(c7_l, b1, a1, 7);
            c7_h = vfmlalq_laneq_high_f16(c7_h, b1, a1, 7);
        }
        for (; k < K; ++k) {
            float16x8_t a = vld1q_f16(wp);
            float16x8_t b = vld1q_f16(bp);
            wp += 8;
            bp += 16;

            c0_l = vfmlalq_laneq_low_f16(c0_l, b, a, 0);
            c0_h = vfmlalq_laneq_high_f16(c0_h, b, a, 0);
            c1_l = vfmlalq_laneq_low_f16(c1_l, b, a, 1);
            c1_h = vfmlalq_laneq_high_f16(c1_h, b, a, 1);
            c2_l = vfmlalq_laneq_low_f16(c2_l, b, a, 2);
            c2_h = vfmlalq_laneq_high_f16(c2_h, b, a, 2);
            c3_l = vfmlalq_laneq_low_f16(c3_l, b, a, 3);
            c3_h = vfmlalq_laneq_high_f16(c3_h, b, a, 3);
            c4_l = vfmlalq_laneq_low_f16(c4_l, b, a, 4);
            c4_h = vfmlalq_laneq_high_f16(c4_h, b, a, 4);
            c5_l = vfmlalq_laneq_low_f16(c5_l, b, a, 5);
            c5_h = vfmlalq_laneq_high_f16(c5_h, b, a, 5);
            c6_l = vfmlalq_laneq_low_f16(c6_l, b, a, 6);
            c6_h = vfmlalq_laneq_high_f16(c6_h, b, a, 6);
            c7_l = vfmlalq_laneq_low_f16(c7_l, b, a, 7);
            c7_h = vfmlalq_laneq_high_f16(c7_h, b, a, 7);
        }

        if (act_silu) {
            c0_l = neon_silu_f32(c0_l); c0_h = neon_silu_f32(c0_h);
            c1_l = neon_silu_f32(c1_l); c1_h = neon_silu_f32(c1_h);
            c2_l = neon_silu_f32(c2_l); c2_h = neon_silu_f32(c2_h);
            c3_l = neon_silu_f32(c3_l); c3_h = neon_silu_f32(c3_h);
            c4_l = neon_silu_f32(c4_l); c4_h = neon_silu_f32(c4_h);
            c5_l = neon_silu_f32(c5_l); c5_h = neon_silu_f32(c5_h);
            c6_l = neon_silu_f32(c6_l); c6_h = neon_silu_f32(c6_h);
            c7_l = neon_silu_f32(c7_l); c7_h = neon_silu_f32(c7_h);
        }
        out_lo[0] = vcombine_f16(vcvt_f16_f32(c0_l), vcvt_f16_f32(c0_h));
        out_lo[1] = vcombine_f16(vcvt_f16_f32(c1_l), vcvt_f16_f32(c1_h));
        out_lo[2] = vcombine_f16(vcvt_f16_f32(c2_l), vcvt_f16_f32(c2_h));
        out_lo[3] = vcombine_f16(vcvt_f16_f32(c3_l), vcvt_f16_f32(c3_h));
        out_lo[4] = vcombine_f16(vcvt_f16_f32(c4_l), vcvt_f16_f32(c4_h));
        out_lo[5] = vcombine_f16(vcvt_f16_f32(c5_l), vcvt_f16_f32(c5_h));
        out_lo[6] = vcombine_f16(vcvt_f16_f32(c6_l), vcvt_f16_f32(c6_h));
        out_lo[7] = vcombine_f16(vcvt_f16_f32(c7_l), vcvt_f16_f32(c7_h));
    }

    /* Half 1: pixels [8..15] */
    {
        float32x4_t c0_l = vdupq_n_f32(bias8[0]), c0_h = c0_l;
        float32x4_t c1_l = vdupq_n_f32(bias8[1]), c1_h = c1_l;
        float32x4_t c2_l = vdupq_n_f32(bias8[2]), c2_h = c2_l;
        float32x4_t c3_l = vdupq_n_f32(bias8[3]), c3_h = c3_l;
        float32x4_t c4_l = vdupq_n_f32(bias8[4]), c4_h = c4_l;
        float32x4_t c5_l = vdupq_n_f32(bias8[5]), c5_h = c5_l;
        float32x4_t c6_l = vdupq_n_f32(bias8[6]), c6_h = c6_l;
        float32x4_t c7_l = vdupq_n_f32(bias8[7]), c7_h = c7_l;

        const __fp16 *wp = w_tile;
        const __fp16 *bp = b_tile + 8;
        uint32_t k = 0;
        for (; k + 2u <= K; k += 2u) {
            float16x8_t a0 = vld1q_f16(wp + 0);
            float16x8_t b0 = vld1q_f16(bp + 0);
            float16x8_t a1 = vld1q_f16(wp + 8);
            float16x8_t b1 = vld1q_f16(bp + 16);
            wp += 16;
            bp += 32;

            c0_l = vfmlalq_laneq_low_f16(c0_l, b0, a0, 0);
            c0_h = vfmlalq_laneq_high_f16(c0_h, b0, a0, 0);
            c1_l = vfmlalq_laneq_low_f16(c1_l, b0, a0, 1);
            c1_h = vfmlalq_laneq_high_f16(c1_h, b0, a0, 1);
            c2_l = vfmlalq_laneq_low_f16(c2_l, b0, a0, 2);
            c2_h = vfmlalq_laneq_high_f16(c2_h, b0, a0, 2);
            c3_l = vfmlalq_laneq_low_f16(c3_l, b0, a0, 3);
            c3_h = vfmlalq_laneq_high_f16(c3_h, b0, a0, 3);
            c4_l = vfmlalq_laneq_low_f16(c4_l, b0, a0, 4);
            c4_h = vfmlalq_laneq_high_f16(c4_h, b0, a0, 4);
            c5_l = vfmlalq_laneq_low_f16(c5_l, b0, a0, 5);
            c5_h = vfmlalq_laneq_high_f16(c5_h, b0, a0, 5);
            c6_l = vfmlalq_laneq_low_f16(c6_l, b0, a0, 6);
            c6_h = vfmlalq_laneq_high_f16(c6_h, b0, a0, 6);
            c7_l = vfmlalq_laneq_low_f16(c7_l, b0, a0, 7);
            c7_h = vfmlalq_laneq_high_f16(c7_h, b0, a0, 7);

            c0_l = vfmlalq_laneq_low_f16(c0_l, b1, a1, 0);
            c0_h = vfmlalq_laneq_high_f16(c0_h, b1, a1, 0);
            c1_l = vfmlalq_laneq_low_f16(c1_l, b1, a1, 1);
            c1_h = vfmlalq_laneq_high_f16(c1_h, b1, a1, 1);
            c2_l = vfmlalq_laneq_low_f16(c2_l, b1, a1, 2);
            c2_h = vfmlalq_laneq_high_f16(c2_h, b1, a1, 2);
            c3_l = vfmlalq_laneq_low_f16(c3_l, b1, a1, 3);
            c3_h = vfmlalq_laneq_high_f16(c3_h, b1, a1, 3);
            c4_l = vfmlalq_laneq_low_f16(c4_l, b1, a1, 4);
            c4_h = vfmlalq_laneq_high_f16(c4_h, b1, a1, 4);
            c5_l = vfmlalq_laneq_low_f16(c5_l, b1, a1, 5);
            c5_h = vfmlalq_laneq_high_f16(c5_h, b1, a1, 5);
            c6_l = vfmlalq_laneq_low_f16(c6_l, b1, a1, 6);
            c6_h = vfmlalq_laneq_high_f16(c6_h, b1, a1, 6);
            c7_l = vfmlalq_laneq_low_f16(c7_l, b1, a1, 7);
            c7_h = vfmlalq_laneq_high_f16(c7_h, b1, a1, 7);
        }
        for (; k < K; ++k) {
            float16x8_t a = vld1q_f16(wp);
            float16x8_t b = vld1q_f16(bp);
            wp += 8;
            bp += 16;

            c0_l = vfmlalq_laneq_low_f16(c0_l, b, a, 0);
            c0_h = vfmlalq_laneq_high_f16(c0_h, b, a, 0);
            c1_l = vfmlalq_laneq_low_f16(c1_l, b, a, 1);
            c1_h = vfmlalq_laneq_high_f16(c1_h, b, a, 1);
            c2_l = vfmlalq_laneq_low_f16(c2_l, b, a, 2);
            c2_h = vfmlalq_laneq_high_f16(c2_h, b, a, 2);
            c3_l = vfmlalq_laneq_low_f16(c3_l, b, a, 3);
            c3_h = vfmlalq_laneq_high_f16(c3_h, b, a, 3);
            c4_l = vfmlalq_laneq_low_f16(c4_l, b, a, 4);
            c4_h = vfmlalq_laneq_high_f16(c4_h, b, a, 4);
            c5_l = vfmlalq_laneq_low_f16(c5_l, b, a, 5);
            c5_h = vfmlalq_laneq_high_f16(c5_h, b, a, 5);
            c6_l = vfmlalq_laneq_low_f16(c6_l, b, a, 6);
            c6_h = vfmlalq_laneq_high_f16(c6_h, b, a, 6);
            c7_l = vfmlalq_laneq_low_f16(c7_l, b, a, 7);
            c7_h = vfmlalq_laneq_high_f16(c7_h, b, a, 7);
        }

        if (act_silu) {
            c0_l = neon_silu_f32(c0_l); c0_h = neon_silu_f32(c0_h);
            c1_l = neon_silu_f32(c1_l); c1_h = neon_silu_f32(c1_h);
            c2_l = neon_silu_f32(c2_l); c2_h = neon_silu_f32(c2_h);
            c3_l = neon_silu_f32(c3_l); c3_h = neon_silu_f32(c3_h);
            c4_l = neon_silu_f32(c4_l); c4_h = neon_silu_f32(c4_h);
            c5_l = neon_silu_f32(c5_l); c5_h = neon_silu_f32(c5_h);
            c6_l = neon_silu_f32(c6_l); c6_h = neon_silu_f32(c6_h);
            c7_l = neon_silu_f32(c7_l); c7_h = neon_silu_f32(c7_h);
        }
        out_hi[0] = vcombine_f16(vcvt_f16_f32(c0_l), vcvt_f16_f32(c0_h));
        out_hi[1] = vcombine_f16(vcvt_f16_f32(c1_l), vcvt_f16_f32(c1_h));
        out_hi[2] = vcombine_f16(vcvt_f16_f32(c2_l), vcvt_f16_f32(c2_h));
        out_hi[3] = vcombine_f16(vcvt_f16_f32(c3_l), vcvt_f16_f32(c3_h));
        out_hi[4] = vcombine_f16(vcvt_f16_f32(c4_l), vcvt_f16_f32(c4_h));
        out_hi[5] = vcombine_f16(vcvt_f16_f32(c5_l), vcvt_f16_f32(c5_h));
        out_hi[6] = vcombine_f16(vcvt_f16_f32(c6_l), vcvt_f16_f32(c6_h));
        out_hi[7] = vcombine_f16(vcvt_f16_f32(c7_l), vcvt_f16_f32(c7_h));
    }
}

/* Ultra-fast native FP16 8x16 microkernel using vfmaq_laneq_f16 */
static inline void gemm_tile_8x16_fp16acc(const __fp16 *w_tile,
                                          const __fp16 *b_tile,
                                          const float  *bias8,
                                          uint32_t K,
                                          int act_silu,
                                          float16x8_t out_lo[8],
                                          float16x8_t out_hi[8]) {
    float16x8_t c00 = vdupq_n_f16((__fp16)bias8[0]), c01 = c00;
    float16x8_t c10 = vdupq_n_f16((__fp16)bias8[1]), c11 = c10;
    float16x8_t c20 = vdupq_n_f16((__fp16)bias8[2]), c21 = c20;
    float16x8_t c30 = vdupq_n_f16((__fp16)bias8[3]), c31 = c30;
    float16x8_t c40 = vdupq_n_f16((__fp16)bias8[4]), c41 = c40;
    float16x8_t c50 = vdupq_n_f16((__fp16)bias8[5]), c51 = c50;
    float16x8_t c60 = vdupq_n_f16((__fp16)bias8[6]), c61 = c60;
    float16x8_t c70 = vdupq_n_f16((__fp16)bias8[7]), c71 = c70;

    const __fp16 *wp = w_tile;
    const __fp16 *bp = b_tile;
    uint32_t k = 0;
    for (; k + 2u <= K; k += 2u) {
        float16x8_t a0  = vld1q_f16(wp + 0);
        float16x8_t b00 = vld1q_f16(bp + 0);
        float16x8_t b01 = vld1q_f16(bp + 8);
        float16x8_t a1  = vld1q_f16(wp + 8);
        float16x8_t b10 = vld1q_f16(bp + 16);
        float16x8_t b11 = vld1q_f16(bp + 24);
        wp += 16;
        bp += 32;

        c00 = vfmaq_laneq_f16(c00, b00, a0, 0); c01 = vfmaq_laneq_f16(c01, b01, a0, 0);
        c10 = vfmaq_laneq_f16(c10, b00, a0, 1); c11 = vfmaq_laneq_f16(c11, b01, a0, 1);
        c20 = vfmaq_laneq_f16(c20, b00, a0, 2); c21 = vfmaq_laneq_f16(c21, b01, a0, 2);
        c30 = vfmaq_laneq_f16(c30, b00, a0, 3); c31 = vfmaq_laneq_f16(c31, b01, a0, 3);
        c40 = vfmaq_laneq_f16(c40, b00, a0, 4); c41 = vfmaq_laneq_f16(c41, b01, a0, 4);
        c50 = vfmaq_laneq_f16(c50, b00, a0, 5); c51 = vfmaq_laneq_f16(c51, b01, a0, 5);
        c60 = vfmaq_laneq_f16(c60, b00, a0, 6); c61 = vfmaq_laneq_f16(c61, b01, a0, 6);
        c70 = vfmaq_laneq_f16(c70, b00, a0, 7); c71 = vfmaq_laneq_f16(c71, b01, a0, 7);

        c00 = vfmaq_laneq_f16(c00, b10, a1, 0); c01 = vfmaq_laneq_f16(c01, b11, a1, 0);
        c10 = vfmaq_laneq_f16(c10, b10, a1, 1); c11 = vfmaq_laneq_f16(c11, b11, a1, 1);
        c20 = vfmaq_laneq_f16(c20, b10, a1, 2); c21 = vfmaq_laneq_f16(c21, b11, a1, 2);
        c30 = vfmaq_laneq_f16(c30, b10, a1, 3); c31 = vfmaq_laneq_f16(c31, b11, a1, 3);
        c40 = vfmaq_laneq_f16(c40, b10, a1, 4); c41 = vfmaq_laneq_f16(c41, b11, a1, 4);
        c50 = vfmaq_laneq_f16(c50, b10, a1, 5); c51 = vfmaq_laneq_f16(c51, b11, a1, 5);
        c60 = vfmaq_laneq_f16(c60, b10, a1, 6); c61 = vfmaq_laneq_f16(c61, b11, a1, 6);
        c70 = vfmaq_laneq_f16(c70, b10, a1, 7); c71 = vfmaq_laneq_f16(c71, b11, a1, 7);
    }
    for (; k < K; ++k) {
        float16x8_t a  = vld1q_f16(wp);
        float16x8_t b0 = vld1q_f16(bp + 0);
        float16x8_t b1 = vld1q_f16(bp + 8);
        wp += 8;
        bp += 16;

        c00 = vfmaq_laneq_f16(c00, b0, a, 0); c01 = vfmaq_laneq_f16(c01, b1, a, 0);
        c10 = vfmaq_laneq_f16(c10, b0, a, 1); c11 = vfmaq_laneq_f16(c11, b1, a, 1);
        c20 = vfmaq_laneq_f16(c20, b0, a, 2); c21 = vfmaq_laneq_f16(c21, b1, a, 2);
        c30 = vfmaq_laneq_f16(c30, b0, a, 3); c31 = vfmaq_laneq_f16(c31, b1, a, 3);
        c40 = vfmaq_laneq_f16(c40, b0, a, 4); c41 = vfmaq_laneq_f16(c41, b1, a, 4);
        c50 = vfmaq_laneq_f16(c50, b0, a, 5); c51 = vfmaq_laneq_f16(c51, b1, a, 5);
        c60 = vfmaq_laneq_f16(c60, b0, a, 6); c61 = vfmaq_laneq_f16(c61, b1, a, 6);
        c70 = vfmaq_laneq_f16(c70, b0, a, 7); c71 = vfmaq_laneq_f16(c71, b1, a, 7);
    }

    if (act_silu) {
        out_lo[0] = neon_silu_f16x8(c00); out_hi[0] = neon_silu_f16x8(c01);
        out_lo[1] = neon_silu_f16x8(c10); out_hi[1] = neon_silu_f16x8(c11);
        out_lo[2] = neon_silu_f16x8(c20); out_hi[2] = neon_silu_f16x8(c21);
        out_lo[3] = neon_silu_f16x8(c30); out_hi[3] = neon_silu_f16x8(c31);
        out_lo[4] = neon_silu_f16x8(c40); out_hi[4] = neon_silu_f16x8(c41);
        out_lo[5] = neon_silu_f16x8(c50); out_hi[5] = neon_silu_f16x8(c51);
        out_lo[6] = neon_silu_f16x8(c60); out_hi[6] = neon_silu_f16x8(c61);
        out_lo[7] = neon_silu_f16x8(c70); out_hi[7] = neon_silu_f16x8(c71);
    } else {
        out_lo[0] = c00; out_hi[0] = c01;
        out_lo[1] = c10; out_hi[1] = c11;
        out_lo[2] = c20; out_hi[2] = c21;
        out_lo[3] = c30; out_hi[3] = c31;
        out_lo[4] = c40; out_hi[4] = c41;
        out_lo[5] = c50; out_hi[5] = c51;
        out_lo[6] = c60; out_hi[6] = c61;
        out_lo[7] = c70; out_hi[7] = c71;
    }
}

typedef struct {
    NeonConvCtx      *ctx;
    const NeonConvOp *op;
    __fp16           *dst;
    uint32_t          out_h;
    uint32_t          out_w;
    uint32_t          dst_row_el;
    uint32_t          m_tiles;
    uint32_t          n_tiles;
    int               split_n; /* 0 = split across M tiles, 1 = split across N tiles */
} GemmJob;

static void gemm_worker(void *arg, int tid, int nthreads) {
    const GemmJob *j = (const GemmJob *)arg;
    const NeonConvOp *op = j->op;
    const uint32_t K = op->k_dim;
    const uint32_t H = j->out_h;
    const uint32_t W = j->out_w;
    const uint32_t N = H * W;
    const __fp16 *b_pack = j->ctx->b_pack;
    const int use_f16 = j->ctx->use_fp16_acc;
    const int silu = (int)op->act_silu;

    uint32_t mt0 = 0, mt1 = j->m_tiles;
    uint32_t nt0 = 0, nt1 = j->n_tiles;
    if (j->split_n) {
        nt0 = (j->n_tiles * (uint32_t)tid) / (uint32_t)nthreads;
        nt1 = (j->n_tiles * (uint32_t)(tid + 1)) / (uint32_t)nthreads;
    } else {
        mt0 = (j->m_tiles * (uint32_t)tid) / (uint32_t)nthreads;
        mt1 = (j->m_tiles * (uint32_t)(tid + 1)) / (uint32_t)nthreads;
    }

    float16x8_t out_lo[8], out_hi[8];
    for (uint32_t mt = mt0; mt < mt1; ++mt) {
        const __fp16 *w_tile = op->w_packed + (size_t)mt * K * MR_TILE;
        const float  *bias8  = op->bias + (size_t)mt * MR_TILE;
        const uint32_t m0    = mt * MR_TILE;

        for (uint32_t nt = nt0; nt < nt1; ++nt) {
            const __fp16 *b_tile = b_pack + (size_t)nt * K * NR_TILE;
            if (use_f16) {
                gemm_tile_8x16_fp16acc(w_tile, b_tile, bias8, K, silu, out_lo, out_hi);
            } else {
                gemm_tile_8x16_fp32acc(w_tile, b_tile, bias8, K, silu, out_lo, out_hi);
            }
            store_tile_8x16_f16(j->dst, m0, op->cout, nt * NR_TILE, N,
                                H, W, j->dst_row_el, out_lo, out_hi);
        }
    }
}

/* -------------------------------------------------------------------------
 * Direct NEON FP16 Depthwise 3x3 s=1 p=1 Conv (+ fused bias & SiLU)
 * ------------------------------------------------------------------------- */
typedef struct {
    NeonConvCtx      *ctx;
    const NeonConvOp *op;
    const __fp16     *src;
    uint32_t          h;
    uint32_t          w;
    uint32_t          src_row_el;
    __fp16           *dst;
    uint32_t          dst_row_el;
    int               zero_tail;
} DwJob;

static void dwconv3x3_worker(void *arg, int tid, int nthreads) {
    const DwJob *j = (const DwJob *)arg;
    const NeonConvOp *op = j->op;
    const uint32_t C = op->cout;
    const uint32_t H = j->h;
    const uint32_t W = j->w;
    const uint32_t Wp = W + 2u;
    const uint32_t src_row_el = j->src_row_el;
    const uint32_t dst_row_el = j->dst_row_el;
    const size_t   src_plane  = (size_t)H * src_row_el;
    const size_t   dst_plane  = (size_t)H * dst_row_el;
    const size_t   row_bytes  = (size_t)W * sizeof(__fp16);
    const size_t   pad_bytes  = (size_t)(dst_row_el - W) * sizeof(__fp16);
    const int      silu       = (int)op->act_silu;
    const int      zero_tail  = j->zero_tail;

    __fp16 *pad_p = j->ctx->t_pad[tid];
    memset(pad_p, 0, (size_t)Wp * sizeof(__fp16));
    memset(pad_p + (size_t)(H + 1u) * Wp, 0, (size_t)Wp * sizeof(__fp16));

    const uint32_t c0 = (C * (uint32_t)tid) / (uint32_t)nthreads;
    const uint32_t c1 = (C * (uint32_t)(tid + 1)) / (uint32_t)nthreads;

    for (uint32_t c = c0; c < c1; ++c) {
        const __fp16 *sc = j->src + (size_t)c * src_plane;
        __fp16 *dc = j->dst + (size_t)c * dst_plane;

        for (uint32_t y = 0; y < H; ++y) {
            __fp16 *pr = pad_p + (size_t)(y + 1u) * Wp;
            pr[0] = (__fp16)0.0f;
            memcpy(pr + 1, sc + (size_t)y * src_row_el, row_bytes);
            pr[W + 1u] = (__fp16)0.0f;
        }

        const __fp16 *kw = op->w_packed + (size_t)c * 9u;
        const float32x4_t w0 = vdupq_n_f32((float)kw[0]);
        const float32x4_t w1 = vdupq_n_f32((float)kw[1]);
        const float32x4_t w2 = vdupq_n_f32((float)kw[2]);
        const float32x4_t w3 = vdupq_n_f32((float)kw[3]);
        const float32x4_t w4 = vdupq_n_f32((float)kw[4]);
        const float32x4_t w5 = vdupq_n_f32((float)kw[5]);
        const float32x4_t w6 = vdupq_n_f32((float)kw[6]);
        const float32x4_t w7 = vdupq_n_f32((float)kw[7]);
        const float32x4_t w8 = vdupq_n_f32((float)kw[8]);
        const float32x4_t vb = vdupq_n_f32(op->bias[c]);
        const float bf = op->bias[c];

        for (uint32_t y = 0; y < H; ++y) {
            const __fp16 *r0 = pad_p + (size_t)(y + 0u) * Wp;
            const __fp16 *r1 = pad_p + (size_t)(y + 1u) * Wp;
            const __fp16 *r2 = pad_p + (size_t)(y + 2u) * Wp;
            __fp16 *dr = dc + (size_t)y * dst_row_el;

            uint32_t x = 0;
            for (; x + 4u <= W; x += 4u) {
                float32x4_t acc = vb;
                acc = vfmaq_f32(acc, w0, vcvt_f32_f16(vld1_f16(r0 + x + 0)));
                acc = vfmaq_f32(acc, w1, vcvt_f32_f16(vld1_f16(r0 + x + 1)));
                acc = vfmaq_f32(acc, w2, vcvt_f32_f16(vld1_f16(r0 + x + 2)));
                acc = vfmaq_f32(acc, w3, vcvt_f32_f16(vld1_f16(r1 + x + 0)));
                acc = vfmaq_f32(acc, w4, vcvt_f32_f16(vld1_f16(r1 + x + 1)));
                acc = vfmaq_f32(acc, w5, vcvt_f32_f16(vld1_f16(r1 + x + 2)));
                acc = vfmaq_f32(acc, w6, vcvt_f32_f16(vld1_f16(r2 + x + 0)));
                acc = vfmaq_f32(acc, w7, vcvt_f32_f16(vld1_f16(r2 + x + 1)));
                acc = vfmaq_f32(acc, w8, vcvt_f32_f16(vld1_f16(r2 + x + 2)));
                if (silu) acc = neon_silu_f32(acc);
                vst1_f16(dr + x, vcvt_f16_f32(acc));
            }
            for (; x < W; ++x) {
                float acc = bf
                    + (float)kw[0] * (float)r0[x + 0] + (float)kw[1] * (float)r0[x + 1] + (float)kw[2] * (float)r0[x + 2]
                    + (float)kw[3] * (float)r1[x + 0] + (float)kw[4] * (float)r1[x + 1] + (float)kw[5] * (float)r1[x + 2]
                    + (float)kw[6] * (float)r2[x + 0] + (float)kw[7] * (float)r2[x + 1] + (float)kw[8] * (float)r2[x + 2];
                if (silu) acc = acc / (1.0f + expf(-acc));
                dr[x] = (__fp16)acc;
            }
            if (zero_tail && pad_bytes) {
                memset(dr + W, 0, pad_bytes);
            }
        }
    }
}

/* -------------------------------------------------------------------------
 * Public Dispatch Entry Points
 * ------------------------------------------------------------------------- */
static void zero_output_tail(__fp16 *dst, uint32_t C, uint32_t H, uint32_t W, uint32_t dst_row_el) {
    if (W >= dst_row_el) return;
    const size_t pad_bytes = (size_t)(dst_row_el - W) * sizeof(__fp16);
    const uint32_t rows = C * H;
    __fp16 *dp = dst + W;
    for (uint32_t r = 0; r < rows; ++r) {
        memset(dp, 0, pad_bytes);
        dp += dst_row_el;
    }
}

static void run_dense_gemm(NeonConvCtx *ctx,
                           const NeonConvOp *op,
                           const __fp16 *src,
                           uint32_t in_h,
                           uint32_t in_w,
                           uint32_t src_row_el,
                           __fp16 *dst,
                           uint32_t out_h,
                           uint32_t out_w,
                           uint32_t dst_row_el,
                           int zero_tail,
                           int pre_im2col) {
    const uint32_t N       = out_h * out_w;
    const uint32_t n_tiles = (N + NR_TILE - 1u) / NR_TILE;
    const uint32_t m_tiles = op->cout_pad8 / MR_TILE;
    const uint64_t macs    = (uint64_t)N * op->k_dim * op->cout;

    int nt_pack = ctx->num_threads;
    if (macs < 200000ULL) nt_pack = 1;

    PackJob pj = {
        .ctx        = ctx,
        .src        = src,
        .cin        = op->cin,
        .in_h       = in_h,
        .in_w       = in_w,
        .src_row_el = src_row_el,
        .out_h      = out_h,
        .out_w      = out_w,
        .k_dim      = op->k_dim,
        .n_tiles    = n_tiles,
        .op_kind    = op->op_kind,
    };

    if (pre_im2col || op->op_kind == ANEB_OP_CONV1X1) {
        if ((uint32_t)nt_pack > op->k_dim) nt_pack = (int)op->k_dim;
        parallel_for(ctx, nt_pack, pack_1x1_worker, &pj);
    } else if (op->op_kind == ANEB_OP_CONV3X3_S1) {
        if ((uint32_t)nt_pack > op->cin) nt_pack = (int)op->cin;
        parallel_for(ctx, nt_pack, pack_3x3_s1_worker, &pj);
    } else {
        if ((uint32_t)nt_pack > op->cin) nt_pack = (int)op->cin;
        parallel_for(ctx, nt_pack, pack_3x3_s2_worker, &pj);
    }

    int nt_gemm = ctx->num_threads;
    if (macs < 120000ULL) nt_gemm = 1;

    /* Choose whether to split across M tiles or N tiles to maximize parallelism */
    int split_n = 0;
    if (m_tiles < (uint32_t)nt_gemm && n_tiles > m_tiles) {
        split_n = 1;
        if ((uint32_t)nt_gemm > n_tiles) nt_gemm = (int)n_tiles;
    } else {
        split_n = 0;
        if ((uint32_t)nt_gemm > m_tiles) nt_gemm = (int)m_tiles;
    }

    GemmJob gj = {
        .ctx        = ctx,
        .op         = op,
        .dst        = dst,
        .out_h      = out_h,
        .out_w      = out_w,
        .dst_row_el = dst_row_el,
        .m_tiles    = m_tiles,
        .n_tiles    = n_tiles,
        .split_n    = split_n,
    };
    parallel_for(ctx, nt_gemm, gemm_worker, &gj);

    if (zero_tail && out_w < dst_row_el) {
        zero_output_tail(dst, op->cout, out_h, out_w, dst_row_el);
    }
}

void neon_conv_run(NeonConvCtx *ctx,
                   const NeonConvOp *op,
                   const __fp16 *src,
                   uint32_t in_h,
                   uint32_t in_w,
                   uint32_t src_row_el,
                   __fp16 *dst,
                   uint32_t out_h,
                   uint32_t out_w,
                   uint32_t dst_row_el,
                   int zero_tail) {
    if (op->op_kind == ANEB_OP_DWCONV3X3_S1) {
        DwJob dj = {
            .ctx        = ctx,
            .op         = op,
            .src        = src,
            .h          = out_h,
            .w          = out_w,
            .src_row_el = src_row_el,
            .dst        = dst,
            .dst_row_el = dst_row_el,
            .zero_tail  = zero_tail,
        };
        int nt = ctx->num_threads;
        if ((uint64_t)op->cout * out_h * out_w < 32768ULL) nt = 1;
        parallel_for(ctx, nt, dwconv3x3_worker, &dj);
        return;
    }
    run_dense_gemm(ctx, op, src, in_h, in_w, src_row_el, dst, out_h, out_w, dst_row_el, zero_tail, 0);
}

void neon_conv_run_pre_im2col(NeonConvCtx *ctx,
                              const NeonConvOp *op,
                              const __fp16 *col_src,
                              uint32_t out_h,
                              uint32_t out_w,
                              uint32_t col_row_el,
                              __fp16 *dst,
                              uint32_t dst_row_el,
                              int zero_tail) {
    run_dense_gemm(ctx, op, col_src, out_h, out_w, col_row_el, dst, out_h, out_w, dst_row_el, zero_tail, 1);
}
