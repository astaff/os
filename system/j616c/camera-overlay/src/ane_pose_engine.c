#define _GNU_SOURCE

#include "ane_pose_engine.h"
#include "bundle_format.h"
#include "neon_conv_f16.h"

#include <arm_neon.h>
#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

/* -------------------------------------------------------------------------
 * Linux /dev/accel/accel0 H16 ABI-3 ioctl definitions
 * ------------------------------------------------------------------------- */
#define ANE_DEV_PATH                     "/dev/accel/accel0"
#define DRM_IOCTL_ANE_H16_LOAD           0xC0586447UL
#define DRM_IOCTL_ANE_H16_EXEC           0x40106448UL
#define DRM_IOCTL_ANE_H16_EXPORT_DMABUF  0xC0106449UL

typedef struct {
    uint32_t kind;     /* 1..4 */
    uint32_t size;
    uint64_t ptr;
} AneH16Section;

typedef struct {
    uint64_t hwx_ptr;
    uint64_t hwx_size;
    uint64_t sections_ptr;
    uint32_t sections_cnt;
    uint32_t flags;
    uint32_t surf_cnt;
    uint32_t pad;
    uint64_t surf_sizes[4];
    uint32_t surf_dirs[4];
} AneH16LoadArgs;

typedef struct {
    uint64_t ptr;
    uint64_t size;
} AneH16ExecBuf;

typedef struct {
    uint64_t buffers_ptr;
    uint32_t count;
    uint32_t flags;
} AneH16ExecArgs;

typedef struct {
    uint32_t index;
    uint32_t flags;
    int32_t  fd;
    uint32_t pad;
} AneH16ExportDmabufArgs;

_Static_assert(sizeof(AneH16Section) == 16, "AneH16Section must be 16 bytes");
_Static_assert(sizeof(AneH16LoadArgs) == 88, "AneH16LoadArgs must be 88 bytes");
_Static_assert(sizeof(AneH16ExecBuf) == 16, "AneH16ExecBuf must be 16 bytes");
_Static_assert(sizeof(AneH16ExecArgs) == 16, "AneH16ExecArgs must be 16 bytes");
_Static_assert(sizeof(AneH16ExportDmabufArgs) == 16, "AneH16ExportDmabufArgs must be 16 bytes");

/* -------------------------------------------------------------------------
 * Timing helper
 * ------------------------------------------------------------------------- */
static inline double now_us(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec * 1e6 + (double)ts.tv_nsec * 1e-3;
}

static inline size_t align_up_sz(size_t v, size_t a) {
    return (v + a - 1u) & ~(a - 1u);
}

/* -------------------------------------------------------------------------
 * Loaded H16 Op & Tensor views
 * ------------------------------------------------------------------------- */
typedef struct {
    char     name[48];
    uint32_t op_kind;
    uint32_t cin_logical;
    uint32_t cout_logical;
    uint32_t cout_padded;
    uint32_t in_h;
    uint32_t in_w;
    uint32_t out_h;
    uint32_t out_w;
    uint32_t ane_in_c;
    uint32_t in_row_el;
    uint32_t out_row_el;

    int      fd;
    uint32_t surf_cnt;
    uint64_t surf_sizes[4];
    uint32_t surf_dirs[4];
    void    *surf_maps[4];
    size_t   surf_map_lens[4];
    int      in_idx;
    int      out_idx;
    int      use_dmabuf;

    __fp16       *in_ptr;        /* writable input surface (ANE dmabuf or NEON buf) */
    const __fp16 *out_ptr;       /* ANE output surface (read-only in dmabuf mode) */
    __fp16       *neon_in_ptr;   /* 64B-aligned input buffer when use_neon == 1 */
    __fp16       *neon_out_ptr;  /* 64B-aligned output buffer when use_neon == 1 */

    AneH16ExecBuf  exec_bufs[4];
    AneH16ExecArgs exec_args;

    const NeonConvOp *neon_op;
    int               use_neon;  /* 0 = H16 ANE, 1 = M4 NEON FP16 */
} AneOp;

typedef struct {
    const __fp16 *ptr;
    uint32_t      c;
    uint32_t      h;
    uint32_t      w;
    uint32_t      row_el;
} TensorRO;

static inline TensorRO op_out_view(const AneOp *op) {
    TensorRO t;
    t.ptr    = op->use_neon ? op->neon_out_ptr : op->out_ptr;
    t.c      = op->cout_logical;
    t.h      = op->out_h;
    t.w      = op->out_w;
    t.row_el = op->out_row_el;
    return t;
}

static inline TensorRO tensor_slice(TensorRO t, uint32_t c_off, uint32_t c_len) {
    TensorRO s = t;
    s.ptr = t.ptr + (size_t)c_off * t.h * t.row_el;
    s.c   = c_len;
    return s;
}

typedef struct {
    AneOp *cv1;
    AneOp *cv2;
    AneOp *m0_cv1;
    AneOp *m0_cv2;
} C3k2BnOps;

typedef struct {
    AneOp *cv1;
    AneOp *cv2;
    AneOp *m0_cv1;
    AneOp *m0_cv2;
    AneOp *m0_cv3;
    AneOp *m0_m0_cv1;
    AneOp *m0_m0_cv2;
    AneOp *m0_m1_cv1;
    AneOp *m0_m1_cv2;
} C3k2C3kOps;

typedef struct {
    AneOp *qkv;
    AneOp *pe;
    AneOp *proj;
    AneOp *ffn0;
    AneOp *ffn1;
} PsaOps;

typedef struct {
    AneOp *cv2[3];
    AneOp *cv3_00, *cv3_01, *cv3_10, *cv3_11, *cv3_2;
    AneOp *cv4[2];
    AneOp *cv4_kpts;
} HeadScaleOps;

struct AnePoseEngine {
    AneBundleHeader hdr;
    AnePoseConfig   cfg;
    size_t          page_size;
    int             used_dmabuf;
    int             num_ane_ops;
    int             num_neon_ops;

    uint32_t        num_ops;
    AneOp          *ops;

    /* Optional M4 Max NEON FP16 backend */
    NeonConvOp     *neon_weights;
    uint32_t        neon_num_ops;
    NeonConvCtx    *neon_ctx;

    /* Named op bindings for YOLO26n-pose graph */
    AneOp          *m0, *m1, *m3, *m5, *m7, *m17, *m20;
    C3k2BnOps       m2, m4;
    C3k2C3kOps      m6, m8, m13, m16, m19;
    AneOp          *m9_cv1, *m9_cv2;
    AneOp          *m10_cv1, *m10_cv2;
    PsaOps          m10_psa;
    AneOp          *m22_cv1, *m22_cv2;
    AneOp          *m22_bn_cv1, *m22_bn_cv2;
    PsaOps          m22_psa;
    HeadScaleOps    head[3];

    /* Pre-allocated persistent buffers (ZERO allocs during inference) */
    __fp16         *input_rgb_f16;   /* [3, img_size, img_size] */
    float          *attn_q;          /* [N * 32] */
    float          *attn_k;          /* [N * 32] */
    float          *attn_v;          /* [N * 64] */
    float          *attn_scores;     /* [N * N] */
    float          *attn_out_px;     /* [N * 64] */
    __fp16         *maxpool_tmp;     /* [h5 * w5] */
    AneHeadPose    *cand_buf;        /* [max_cands] */
    uint32_t        max_cands;
};

/* -------------------------------------------------------------------------
 * NEON FP16 Kernels
 * ------------------------------------------------------------------------- */

/*
 * Copy TensorRO [c, h, w] into dst [c, h, dst_row_el] at channel offset dst_c_off.
 * If zero_tail is non-zero and w < dst_row_el, zeroes padding columns [w..dst_row_el-1].
 */
static void copy_tensor_f16(TensorRO src,
                            __fp16 *dst_base,
                            uint32_t dst_c_off,
                            uint32_t dst_row_el,
                            int zero_tail) {
    const uint32_t C = src.c;
    const uint32_t H = src.h;
    const uint32_t W = src.w;
    __fp16 *dst = dst_base + (size_t)dst_c_off * H * dst_row_el;

    if (src.row_el == dst_row_el && (!zero_tail || W == dst_row_el)) {
        memcpy(dst, src.ptr, (size_t)C * H * dst_row_el * sizeof(__fp16));
        return;
    }

    const size_t row_bytes = (size_t)W * sizeof(__fp16);
    const size_t pad_bytes = (size_t)(dst_row_el - W) * sizeof(__fp16);
    const __fp16 *sp = src.ptr;
    __fp16 *dp = dst;
    const uint32_t rows = C * H;
    for (uint32_t r = 0; r < rows; ++r) {
        memcpy(dp, sp, row_bytes);
        if (zero_tail && pad_bytes) {
            memset(dp + W, 0, pad_bytes);
        }
        sp += src.row_el;
        dp += dst_row_el;
    }
}

static inline void copy_to_op_in(TensorRO src, AneOp *dst, uint32_t dst_c_off) {
    const int need_zero_tail = (!dst->use_neon) && (dst->op_kind != ANEB_OP_CONV1X1) && (dst->in_w < dst->in_row_el);
    copy_tensor_f16(src, dst->in_ptr, dst_c_off, dst->in_row_el, need_zero_tail);
}

/*
 * Vectorized NEON FP16 elementwise add: dst = a + b, writing directly into
 * dst_base at channel offset dst_c_off with physical row stride dst_row_el.
 */
static void add_f16(TensorRO a,
                    TensorRO b,
                    __fp16 *dst_base,
                    uint32_t dst_c_off,
                    uint32_t dst_row_el,
                    int zero_tail) {
    const uint32_t C = a.c;
    const uint32_t H = a.h;
    const uint32_t W = a.w;
    const uint32_t rows = C * H;
    const __fp16 *pa = a.ptr;
    const __fp16 *pb = b.ptr;
    __fp16 *pd = dst_base + (size_t)dst_c_off * H * dst_row_el;

    if (a.row_el == dst_row_el && b.row_el == dst_row_el && W == dst_row_el) {
        const size_t n = (size_t)rows * W;
        size_t i = 0;
        for (; i + 32 <= n; i += 32) {
            vst1q_f16(pd + i +  0, vaddq_f16(vld1q_f16(pa + i +  0), vld1q_f16(pb + i +  0)));
            vst1q_f16(pd + i +  8, vaddq_f16(vld1q_f16(pa + i +  8), vld1q_f16(pb + i +  8)));
            vst1q_f16(pd + i + 16, vaddq_f16(vld1q_f16(pa + i + 16), vld1q_f16(pb + i + 16)));
            vst1q_f16(pd + i + 24, vaddq_f16(vld1q_f16(pa + i + 24), vld1q_f16(pb + i + 24)));
        }
        for (; i + 8 <= n; i += 8) {
            vst1q_f16(pd + i, vaddq_f16(vld1q_f16(pa + i), vld1q_f16(pb + i)));
        }
        for (; i < n; ++i) {
            pd[i] = pa[i] + pb[i];
        }
        return;
    }

    const size_t pad_bytes = (size_t)(dst_row_el - W) * sizeof(__fp16);
    for (uint32_t r = 0; r < rows; ++r) {
        uint32_t x = 0;
        for (; x + 16 <= W; x += 16) {
            vst1q_f16(pd + x + 0, vaddq_f16(vld1q_f16(pa + x + 0), vld1q_f16(pb + x + 0)));
            vst1q_f16(pd + x + 8, vaddq_f16(vld1q_f16(pa + x + 8), vld1q_f16(pb + x + 8)));
        }
        for (; x + 8 <= W; x += 8) {
            vst1q_f16(pd + x, vaddq_f16(vld1q_f16(pa + x), vld1q_f16(pb + x)));
        }
        for (; x < W; ++x) {
            pd[x] = pa[x] + pb[x];
        }
        if (zero_tail && pad_bytes) {
            memset(pd + W, 0, pad_bytes);
        }
        pa += a.row_el;
        pb += b.row_el;
        pd += dst_row_el;
    }
}

