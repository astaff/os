#ifndef REINDEER_NEON_CONV_F16_H
#define REINDEER_NEON_CONV_F16_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Binary sidecar format magic ("Y26W") & version */
#define FP16W_MAGIC   0x57363259u
#define FP16W_VERSION 1u

typedef struct {
    uint32_t magic;
    uint32_t version;
    uint32_t num_ops;
    uint32_t reserved;
} Fp16WeightsHeader;

typedef struct {
    char     name[48];
    uint32_t op_kind;       /* matches ANEB_OP_* (0=1x1, 1=3x3s1, 2=3x3s2, 3=dw3x3s1) */
    uint32_t cin;
    uint32_t cout;
    uint32_t kh;
    uint32_t kw;
    uint32_t stride;
    uint32_t pad;
    uint32_t groups;
    uint32_t act_silu;      /* 1 = SiLU, 0 = linear */
    uint32_t reserved;
    uint64_t weight_off;
    uint32_t weight_elems;
    uint32_t bias_elems;
    uint64_t bias_off;
} Fp16WeightOpEntry;

_Static_assert(sizeof(Fp16WeightsHeader) == 16, "Fp16WeightsHeader must be 16 bytes");
_Static_assert(sizeof(Fp16WeightOpEntry) == 112, "Fp16WeightOpEntry must be 112 bytes");

typedef struct {
    char     name[48];
    uint32_t op_kind;
    uint32_t cin;
    uint32_t cout;
    uint32_t cout_pad8;     /* align_up(cout, 8) */
    uint32_t kh;
    uint32_t kw;
    uint32_t stride;
    uint32_t pad;
    uint32_t groups;
    uint32_t act_silu;
    uint32_t k_dim;         /* cin * kh * kw for dense conv, 9 for dwconv */

    /* Packed FP16 weights:
     * - Dense conv (1x1, 3x3s1, 3x3s2): [cout_pad8 / 8, k_dim, 8] (64B aligned)
     * - DWConv3x3: [cout, 9] (64B aligned)
     */
    __fp16  *w_packed;
    /* FP32 biases [cout_pad8] (64B aligned, zero-padded) */
    float   *bias;
} NeonConvOp;

typedef struct NeonConvCtx NeonConvCtx;

/*
 * Create NEON FP16 execution context with persistent worker thread pool
 * (pinned to Apple M4 P-cores when num_threads > 1) and pre-allocated
 * im2col/GEMM packing scratch buffers.
 *
 * num_threads: 1 = single-threaded (no worker threads spawned),
 *              2..12 = persistent P-core worker pool.
 * max_img_size: e.g. 320 or 640 (sizes scratch buffers once; zero allocs at runtime).
 */
NeonConvCtx *neon_conv_ctx_create(int num_threads, uint32_t max_img_size);
void         neon_conv_ctx_destroy(NeonConvCtx *ctx);
int          neon_conv_ctx_threads(const NeonConvCtx *ctx);

/*
 * Select accumulation mode:
 *   0 = FP32 accumulation via ARMv8.2 FP16FML (vfmlalq_laneq_low/high_f16) [default, exact]
 *   1 = FP16 accumulation via NEON FP16 FMA (vfmaq_laneq_f16) [fastest]
 */
void neon_conv_ctx_set_fp16_acc(NeonConvCtx *ctx, int use_fp16_acc);

/*
 * Load all BN-folded FP16 weights from a `.fp16` sidecar file and pre-pack
 * them for the NEON microkernel.
 * Returns array of *out_num_ops NeonConvOp structs (free with neon_conv_free_weights).
 */
NeonConvOp *neon_conv_load_weights(const char *weights_path, uint32_t *out_num_ops);
void        neon_conv_free_weights(NeonConvOp *ops, uint32_t num_ops);
const NeonConvOp *neon_conv_find_op(const NeonConvOp *ops, uint32_t num_ops, const char *name);

/*
 * Execute a single fused Conv/DWConv op on ARMv8.2-A NEON FP16:
 *   src: [cin, in_h, in_w] stored with physical row stride `src_row_el` (>= in_w)
 *   dst: [cout, out_h, out_w] written with physical row stride `dst_row_el` (>= out_w)
 *
 * Note: For ANEB_OP_CONV3X3_S2, `src` is the LOGICAL input [cin, in_h, in_w]
 * (NOT im2col'd!). This function performs fused im2col+pack+GEMM+bias+SiLU directly.
 * If `zero_tail` is non-zero and out_w < dst_row_el, zeroes trailing columns [out_w..dst_row_el-1].
 */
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
                   int zero_tail);

/*
 * Variant for ANEB_OP_CONV3X3_S2 when the caller has ALREADY im2col'd the input
 * into [cin*9, out_h, out_w] with row stride `col_row_el` (e.g., sharing ANE in_ptr).
 */
void neon_conv_run_pre_im2col(NeonConvCtx *ctx,
                              const NeonConvOp *op,
                              const __fp16 *col_src,
                              uint32_t out_h,
                              uint32_t out_w,
                              uint32_t col_row_el,
                              __fp16 *dst,
                              uint32_t dst_row_el,
                              int zero_tail);

#ifdef __cplusplus
}
#endif

#endif /* REINDEER_NEON_CONV_F16_H */
