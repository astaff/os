#define _GNU_SOURCE
#include "v4l2_cam.h"

#include <arm_neon.h>
#include <ctype.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <glob.h>
#include <linux/futex.h>
#include <linux/videodev2.h>
#include <math.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

/* =========================================================================
 * Monotonic Clock Helper
 * ========================================================================= */
static double monotonic_sec(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec * 1e-9;
}

static int xioctl(int fd, unsigned long req, void *arg) {
    int r;
    do {
        r = ioctl(fd, req, arg);
    } while (r == -1 && errno == EINTR);
    return r;
}

void v4l2_pixfmt_to_str(uint32_t pixfmt, char out[5]) {
    out[0] = (char)( pixfmt        & 0xFFu);
    out[1] = (char)((pixfmt >>  8) & 0xFFu);
    out[2] = (char)((pixfmt >> 16) & 0xFFu);
    out[3] = (char)((pixfmt >> 24) & 0xFFu);
    out[4] = '\0';
}

/* =========================================================================
 * ARM NEON YUV -> XRGB8888 Kernels
 * ========================================================================= */
static inline uint8_t clamp_u8(int v) {
    if (v < 0) return 0;
    if (v > 255) return 255;
    return (uint8_t)v;
}

static inline uint32_t yuv_pixel_to_xrgb(int y, int u, int v) {
    int c = y - 16;
    int d = u - 128;
    int e = v - 128;
    int r = (298 * c + 409 * e + 128) >> 8;
    int g = (298 * c - 100 * d - 208 * e + 128) >> 8;
    int b = (298 * c + 516 * d + 128) >> 8;
    return 0xFF000000u | ((uint32_t)clamp_u8(r) << 16) |
           ((uint32_t)clamp_u8(g) << 8) | (uint32_t)clamp_u8(b);
}

static inline void yuv8_to_bgr8_neon(uint8x8_t y8, uint8x8_t u8, uint8x8_t v8,
                                     uint8x8_t *out_b, uint8x8_t *out_g, uint8x8_t *out_r) {
    int16x8_t c16 = vsubq_s16(vreinterpretq_s16_u16(vmovl_u8(y8)), vdupq_n_s16(16));
    int16x8_t d16 = vsubq_s16(vreinterpretq_s16_u16(vmovl_u8(u8)), vdupq_n_s16(128));
    int16x8_t e16 = vsubq_s16(vreinterpretq_s16_u16(vmovl_u8(v8)), vdupq_n_s16(128));

    /* BT.601 fixed-point >> 6 with saturating add + rounding unsigned narrowing */
    int16x8_t y_term = vmulq_n_s16(c16, 75);
    int16x8_t r_uv   = vmulq_n_s16(e16, 102);
    int16x8_t g_uv   = vsubq_s16(vmulq_n_s16(d16, -25), vmulq_n_s16(e16, 52));
    int16x8_t b_uv   = vmulq_n_s16(d16, 129);

    *out_r = vqrshrun_n_s16(vqaddq_s16(y_term, r_uv), 6);
    *out_g = vqrshrun_n_s16(vqaddq_s16(y_term, g_uv), 6);
    *out_b = vqrshrun_n_s16(vqaddq_s16(y_term, b_uv), 6);
}

static inline uint8x16_t reverse_u8x16(uint8x16_t v) {
    uint8x16_t rev = vrev64q_u8(v);
    return vextq_u8(rev, rev, 8);
}

void nv12_to_xrgb8888_neon(const uint8_t *y_plane, int y_stride,
                           const uint8_t *uv_plane, int uv_stride,
                           uint32_t *dst_xrgb, int width, int height,
                           int mirror) {
    if (!y_plane || !uv_plane || !dst_xrgb || width <= 0 || height <= 0) return;

    const uint8x16_t v_alpha = vdupq_n_u8(0xFFu);
    const int simd_w = width & ~15;

    for (int row = 0; row < height; row++) {
        const uint8_t *y_row  = y_plane  + (size_t)row * (size_t)y_stride;
        const uint8_t *uv_row = uv_plane + (size_t)(row >> 1) * (size_t)uv_stride;
        uint32_t *dst_row = dst_xrgb + (size_t)row * (size_t)width;

        int x = 0;
        for (; x < simd_w; x += 16) {
            uint8x16_t y16 = vld1q_u8(y_row + x);
            uint8x8x2_t uv = vld2_u8(uv_row + x); /* 8 U and 8 V for 16 pixels */

            uint8x8_t u_lo = vzip1_u8(uv.val[0], uv.val[0]);
            uint8x8_t u_hi = vzip2_u8(uv.val[0], uv.val[0]);
            uint8x8_t v_lo = vzip1_u8(uv.val[1], uv.val[1]);
            uint8x8_t v_hi = vzip2_u8(uv.val[1], uv.val[1]);

            uint8x8_t b_lo, g_lo, r_lo, b_hi, g_hi, r_hi;
            yuv8_to_bgr8_neon(vget_low_u8(y16),  u_lo, v_lo, &b_lo, &g_lo, &r_lo);
            yuv8_to_bgr8_neon(vget_high_u8(y16), u_hi, v_hi, &b_hi, &g_hi, &r_hi);

            uint8x16x4_t bgra;
            bgra.val[0] = vcombine_u8(b_lo, b_hi);
            bgra.val[1] = vcombine_u8(g_lo, g_hi);
            bgra.val[2] = vcombine_u8(r_lo, r_hi);
            bgra.val[3] = v_alpha;

            if (mirror) {
                bgra.val[0] = reverse_u8x16(bgra.val[0]);
                bgra.val[1] = reverse_u8x16(bgra.val[1]);
                bgra.val[2] = reverse_u8x16(bgra.val[2]);
                vst4q_u8((uint8_t *)(dst_row + (width - 16 - x)), bgra);
            } else {
                vst4q_u8((uint8_t *)(dst_row + x), bgra);
            }
        }

        for (; x < width; x++) {
            int uv_idx = (x & ~1);
            uint32_t px = yuv_pixel_to_xrgb(y_row[x], uv_row[uv_idx], uv_row[uv_idx + 1]);
            dst_row[mirror ? (width - 1 - x) : x] = px;
        }
    }
}