/*
 * Vectorized NEON FP16 3x3 stride-2 pad-1 im2col:
 *   src: [C, 2*ho, 2*wo] with row stride src.row_el
 *   dst: [C*9, ho, wo] written directly into dst_op->in_ptr with row stride dst_row_el!
 *
 * Uses vld2q_f16 to de-interleave 16 input pixels into even (kx=1) and odd (kx=2)
 * vectors, and vextq_f16(prev_odd, odd, 7) for kx=0 — reading each odd source row
 * ONLY ONCE to populate both (ky=2, oy) and (ky=0, oy+1)!
 */
static void im2col_3x3_s2_f16(TensorRO src, AneOp *dst_op) {
    const uint32_t C          = src.c;
    const uint32_t h2         = src.h;
    const uint32_t src_row_el = src.row_el;
    const uint32_t ho         = dst_op->out_h;
    const uint32_t wo         = dst_op->out_w;
    const uint32_t dst_row_el = dst_op->in_row_el;
    const size_t   dst_plane  = (size_t)ho * dst_row_el;
    const size_t   pad_bytes  = (size_t)(dst_row_el - wo) * sizeof(__fp16);
    const uint32_t wo_vec     = wo & ~7u;
    const float16x8_t vzero   = vdupq_n_f16((__fp16)0.0f);

    __fp16 *dst_base = dst_op->in_ptr;

    for (uint32_t c = 0; c < C; ++c) {
        const __fp16 *src_c = src.ptr + (size_t)c * h2 * src_row_el;
        __fp16 *t0 = dst_base + (size_t)(c * 9 + 0) * dst_plane;
        __fp16 *t1 = dst_base + (size_t)(c * 9 + 1) * dst_plane;
        __fp16 *t2 = dst_base + (size_t)(c * 9 + 2) * dst_plane;
        __fp16 *t3 = dst_base + (size_t)(c * 9 + 3) * dst_plane;
        __fp16 *t4 = dst_base + (size_t)(c * 9 + 4) * dst_plane;
        __fp16 *t5 = dst_base + (size_t)(c * 9 + 5) * dst_plane;
        __fp16 *t6 = dst_base + (size_t)(c * 9 + 6) * dst_plane;
        __fp16 *t7 = dst_base + (size_t)(c * 9 + 7) * dst_plane;
        __fp16 *t8 = dst_base + (size_t)(c * 9 + 8) * dst_plane;

        /* oy = 0, ky = 0 -> sy = -1 (zero row for t=0,1,2) */
        memset(t0, 0, dst_row_el * sizeof(__fp16));
        memset(t1, 0, dst_row_el * sizeof(__fp16));
        memset(t2, 0, dst_row_el * sizeof(__fp16));

        for (uint32_t oy = 0; oy < ho; ++oy) {
            const size_t row_off = (size_t)oy * dst_row_el;

            /* Even source row sy = 2*oy -> ky = 1 (t=3,4,5) at oy */
            {
                const __fp16 *srow = src_c + (size_t)(2u * oy) * src_row_el;
                __fp16 *d0 = t3 + row_off;
                __fp16 *d1 = t4 + row_off;
                __fp16 *d2 = t5 + row_off;
                float16x8_t prev_odd = vzero;
                for (uint32_t ox = 0; ox < wo_vec; ox += 8) {
                    float16x8x2_t de = vld2q_f16(srow + 2u * ox);
                    float16x8_t kx0  = vextq_f16(prev_odd, de.val[1], 7);
                    vst1q_f16(d0 + ox, kx0);
                    vst1q_f16(d1 + ox, de.val[0]);
                    vst1q_f16(d2 + ox, de.val[1]);
                    prev_odd = de.val[1];
                }
                for (uint32_t ox = wo_vec; ox < wo; ++ox) {
                    d0[ox] = (ox == 0) ? (__fp16)0.0f : srow[2u * ox - 1u];
                    d1[ox] = srow[2u * ox];
                    d2[ox] = srow[2u * ox + 1u];
                }
                if (pad_bytes) {
                    memset(d0 + wo, 0, pad_bytes);
                    memset(d1 + wo, 0, pad_bytes);
                    memset(d2 + wo, 0, pad_bytes);
                }
            }

            /* Odd source row sy = 2*oy + 1 -> ky = 2 (t=6,7,8) at oy
             * AND (if oy + 1 < ho) ky = 0 (t=0,1,2) at oy + 1! */
            {
                const __fp16 *srow = src_c + (size_t)(2u * oy + 1u) * src_row_el;
                __fp16 *d6 = t6 + row_off;
                __fp16 *d7 = t7 + row_off;
                __fp16 *d8 = t8 + row_off;
                if (oy + 1u < ho) {
                    const size_t next_off = (size_t)(oy + 1u) * dst_row_el;
                    __fp16 *n0 = t0 + next_off;
                    __fp16 *n1 = t1 + next_off;
                    __fp16 *n2 = t2 + next_off;
                    float16x8_t prev_odd = vzero;
                    for (uint32_t ox = 0; ox < wo_vec; ox += 8) {
                        float16x8x2_t de = vld2q_f16(srow + 2u * ox);
                        float16x8_t kx0  = vextq_f16(prev_odd, de.val[1], 7);
                        vst1q_f16(d6 + ox, kx0);
                        vst1q_f16(d7 + ox, de.val[0]);
                        vst1q_f16(d8 + ox, de.val[1]);
                        vst1q_f16(n0 + ox, kx0);
                        vst1q_f16(n1 + ox, de.val[0]);
                        vst1q_f16(n2 + ox, de.val[1]);
                        prev_odd = de.val[1];
                    }
                    for (uint32_t ox = wo_vec; ox < wo; ++ox) {
                        __fp16 v0 = (ox == 0) ? (__fp16)0.0f : srow[2u * ox - 1u];
                        __fp16 v1 = srow[2u * ox];
                        __fp16 v2 = srow[2u * ox + 1u];
                        d6[ox] = v0; d7[ox] = v1; d8[ox] = v2;
                        n0[ox] = v0; n1[ox] = v1; n2[ox] = v2;
                    }
                    if (pad_bytes) {
                        memset(d6 + wo, 0, pad_bytes);
                        memset(d7 + wo, 0, pad_bytes);
                        memset(d8 + wo, 0, pad_bytes);
                        memset(n0 + wo, 0, pad_bytes);
                        memset(n1 + wo, 0, pad_bytes);
                        memset(n2 + wo, 0, pad_bytes);
                    }
                } else {
                    float16x8_t prev_odd = vzero;
                    for (uint32_t ox = 0; ox < wo_vec; ox += 8) {
                        float16x8x2_t de = vld2q_f16(srow + 2u * ox);
                        float16x8_t kx0  = vextq_f16(prev_odd, de.val[1], 7);
                        vst1q_f16(d6 + ox, kx0);
                        vst1q_f16(d7 + ox, de.val[0]);
                        vst1q_f16(d8 + ox, de.val[1]);
                        prev_odd = de.val[1];
                    }
                    for (uint32_t ox = wo_vec; ox < wo; ++ox) {
                        d6[ox] = (ox == 0) ? (__fp16)0.0f : srow[2u * ox - 1u];
                        d7[ox] = srow[2u * ox];
                        d8[ox] = srow[2u * ox + 1u];
                    }
                    if (pad_bytes) {
                        memset(d6 + wo, 0, pad_bytes);
                        memset(d7 + wo, 0, pad_bytes);
                        memset(d8 + wo, 0, pad_bytes);
                    }
                }
            }
        }
    }
}

/*
 * Vectorized NEON FP16 2x nearest-neighbor upsample:
 *   src: [C, H, W] -> dst: [C, 2H, 2W] written directly into dst_base at dst_c_off.
 */
static void upsample2x_f16(TensorRO src,
                           __fp16 *dst_base,
                           uint32_t dst_c_off,
                           uint32_t dst_row_el,
                           int zero_tail) {
    const uint32_t C     = src.c;
    const uint32_t H     = src.h;
    const uint32_t W     = src.w;
    const uint32_t W2    = W * 2u;
    const uint32_t H2    = H * 2u;
    const uint32_t W_vec = W & ~7u;
    const size_t   pad_bytes = (size_t)(dst_row_el - W2) * sizeof(__fp16);
    __fp16 *dst = dst_base + (size_t)dst_c_off * H2 * dst_row_el;

    for (uint32_t c = 0; c < C; ++c) {
        const __fp16 *sp = src.ptr + (size_t)c * H * src.row_el;
        __fp16 *dp = dst + (size_t)c * H2 * dst_row_el;
        for (uint32_t y = 0; y < H; ++y) {
            const __fp16 *srow = sp + (size_t)y * src.row_el;
            __fp16 *drow0 = dp + (size_t)(2u * y) * dst_row_el;
            __fp16 *drow1 = drow0 + dst_row_el;

            for (uint32_t x = 0; x < W_vec; x += 8) {
                float16x8_t v  = vld1q_f16(srow + x);
                float16x8_t lo = vzip1q_f16(v, v);
                float16x8_t hi = vzip2q_f16(v, v);
                vst1q_f16(drow0 + 2u * x + 0, lo);
                vst1q_f16(drow0 + 2u * x + 8, hi);
                vst1q_f16(drow1 + 2u * x + 0, lo);
                vst1q_f16(drow1 + 2u * x + 8, hi);
            }
            for (uint32_t x = W_vec; x < W; ++x) {
                __fp16 val = srow[x];
                drow0[2u * x + 0] = val;
                drow0[2u * x + 1] = val;
                drow1[2u * x + 0] = val;
                drow1[2u * x + 1] = val;
            }
            if (zero_tail && pad_bytes) {
                memset(drow0 + W2, 0, pad_bytes);
                memset(drow1 + W2, 0, pad_bytes);
            }
        }
    }
}

/*
 * Vectorized NEON FP16 separable 5x5 MaxPool (stride=1, pad=2).
 * Exact to square 5x5 MaxPool; writes directly into dst_base at dst_c_off.
 */
static void maxpool5x5_f16(TensorRO src,
                           __fp16 *dst_base,
                           uint32_t dst_c_off,
                           uint32_t dst_row_el,
                           __fp16 *tmp_plane) {
    const uint32_t C = src.c;
    const uint32_t H = src.h;
    const uint32_t W = src.w;
    const __fp16 NEG_MAX_F16 = (__fp16)(-65504.0f);
    const size_t pad_bytes = (size_t)(dst_row_el - W) * sizeof(__fp16);
    __fp16 *dst = dst_base + (size_t)dst_c_off * H * dst_row_el;

    /* Stack padded row buffer (W <= 64 even for img_size=2048!) */
    __fp16 row_pad[128];

    for (uint32_t c = 0; c < C; ++c) {
        const __fp16 *sp = src.ptr + (size_t)c * H * src.row_el;
        __fp16 *dp = dst + (size_t)c * H * dst_row_el;

        /* Horizontal 1x5 pass into tmp_plane[H, W] */
        for (uint32_t y = 0; y < H; ++y) {
            const __fp16 *srow = sp + (size_t)y * src.row_el;
            __fp16 *trow = tmp_plane + (size_t)y * W;
            row_pad[0] = NEG_MAX_F16;
            row_pad[1] = NEG_MAX_F16;
            memcpy(row_pad + 2, srow, (size_t)W * sizeof(__fp16));
            row_pad[W + 2] = NEG_MAX_F16;
            row_pad[W + 3] = NEG_MAX_F16;

            uint32_t x = 0;
            for (; x + 8 <= W; x += 8) {
                float16x8_t m = vmaxq_f16(vld1q_f16(row_pad + x + 0), vld1q_f16(row_pad + x + 1));
                float16x8_t n = vmaxq_f16(vld1q_f16(row_pad + x + 2), vld1q_f16(row_pad + x + 3));
                m = vmaxq_f16(vmaxq_f16(m, n), vld1q_f16(row_pad + x + 4));
                vst1q_f16(trow + x, m);
            }
            for (; x < W; ++x) {
                __fp16 m = row_pad[x + 0];
                if (row_pad[x + 1] > m) m = row_pad[x + 1];
                if (row_pad[x + 2] > m) m = row_pad[x + 2];
                if (row_pad[x + 3] > m) m = row_pad[x + 3];
                if (row_pad[x + 4] > m) m = row_pad[x + 4];
                trow[x] = m;
            }
        }

        /* Vertical 5x1 pass from tmp_plane into dp */
        for (uint32_t y = 0; y < H; ++y) {
            const uint32_t y0 = (y >= 2u) ? (y - 2u) : 0u;
            const uint32_t y1 = (y >= 1u) ? (y - 1u) : 0u;
            const uint32_t y2 = y;
            const uint32_t y3 = (y + 1u < H) ? (y + 1u) : (H - 1u);
            const uint32_t y4 = (y + 2u < H) ? (y + 2u) : (H - 1u);
            const __fp16 *r0 = tmp_plane + (size_t)y0 * W;
            const __fp16 *r1 = tmp_plane + (size_t)y1 * W;
            const __fp16 *r2 = tmp_plane + (size_t)y2 * W;
            const __fp16 *r3 = tmp_plane + (size_t)y3 * W;
            const __fp16 *r4 = tmp_plane + (size_t)y4 * W;
            __fp16 *drow = dp + (size_t)y * dst_row_el;

            uint32_t x = 0;
            for (; x + 8 <= W; x += 8) {
                float16x8_t m = vmaxq_f16(vld1q_f16(r0 + x), vld1q_f16(r1 + x));
                float16x8_t n = vmaxq_f16(vld1q_f16(r2 + x), vld1q_f16(r3 + x));
                m = vmaxq_f16(vmaxq_f16(m, n), vld1q_f16(r4 + x));
                vst1q_f16(drow + x, m);
            }
            for (; x < W; ++x) {
                __fp16 m = r0[x];
                if (r1[x] > m) m = r1[x];
                if (r2[x] > m) m = r2[x];
                if (r3[x] > m) m = r3[x];
                if (r4[x] > m) m = r4[x];
                drow[x] = m;
            }
            if (pad_bytes) {
                memset(drow + W, 0, pad_bytes);
            }
        }
    }
}

/* -------------------------------------------------------------------------
 * Hybrid ANE + NEON Op Execution Dispatch
 * ------------------------------------------------------------------------- */
typedef struct {
    double ioctl_us;
    double neon_us;
    double im2col_us;
    double glue_us;
    double attn_us;
    double post_us;
    int    ane_ops_run;
    int    neon_ops_run;
    int    ops_skipped;
} InferAccum;

static inline int run_op_from_inptr(AnePoseEngine *eng, AneOp *op, InferAccum *ac) {
    if (op->use_neon) {
        double t0 = now_us();
        if (op->op_kind == ANEB_OP_CONV3X3_S2) {
            neon_conv_run_pre_im2col(eng->neon_ctx, op->neon_op, op->in_ptr,
                                     op->out_h, op->out_w, op->in_row_el,
                                     op->neon_out_ptr, op->out_row_el, 0);
        } else {
            neon_conv_run(eng->neon_ctx, op->neon_op, op->in_ptr,
                          op->in_h, op->in_w, op->in_row_el,
                          op->neon_out_ptr, op->out_h, op->out_w, op->out_row_el, 0);
        }
        ac->neon_us += now_us() - t0;
        ac->neon_ops_run++;
        return 0;
    }
    double t0 = now_us();
    int rc = ioctl(op->fd, DRM_IOCTL_ANE_H16_EXEC, &op->exec_args);
    ac->ioctl_us += now_us() - t0;
    ac->ane_ops_run++;
    if (rc < 0) {
        fprintf(stderr, "ane_pose_engine: EXEC failed on op '%s': errno=%d (%s)\n",
                op->name, errno, strerror(errno));
        return -1;
    }
    return 0;
}

static inline int run_op_direct(AnePoseEngine *eng, AneOp *op, TensorRO src, InferAccum *ac) {
    if (op->use_neon) {
        double t0 = now_us();
        neon_conv_run(eng->neon_ctx, op->neon_op, src.ptr,
                      src.h, src.w, src.row_el,
                      op->neon_out_ptr, op->out_h, op->out_w, op->out_row_el, 0);
        ac->neon_us += now_us() - t0;
        ac->neon_ops_run++;
        return 0;
    }
    if (op->op_kind == ANEB_OP_CONV3X3_S2) {
        double ti = now_us();
        im2col_3x3_s2_f16(src, op);
        ac->im2col_us += now_us() - ti;
    } else {
        double tg = now_us();
        copy_to_op_in(src, op, 0u);
        ac->glue_us += now_us() - tg;
    }
    return run_op_from_inptr(eng, op, ac);
}

static float scan_max_logit_f16(TensorRO cls) {
    float max_v = -1e30f;
    const uint32_t H = cls.h, W = cls.w;
    for (uint32_t y = 0; y < H; ++y) {
        const __fp16 *row = cls.ptr + (size_t)y * cls.row_el;
        uint32_t x = 0;
        if (W >= 8u) {
            float16x8_t vmax = vdupq_n_f16((__fp16)(-65504.0f));
            for (; x + 8u <= W; x += 8u) {
                vmax = vmaxq_f16(vmax, vld1q_f16(row + x));
            }
            float mv = (float)vmaxvq_f16(vmax);
            if (mv > max_v) max_v = mv;
        }
        for (; x < W; ++x) {
            float v = (float)row[x];
            if (v > max_v) max_v = v;
        }
    }
    return max_v;
}

/* -------------------------------------------------------------------------
 * Graph Block Runners (Hybrid-aware)
 * ------------------------------------------------------------------------- */

/* C3k2 with a single Bottleneck(add=True): model.2, model.4 */
static int run_c3k2_bn(AnePoseEngine *eng, const C3k2BnOps *b, TensorRO inp, InferAccum *ac) {
    if (run_op_direct(eng, b->cv1, inp, ac) < 0) return -1;

    TensorRO y0 = op_out_view(b->cv1);
    const uint32_t c = y0.c / 2u;
    TensorRO y0_b = tensor_slice(y0, c, c);

    double tg = now_us();
    copy_to_op_in(y0, b->cv2, 0);
    ac->glue_us += now_us() - tg;

    if (run_op_direct(eng, b->m0_cv1, y0_b, ac) < 0) return -1;
    if (run_op_direct(eng, b->m0_cv2, op_out_view(b->m0_cv1), ac) < 0) return -1;

    tg = now_us();
    add_f16(y0_b, op_out_view(b->m0_cv2), b->cv2->in_ptr, 2u * c, b->cv2->in_row_el, 0);
    ac->glue_us += now_us() - tg;

    return run_op_from_inptr(eng, b->cv2, ac);
}

/* C3k2 with C3k(2x Bottleneck add=True): model.6, 8, 13, 16, 19.
 * If skip_cv1_copy != 0, caller already populated b->cv1->in_ptr directly. */
static int run_c3k2_c3k(AnePoseEngine *eng, const C3k2C3kOps *b, TensorRO inp,
                        int skip_cv1_copy, InferAccum *ac) {
    if (skip_cv1_copy) {
        if (run_op_from_inptr(eng, b->cv1, ac) < 0) return -1;
    } else {
        if (run_op_direct(eng, b->cv1, inp, ac) < 0) return -1;
    }

    TensorRO y0 = op_out_view(b->cv1);
    const uint32_t c = y0.c / 2u;
    const uint32_t c_half = c / 2u;
    TensorRO x = tensor_slice(y0, c, c);

    double tg = now_us();
    copy_to_op_in(y0, b->cv2, 0);
    ac->glue_us += now_us() - tg;

    if (run_op_direct(eng, b->m0_cv1, x, ac) < 0) return -1;
    if (run_op_direct(eng, b->m0_cv2, x, ac) < 0) return -1;

    TensorRO y1 = op_out_view(b->m0_cv1);

    tg = now_us();
    copy_to_op_in(op_out_view(b->m0_cv2), b->m0_cv3, c_half);
    ac->glue_us += now_us() - tg;

    if (run_op_direct(eng, b->m0_m0_cv1, y1, ac) < 0) return -1;
    if (run_op_direct(eng, b->m0_m0_cv2, op_out_view(b->m0_m0_cv1), ac) < 0) return -1;

    const int m1_zero_tail = (!b->m0_m1_cv1->use_neon) && (b->m0_m1_cv1->in_w < b->m0_m1_cv1->in_row_el);
    tg = now_us();
    add_f16(y1, op_out_view(b->m0_m0_cv2), b->m0_m1_cv1->in_ptr, 0,
            b->m0_m1_cv1->in_row_el, m1_zero_tail);
    ac->glue_us += now_us() - tg;

    if (run_op_from_inptr(eng, b->m0_m1_cv1, ac) < 0) return -1;
    if (run_op_direct(eng, b->m0_m1_cv2, op_out_view(b->m0_m1_cv1), ac) < 0) return -1;

    TensorRO bn0_out = {
        .ptr    = b->m0_m1_cv1->in_ptr,
        .c      = c_half,
        .h      = y1.h,
        .w      = y1.w,
        .row_el = b->m0_m1_cv1->in_row_el,
    };
    tg = now_us();
    add_f16(bn0_out, op_out_view(b->m0_m1_cv2), b->m0_cv3->in_ptr, 0,
            b->m0_cv3->in_row_el, 0);
    ac->glue_us += now_us() - tg;

    if (run_op_from_inptr(eng, b->m0_cv3, ac) < 0) return -1;

    tg = now_us();
    copy_to_op_in(op_out_view(b->m0_cv3), b->cv2, 2u * c);
    ac->glue_us += now_us() - tg;

    return run_op_from_inptr(eng, b->cv2, ac);
}

/*
 * PSABlock (Attention + FFN, both add=True, C=128, nh=2, kd=32, hd=64):
 * Caller has ALREADY placed input `x` (128ch) inside `psa->qkv->in_ptr`.
 * Writes final output (128ch) directly into `dst_base` at channel offset `dst_c_off`.
 */