void yuyv_to_xrgb8888_neon(const uint8_t *src_yuyv, int src_stride,
                           uint32_t *dst_xrgb, int width, int height,
                           int mirror) {
    if (!src_yuyv || !dst_xrgb || width <= 0 || height <= 0) return;

    const uint8x16_t v_alpha = vdupq_n_u8(0xFFu);
    const int simd_w = width & ~15;

    for (int row = 0; row < height; row++) {
        const uint8_t *srow = src_yuyv + (size_t)row * (size_t)src_stride;
        uint32_t *dst_row = dst_xrgb + (size_t)row * (size_t)width;

        int x = 0;
        for (; x < simd_w; x += 16) {
            /* 16 pixels = 32 bytes: [Y0, U, Y1, V] x 8 */
            uint8x8x4_t p = vld4_u8(srow + x * 2);

            uint8x8_t y_lo = vzip1_u8(p.val[0], p.val[2]);
            uint8x8_t y_hi = vzip2_u8(p.val[0], p.val[2]);
            uint8x8_t u_lo = vzip1_u8(p.val[1], p.val[1]);
            uint8x8_t u_hi = vzip2_u8(p.val[1], p.val[1]);
            uint8x8_t v_lo = vzip1_u8(p.val[3], p.val[3]);
            uint8x8_t v_hi = vzip2_u8(p.val[3], p.val[3]);

            uint8x8_t b_lo, g_lo, r_lo, b_hi, g_hi, r_hi;
            yuv8_to_bgr8_neon(y_lo, u_lo, v_lo, &b_lo, &g_lo, &r_lo);
            yuv8_to_bgr8_neon(y_hi, u_hi, v_hi, &b_hi, &g_hi, &r_hi);

            uint8x16x4_t bgra;
            bgra.val[0] = vcombine_u8(b_lo, b_hi);
            bgra.val[1] = vcombine_u8(g_lo, g_hi);
            bgra.val[2] = vcombine_u8(r_lo, r_hi);
            bgra.val[3] = v_alpha;

            if (mirror) {
                bgra.val[0] = reverse_u8x16(bgra.val[0]);
                bgra.val[1] = reverse_u8x16(bgra.val[1]);
                bgra.val[2] = reverse_u8x16(bgra.val[2]);
                vst4q_u8((uint8_t *)(dst_row + (width - 16 - x)), bgra);
            } else {
                vst4q_u8((uint8_t *)(dst_row + x), bgra);
            }
        }

        for (; x < width; x += 2) {
            const uint8_t *q = srow + x * 2;
            uint32_t p0 = yuv_pixel_to_xrgb(q[0], q[1], q[3]);
            dst_row[mirror ? (width - 1 - x) : x] = p0;
            if (x + 1 < width) {
                uint32_t p1 = yuv_pixel_to_xrgb(q[2], q[1], q[3]);
                dst_row[mirror ? (width - 2 - x) : (x + 1)] = p1;
            }
        }
    }
}

/* =========================================================================
 * ARM NEON Letterbox XRGB8888 -> [3, S, S] __fp16 (RGB / 255.0, pad 114/255)
 * ========================================================================= */
static void fill_f16_neon(__fp16 *dst, size_t count, __fp16 val) {
    float16x8_t v = vdupq_n_f16(val);
    size_t i = 0;
    for (; i + 8 <= count; i += 8) {
        vst1q_f16(dst + i, v);
    }
    for (; i < count; i++) {
        dst[i] = val;
    }
}

void xrgb8888_to_letterbox_f16_nchw(const uint32_t *src_xrgb, int src_w, int src_h,
                                    __fp16 *dst_nchw, int dst_size,
                                    LetterboxInfo *out_info) {
    if (!src_xrgb || !dst_nchw || src_w <= 0 || src_h <= 0 || dst_size <= 0) return;

    float scale = fminf((float)dst_size / (float)src_w, (float)dst_size / (float)src_h);
    int new_w = (int)lroundf((float)src_w * scale);
    int new_h = (int)lroundf((float)src_h * scale);
    if (new_w < 1) new_w = 1;
    if (new_h < 1) new_h = 1;
    if (new_w > dst_size) new_w = dst_size;
    if (new_h > dst_size) new_h = dst_size;

    int pad_x = (int)lroundf(((float)(dst_size - new_w) * 0.5f) - 0.1f);
    int pad_y = (int)lroundf(((float)(dst_size - new_h) * 0.5f) - 0.1f);
    if (pad_x < 0) pad_x = 0;
    if (pad_y < 0) pad_y = 0;
    if (pad_x + new_w > dst_size) pad_x = dst_size - new_w;
    if (pad_y + new_h > dst_size) pad_y = dst_size - new_h;

    if (out_info) {
        out_info->scale = scale;
        out_info->pad_x = pad_x;
        out_info->pad_y = pad_y;
        out_info->new_w = new_w;
        out_info->new_h = new_h;
        out_info->src_w = src_w;
        out_info->src_h = src_h;
        out_info->dst_size = dst_size;
    }

    const size_t plane_el = (size_t)dst_size * (size_t)dst_size;
    __fp16 *plane_r = dst_nchw;
    __fp16 *plane_g = dst_nchw + plane_el;
    __fp16 *plane_b = dst_nchw + 2 * plane_el;
    const __fp16 pad_val = (__fp16)(114.0f / 255.0f);

    /* Fill top & bottom letterbox bands across all 3 planes */
    if (pad_y > 0) {
        size_t top_el = (size_t)pad_y * (size_t)dst_size;
        fill_f16_neon(plane_r, top_el, pad_val);
        fill_f16_neon(plane_g, top_el, pad_val);
        fill_f16_neon(plane_b, top_el, pad_val);
    }
    int bot_y = pad_y + new_h;
    if (bot_y < dst_size) {
        size_t bot_off = (size_t)bot_y * (size_t)dst_size;
        size_t bot_el  = (size_t)(dst_size - bot_y) * (size_t)dst_size;
        fill_f16_neon(plane_r + bot_off, bot_el, pad_val);
        fill_f16_neon(plane_g + bot_off, bot_el, pad_val);
        fill_f16_neon(plane_b + bot_off, bot_el, pad_val);
    }

    /* Precompute horizontal bilinear lookup tables */
    int stack_x0[2048], stack_x1[2048];
    uint16_t stack_wx[2048];
    int *x0_tbl = stack_x0;
    int *x1_tbl = stack_x1;
    uint16_t *wx_tbl = stack_wx;
    int heap_tbl = 0;

    if (new_w > 2048) {
        x0_tbl = (int *)malloc((size_t)new_w * sizeof(int));
        x1_tbl = (int *)malloc((size_t)new_w * sizeof(int));
        wx_tbl = (uint16_t *)malloc((size_t)new_w * sizeof(uint16_t));
        heap_tbl = 1;
    }

    const float x_ratio = (float)src_w / (float)new_w;
    const float y_ratio = (float)src_h / (float)new_h;
    for (int dx = 0; dx < new_w; dx++) {
        float sx = ((float)dx + 0.5f) * x_ratio - 0.5f;
        if (sx < 0.0f) sx = 0.0f;
        if (sx > (float)(src_w - 1)) sx = (float)(src_w - 1);
        int x0 = (int)sx;
        int x1 = (x0 + 1 < src_w) ? (x0 + 1) : x0;
        x0_tbl[dx] = x0;
        x1_tbl[dx] = x1;
        wx_tbl[dx] = (uint16_t)lrintf((sx - (float)x0) * 256.0f);
    }

    /* 10-bit bilinear result [0..1020] -> normalized [0..1] in fp16 (no subnormals) */
    const float16x8_t v_inv1020 = vdupq_n_f16((__fp16)(1.0f / (255.0f * 4.0f)));
    const int right_pad = dst_size - (pad_x + new_w);

    for (int dy = 0; dy < new_h; dy++) {
        float sy = ((float)dy + 0.5f) * y_ratio - 0.5f;
        if (sy < 0.0f) sy = 0.0f;
        if (sy > (float)(src_h - 1)) sy = (float)(src_h - 1);
        int y0 = (int)sy;
        int y1 = (y0 + 1 < src_h) ? (y0 + 1) : y0;
        uint32_t wy1 = (uint32_t)lrintf((sy - (float)y0) * 256.0f);
        uint32_t wy0 = 256u - wy1;

        const uint32_t *srow0 = src_xrgb + (size_t)y0 * (size_t)src_w;
        const uint32_t *srow1 = src_xrgb + (size_t)y1 * (size_t)src_w;

        size_t row_off = (size_t)(pad_y + dy) * (size_t)dst_size;
        __fp16 *dr = plane_r + row_off;
        __fp16 *dg = plane_g + row_off;
        __fp16 *db = plane_b + row_off;

        if (pad_x > 0) {
            fill_f16_neon(dr, (size_t)pad_x, pad_val);
            fill_f16_neon(dg, (size_t)pad_x, pad_val);
            fill_f16_neon(db, (size_t)pad_x, pad_val);
            dr += pad_x;
            dg += pad_x;
            db += pad_x;
        }

        int dx = 0;
        for (; dx + 8 <= new_w; dx += 8) {
            uint16_t r_u16[8], g_u16[8], b_u16[8];
            for (int k = 0; k < 8; k++) {
                int x0 = x0_tbl[dx + k];
                int x1 = x1_tbl[dx + k];
                uint32_t wx1 = wx_tbl[dx + k];
                uint32_t wx0 = 256u - wx1;

                uint32_t w00 = wx0 * wy0;
                uint32_t w01 = wx1 * wy0;
                uint32_t w10 = wx0 * wy1;
                uint32_t w11 = wx1 * wy1;

                uint32_t p00 = srow0[x0];
                uint32_t p01 = srow0[x1];
                uint32_t p10 = srow1[x0];
                uint32_t p11 = srow1[x1];

                uint32_t b_acc = w00 * (p00 & 0xFFu) + w01 * (p01 & 0xFFu) +
                                 w10 * (p10 & 0xFFu) + w11 * (p11 & 0xFFu);
                uint32_t g_acc = w00 * ((p00 >> 8) & 0xFFu) + w01 * ((p01 >> 8) & 0xFFu) +
                                 w10 * ((p10 >> 8) & 0xFFu) + w11 * ((p11 >> 8) & 0xFFu);
                uint32_t r_acc = w00 * ((p00 >> 16) & 0xFFu) + w01 * ((p01 >> 16) & 0xFFu) +
                                 w10 * ((p10 >> 16) & 0xFFu) + w11 * ((p11 >> 16) & 0xFFu);

                r_u16[k] = (uint16_t)((r_acc + 8192u) >> 14);
                g_u16[k] = (uint16_t)((g_acc + 8192u) >> 14);
                b_u16[k] = (uint16_t)((b_acc + 8192u) >> 14);
            }

            float16x8_t fr = vmulq_f16(vcvtq_f16_u16(vld1q_u16(r_u16)), v_inv1020);
            float16x8_t fg = vmulq_f16(vcvtq_f16_u16(vld1q_u16(g_u16)), v_inv1020);
            float16x8_t fb = vmulq_f16(vcvtq_f16_u16(vld1q_u16(b_u16)), v_inv1020);

            vst1q_f16(dr + dx, fr);
            vst1q_f16(dg + dx, fg);
            vst1q_f16(db + dx, fb);
        }

        const float inv_1020 = 1.0f / (255.0f * 4.0f);
        for (; dx < new_w; dx++) {
            int x0 = x0_tbl[dx];
            int x1 = x1_tbl[dx];
            uint32_t wx1 = wx_tbl[dx];
            uint32_t wx0 = 256u - wx1;

            uint32_t w00 = wx0 * wy0;
            uint32_t w01 = wx1 * wy0;
            uint32_t w10 = wx0 * wy1;
            uint32_t w11 = wx1 * wy1;

            uint32_t p00 = srow0[x0];
            uint32_t p01 = srow0[x1];
            uint32_t p10 = srow1[x0];
            uint32_t p11 = srow1[x1];

            uint32_t b_acc = w00 * (p00 & 0xFFu) + w01 * (p01 & 0xFFu) +
                             w10 * (p10 & 0xFFu) + w11 * (p11 & 0xFFu);
            uint32_t g_acc = w00 * ((p00 >> 8) & 0xFFu) + w01 * ((p01 >> 8) & 0xFFu) +
                             w10 * ((p10 >> 8) & 0xFFu) + w11 * ((p11 >> 8) & 0xFFu);
            uint32_t r_acc = w00 * ((p00 >> 16) & 0xFFu) + w01 * ((p01 >> 16) & 0xFFu) +
                             w10 * ((p10 >> 16) & 0xFFu) + w11 * ((p11 >> 16) & 0xFFu);

            dr[dx] = (__fp16)((float)((r_acc + 8192u) >> 14) * inv_1020);
            dg[dx] = (__fp16)((float)((g_acc + 8192u) >> 14) * inv_1020);
            db[dx] = (__fp16)((float)((b_acc + 8192u) >> 14) * inv_1020);
        }

        if (right_pad > 0) {
            fill_f16_neon(dr + new_w, (size_t)right_pad, pad_val);
            fill_f16_neon(dg + new_w, (size_t)right_pad, pad_val);
            fill_f16_neon(db + new_w, (size_t)right_pad, pad_val);
        }
    }

    if (heap_tbl) {
        free(x0_tbl);
        free(x1_tbl);
        free(wx_tbl);
    }
}