static int run_psablock(AnePoseEngine *eng,
                        const PsaOps *psa,
                        __fp16 *dst_base,
                        uint32_t dst_c_off,
                        uint32_t dst_row_el,
                        InferAccum *ac) {
    const uint32_t H = psa->qkv->out_h;
    const uint32_t W = psa->qkv->out_w;
    const uint32_t N = H * W;
    const uint32_t pr_row  = psa->proj->in_row_el;
    const float    scale   = 0.1767766952966369f; /* 1 / sqrt(32) */

    TensorRO x_view = {
        .ptr    = psa->qkv->in_ptr,
        .c      = 128u,
        .h      = H,
        .w      = W,
        .row_el = psa->qkv->in_row_el,
    };

    if (run_op_from_inptr(eng, psa->qkv, ac) < 0) return -1;

    double tg = now_us();
    TensorRO qkv_out = op_out_view(psa->qkv);
    copy_to_op_in(tensor_slice(qkv_out,  64u, 64u), psa->pe,  0u);
    copy_to_op_in(tensor_slice(qkv_out, 192u, 64u), psa->pe, 64u);
    ac->glue_us += now_us() - tg;

    if (run_op_from_inptr(eng, psa->pe, ac) < 0) return -1;
    TensorRO pe_out = op_out_view(psa->pe);
    const uint32_t qkv_row = qkv_out.row_el;
    const uint32_t pe_row  = pe_out.row_el;

    double ta = now_us();
    float *Q  = eng->attn_q;
    float *K  = eng->attn_k;
    float *V  = eng->attn_v;
    float *SC = eng->attn_scores;
    float *AO = eng->attn_out_px;

    for (uint32_t head = 0; head < 2u; ++head) {
        const uint32_t ch_base = head * 128u;
        const size_t   qkv_plane = (size_t)H * qkv_row;

        for (uint32_t d = 0; d < 32u; ++d) {
            const __fp16 *q_ch = qkv_out.ptr + (size_t)(ch_base + d) * qkv_plane;
            const __fp16 *k_ch = qkv_out.ptr + (size_t)(ch_base + 32u + d) * qkv_plane;
            uint32_t tok = 0;
            for (uint32_t y = 0; y < H; ++y) {
                const __fp16 *qr = q_ch + (size_t)y * qkv_row;
                const __fp16 *kr = k_ch + (size_t)y * qkv_row;
                for (uint32_t x = 0; x < W; ++x, ++tok) {
                    Q[tok * 32u + d] = (float)qr[x] * scale;
                    K[tok * 32u + d] = (float)kr[x];
                }
            }
        }
        for (uint32_t d = 0; d < 64u; ++d) {
            const __fp16 *v_ch = qkv_out.ptr + (size_t)(ch_base + 64u + d) * qkv_plane;
            uint32_t tok = 0;
            for (uint32_t y = 0; y < H; ++y) {
                const __fp16 *vr = v_ch + (size_t)y * qkv_row;
                for (uint32_t x = 0; x < W; ++x, ++tok) {
                    V[tok * 64u + d] = (float)vr[x];
                }
            }
        }

        for (uint32_t i = 0; i < N; ++i) {
            const float *qi = Q + (size_t)i * 32u;
            float *si = SC + (size_t)i * N;
            float max_val = -1e30f;

            const float32x4_t q0 = vld1q_f32(qi +  0);
            const float32x4_t q1 = vld1q_f32(qi +  4);
            const float32x4_t q2 = vld1q_f32(qi +  8);
            const float32x4_t q3 = vld1q_f32(qi + 12);
            const float32x4_t q4 = vld1q_f32(qi + 16);
            const float32x4_t q5 = vld1q_f32(qi + 20);
            const float32x4_t q6 = vld1q_f32(qi + 24);
            const float32x4_t q7 = vld1q_f32(qi + 28);

            for (uint32_t j = 0; j < N; ++j) {
                const float *kj = K + (size_t)j * 32u;
                float32x4_t a0 = vmulq_f32(q0, vld1q_f32(kj +  0));
                float32x4_t a1 = vmulq_f32(q1, vld1q_f32(kj +  4));
                a0 = vfmaq_f32(a0, q2, vld1q_f32(kj +  8));
                a1 = vfmaq_f32(a1, q3, vld1q_f32(kj + 12));
                a0 = vfmaq_f32(a0, q4, vld1q_f32(kj + 16));
                a1 = vfmaq_f32(a1, q5, vld1q_f32(kj + 20));
                a0 = vfmaq_f32(a0, q6, vld1q_f32(kj + 24));
                a1 = vfmaq_f32(a1, q7, vld1q_f32(kj + 28));
                float dot = vaddvq_f32(vaddq_f32(a0, a1));
                si[j] = dot;
                if (dot > max_val) max_val = dot;
            }

            float sum = 0.0f;
            for (uint32_t j = 0; j < N; ++j) {
                float e = expf(si[j] - max_val);
                si[j] = e;
                sum += e;
            }
            const float inv_sum = 1.0f / sum;
            const float32x4_t vinv = vdupq_n_f32(inv_sum);
            uint32_t j = 0;
            for (; j + 4u <= N; j += 4u) {
                vst1q_f32(si + j, vmulq_f32(vld1q_f32(si + j), vinv));
            }
            for (; j < N; ++j) {
                si[j] *= inv_sum;
            }

            float *aoi = AO + (size_t)i * 64u;
            float32x4_t acc[16];
            for (int k = 0; k < 16; ++k) acc[k] = vdupq_n_f32(0.0f);
            for (uint32_t jj = 0; jj < N; ++jj) {
                const float32x4_t wj = vdupq_n_f32(si[jj]);
                const float *vj = V + (size_t)jj * 64u;
                for (int k = 0; k < 16; ++k) {
                    acc[k] = vfmaq_f32(acc[k], wj, vld1q_f32(vj + k * 4));
                }
            }
            for (int k = 0; k < 16; ++k) {
                vst1q_f32(aoi + k * 4, acc[k]);
            }
        }

        const uint32_t out_c_base = head * 64u;
        const size_t   pe_plane   = (size_t)H * pe_row;
        const size_t   pr_plane   = (size_t)H * pr_row;
        for (uint32_t d = 0; d < 64u; ++d) {
            const __fp16 *pe_ch = pe_out.ptr + (size_t)(out_c_base + d) * pe_plane;
            __fp16       *pr_ch = psa->proj->in_ptr + (size_t)(out_c_base + d) * pr_plane;
            uint32_t tok = 0;
            for (uint32_t y = 0; y < H; ++y) {
                const __fp16 *per = pe_ch + (size_t)y * pe_row;
                __fp16       *prr = pr_ch + (size_t)y * pr_row;
                for (uint32_t x = 0; x < W; ++x, ++tok) {
                    prr[x] = (__fp16)(AO[tok * 64u + d] + (float)per[x]);
                }
            }
        }
    }
    ac->attn_us += now_us() - ta;

    if (run_op_from_inptr(eng, psa->proj, ac) < 0) return -1;

    tg = now_us();
    add_f16(x_view, op_out_view(psa->proj), psa->ffn0->in_ptr, 0, psa->ffn0->in_row_el, 0);
    ac->glue_us += now_us() - tg;

    if (run_op_from_inptr(eng, psa->ffn0, ac) < 0) return -1;
    if (run_op_direct(eng, psa->ffn1, op_out_view(psa->ffn0), ac) < 0) return -1;

    TensorRO x1_view = {
        .ptr    = psa->ffn0->in_ptr,
        .c      = 128u,
        .h      = H,
        .w      = W,
        .row_el = psa->ffn0->in_row_el,
    };
    tg = now_us();
    add_f16(x1_view, op_out_view(psa->ffn1), dst_base, dst_c_off, dst_row_el, 0);
    ac->glue_us += now_us() - tg;

    return 0;
}

/* -------------------------------------------------------------------------
 * Head Geometry Derivation (COCO 17 keypoints -> reindeer antler anchor)
 * ------------------------------------------------------------------------- */
void ane_pose_compute_head_geometry(AneHeadPose *p) {
    const float KPT_THRESH = 0.25f;
    const float nx  = p->kpts[0][0], ny  = p->kpts[0][1], nc  = p->kpts[0][2];
    const float lex = p->kpts[1][0], ley = p->kpts[1][1], lec = p->kpts[1][2];
    const float rex = p->kpts[2][0], rey = p->kpts[2][1], rec = p->kpts[2][2];
    const float lrx = p->kpts[3][0], lry = p->kpts[3][1], lrc = p->kpts[3][2];
    const float rrx = p->kpts[4][0], rry = p->kpts[4][1], rrc = p->kpts[4][2];
    const float lsx = p->kpts[5][0], lsy = p->kpts[5][1], lsc = p->kpts[5][2];
    const float rsx = p->kpts[6][0], rsy = p->kpts[6][1], rsc = p->kpts[6][2];

    const int has_nose = (nc  >= KPT_THRESH);
    const int has_le   = (lec >= KPT_THRESH);
    const int has_re   = (rec >= KPT_THRESH);
    const int has_lr   = (lrc >= KPT_THRESH);
    const int has_rr   = (rrc >= KPT_THRESH);
    const int has_sh   = (lsc >= KPT_THRESH && rsc >= KPT_THRESH);

    p->has_head = 0;
    p->head_cx  = 0.0f;
    p->head_cy  = 0.0f;
    p->head_w   = 0.0f;
    p->roll_rad = 0.0f;

    if (has_le && has_re) {
        /* Vector from right eye (viewer's left) to left eye (viewer's right) */
        float dx = lex - rex;
        float dy = ley - rey;
        if (dx < 0.0f) { dx = -dx; dy = -dy; }
        float eye_d = hypotf(dx, dy);
        if (eye_d < 1.0f) eye_d = 1.0f;

        float roll = atan2f(dy, dx);
        float up_x =  dy / eye_d;  /* sin(roll): points up-right when tilted CW */
        float up_y = -dx / eye_d;  /* -cos(roll): points up (negative y) */

        float hw = 2.2f * eye_d;
        if (has_lr && has_rr) {
            float ear_d = hypotf(lrx - rrx, lry - rry);
            if (ear_d > 1.2f * eye_d) {
                hw = 0.5f * (hw + ear_d);
            }
        }
        float mx = 0.5f * (lex + rex);
        float my = 0.5f * (ley + rey);
        /* Top crown silhouette of head sits ~0.72 * head_w above the eye line */
        float lift = 0.72f * hw;

        p->has_head = 1;
        p->head_cx  = mx + up_x * lift;
        p->head_cy  = my + up_y * lift;
        p->head_w   = hw;
        p->roll_rad = roll;
        return;
    }

    if (has_lr && has_rr) {
        float dx = lrx - rrx;
        float dy = lry - rry;
        if (dx < 0.0f) { dx = -dx; dy = -dy; }
        float ear_d = hypotf(dx, dy);
        if (ear_d < 1.0f) ear_d = 1.0f;

        float roll = atan2f(dy, dx);
        float up_x =  dy / ear_d;
        float up_y = -dx / ear_d;

        float mx = 0.5f * (lrx + rrx);
        float my = 0.5f * (lry + rry);
        float lift = 0.75f * ear_d;

        p->has_head = 1;
        p->head_cx  = mx + up_x * lift;
        p->head_cy  = my + up_y * lift;
        p->head_w   = ear_d;
        p->roll_rad = roll;
        return;
    }

    if (has_nose) {
        float hw = 0.25f * (p->x2 - p->x1);
        if (has_le) {
            hw = 2.8f * hypotf(lex - nx, ley - ny);
        } else if (has_re) {
            hw = 2.8f * hypotf(rex - nx, rey - ny);
        } else if (has_lr) {
            hw = 1.8f * hypotf(lrx - nx, lry - ny);
        } else if (has_rr) {
            hw = 1.8f * hypotf(rrx - nx, rry - ny);
        } else if (has_sh) {
            hw = 0.42f * hypotf(lsx - rsx, lsy - rsy);
        }
        if (hw < 4.0f) hw = 4.0f;
        p->has_head = 1;
        p->head_cx  = nx;
        p->head_cy  = ny - 0.78f * hw;
        p->head_w   = hw;
        p->roll_rad = 0.0f;
    }
}

/* -------------------------------------------------------------------------
 * Bundle Loading & ANE Program Initialization
 * ------------------------------------------------------------------------- */
static void *alloc_aligned64(size_t bytes) {
    void *p = NULL;
    if (bytes == 0) bytes = 64;
    if (posix_memalign(&p, 64, align_up_sz(bytes, 64)) != 0) {
        return NULL;
    }
    memset(p, 0, align_up_sz(bytes, 64));
    return p;
}

static void close_ane_for_op(AneOp *op) {
    for (uint32_t i = 0; i < op->surf_cnt && i < 4u; ++i) {
        if (op->surf_maps[i] && op->surf_maps[i] != MAP_FAILED) {
            munmap(op->surf_maps[i], op->surf_map_lens[i]);
            op->surf_maps[i] = NULL;
        }
    }
    op->surf_cnt = 0;
    op->in_idx = -1;
    op->out_idx = -1;
    op->out_ptr = NULL;
    if (!op->use_neon) op->in_ptr = NULL;
    if (op->fd >= 0) {
        close(op->fd);
        op->fd = -1;
    }
}

static void close_op(AneOp *op) {
    close_ane_for_op(op);
    free(op->neon_in_ptr);
    op->neon_in_ptr = NULL;
    free(op->neon_out_ptr);
    op->neon_out_ptr = NULL;
    op->in_ptr = NULL;
}

static void init_op_meta(AneOp *op, const AneOpEntry *ent) {
    memset(op, 0, sizeof(*op));
    op->fd      = -1;
    op->in_idx  = -1;
    op->out_idx = -1;

    memcpy(op->name, ent->name, sizeof(op->name));
    op->name[sizeof(op->name) - 1] = '\0';
    op->op_kind      = ent->op_kind;
    op->cin_logical  = ent->cin_logical;
    op->cout_logical = ent->cout_logical;
    op->cout_padded  = ent->cout_padded;
    op->in_h         = ent->in_h;
    op->in_w         = ent->in_w;
    op->out_h        = ent->out_h;
    op->out_w        = ent->out_w;
    op->ane_in_c     = ent->ane_in_c;
    op->in_row_el    = ent->ane_in_row_el;
    op->out_row_el   = ent->ane_out_row_el;
}