/* =========================================================================
 * Optional libturbojpeg loader (dlopen) + NEON in-place XRGB8888 mirror
 * ========================================================================= */
#define TJPF_BGRX_VAL           3
#define TJFLAG_FASTUPSAMPLE_VAL 256
#define TJFLAG_FASTDCT_VAL      2048
#define TJERR_WARNING_VAL       0

typedef void *(*TjInitDecompressFn)(void);
typedef int   (*TjDecompress2Fn)(void *, const unsigned char *, unsigned long,
                                 unsigned char *, int, int, int, int, int);
typedef int   (*TjGetErrorCodeFn)(void *);
typedef int   (*TjDestroyFn)(void *);

static int load_turbojpeg(V4l2Cam *cam) {
    if (cam->tj_handle) return 0;

    void *dl = dlopen("libturbojpeg.so.0", RTLD_LAZY | RTLD_LOCAL);
    if (!dl) dl = dlopen("libturbojpeg.so", RTLD_LAZY | RTLD_LOCAL);
    if (!dl) {
        glob_t g;
        memset(&g, 0, sizeof(g));
        if (glob("/nix/store/*libjpeg-turbo*/lib/libturbojpeg.so.0", 0, NULL, &g) == 0) {
            for (size_t i = 0; i < g.gl_pathc && !dl; i++) {
                dl = dlopen(g.gl_pathv[i], RTLD_LAZY | RTLD_LOCAL);
            }
        }
        globfree(&g);
    }
    if (!dl) return -1;

    TjInitDecompressFn init_fn = (TjInitDecompressFn)dlsym(dl, "tjInitDecompress");
    TjDecompress2Fn    dec_fn  = (TjDecompress2Fn)dlsym(dl, "tjDecompress2");
    TjGetErrorCodeFn   err_fn  = (TjGetErrorCodeFn)dlsym(dl, "tjGetErrorCode");
    TjDestroyFn        des_fn  = (TjDestroyFn)dlsym(dl, "tjDestroy");
    if (!init_fn || !dec_fn || !des_fn) {
        dlclose(dl);
        return -1;
    }

    void *h = init_fn();
    if (!h) {
        dlclose(dl);
        return -1;
    }

    cam->tj_dl             = dl;
    cam->tj_handle         = h;
    cam->tj_decompress2    = dec_fn;
    cam->tj_get_error_code = err_fn;
    cam->tj_destroy        = des_fn;
    return 0;
}