static int alloc_neon_for_op(AneOp *op) {
    const uint32_t in_h_eff = (op->op_kind == ANEB_OP_CONV3X3_S2) ? op->out_h : op->in_h;
    const size_t in_bytes  = (size_t)op->ane_in_c * in_h_eff * op->in_row_el * sizeof(__fp16);
    const size_t out_bytes = (size_t)op->cout_padded * op->out_h * op->out_row_el * sizeof(__fp16);
    if (!op->neon_in_ptr) {
        op->neon_in_ptr = (__fp16 *)alloc_aligned64(in_bytes);
        if (!op->neon_in_ptr) return -1;
    }
    if (!op->neon_out_ptr) {
        op->neon_out_ptr = (__fp16 *)alloc_aligned64(out_bytes);
        if (!op->neon_out_ptr) return -1;
    }
    op->use_neon = 1;
    op->in_ptr   = op->neon_in_ptr;
    return 0;
}

static int load_ane_for_op(AneOp *op,
                           const AneOpEntry *ent,
                           const uint8_t *file_base,
                           size_t file_size,
                           size_t page_size,
                           int allow_dmabuf) {
    if (ent->hwx_off + ent->hwx_size > file_size) {
        fprintf(stderr, "ane_pose_engine: op '%s' hwx out of bounds\n", op->name);
        return -1;
    }
    AneH16Section secs[4];
    for (int s = 0; s < 4; ++s) {
        if (ent->sec_offs[s] + ent->sec_sizes[s] > file_size) {
            fprintf(stderr, "ane_pose_engine: op '%s' sec[%d] out of bounds\n", op->name, s);
            return -1;
        }
        secs[s].kind = (uint32_t)(s + 1);
        secs[s].size = ent->sec_sizes[s];
        secs[s].ptr  = (uint64_t)(uintptr_t)(file_base + ent->sec_offs[s]);
    }

    op->fd = open(ANE_DEV_PATH, O_RDWR | O_CLOEXEC);
    if (op->fd < 0) {
        fprintf(stderr, "ane_pose_engine: open(%s) failed for '%s': %s\n",
                ANE_DEV_PATH, op->name, strerror(errno));
        return -1;
    }

    AneH16LoadArgs la;
    memset(&la, 0, sizeof(la));
    la.hwx_ptr      = (uint64_t)(uintptr_t)(file_base + ent->hwx_off);
    la.hwx_size     = ent->hwx_size;
    la.sections_ptr = (uint64_t)(uintptr_t)secs;
    la.sections_cnt = 4u;
    la.flags        = 0u;

    if (ioctl(op->fd, DRM_IOCTL_ANE_H16_LOAD, &la) < 0) {
        fprintf(stderr, "ane_pose_engine: H16_LOAD failed for '%s': %s\n",
                op->name, strerror(errno));
        close_ane_for_op(op);
        return -1;
    }

    if (la.surf_cnt < 2u || la.surf_cnt > 4u) {
        fprintf(stderr, "ane_pose_engine: unexpected surf_cnt=%u for '%s'\n",
                la.surf_cnt, op->name);
        close_ane_for_op(op);
        return -1;
    }

    op->surf_cnt = la.surf_cnt;
    op->in_idx = -1;
    op->out_idx = -1;
    for (uint32_t i = 0; i < op->surf_cnt; ++i) {
        op->surf_sizes[i] = la.surf_sizes[i];
        op->surf_dirs[i]  = la.surf_dirs[i];
        if (la.surf_dirs[i] == 1u && op->in_idx < 0)  op->in_idx  = (int)i;
        if (la.surf_dirs[i] == 2u && op->out_idx < 0) op->out_idx = (int)i;
    }
    if (op->in_idx < 0 || op->out_idx < 0) {
        fprintf(stderr, "ane_pose_engine: missing in/out surface for '%s'\n", op->name);
        close_ane_for_op(op);
        return -1;
    }

    const uint32_t ane_in_h = (op->op_kind == ANEB_OP_CONV3X3_S2) ? op->out_h : op->in_h;
    const size_t need_in_bytes  = (size_t)op->ane_in_c * ane_in_h * op->in_row_el * sizeof(__fp16);
    const size_t need_out_bytes = (size_t)op->cout_padded * op->out_h * op->out_row_el * sizeof(__fp16);
    if (op->surf_sizes[op->in_idx] < need_in_bytes ||
        op->surf_sizes[op->out_idx] < need_out_bytes) {
        fprintf(stderr, "ane_pose_engine: surface size mismatch on '%s' (in=%llu<%zu, out=%llu<%zu)\n",
                op->name,
                (unsigned long long)op->surf_sizes[op->in_idx], need_in_bytes,
                (unsigned long long)op->surf_sizes[op->out_idx], need_out_bytes);
        close_ane_for_op(op);
        return -1;
    }

    int dmabuf_ok = 0;
    if (allow_dmabuf) {
        dmabuf_ok = 1;
        for (uint32_t i = 0; i < op->surf_cnt; ++i) {
            AneH16ExportDmabufArgs ex;
            memset(&ex, 0, sizeof(ex));
            ex.index = i;
            ex.flags = (op->surf_dirs[i] == 1u) ? (uint32_t)(O_RDWR | O_CLOEXEC)
                                                : (uint32_t)O_CLOEXEC;
            ex.fd    = -1;
            ex.pad   = 0u;
            if (ioctl(op->fd, DRM_IOCTL_ANE_H16_EXPORT_DMABUF, &ex) < 0 || ex.fd < 0) {
                dmabuf_ok = 0;
                break;
            }
            size_t map_len = align_up_sz((size_t)op->surf_sizes[i], page_size);
            int prot = (op->surf_dirs[i] == 1u) ? (PROT_READ | PROT_WRITE) : PROT_READ;
            void *p = mmap(NULL, map_len, prot, MAP_SHARED, ex.fd, 0);
            close(ex.fd);
            if (p == MAP_FAILED) {
                dmabuf_ok = 0;
                break;
            }
            op->surf_maps[i]     = p;
            op->surf_map_lens[i] = map_len;
        }
        if (!dmabuf_ok) {
            for (uint32_t i = 0; i < op->surf_cnt; ++i) {
                if (op->surf_maps[i] && op->surf_maps[i] != MAP_FAILED) {
                    munmap(op->surf_maps[i], op->surf_map_lens[i]);
                    op->surf_maps[i] = NULL;
                }
            }
        }
    }

    if (dmabuf_ok) {
        op->use_dmabuf            = 1;
        op->exec_args.buffers_ptr = 0u;
        op->exec_args.count       = op->surf_cnt;
        op->exec_args.flags       = 1u;
    } else {
        op->use_dmabuf = 0;
        for (uint32_t i = 0; i < op->surf_cnt; ++i) {
            size_t map_len = align_up_sz((size_t)op->surf_sizes[i], page_size);
            void *p = mmap(NULL, map_len, PROT_READ | PROT_WRITE,
                           MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
            if (p == MAP_FAILED) {
                fprintf(stderr, "ane_pose_engine: fallback mmap failed for '%s': %s\n",
                        op->name, strerror(errno));
                close_ane_for_op(op);
                return -1;
            }
            op->surf_maps[i]     = p;
            op->surf_map_lens[i] = map_len;
            op->exec_bufs[i].ptr  = (uint64_t)(uintptr_t)p;
            op->exec_bufs[i].size = op->surf_sizes[i];
        }
        op->exec_args.buffers_ptr = (uint64_t)(uintptr_t)op->exec_bufs;
        op->exec_args.count       = op->surf_cnt;
        op->exec_args.flags       = 0u;
    }

    op->use_neon = 0;
    op->in_ptr   = (__fp16 *)op->surf_maps[op->in_idx];
    op->out_ptr  = (const __fp16 *)op->surf_maps[op->out_idx];

    memset(op->in_ptr, 0, (size_t)op->surf_sizes[op->in_idx]);
    return 0;
}

static AneOp *find_op(AnePoseEngine *eng, const char *name) {
    for (uint32_t i = 0; i < eng->num_ops; ++i) {
        if (strcmp(eng->ops[i].name, name) == 0) {
            return &eng->ops[i];
        }
    }
    fprintf(stderr, "ane_pose_engine: missing required op '%s' in bundle\n", name);
    return NULL;
}

static int bind_c3k2_bn(AnePoseEngine *eng, C3k2BnOps *b, int idx) {
    char buf[64];
    snprintf(buf, sizeof(buf), "model.%d.cv1", idx);     if (!(b->cv1    = find_op(eng, buf))) return -1;
    snprintf(buf, sizeof(buf), "model.%d.cv2", idx);     if (!(b->cv2    = find_op(eng, buf))) return -1;
    snprintf(buf, sizeof(buf), "model.%d.m.0.cv1", idx); if (!(b->m0_cv1 = find_op(eng, buf))) return -1;
    snprintf(buf, sizeof(buf), "model.%d.m.0.cv2", idx); if (!(b->m0_cv2 = find_op(eng, buf))) return -1;
    return 0;
}

static int bind_c3k2_c3k(AnePoseEngine *eng, C3k2C3kOps *b, int idx) {
    char buf[64];
    snprintf(buf, sizeof(buf), "model.%d.cv1", idx);         if (!(b->cv1       = find_op(eng, buf))) return -1;
    snprintf(buf, sizeof(buf), "model.%d.cv2", idx);         if (!(b->cv2       = find_op(eng, buf))) return -1;
    snprintf(buf, sizeof(buf), "model.%d.m.0.cv1", idx);     if (!(b->m0_cv1    = find_op(eng, buf))) return -1;
    snprintf(buf, sizeof(buf), "model.%d.m.0.cv2", idx);     if (!(b->m0_cv2    = find_op(eng, buf))) return -1;
    snprintf(buf, sizeof(buf), "model.%d.m.0.cv3", idx);     if (!(b->m0_cv3    = find_op(eng, buf))) return -1;
    snprintf(buf, sizeof(buf), "model.%d.m.0.m.0.cv1", idx); if (!(b->m0_m0_cv1 = find_op(eng, buf))) return -1;
    snprintf(buf, sizeof(buf), "model.%d.m.0.m.0.cv2", idx); if (!(b->m0_m0_cv2 = find_op(eng, buf))) return -1;
    snprintf(buf, sizeof(buf), "model.%d.m.0.m.1.cv1", idx); if (!(b->m0_m1_cv1 = find_op(eng, buf))) return -1;
    snprintf(buf, sizeof(buf), "model.%d.m.0.m.1.cv2", idx); if (!(b->m0_m1_cv2 = find_op(eng, buf))) return -1;
    return 0;
}

static int bind_psa(AnePoseEngine *eng, PsaOps *p, const char *prefix) {
    char buf[64];
    snprintf(buf, sizeof(buf), "%s.attn.qkv",  prefix); if (!(p->qkv  = find_op(eng, buf))) return -1;
    snprintf(buf, sizeof(buf), "%s.attn.pe",   prefix); if (!(p->pe   = find_op(eng, buf))) return -1;
    snprintf(buf, sizeof(buf), "%s.attn.proj", prefix); if (!(p->proj = find_op(eng, buf))) return -1;
    snprintf(buf, sizeof(buf), "%s.ffn.0",     prefix); if (!(p->ffn0 = find_op(eng, buf))) return -1;
    snprintf(buf, sizeof(buf), "%s.ffn.1",     prefix); if (!(p->ffn1 = find_op(eng, buf))) return -1;
    return 0;
}

static int bind_all_ops(AnePoseEngine *eng) {
    if (!(eng->m0  = find_op(eng, "model.0")))  return -1;
    if (!(eng->m1  = find_op(eng, "model.1")))  return -1;
    if (bind_c3k2_bn(eng, &eng->m2, 2) < 0)     return -1;
    if (!(eng->m3  = find_op(eng, "model.3")))  return -1;
    if (bind_c3k2_bn(eng, &eng->m4, 4) < 0)     return -1;
    if (!(eng->m5  = find_op(eng, "model.5")))  return -1;
    if (bind_c3k2_c3k(eng, &eng->m6, 6) < 0)    return -1;
    if (!(eng->m7  = find_op(eng, "model.7")))  return -1;
    if (bind_c3k2_c3k(eng, &eng->m8, 8) < 0)    return -1;

    if (!(eng->m9_cv1  = find_op(eng, "model.9.cv1")))  return -1;
    if (!(eng->m9_cv2  = find_op(eng, "model.9.cv2")))  return -1;
    if (!(eng->m10_cv1 = find_op(eng, "model.10.cv1"))) return -1;
    if (!(eng->m10_cv2 = find_op(eng, "model.10.cv2"))) return -1;
    if (bind_psa(eng, &eng->m10_psa, "model.10.m.0") < 0) return -1;

    if (bind_c3k2_c3k(eng, &eng->m13, 13) < 0)  return -1;
    if (bind_c3k2_c3k(eng, &eng->m16, 16) < 0)  return -1;
    if (!(eng->m17 = find_op(eng, "model.17"))) return -1;
    if (bind_c3k2_c3k(eng, &eng->m19, 19) < 0)  return -1;
    if (!(eng->m20 = find_op(eng, "model.20"))) return -1;

    if (!(eng->m22_cv1    = find_op(eng, "model.22.cv1")))       return -1;
    if (!(eng->m22_cv2    = find_op(eng, "model.22.cv2")))       return -1;
    if (!(eng->m22_bn_cv1 = find_op(eng, "model.22.m.0.0.cv1"))) return -1;
    if (!(eng->m22_bn_cv2 = find_op(eng, "model.22.m.0.0.cv2"))) return -1;
    if (bind_psa(eng, &eng->m22_psa, "model.22.m.0.1") < 0)      return -1;

    char buf[64];
    for (int s = 0; s < 3; ++s) {
        HeadScaleOps *hs = &eng->head[s];
        for (int i = 0; i < 3; ++i) {
            snprintf(buf, sizeof(buf), "model.23.o2o_cv2.%d.%d", s, i);
            if (!(hs->cv2[i] = find_op(eng, buf))) return -1;
        }
        snprintf(buf, sizeof(buf), "model.23.o2o_cv3.%d.0.0", s); if (!(hs->cv3_00 = find_op(eng, buf))) return -1;
        snprintf(buf, sizeof(buf), "model.23.o2o_cv3.%d.0.1", s); if (!(hs->cv3_01 = find_op(eng, buf))) return -1;
        snprintf(buf, sizeof(buf), "model.23.o2o_cv3.%d.1.0", s); if (!(hs->cv3_10 = find_op(eng, buf))) return -1;
        snprintf(buf, sizeof(buf), "model.23.o2o_cv3.%d.1.1", s); if (!(hs->cv3_11 = find_op(eng, buf))) return -1;
        snprintf(buf, sizeof(buf), "model.23.o2o_cv3.%d.2",   s); if (!(hs->cv3_2  = find_op(eng, buf))) return -1;

        snprintf(buf, sizeof(buf), "model.23.o2o_cv4.%d.0",    s); if (!(hs->cv4[0]   = find_op(eng, buf))) return -1;
        snprintf(buf, sizeof(buf), "model.23.o2o_cv4.%d.1",    s); if (!(hs->cv4[1]   = find_op(eng, buf))) return -1;
        snprintf(buf, sizeof(buf), "model.23.o2o_cv4_kpts.%d", s); if (!(hs->cv4_kpts = find_op(eng, buf))) return -1;
    }
    return 0;
}

static double median3(double a, double b, double c) {
    if (a > b) { double t = a; a = b; b = t; }
    if (b > c) { double t = b; b = c; c = t; }
    if (a > b) { double t = a; a = b; b = t; }
    return b;
}

static int resolve_weights_path(const char *bundle_path, const char *override_path,
                                char *out_buf, size_t out_sz) {
    if (override_path && override_path[0] != '\0') {
        if (access(override_path, R_OK) == 0) {
            snprintf(out_buf, out_sz, "%s", override_path);
            return 0;
        }
        return -1;
    }
    const char *slash = strrchr(bundle_path, '/');
    if (slash) {
        size_t dir_len = (size_t)(slash - bundle_path);
        if (dir_len + 32 < out_sz) {
            snprintf(out_buf, out_sz, "%.*s/yolo26n_pose_weights.fp16",
                     (int)dir_len, bundle_path);
            if (access(out_buf, R_OK) == 0) return 0;
        }
    }
    const char *env_dir = getenv("CAM_OVERLAY_DIR");
    if (env_dir && env_dir[0] != '\0') {
        snprintf(out_buf, out_sz, "%s/yolo26n_pose_weights.fp16", env_dir);
        if (access(out_buf, R_OK) == 0) return 0;
    }
#ifdef CAM_OVERLAY_DEFAULT_DIR
    snprintf(out_buf, out_sz, "%s/yolo26n_pose_weights.fp16", CAM_OVERLAY_DEFAULT_DIR);
    if (access(out_buf, R_OK) == 0) return 0;
#endif
    return -1;
}

void ane_pose_default_config(AnePoseConfig *cfg) {
    if (!cfg) return;
    memset(cfg, 0, sizeof(*cfg));
    cfg->mode         = ANE_MODE_HYBRID;
    cfg->num_threads  = 4;
    cfg->fp16_acc     = 0;
    cfg->lazy_prune   = 1;
    cfg->weights_path = NULL;
}

AnePoseEngine *ane_pose_init_ex(const char *bundle_path, const AnePoseConfig *in_cfg) {
    if (!bundle_path) return NULL;

    AnePoseConfig cfg;
    if (in_cfg) cfg = *in_cfg;
    else        ane_pose_default_config(&cfg);
    if (cfg.num_threads < 1)  cfg.num_threads = 1;
    if (cfg.num_threads > 12) cfg.num_threads = 12;

    int bfd = open(bundle_path, O_RDONLY | O_CLOEXEC);
    if (bfd < 0) {
        fprintf(stderr, "ane_pose_engine: open('%s') failed: %s\n",
                bundle_path, strerror(errno));
        return NULL;
    }
    struct stat st;
    if (fstat(bfd, &st) < 0 || (size_t)st.st_size < sizeof(AneBundleHeader)) {
        fprintf(stderr, "ane_pose_engine: invalid bundle file '%s'\n", bundle_path);
        close(bfd);
        return NULL;
    }
    const size_t file_size = (size_t)st.st_size;
    uint8_t *file_base = (uint8_t *)mmap(NULL, file_size, PROT_READ, MAP_PRIVATE, bfd, 0);
    close(bfd);
    if (file_base == MAP_FAILED) {
        fprintf(stderr, "ane_pose_engine: mmap('%s') failed: %s\n",
                bundle_path, strerror(errno));
        return NULL;
    }

    AneBundleHeader hdr;
    memcpy(&hdr, file_base, sizeof(hdr));
    if (hdr.magic != ANEB_MAGIC || hdr.version != ANEB_VERSION) {
        fprintf(stderr, "ane_pose_engine: bad bundle header (magic=0x%08X ver=%u)\n",
                hdr.magic, hdr.version);
        munmap(file_base, file_size);
        return NULL;
    }
    if (hdr.img_size < 32u || (hdr.img_size % 32u) != 0u || hdr.num_ops == 0u ||
        hdr.num_classes != 1u || hdr.num_kpts != 17u) {
        fprintf(stderr, "ane_pose_engine: unsupported bundle params (img=%u ops=%u nc=%u kpts=%u)\n",
                hdr.img_size, hdr.num_ops, hdr.num_classes, hdr.num_kpts);
        munmap(file_base, file_size);
        return NULL;
    }
    const size_t table_end = sizeof(AneBundleHeader) + (size_t)hdr.num_ops * sizeof(AneOpEntry);
    if (table_end > file_size) {
        fprintf(stderr, "ane_pose_engine: truncated op table\n");
        munmap(file_base, file_size);
        return NULL;
    }

    AnePoseEngine *eng = (AnePoseEngine *)calloc(1, sizeof(*eng));
    if (!eng) {
        munmap(file_base, file_size);
        return NULL;
    }
    eng->hdr       = hdr;
    eng->cfg       = cfg;
    eng->num_ops   = hdr.num_ops;
    eng->page_size = (size_t)sysconf(_SC_PAGESIZE);
    if (eng->page_size == 0) eng->page_size = 16384u;

    eng->ops = (AneOp *)calloc(eng->num_ops, sizeof(AneOp));
    if (!eng->ops) {
        munmap(file_base, file_size);
        ane_pose_destroy(eng);
        return NULL;
    }
    const AneOpEntry *entries = (const AneOpEntry *)(file_base + sizeof(AneBundleHeader));
    for (uint32_t i = 0; i < eng->num_ops; ++i) {
        init_op_meta(&eng->ops[i], &entries[i]);
    }

    /* Load NEON FP16 weights if mode != ANE_MODE_ANE */
    char wpath[512];
    if (eng->cfg.mode != ANE_MODE_ANE) {
        if (resolve_weights_path(bundle_path, eng->cfg.weights_path, wpath, sizeof(wpath)) == 0) {
            eng->neon_weights = neon_conv_load_weights(wpath, &eng->neon_num_ops);
            if (eng->neon_weights) {
                eng->neon_ctx = neon_conv_ctx_create(eng->cfg.num_threads, hdr.img_size);
                if (eng->neon_ctx) {
                    neon_conv_ctx_set_fp16_acc(eng->neon_ctx, eng->cfg.fp16_acc);
                }
            }
        }
        if (!eng->neon_weights || !eng->neon_ctx) {
            if (eng->cfg.mode == ANE_MODE_NEON) {
                fprintf(stderr, "ane_pose_engine: NEON mode requested but failed to load .fp16 weights\n");
                munmap(file_base, file_size);
                ane_pose_destroy(eng);
                return NULL;
            }
            fprintf(stderr, "ane_pose_engine: .fp16 weights unavailable, falling back to pure ANE mode\n");
            eng->cfg.mode = ANE_MODE_ANE;
        }
    }

    const char *no_dmabuf_env = getenv("ANE_NO_DMABUF");
    const int allow_dmabuf = !(no_dmabuf_env && no_dmabuf_env[0] == '1');

    if (eng->cfg.mode == ANE_MODE_ANE) {
        int all_dmabuf = 1;
        for (uint32_t i = 0; i < eng->num_ops; ++i) {
            if (load_ane_for_op(&eng->ops[i], &entries[i], file_base, file_size,
                                eng->page_size, allow_dmabuf) < 0) {
                munmap(file_base, file_size);
                ane_pose_destroy(eng);
                return NULL;
            }
            if (!eng->ops[i].use_dmabuf) all_dmabuf = 0;
        }
        eng->used_dmabuf  = all_dmabuf;
        eng->num_ane_ops  = (int)eng->num_ops;
        eng->num_neon_ops = 0;
    } else if (eng->cfg.mode == ANE_MODE_NEON) {
        for (uint32_t i = 0; i < eng->num_ops; ++i) {
            AneOp *op = &eng->ops[i];
            op->neon_op = neon_conv_find_op(eng->neon_weights, eng->neon_num_ops, op->name);
            if (!op->neon_op || alloc_neon_for_op(op) < 0) {
                fprintf(stderr, "ane_pose_engine: missing NEON weight or OOM for '%s'\n", op->name);
                munmap(file_base, file_size);
                ane_pose_destroy(eng);
                return NULL;
            }
        }
        eng->used_dmabuf  = 0;
        eng->num_ane_ops  = 0;
        eng->num_neon_ops = (int)eng->num_ops;
    } else {
        /*
         * ANE_MODE_HYBRID:
         * 1) Measure NEON latency per op first (zero /dev/accel/accel0 opens yet).
         * 2) ONLY load ANE candidates where t_neon > 175 us (keeps resident ANE
         *    program count tiny, avoiding the +1.35 us/program driver penalty!).
         * 3) Measure actual low-resident ANE latency per candidate and keep on ANE
         *    only ops where ANE beats NEON; close loser fds immediately!
         */
        double *t_neon = (double *)calloc(eng->num_ops, sizeof(double));
        uint8_t *cand  = (uint8_t *)calloc(eng->num_ops, sizeof(uint8_t));
        if (!t_neon || !cand) {
            free(t_neon);
            free(cand);
            munmap(file_base, file_size);
            ane_pose_destroy(eng);
            return NULL;
        }

        /* Scratch logical input buffer large enough for any op's direct NEON probe */
        const size_t max_probe_in = (size_t)512u * (hdr.img_size / 8u) * (hdr.img_size / 8u) * sizeof(__fp16);
        const size_t rgb_probe_in = (size_t)3u * hdr.img_size * hdr.img_size * sizeof(__fp16);
        __fp16 *probe_in = (__fp16 *)alloc_aligned64(max_probe_in > rgb_probe_in ? max_probe_in : rgb_probe_in);

        /* Warm up P-core frequency before measuring NEON vs ANE crossover */
        for (uint32_t i = 0; i < eng->num_ops; ++i) {
            AneOp *op = &eng->ops[i];
            op->neon_op = neon_conv_find_op(eng->neon_weights, eng->neon_num_ops, op->name);
            if (!op->neon_op || alloc_neon_for_op(op) < 0) {
                cand[i] = 2u;
                continue;
            }
            const uint32_t in_row = (op->op_kind == ANEB_OP_CONV3X3_S2) ? op->in_w : op->in_row_el;
            neon_conv_run(eng->neon_ctx, op->neon_op, probe_in,
                          op->in_h, op->in_w, in_row,
                          op->neon_out_ptr, op->out_h, op->out_w, op->out_row_el, 0);
        }

        for (uint32_t i = 0; i < eng->num_ops; ++i) {
            if (cand[i] == 2u) continue;
            AneOp *op = &eng->ops[i];
            const uint32_t in_row = (op->op_kind == ANEB_OP_CONV3X3_S2) ? op->in_w : op->in_row_el;
            double s[3];
            for (int r = 0; r < 3; ++r) {
                double t0 = now_us();
                neon_conv_run(eng->neon_ctx, op->neon_op, probe_in,
                              op->in_h, op->in_w, in_row,
                              op->neon_out_ptr, op->out_h, op->out_w, op->out_row_el, 0);
                s[r] = now_us() - t0;
            }
            t_neon[i] = median3(s[0], s[1], s[2]);
            /* Only promote heavy ops to ANE (low-resident ANE floor is ~180 us) */
            if (t_neon[i] > 180.0) {
                cand[i] = 1u;
            }
        }

        /* Load ONLY heavy candidates on H16 ANE and verify ANE actually wins */
        int all_dmabuf = 1;
        int n_ane = 0;
        for (uint32_t i = 0; i < eng->num_ops; ++i) {
            if (!cand[i]) continue;
            AneOp *op = &eng->ops[i];
            if (load_ane_for_op(op, &entries[i], file_base, file_size,
                                eng->page_size, allow_dmabuf) < 0) {
                if (cand[i] == 2u) {
                    free(probe_in); free(t_neon); free(cand);
                    munmap(file_base, file_size);
                    ane_pose_destroy(eng);
                    return NULL;
                }
                /* Keep on NEON if ANE load failed */
                op->use_neon = 1;
                op->in_ptr   = op->neon_in_ptr;
                continue;
            }
            if (cand[i] == 2u) {
                free(op->neon_in_ptr);  op->neon_in_ptr  = NULL;
                free(op->neon_out_ptr); op->neon_out_ptr = NULL;
                if (!op->use_dmabuf) all_dmabuf = 0;
                n_ane++;
                continue;
            }
            /* Warmup + 3-sample median ANE timing (including im2col if stride-2) */
            TensorRO psrc = {
                .ptr = probe_in, .c = op->cin_logical,
                .h = op->in_h, .w = op->in_w, .row_el = op->in_w
            };
            (void)ioctl(op->fd, DRM_IOCTL_ANE_H16_EXEC, &op->exec_args);
            double s[3];
            for (int r = 0; r < 3; ++r) {
                double t0 = now_us();
                if (op->op_kind == ANEB_OP_CONV3X3_S2) {
                    im2col_3x3_s2_f16(psrc, op);
                }
                (void)ioctl(op->fd, DRM_IOCTL_ANE_H16_EXEC, &op->exec_args);
                s[r] = now_us() - t0;
            }
            double t_ane = median3(s[0], s[1], s[2]);
            if (t_ane < t_neon[i]) {
                /* ANE wins! Free redundant NEON buffers */
                free(op->neon_in_ptr);  op->neon_in_ptr  = NULL;
                free(op->neon_out_ptr); op->neon_out_ptr = NULL;
                op->use_neon = 0;
                op->in_ptr   = (__fp16 *)op->surf_maps[op->in_idx];
                if (!op->use_dmabuf) all_dmabuf = 0;
                n_ane++;
            } else {
                /* NEON wins! Close ANE fd immediately so resident count stays minimal */
                close_ane_for_op(op);
                op->use_neon = 1;
                op->in_ptr   = op->neon_in_ptr;
            }
        }
        free(probe_in);
        free(t_neon);
        free(cand);
        eng->used_dmabuf  = (n_ane > 0) ? all_dmabuf : 0;
        eng->num_ane_ops  = n_ane;
        eng->num_neon_ops = (int)eng->num_ops - n_ane;
    }

    munmap(file_base, file_size);

    if (bind_all_ops(eng) < 0) {
        ane_pose_destroy(eng);
        return NULL;
    }

    /* Pre-allocate all inference scratch & input buffers ONCE */
    const uint32_t S  = hdr.img_size;
    const uint32_t h5 = S / 32u;
    const uint32_t N5 = h5 * h5;
    const uint32_t total_anchors = (S / 8u) * (S / 8u) + (S / 16u) * (S / 16u) + N5;

    eng->input_rgb_f16 = (__fp16 *)alloc_aligned64((size_t)3u * S * S * sizeof(__fp16));
    eng->attn_q        = (float *)alloc_aligned64((size_t)N5 * 32u * sizeof(float));
    eng->attn_k        = (float *)alloc_aligned64((size_t)N5 * 32u * sizeof(float));
    eng->attn_v        = (float *)alloc_aligned64((size_t)N5 * 64u * sizeof(float));
    eng->attn_scores   = (float *)alloc_aligned64((size_t)N5 * N5 * sizeof(float));
    eng->attn_out_px   = (float *)alloc_aligned64((size_t)N5 * 64u * sizeof(float));
    eng->maxpool_tmp   = (__fp16 *)alloc_aligned64((size_t)N5 * sizeof(__fp16));
    eng->max_cands     = total_anchors;
    eng->cand_buf      = (AneHeadPose *)calloc(eng->max_cands, sizeof(AneHeadPose));

    if (!eng->input_rgb_f16 || !eng->attn_q || !eng->attn_k || !eng->attn_v ||
        !eng->attn_scores || !eng->attn_out_px || !eng->maxpool_tmp || !eng->cand_buf) {
        fprintf(stderr, "ane_pose_engine: out of memory allocating scratch buffers\n");
        ane_pose_destroy(eng);
        return NULL;
    }

    return eng;
}

AnePoseEngine *ane_pose_init(const char *bundle_path) {
    return ane_pose_init_ex(bundle_path, NULL);
}

void ane_pose_destroy(AnePoseEngine *eng) {
    if (!eng) return;
    if (eng->ops) {
        for (uint32_t i = 0; i < eng->num_ops; ++i) {
            close_op(&eng->ops[i]);
        }
        free(eng->ops);
    }
    if (eng->neon_ctx) {
        neon_conv_ctx_destroy(eng->neon_ctx);
    }
    if (eng->neon_weights) {
        neon_conv_free_weights(eng->neon_weights, eng->neon_num_ops);
    }
    free(eng->input_rgb_f16);
    free(eng->attn_q);
    free(eng->attn_k);
    free(eng->attn_v);
    free(eng->attn_scores);
    free(eng->attn_out_px);
    free(eng->maxpool_tmp);
    free(eng->cand_buf);
    free(eng);
}

uint32_t ane_pose_img_size(const AnePoseEngine *eng) {
    return eng ? eng->hdr.img_size : 0u;
}

int ane_pose_uses_dmabuf(const AnePoseEngine *eng) {
    return eng ? eng->used_dmabuf : 0;
}

int ane_pose_num_ane_ops(const AnePoseEngine *eng) {
    return eng ? eng->num_ane_ops : 0;
}

int ane_pose_num_neon_ops(const AnePoseEngine *eng) {
    return eng ? eng->num_neon_ops : 0;
}

const char *ane_pose_mode_name(const AnePoseEngine *eng) {
    if (!eng) return "none";
    switch (eng->cfg.mode) {
        case ANE_MODE_HYBRID: return "hybrid";
        case ANE_MODE_ANE:    return "ane";
        case ANE_MODE_NEON:   return "neon";
        default:              return "unknown";
    }
}

uint16_t *ane_pose_get_input_buf(AnePoseEngine *eng,
                                 uint32_t *out_h,
                                 uint32_t *out_w,
                                 uint32_t *out_row_elems) {
    if (!eng) return NULL;
    if (out_h)         *out_h         = eng->hdr.img_size;
    if (out_w)         *out_w         = eng->hdr.img_size;
    if (out_row_elems) *out_row_elems = eng->hdr.img_size;
    return (uint16_t *)eng->input_rgb_f16;
}

/* -------------------------------------------------------------------------
 * Full YOLO26n-Pose Forward Pass (Zero Allocations)
 * ------------------------------------------------------------------------- */
static int cmp_pose_desc(const void *a, const void *b) {
    const float sa = ((const AneHeadPose *)a)->score;
    const float sb = ((const AneHeadPose *)b)->score;
    return (sb > sa) - (sb < sa);
}

int ane_pose_infer(AnePoseEngine *eng,
                   const uint16_t *input_nchw_f16,
                   float conf_thresh,
                   AneHeadPose *out_poses,
                   int max_poses,
                   AneInferTiming *out_timing) {
    if (!eng) return -1;

    const double t_start = now_us();
    InferAccum ac;
    memset(&ac, 0, sizeof(ac));

    const uint32_t S = eng->hdr.img_size;
    const __fp16 *in_ptr = input_nchw_f16 ? (const __fp16 *)input_nchw_f16 : eng->input_rgb_f16;

    /* -------------------- BACKBONE -------------------- */
    TensorRO x0 = { .ptr = in_ptr, .c = 3u, .h = S, .w = S, .row_el = S };
    if (run_op_direct(eng, eng->m0, x0, &ac) < 0) return -1;
    if (run_op_direct(eng, eng->m1, op_out_view(eng->m0), &ac) < 0) return -1;
    if (run_c3k2_bn(eng, &eng->m2, op_out_view(eng->m1), &ac) < 0) return -1;
    if (run_op_direct(eng, eng->m3, op_out_view(eng->m2.cv2), &ac) < 0) return -1;
    if (run_c3k2_bn(eng, &eng->m4, op_out_view(eng->m3), &ac) < 0) return -1;
    TensorRO feat4 = op_out_view(eng->m4.cv2);

    if (run_op_direct(eng, eng->m5, feat4, &ac) < 0) return -1;
    if (run_c3k2_c3k(eng, &eng->m6, op_out_view(eng->m5), 0, &ac) < 0) return -1;
    TensorRO feat6 = op_out_view(eng->m6.cv2);

    if (run_op_direct(eng, eng->m7, feat6, &ac) < 0) return -1;
    if (run_c3k2_c3k(eng, &eng->m8, op_out_view(eng->m7), 0, &ac) < 0) return -1;
    TensorRO feat8 = op_out_view(eng->m8.cv2);

    /* model.9: SPPF (n=3, add=True, 256 -> 256, S/32) */
    if (run_op_direct(eng, eng->m9_cv1, feat8, &ac) < 0) return -1;

    TensorRO sp0 = op_out_view(eng->m9_cv1);
    const uint32_t sp_row = eng->m9_cv2->in_row_el;
    double tg = now_us();
    copy_to_op_in(sp0, eng->m9_cv2, 0u);
    maxpool5x5_f16(sp0, eng->m9_cv2->in_ptr, 128u, sp_row, eng->maxpool_tmp);
    TensorRO sp1 = { .ptr = eng->m9_cv2->in_ptr + (size_t)128u * sp0.h * sp_row,
                     .c = 128u, .h = sp0.h, .w = sp0.w, .row_el = sp_row };
    maxpool5x5_f16(sp1, eng->m9_cv2->in_ptr, 256u, sp_row, eng->maxpool_tmp);
    TensorRO sp2 = { .ptr = eng->m9_cv2->in_ptr + (size_t)256u * sp0.h * sp_row,
                     .c = 128u, .h = sp0.h, .w = sp0.w, .row_el = sp_row };
    maxpool5x5_f16(sp2, eng->m9_cv2->in_ptr, 384u, sp_row, eng->maxpool_tmp);
    ac.glue_us += now_us() - tg;
    if (run_op_from_inptr(eng, eng->m9_cv2, &ac) < 0) return -1;

    /* SPPF residual add -> directly into model.10.cv1->in_ptr */
    tg = now_us();
    add_f16(op_out_view(eng->m9_cv2), feat8, eng->m10_cv1->in_ptr, 0,
            eng->m10_cv1->in_row_el, 0);
    ac.glue_us += now_us() - tg;

    /* model.10: C2PSA */
    if (run_op_from_inptr(eng, eng->m10_cv1, &ac) < 0) return -1;
    TensorRO y10 = op_out_view(eng->m10_cv1);
    tg = now_us();
    copy_to_op_in(tensor_slice(y10,   0u, 128u), eng->m10_cv2,     0u);
    copy_to_op_in(tensor_slice(y10, 128u, 128u), eng->m10_psa.qkv, 0u);
    ac.glue_us += now_us() - tg;
    if (run_psablock(eng, &eng->m10_psa, eng->m10_cv2->in_ptr, 128u,
                     eng->m10_cv2->in_row_el, &ac) < 0) return -1;
    if (run_op_from_inptr(eng, eng->m10_cv2, &ac) < 0) return -1;
    TensorRO feat10 = op_out_view(eng->m10_cv2);

    /* -------------------- NECK (FPN + PAN) -------------------- */
    tg = now_us();
    upsample2x_f16(feat10, eng->m13.cv1->in_ptr, 0u, eng->m13.cv1->in_row_el, 0);
    copy_to_op_in(feat6, eng->m13.cv1, 256u);
    ac.glue_us += now_us() - tg;
    if (run_c3k2_c3k(eng, &eng->m13, feat6, 1, &ac) < 0) return -1;
    TensorRO feat13 = op_out_view(eng->m13.cv2);

    tg = now_us();
    upsample2x_f16(feat13, eng->m16.cv1->in_ptr, 0u, eng->m16.cv1->in_row_el, 0);
    copy_to_op_in(feat4, eng->m16.cv1, 128u);
    ac.glue_us += now_us() - tg;
    if (run_c3k2_c3k(eng, &eng->m16, feat4, 1, &ac) < 0) return -1;
    TensorRO feat16 = op_out_view(eng->m16.cv2);

    if (run_op_direct(eng, eng->m17, feat16, &ac) < 0) return -1;
    tg = now_us();
    copy_to_op_in(op_out_view(eng->m17), eng->m19.cv1, 0u);
    copy_to_op_in(feat13, eng->m19.cv1, 64u);
    ac.glue_us += now_us() - tg;
    if (run_c3k2_c3k(eng, &eng->m19, feat13, 1, &ac) < 0) return -1;
    TensorRO feat19 = op_out_view(eng->m19.cv2);

    if (run_op_direct(eng, eng->m20, feat19, &ac) < 0) return -1;
    tg = now_us();
    copy_to_op_in(op_out_view(eng->m20), eng->m22_cv1, 0u);
    copy_to_op_in(feat10, eng->m22_cv1, 128u);
    ac.glue_us += now_us() - tg;

    /* model.22: C3k2 (Sequential[Bottleneck, PSABlock]) */
    if (run_op_from_inptr(eng, eng->m22_cv1, &ac) < 0) return -1;
    TensorRO y22 = op_out_view(eng->m22_cv1);
    TensorRO y22_b = tensor_slice(y22, 128u, 128u);
    tg = now_us();
    copy_to_op_in(y22, eng->m22_cv2, 0u);
    ac.glue_us += now_us() - tg;
    if (run_op_direct(eng, eng->m22_bn_cv1, y22_b, &ac) < 0) return -1;
    if (run_op_direct(eng, eng->m22_bn_cv2, op_out_view(eng->m22_bn_cv1), &ac) < 0) return -1;

    tg = now_us();
    add_f16(y22_b, op_out_view(eng->m22_bn_cv2), eng->m22_psa.qkv->in_ptr, 0,
            eng->m22_psa.qkv->in_row_el, 0);
    ac.glue_us += now_us() - tg;
    if (run_psablock(eng, &eng->m22_psa, eng->m22_cv2->in_ptr, 256u,
                     eng->m22_cv2->in_row_el, &ac) < 0) return -1;
    if (run_op_from_inptr(eng, eng->m22_cv2, &ac) < 0) return -1;
    TensorRO feat22 = op_out_view(eng->m22_cv2);

    /* -------------------- POSE26 ONE2ONE HEAD (LAZY SCALE PRUNING) -------------------- */
    float clamped_conf = conf_thresh;
    if (clamped_conf < 1e-6f) clamped_conf = 1e-6f;
    if (clamped_conf > 1.0f - 1e-6f) clamped_conf = 1.0f - 1e-6f;
    const float logit_thresh = logf(clamped_conf / (1.0f - clamped_conf));

    TensorRO feats[3] = { feat16, feat19, feat22 };
    int scale_active[3] = { 1, 1, 1 };

    for (int s = 0; s < 3; ++s) {
        HeadScaleOps *hs = &eng->head[s];

        /* 1) Run lightweight person-class branch FIRST */
        if (run_op_direct(eng, hs->cv3_00, feats[s], &ac) < 0) return -1;
        if (run_op_direct(eng, hs->cv3_01, op_out_view(hs->cv3_00), &ac) < 0) return -1;
        if (run_op_direct(eng, hs->cv3_10, op_out_view(hs->cv3_01), &ac) < 0) return -1;
        if (run_op_direct(eng, hs->cv3_11, op_out_view(hs->cv3_10), &ac) < 0) return -1;
        if (run_op_direct(eng, hs->cv3_2,  op_out_view(hs->cv3_11), &ac) < 0) return -1;

        if (eng->cfg.lazy_prune) {
            float max_logit = scan_max_logit_f16(op_out_view(hs->cv3_2));
            if (max_logit < logit_thresh) {
                scale_active[s] = 0;
                ac.ops_skipped += 6;
                continue;
            }
        }

        /* 2) Box branch */
        if (run_op_direct(eng, hs->cv2[0], feats[s], &ac) < 0) return -1;
        if (run_op_direct(eng, hs->cv2[1], op_out_view(hs->cv2[0]), &ac) < 0) return -1;
        if (run_op_direct(eng, hs->cv2[2], op_out_view(hs->cv2[1]), &ac) < 0) return -1;

        /* 3) Pose keypoint branch */
        if (run_op_direct(eng, hs->cv4[0], feats[s], &ac) < 0) return -1;
        if (run_op_direct(eng, hs->cv4[1], op_out_view(hs->cv4[0]), &ac) < 0) return -1;
        if (run_op_direct(eng, hs->cv4_kpts, op_out_view(hs->cv4[1]), &ac) < 0) return -1;
    }

    /* -------------------- POSTPROCESS (NMS-free One2One) -------------------- */
    double tp = now_us();
    uint32_t n_cands = 0;
    for (int s = 0; s < 3; ++s) {
        if (!scale_active[s]) continue;
        const HeadScaleOps *hs = &eng->head[s];
        TensorRO cls_t = op_out_view(hs->cv3_2);
        TensorRO box_t = op_out_view(hs->cv2[2]);
        TensorRO kpt_t = op_out_view(hs->cv4_kpts);
        const uint32_t H = cls_t.h;
        const uint32_t W = cls_t.w;
        const uint32_t c_row = cls_t.row_el;
        const uint32_t b_row = box_t.row_el;
        const uint32_t k_row = kpt_t.row_el;
        const size_t   b_plane = (size_t)H * b_row;
        const size_t   k_plane = (size_t)H * k_row;
        const float    stride  = (float)eng->hdr.strides[s];

        const __fp16 *cls_ptr = cls_t.ptr;
        const __fp16 *box_ptr = box_t.ptr;
        const __fp16 *kpt_ptr = kpt_t.ptr;

        for (uint32_t y = 0; y < H; ++y) {
            const __fp16 *crow = cls_ptr + (size_t)y * c_row;
            const float ay = (float)y + 0.5f;
            for (uint32_t x = 0; x < W; ++x) {
                const float logit = (float)crow[x];
                if (logit < logit_thresh) continue;
                if (n_cands >= eng->max_cands) break;

                AneHeadPose *p = &eng->cand_buf[n_cands++];
                const float ax = (float)x + 0.5f;
                const size_t boff = (size_t)y * b_row + x;
                const size_t koff = (size_t)y * k_row + x;

                p->score = 1.0f / (1.0f + expf(-logit));

                const float lt_x = (float)box_ptr[0u * b_plane + boff];
                const float lt_y = (float)box_ptr[1u * b_plane + boff];
                const float rb_x = (float)box_ptr[2u * b_plane + boff];
                const float rb_y = (float)box_ptr[3u * b_plane + boff];
                p->x1 = (ax - lt_x) * stride;
                p->y1 = (ay - lt_y) * stride;
                p->x2 = (ax + rb_x) * stride;
                p->y2 = (ay + rb_y) * stride;

                for (uint32_t k = 0; k < 17u; ++k) {
                    const float rx = (float)kpt_ptr[(3u * k + 0u) * k_plane + koff];
                    const float ry = (float)kpt_ptr[(3u * k + 1u) * k_plane + koff];
                    const float rc = (float)kpt_ptr[(3u * k + 2u) * k_plane + koff];
                    p->kpts[k][0] = (rx + ax) * stride;
                    p->kpts[k][1] = (ry + ay) * stride;
                    p->kpts[k][2] = 1.0f / (1.0f + expf(-rc));
                }

                ane_pose_compute_head_geometry(p);
            }
        }
    }

    if (n_cands > 1u) {
        qsort(eng->cand_buf, n_cands, sizeof(AneHeadPose), cmp_pose_desc);
    }

    int out_n = (int)n_cands;
    if (out_n > max_poses) out_n = max_poses;
    if (out_poses && out_n > 0) {
        memcpy(out_poses, eng->cand_buf, (size_t)out_n * sizeof(AneHeadPose));
    }
    ac.post_us = now_us() - tp;

    if (out_timing) {
        out_timing->total_us     = now_us() - t_start;
        out_timing->ane_ioctl_us = ac.ioctl_us;
        out_timing->neon_us      = ac.neon_us;
        out_timing->im2col_us    = ac.im2col_us;
        out_timing->glue_us      = ac.glue_us;
        out_timing->attn_us      = ac.attn_us;
        out_timing->post_us      = ac.post_us;
        out_timing->used_dmabuf  = eng->used_dmabuf;
        out_timing->ane_ops_run  = ac.ane_ops_run;
        out_timing->neon_ops_run = ac.neon_ops_run;
        out_timing->ops_skipped  = ac.ops_skipped;
    }

    return out_n;
}