static void unload_turbojpeg(V4l2Cam *cam) {
    if (cam->tj_handle && cam->tj_destroy) {
        cam->tj_destroy(cam->tj_handle);
        cam->tj_handle = NULL;
    }
    if (cam->tj_dl) {
        dlclose(cam->tj_dl);
        cam->tj_dl = NULL;
    }
    cam->tj_decompress2 = NULL;
    cam->tj_get_error_code = NULL;
    cam->tj_destroy = NULL;
}

static void mirror_xrgb8888_inplace_neon(uint32_t *fb, int width, int height) {
    for (int y = 0; y < height; y++) {
        uint32_t *row = fb + (size_t)y * (size_t)width;
        int l = 0;
        int r = width - 1;
        while (l + 3 < r - 3) {
            uint32x4_t vl = vld1q_u32(row + l);
            uint32x4_t vr = vld1q_u32(row + r - 3);
            /* Reverse 4 lanes: [0,1,2,3] -> [3,2,1,0] */
            vl = vrev64q_u32(vl);
            vl = vextq_u32(vl, vl, 2);
            vr = vrev64q_u32(vr);
            vr = vextq_u32(vr, vr, 2);
            vst1q_u32(row + l, vr);
            vst1q_u32(row + r - 3, vl);
            l += 4;
            r -= 4;
        }
        while (l < r) {
            uint32_t tmp = row[l];
            row[l] = row[r];
            row[r] = tmp;
            l++;
            r--;
        }
    }
}

/* =========================================================================
 * V4L2 Capture Thread (Lock-Free Triple-Buffer Producer)
 * ========================================================================= */
static void signal_capture_error(V4l2Cam *cam, int err) {
    atomic_store_explicit(&cam->thread_error, err ? err : EIO, memory_order_release);
    atomic_fetch_add_explicit(&cam->frame_futex, 1u, memory_order_release);
    syscall(SYS_futex, (uint32_t *)&cam->frame_futex, FUTEX_WAKE_PRIVATE, 1, NULL, NULL, 0);
}

static void *v4l2_capture_thread(void *arg) {
    V4l2Cam *cam = (V4l2Cam *)arg;
    const double stall_timeout_sec = 2.5;
    double last_good_ts = monotonic_sec();
    int consecutive_bad_frames = 0;

    while (atomic_load_explicit(&cam->running, memory_order_relaxed)) {
        struct pollfd pfd;
        pfd.fd = cam->fd;
        pfd.events = POLLIN;
        pfd.revents = 0;

        int pr = poll(&pfd, 1, 50);
        if (pr < 0) {
            if (errno == EINTR) continue;
            signal_capture_error(cam, errno);
            break;
        }
        if (pr == 0) {
            double stalled = monotonic_sec() - last_good_ts;
            if (stalled >= stall_timeout_sec) {
                fprintf(stderr, "v4l2_cam: %s stalled (no valid frame for %.1fs) — aborting capture\n",
                        cam->dev_path, stalled);
                signal_capture_error(cam, ETIMEDOUT);
                break;
            }
            continue;
        }
        if (pfd.revents & (POLLERR | POLLHUP | POLLNVAL)) {
            signal_capture_error(cam, EIO);
            break;
        }

        struct v4l2_buffer buf;
        memset(&buf, 0, sizeof(buf));
        buf.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
        buf.memory = V4L2_MEMORY_MMAP;

        if (xioctl(cam->fd, VIDIOC_DQBUF, &buf) < 0) {
            if (errno == EAGAIN) continue;
            signal_capture_error(cam, errno);
            break;
        }

        int fatal_bad_stream = 0;
        if (buf.index < (uint32_t)cam->num_mmap_bufs) {
            const uint8_t *raw = (const uint8_t *)cam->mmap_bufs[buf.index].start;
            uint32_t *dst = cam->slots[cam->write_idx];
            int mir = atomic_load_explicit(&cam->mirror, memory_order_relaxed);

            int frame_ok = 1;
            if (cam->pixfmt == V4L2_PIX_FMT_NV12) {
                int y_stride = cam->bytesperline > 0 ? cam->bytesperline : cam->width;
                const uint8_t *uv = raw + (size_t)y_stride * (size_t)cam->height;
                nv12_to_xrgb8888_neon(raw, y_stride, uv, y_stride,
                                      dst, cam->width, cam->height, mir);
            } else if (cam->pixfmt == V4L2_PIX_FMT_YUYV) {
                int stride = cam->bytesperline > 0 ? cam->bytesperline : cam->width * 2;
                yuyv_to_xrgb8888_neon(raw, stride, dst, cam->width, cam->height, mir);
            } else if (cam->pixfmt == V4L2_PIX_FMT_MJPEG && cam->tj_handle && buf.bytesused > 0) {
                int rc = cam->tj_decompress2(
                    cam->tj_handle, raw, (unsigned long)buf.bytesused,
                    (unsigned char *)dst, cam->width, cam->width * 4, cam->height,
                    TJPF_BGRX_VAL, TJFLAG_FASTDCT_VAL | TJFLAG_FASTUPSAMPLE_VAL);
                if (rc != 0) {
                    /* Accept non-fatal JPEG warnings (common in USB webcam MJPEG streams). */
                    if (!cam->tj_get_error_code ||
                        cam->tj_get_error_code(cam->tj_handle) != TJERR_WARNING_VAL) {
                        frame_ok = 0;
                    }
                }
                if (frame_ok && mir) {
                    mirror_xrgb8888_inplace_neon(dst, cam->width, cam->height);
                }
            } else {
                frame_ok = 0;
            }

            if (frame_ok) {
                double now = monotonic_sec();
                last_good_ts = now;
                consecutive_bad_frames = 0;
                uint64_t seq = atomic_fetch_add_explicit(&cam->frames_captured, 1, memory_order_relaxed) + 1;
                cam->slot_seq[cam->write_idx] = seq;
                cam->slot_ts[cam->write_idx]  = now;

                /* Publish fresh slot atomically and receive recycled slot */
                uint32_t pub = (1u << 31) | cam->write_idx;
                uint32_t prev = atomic_exchange_explicit(&cam->shared_slot, pub, memory_order_acq_rel);
                cam->write_idx = prev & 0x3u;
                atomic_store_explicit(&cam->frame_futex, (uint32_t)seq, memory_order_release);
                syscall(SYS_futex, (uint32_t *)&cam->frame_futex, FUTEX_WAKE_PRIVATE, 1, NULL, NULL, 0);
            } else {
                consecutive_bad_frames++;
                double stalled = monotonic_sec() - last_good_ts;
                if (consecutive_bad_frames >= 30 || stalled >= stall_timeout_sec) {
                    fprintf(stderr, "v4l2_cam: %s produced %d bad frames over %.1fs — aborting capture\n",
                            cam->dev_path, consecutive_bad_frames, stalled);
                    fatal_bad_stream = 1;
                }
            }
        }

        if (xioctl(cam->fd, VIDIOC_QBUF, &buf) < 0) {
            signal_capture_error(cam, errno);
            break;
        }
        if (fatal_bad_stream) {
            signal_capture_error(cam, EIO);
            break;
        }
    }

    return NULL;
}

/* =========================================================================
 * V4L2 Open / Format Negotiation / Close
 * ========================================================================= */
static int try_set_format(int fd, uint32_t pixfmt, int w, int h,
                          int require_exact_size,
                          struct v4l2_format *out_fmt) {
    struct v4l2_format fmt;
    memset(&fmt, 0, sizeof(fmt));
    fmt.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
    fmt.fmt.pix.width = (uint32_t)w;
    fmt.fmt.pix.height = (uint32_t)h;
    fmt.fmt.pix.pixelformat = pixfmt;
    fmt.fmt.pix.field = V4L2_FIELD_NONE;

    if (xioctl(fd, VIDIOC_S_FMT, &fmt) < 0) return -1;
    if (fmt.fmt.pix.pixelformat != pixfmt) return -1;
    if (require_exact_size &&
        ((int)fmt.fmt.pix.width != w || (int)fmt.fmt.pix.height != h)) {
        return -1;
    }
    *out_fmt = fmt;
    return 0;
}

static int open_single_device(V4l2Cam *cam, const char *path, int req_w, int req_h) {
    int fd = open(path, O_RDWR | O_NONBLOCK);
    if (fd < 0) return -1;

    struct v4l2_capability cap;
    memset(&cap, 0, sizeof(cap));
    if (xioctl(fd, VIDIOC_QUERYCAP, &cap) < 0) {
        close(fd);
        return -2;
    }
    uint32_t caps = (cap.capabilities & V4L2_CAP_DEVICE_CAPS) ? cap.device_caps : cap.capabilities;
    if (!(caps & V4L2_CAP_VIDEO_CAPTURE) || !(caps & V4L2_CAP_STREAMING)) {
        close(fd);
        return -3;
    }

    /* Format preference list:
     * 1) Native uncompressed NV12 at requested size (Apple ISP / USB3 cameras)
     * 2) MJPG for high-res USB2 webcams (e.g. MX Brio / C920: 1280x720@30-60fps
     *    whereas USB2 NV12/YUYV is bandwidth-capped to 640x480!)
     * 3) Native uncompressed YUYV / smaller MJPG / smaller NV12 fallbacks
     *
     * Pass 1 requires exact requested dimensions so a USB2 camera whose NV12 is
     * clamped to 640x480 falls through to 1280x720 MJPEG. Pass 2 relaxes the
     * size check for devices with non-standard native resolutions.
     */
    typedef struct { uint32_t fmt; int w; int h; } FmtTry;
    int has_tj = (load_turbojpeg(cam) == 0);
    FmtTry tries[8];
    int n_tries = 0;
    tries[n_tries++] = (FmtTry){ V4L2_PIX_FMT_NV12, req_w, req_h };
    if (has_tj && (req_w * req_h > 800 * 448)) {
        tries[n_tries++] = (FmtTry){ V4L2_PIX_FMT_MJPEG, req_w, req_h };
        if (req_w != 1280 || req_h != 720) {
            tries[n_tries++] = (FmtTry){ V4L2_PIX_FMT_MJPEG, 1280,  720   };
        }
    }
    tries[n_tries++] = (FmtTry){ V4L2_PIX_FMT_YUYV, req_w, req_h };
    tries[n_tries++] = (FmtTry){ V4L2_PIX_FMT_YUYV, 800,   448   };
    tries[n_tries++] = (FmtTry){ V4L2_PIX_FMT_YUYV, 640,   480   };
    if (has_tj) {
        tries[n_tries++] = (FmtTry){ V4L2_PIX_FMT_MJPEG, 640, 480 };
    }
    tries[n_tries++] = (FmtTry){ V4L2_PIX_FMT_NV12, 640, 480 };

    struct v4l2_format fmt;
    int negotiated = 0;
    for (int exact = 1; exact >= 0 && !negotiated; exact--) {
        for (int i = 0; i < n_tries; i++) {
            if (try_set_format(fd, tries[i].fmt, tries[i].w, tries[i].h, exact, &fmt) == 0) {
                negotiated = 1;
                break;
            }
        }
    }
    if (!negotiated) {
        unload_turbojpeg(cam);
        close(fd);
        return -4;
    }
    if (fmt.fmt.pix.pixelformat != V4L2_PIX_FMT_MJPEG) {
        unload_turbojpeg(cam);
    }

    /* Request 30 fps (best-effort, ignore if unsupported) */
    struct v4l2_streamparm sp;
    memset(&sp, 0, sizeof(sp));
    sp.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
    sp.parm.capture.timeperframe.numerator = 1;
    sp.parm.capture.timeperframe.denominator = 30;
    (void)xioctl(fd, VIDIOC_S_PARM, &sp);

    /* Keep USB webcams (e.g. Logitech C920) locked at 30fps instead of dropping to 15fps */
    struct v4l2_control ctrl;
    memset(&ctrl, 0, sizeof(ctrl));
    ctrl.id = V4L2_CID_EXPOSURE_AUTO_PRIORITY;
    ctrl.value = 0;
    (void)xioctl(fd, VIDIOC_S_CTRL, &ctrl);

    struct v4l2_requestbuffers req;
    memset(&req, 0, sizeof(req));
    req.count = V4L2_CAM_NUM_MMAP_BUFS;
    req.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
    req.memory = V4L2_MEMORY_MMAP;
    if (xioctl(fd, VIDIOC_REQBUFS, &req) < 0 || req.count < 2) {
        close(fd);
        return -5;
    }

    cam->fd = fd;
    snprintf(cam->dev_path, sizeof(cam->dev_path), "%s", path);
    cam->pixfmt = fmt.fmt.pix.pixelformat;
    cam->width = (int)fmt.fmt.pix.width;
    cam->height = (int)fmt.fmt.pix.height;
    cam->bytesperline = (int)fmt.fmt.pix.bytesperline;
    cam->sizeimage = (int)fmt.fmt.pix.sizeimage;
    cam->num_mmap_bufs = (int)(req.count > V4L2_CAM_NUM_MMAP_BUFS ? V4L2_CAM_NUM_MMAP_BUFS : req.count);

    for (int i = 0; i < cam->num_mmap_bufs; i++) {
        struct v4l2_buffer buf;
        memset(&buf, 0, sizeof(buf));
        buf.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
        buf.memory = V4L2_MEMORY_MMAP;
        buf.index = (uint32_t)i;
        if (xioctl(fd, VIDIOC_QUERYBUF, &buf) < 0) {
            v4l2_cam_close(cam);
            return -6;
        }
        void *mem = mmap(NULL, buf.length, PROT_READ | PROT_WRITE, MAP_SHARED, fd, buf.m.offset);
        if (mem == MAP_FAILED) {
            v4l2_cam_close(cam);
            return -7;
        }
        cam->mmap_bufs[i].start = mem;
        cam->mmap_bufs[i].length = buf.length;

        if (xioctl(fd, VIDIOC_QBUF, &buf) < 0) {
            v4l2_cam_close(cam);
            return -8;
        }
    }

    /* Allocate 3 aligned XRGB8888 slots */
    size_t fb_bytes = (size_t)cam->width * (size_t)cam->height * sizeof(uint32_t);
    for (int i = 0; i < 3; i++) {
        if (posix_memalign((void **)&cam->slots[i], 64, fb_bytes) != 0) {
            v4l2_cam_close(cam);
            return -9;
        }
        memset(cam->slots[i], 0, fb_bytes);
    }

    enum v4l2_buf_type type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
    if (xioctl(fd, VIDIOC_STREAMON, &type) < 0) {
        v4l2_cam_close(cam);
        return -10;
    }

    cam->write_idx = 0;
    cam->read_idx  = 2;
    atomic_init(&cam->shared_slot, 1u);
    atomic_init(&cam->frame_futex, 0u);
    atomic_init(&cam->frames_captured, 0u);
    atomic_init(&cam->running, 1);
    atomic_init(&cam->thread_error, 0);

    if (pthread_create(&cam->thread, NULL, v4l2_capture_thread, cam) != 0) {
        atomic_store(&cam->running, 0);
        v4l2_cam_close(cam);
        return -11;
    }
    cam->thread_started = 1;
    return 0;
}

static int strcasestr_match(const char *haystack, const char *needle) {
    if (!haystack || !needle || !needle[0]) return 0;
    size_t nlen = strlen(needle);
    for (const char *p = haystack; *p; p++) {
        size_t k = 0;
        while (k < nlen && p[k] &&
               tolower((unsigned char)p[k]) == tolower((unsigned char)needle[k])) {
            k++;
        }
        if (k == nlen) return 1;
    }
    return 0;
}

static int resolve_device_by_name(const char *query, char *out_path, size_t out_sz) {
    for (int idx = 0; idx < 32; idx++) {
        char dev[32];
        snprintf(dev, sizeof(dev), "/dev/video%d", idx);
        int fd = open(dev, O_RDWR | O_NONBLOCK);
        if (fd < 0) continue;

        struct v4l2_capability cap;
        memset(&cap, 0, sizeof(cap));
        int ok = (xioctl(fd, VIDIOC_QUERYCAP, &cap) == 0);
        close(fd);
        if (!ok) continue;

        uint32_t caps = (cap.capabilities & V4L2_CAP_DEVICE_CAPS) ? cap.device_caps : cap.capabilities;
        if (!(caps & V4L2_CAP_VIDEO_CAPTURE) || !(caps & V4L2_CAP_STREAMING)) continue;

        int matched = strcasestr_match((const char *)cap.card, query) ||
                      strcasestr_match((const char *)cap.driver, query);

        /* Also check USB product name in sysfs */
        if (!matched) {
            char spath[128], buf[128];
            snprintf(spath, sizeof(spath), "/sys/class/video4linux/video%d/device/../product", idx);
            FILE *fp = fopen(spath, "r");
            if (fp) {
                if (fgets(buf, sizeof(buf), fp) && strcasestr_match(buf, query)) {
                    matched = 1;
                }
                fclose(fp);
            }
        }
        if (matched) {
            snprintf(out_path, out_sz, "%s", dev);
            return 0;
        }
    }
    return -1;
}

int v4l2_cam_open(V4l2Cam *cam, const char *dev_path, int req_w, int req_h, int mirror) {
    if (!cam) return -1;
    memset(cam, 0, sizeof(*cam));
    cam->fd = -1;
    atomic_init(&cam->mirror, mirror ? 1 : 0);

    if (req_w <= 0) req_w = 1280;
    if (req_h <= 0) req_h = 720;

    if (dev_path && dev_path[0] != '\0') {
        if (dev_path[0] == '/') {
            return open_single_device(cam, dev_path, req_w, req_h);
        }
        char resolved[64];
        if (resolve_device_by_name(dev_path, resolved, sizeof(resolved)) == 0) {
            return open_single_device(cam, resolved, req_w, req_h);
        }
        fprintf(stderr, "v4l2_cam: no capture camera matching '%s'\n", dev_path);
        return -13;
    }

    const char *candidates[3] = { "/dev/video0", "/dev/video1", "/dev/video2" };
    for (int i = 0; i < 3; i++) {
        if (open_single_device(cam, candidates[i], req_w, req_h) == 0) {
            return 0;
        }
        memset(cam, 0, sizeof(*cam));
        cam->fd = -1;
        atomic_init(&cam->mirror, mirror ? 1 : 0);
    }
    return -12;
}

void v4l2_cam_close(V4l2Cam *cam) {
    if (!cam) return;

    if (cam->thread_started) {
        atomic_store_explicit(&cam->running, 0, memory_order_relaxed);
        pthread_join(cam->thread, NULL);
        cam->thread_started = 0;
    }

    if (cam->fd >= 0) {
        enum v4l2_buf_type type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
        (void)xioctl(cam->fd, VIDIOC_STREAMOFF, &type);
    }

    for (int i = 0; i < cam->num_mmap_bufs; i++) {
        if (cam->mmap_bufs[i].start && cam->mmap_bufs[i].start != MAP_FAILED) {
            munmap(cam->mmap_bufs[i].start, cam->mmap_bufs[i].length);
        }
        cam->mmap_bufs[i].start = NULL;
        cam->mmap_bufs[i].length = 0;
    }

    if (cam->fd >= 0) {
        close(cam->fd);
        cam->fd = -1;
    }

    for (int i = 0; i < 3; i++) {
        free(cam->slots[i]);
        cam->slots[i] = NULL;
    }
    unload_turbojpeg(cam);
}

const uint32_t *v4l2_cam_acquire_latest(V4l2Cam *cam, uint64_t *out_seq, double *out_ts) {
    if (!cam || !cam->slots[0]) return NULL;

    uint32_t cur = atomic_load_explicit(&cam->shared_slot, memory_order_acquire);
    if (cur & (1u << 31)) {
        uint32_t got = atomic_exchange_explicit(&cam->shared_slot, cam->read_idx, memory_order_acq_rel);
        cam->read_idx = got & 0x3u;
    }

    uint64_t seq = cam->slot_seq[cam->read_idx];
    if (seq == 0) return NULL;

    if (out_seq) *out_seq = seq;
    if (out_ts)  *out_ts  = cam->slot_ts[cam->read_idx];
    return cam->slots[cam->read_idx];
}

const uint32_t *v4l2_cam_wait_frame(V4l2Cam *cam, uint64_t last_seq, int timeout_ms,
                                    uint64_t *out_seq, double *out_ts) {
    if (!cam) return NULL;
    double deadline = monotonic_sec() + (double)timeout_ms * 1e-3;

    for (;;) {
        uint32_t cur_f = atomic_load_explicit(&cam->frame_futex, memory_order_acquire);
        uint64_t seq = 0;
        double ts = 0.0;
        const uint32_t *fb = v4l2_cam_acquire_latest(cam, &seq, &ts);
        if (fb && seq > last_seq) {
            if (out_seq) *out_seq = seq;
            if (out_ts)  *out_ts  = ts;
            return fb;
        }
        if (atomic_load_explicit(&cam->thread_error, memory_order_acquire) != 0) {
            return NULL;
        }
        double rem = deadline - monotonic_sec();
        if (rem <= 0.0) {
            return NULL; /* timed out waiting for a newer frame */
        }
        struct timespec tv;
        tv.tv_sec  = (time_t)rem;
        tv.tv_nsec = (long)((rem - (double)tv.tv_sec) * 1e9);
        if (tv.tv_nsec < 0) tv.tv_nsec = 0;
        syscall(SYS_futex, (uint32_t *)&cam->frame_futex, FUTEX_WAIT_PRIVATE, cur_f, &tv, NULL, 0);
    }
}

void v4l2_cam_set_mirror(V4l2Cam *cam, int mirror) {
    if (!cam) return;
    atomic_store_explicit(&cam->mirror, mirror ? 1 : 0, memory_order_relaxed);
}
