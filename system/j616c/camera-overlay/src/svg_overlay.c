#define _GNU_SOURCE
#include "svg_overlay.h"

#include <dlfcn.h>
#include <glob.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

/* =========================================================================
 * Dynamic loading of librsvg-2.so.2 + libcairo.so.2 (zero header deps)
 * ========================================================================= */
#define CAIRO_FORMAT_ARGB32 0

typedef struct {
    double x;
    double y;
    double width;
    double height;
} RsvgRectangle;

typedef void *(*fn_rsvg_handle_new_from_file)(const char *filename, void **error);
typedef int   (*fn_rsvg_handle_render_document)(void *handle, void *cr,
                                                const RsvgRectangle *viewport,
                                                void **error);
typedef void  (*fn_g_object_unref)(void *object);
typedef void  (*fn_g_error_free)(void *error);

typedef void          *(*fn_cairo_image_surface_create)(int format, int width, int height);
typedef void          *(*fn_cairo_create)(void *target);
typedef void           (*fn_cairo_surface_flush)(void *surface);
typedef unsigned char *(*fn_cairo_image_surface_get_data)(void *surface);
typedef int            (*fn_cairo_image_surface_get_stride)(void *surface);
typedef void           (*fn_cairo_destroy)(void *cr);
typedef void           (*fn_cairo_surface_destroy)(void *surface);

typedef struct {
    int loaded;
    void *lib_rsvg;
    void *lib_cairo;
    fn_rsvg_handle_new_from_file      rsvg_new_from_file;
    fn_rsvg_handle_render_document    rsvg_render_document;
    fn_g_object_unref                 g_object_unref;
    fn_g_error_free                   g_error_free;
    fn_cairo_image_surface_create     cairo_image_surface_create;
    fn_cairo_create                   cairo_create;
    fn_cairo_surface_flush            cairo_surface_flush;
    fn_cairo_image_surface_get_data   cairo_image_surface_get_data;
    fn_cairo_image_surface_get_stride cairo_image_surface_get_stride;
    fn_cairo_destroy                  cairo_destroy;
    fn_cairo_surface_destroy          cairo_surface_destroy;
} SvgDynLibs;

static SvgDynLibs g_libs = {0};

static void *dlopen_with_nix_fallback(const char *soname,
                                      const char *known_nix_path,
                                      const char *nix_glob_pattern) {
    void *h = dlopen(soname, RTLD_LAZY | RTLD_LOCAL);
    if (h) return h;

    if (known_nix_path) {
        h = dlopen(known_nix_path, RTLD_LAZY | RTLD_LOCAL);
        if (h) return h;
    }

    if (nix_glob_pattern) {
        glob_t gl;
        memset(&gl, 0, sizeof(gl));
        if (glob(nix_glob_pattern, 0, NULL, &gl) == 0) {
            for (size_t i = 0; i < gl.gl_pathc; i++) {
                h = dlopen(gl.gl_pathv[i], RTLD_LAZY | RTLD_LOCAL);
                if (h) {
                    globfree(&gl);
                    return h;
                }
            }
            globfree(&gl);
        }
    }
    return NULL;
}

static int ensure_svg_libs_loaded(void) {
    if (g_libs.loaded) return 0;

    g_libs.lib_cairo = dlopen_with_nix_fallback(
        "libcairo.so.2",
        "/nix/store/1kywjlirkyg1lb4qlb8a8sw2xnx4w6kw-cairo-1.18.4/lib/libcairo.so.2",
        "/nix/store/*-cairo-*/lib/libcairo.so.2");
    if (!g_libs.lib_cairo) {
        fprintf(stderr, "[svg_overlay] Failed to dlopen libcairo.so.2: %s\n", dlerror());
        return -1;
    }

    g_libs.lib_rsvg = dlopen_with_nix_fallback(
        "librsvg-2.so.2",
        "/nix/store/s6mbs01ql4yrri5dl3vy2vf7rhzlnal8-librsvg-2.62.3/lib/librsvg-2.so.2",
        "/nix/store/*-librsvg-*/lib/librsvg-2.so.2");
    if (!g_libs.lib_rsvg) {
        fprintf(stderr, "[svg_overlay] Failed to dlopen librsvg-2.so.2: %s\n", dlerror());
        return -2;
    }

    g_libs.rsvg_new_from_file   = (fn_rsvg_handle_new_from_file)dlsym(g_libs.lib_rsvg, "rsvg_handle_new_from_file");
    g_libs.rsvg_render_document = (fn_rsvg_handle_render_document)dlsym(g_libs.lib_rsvg, "rsvg_handle_render_document");
    g_libs.g_object_unref       = (fn_g_object_unref)dlsym(g_libs.lib_rsvg, "g_object_unref");
    g_libs.g_error_free         = (fn_g_error_free)dlsym(g_libs.lib_rsvg, "g_error_free");

    g_libs.cairo_image_surface_create     = (fn_cairo_image_surface_create)dlsym(g_libs.lib_cairo, "cairo_image_surface_create");
    g_libs.cairo_create                   = (fn_cairo_create)dlsym(g_libs.lib_cairo, "cairo_create");
    g_libs.cairo_surface_flush            = (fn_cairo_surface_flush)dlsym(g_libs.lib_cairo, "cairo_surface_flush");
    g_libs.cairo_image_surface_get_data   = (fn_cairo_image_surface_get_data)dlsym(g_libs.lib_cairo, "cairo_image_surface_get_data");
    g_libs.cairo_image_surface_get_stride = (fn_cairo_image_surface_get_stride)dlsym(g_libs.lib_cairo, "cairo_image_surface_get_stride");
    g_libs.cairo_destroy                  = (fn_cairo_destroy)dlsym(g_libs.lib_cairo, "cairo_destroy");
    g_libs.cairo_surface_destroy          = (fn_cairo_surface_destroy)dlsym(g_libs.lib_cairo, "cairo_surface_destroy");

    if (!g_libs.rsvg_new_from_file || !g_libs.rsvg_render_document ||
        !g_libs.cairo_image_surface_create || !g_libs.cairo_create ||
        !g_libs.cairo_image_surface_get_data || !g_libs.cairo_image_surface_get_stride ||
        !g_libs.cairo_destroy || !g_libs.cairo_surface_destroy) {
        fprintf(stderr, "[svg_overlay] Missing required librsvg/cairo symbols\n");
        return -3;
    }

    g_libs.loaded = 1;
    return 0;
}

int svg_sprite_load(SvgSprite *out, const char *svg_path,
                    int target_w, int target_h,
                    float anchor_norm_x, float anchor_norm_y) {
    if (!out || !svg_path) return -1;
    memset(out, 0, sizeof(*out));

    if (ensure_svg_libs_loaded() != 0) return -2;

    if (target_w <= 0) target_w = 512;
    if (target_h <= 0) target_h = 332;

    void *err = NULL;
    void *handle = g_libs.rsvg_new_from_file(svg_path, &err);
    if (!handle) {
        fprintf(stderr, "[svg_overlay] rsvg_handle_new_from_file failed for '%s'\n", svg_path);
        if (err && g_libs.g_error_free) g_libs.g_error_free(err);
        return -3;
    }

    void *surface = g_libs.cairo_image_surface_create(CAIRO_FORMAT_ARGB32, target_w, target_h);
    if (!surface) {
        if (g_libs.g_object_unref) g_libs.g_object_unref(handle);
        return -4;
    }

    void *cr = g_libs.cairo_create(surface);
    if (!cr) {
        g_libs.cairo_surface_destroy(surface);
        if (g_libs.g_object_unref) g_libs.g_object_unref(handle);
        return -5;
    }

    RsvgRectangle viewport = { 0.0, 0.0, (double)target_w, (double)target_h };
    int ok = g_libs.rsvg_render_document(handle, cr, &viewport, &err);
    if (!ok) {
        fprintf(stderr, "[svg_overlay] rsvg_handle_render_document failed for '%s'\n", svg_path);
        if (err && g_libs.g_error_free) g_libs.g_error_free(err);
        g_libs.cairo_destroy(cr);
        g_libs.cairo_surface_destroy(surface);
        if (g_libs.g_object_unref) g_libs.g_object_unref(handle);
        return -6;
    }

    if (g_libs.cairo_surface_flush) g_libs.cairo_surface_flush(surface);

    const unsigned char *src_data = g_libs.cairo_image_surface_get_data(surface);
    int src_stride = g_libs.cairo_image_surface_get_stride(surface);

    uint32_t *pixels = (uint32_t *)malloc((size_t)target_w * (size_t)target_h * sizeof(uint32_t));
    if (!pixels) {
        g_libs.cairo_destroy(cr);
        g_libs.cairo_surface_destroy(surface);
        if (g_libs.g_object_unref) g_libs.g_object_unref(handle);
        return -7;
    }

    int min_x = target_w, min_y = target_h, max_x = -1, max_y = -1;
    size_t nonzero = 0;

    for (int y = 0; y < target_h; y++) {
        const uint32_t *srow = (const uint32_t *)(src_data + (size_t)y * (size_t)src_stride);
        uint32_t *drow = pixels + (size_t)y * (size_t)target_w;
        memcpy(drow, srow, (size_t)target_w * sizeof(uint32_t));
        for (int x = 0; x < target_w; x++) {
            uint32_t a = drow[x] >> 24;
            if (a != 0) {
                nonzero++;
                if (x < min_x) min_x = x;
                if (x > max_x) max_x = x;
                if (y < min_y) min_y = y;
                if (y > max_y) max_y = y;
            }
        }
    }

    g_libs.cairo_destroy(cr);
    g_libs.cairo_surface_destroy(surface);
    if (g_libs.g_object_unref) g_libs.g_object_unref(handle);

    out->pixels = pixels;
    out->width = target_w;
    out->height = target_h;
    out->anchor_x = (anchor_norm_x >= 0.0f) ? (anchor_norm_x * (float)target_w) : (0.5f * (float)target_w);
    out->anchor_y = (anchor_norm_y >= 0.0f) ? (anchor_norm_y * (float)target_h) : ((230.0f / 260.0f) * (float)target_h);
    if (nonzero > 0) {
        out->bbox_min_x = min_x;
        out->bbox_min_y = min_y;
        out->bbox_max_x = max_x;
        out->bbox_max_y = max_y;
    } else {
        out->bbox_min_x = 0;
        out->bbox_min_y = 0;
        out->bbox_max_x = -1;
        out->bbox_max_y = -1;
    }
    out->nonzero_alpha_pixels = nonzero;
    return 0;
}

void svg_sprite_free(SvgSprite *sprite) {
    if (!sprite) return;
    free(sprite->pixels);
    memset(sprite, 0, sizeof(*sprite));
}

/* =========================================================================
 * Blazing-fast rotated + scaled premultiplied-alpha blitter (16.16 fixed)
 * ========================================================================= */
static inline void clip_interval_1d(float p0, float dp, float lo, float hi,
                                    float *t_min, float *t_max) {
    if (fabsf(dp) < 1e-8f) {
        if (p0 < lo || p0 > hi) {
            *t_min = 1.0f;
            *t_max = 0.0f;
        }
        return;
    }
    float inv_dp = 1.0f / dp;
    float t0 = (lo - p0) * inv_dp;
    float t1 = (hi - p0) * inv_dp;
    if (t0 > t1) {
        float tmp = t0;
        t0 = t1;
        t1 = tmp;
    }
    if (t0 > *t_min) *t_min = t0;
    if (t1 < *t_max) *t_max = t1;
}

void svg_blit_transformed(uint32_t *dst_fb, int fb_w, int fb_h,
                          const SvgSprite *sprite,
                          float dst_anchor_x, float dst_anchor_y,
                          float scale, float angle_rad) {
    if (!dst_fb || !sprite || !sprite->pixels || sprite->nonzero_alpha_pixels == 0) return;
    if (scale <= 1e-3f || fb_w <= 0 || fb_h <= 0) return;

    const float c = cosf(angle_rad);
    const float s = sinf(angle_rad);
    const float sc = scale * c;
    const float ss = scale * s;

    const float ax = sprite->anchor_x;
    const float ay = sprite->anchor_y;

    /* Transform the 4 corners of the sprite's tight non-empty bounding box */
    const float lx0 = (float)sprite->bbox_min_x - ax;
    const float ly0 = (float)sprite->bbox_min_y - ay;
    const float lx1 = (float)(sprite->bbox_max_x + 1) - ax;
    const float ly1 = (float)(sprite->bbox_max_y + 1) - ay;

    float cx[4], cy[4];
    cx[0] = dst_anchor_x + lx0 * sc - ly0 * ss;
    cy[0] = dst_anchor_y + lx0 * ss + ly0 * sc;
    cx[1] = dst_anchor_x + lx1 * sc - ly0 * ss;
    cy[1] = dst_anchor_y + lx1 * ss + ly0 * sc;
    cx[2] = dst_anchor_x + lx0 * sc - ly1 * ss;
    cy[2] = dst_anchor_y + lx0 * ss + ly1 * sc;
    cx[3] = dst_anchor_x + lx1 * sc - ly1 * ss;
    cy[3] = dst_anchor_y + lx1 * ss + ly1 * sc;

    float fmin_x = cx[0], fmax_x = cx[0];
    float fmin_y = cy[0], fmax_y = cy[0];
    for (int i = 1; i < 4; i++) {
        if (cx[i] < fmin_x) fmin_x = cx[i];
        if (cx[i] > fmax_x) fmax_x = cx[i];
        if (cy[i] < fmin_y) fmin_y = cy[i];
        if (cy[i] > fmax_y) fmax_y = cy[i];
    }

    int y0 = (int)floorf(fmin_y);
    int y1 = (int)ceilf(fmax_y);
    int x_bound0 = (int)floorf(fmin_x);
    int x_bound1 = (int)ceilf(fmax_x);

    if (y0 < 0) y0 = 0;
    if (y1 > fb_h) y1 = fb_h;
    if (x_bound0 < 0) x_bound0 = 0;
    if (x_bound1 > fb_w) x_bound1 = fb_w;
    if (y0 >= y1 || x_bound0 >= x_bound1) return;

    /* Inverse affine transform derivatives */
    const float inv_scale = 1.0f / scale;
    const float ux =  c * inv_scale;   /* du/dx */
    const float uy =  s * inv_scale;   /* du/dy */
    const float vx = -uy;              /* dv/dx */
    const float vy =  ux;              /* dv/dy */

    const int32_t du_fp = (int32_t)lrintf(ux * 65536.0f);
    const int32_t dv_fp = (int32_t)lrintf(vx * 65536.0f);

    const float u_lo = (float)sprite->bbox_min_x + 1e-3f;
    const float u_hi = (float)(sprite->bbox_max_x + 1) - 1e-3f;
    const float v_lo = (float)sprite->bbox_min_y + 1e-3f;
    const float v_hi = (float)(sprite->bbox_max_y + 1) - 1e-3f;

    const uint32_t *restrict src_px = sprite->pixels;
    const int sw = sprite->width;
    const int bmin_x = sprite->bbox_min_x;
    const int bmax_x = sprite->bbox_max_x;
    const int bmin_y = sprite->bbox_min_y;
    const int bmax_y = sprite->bbox_max_y;

    for (int y = y0; y < y1; y++) {
        const float dy = ((float)y + 0.5f) - dst_anchor_y;
        const float u_at_0 = ax + (0.5f - dst_anchor_x) * ux + dy * uy;
        const float v_at_0 = ay + (0.5f - dst_anchor_x) * vx + dy * vy;

        float fx0 = (float)x_bound0;
        float fx1 = (float)(x_bound1 - 1);
        clip_interval_1d(u_at_0, ux, u_lo, u_hi, &fx0, &fx1);
        clip_interval_1d(v_at_0, vx, v_lo, v_hi, &fx0, &fx1);

        int xs = (int)ceilf(fx0);
        int xe = (int)floorf(fx1);
        if (xs < x_bound0) xs = x_bound0;
        if (xe >= x_bound1) xe = x_bound1 - 1;
        if (xs > xe) continue;

        int32_t u_fp = (int32_t)((u_at_0 + (float)xs * ux) * 65536.0f);
        int32_t v_fp = (int32_t)((v_at_0 + (float)xs * vx) * 65536.0f);

        uint32_t *restrict dst_row = dst_fb + (size_t)y * (size_t)fb_w;

        for (int x = xs; x <= xe; x++) {
            int sx = u_fp >> 16;
            int sy = v_fp >> 16;
            u_fp += du_fp;
            v_fp += dv_fp;

            /* Safety guard against 1-ULP fixed-point drift on very long spans */
            if ((unsigned)(sx - bmin_x) > (unsigned)(bmax_x - bmin_x) ||
                (unsigned)(sy - bmin_y) > (unsigned)(bmax_y - bmin_y)) {
                continue;
            }

            uint32_t sp = src_px[sy * sw + sx];
            uint32_t a = sp >> 24;
            if (a == 0u) continue;
            if (a == 255u) {
                dst_row[x] = sp;
                continue;
            }

            /* Exact SWAR premultiplied-alpha blend: dst = src + round(dst * (255 - a) / 255) */
            uint32_t inv_a = 255u - a;
            uint32_t d = dst_row[x];
            uint32_t d_rb = (d & 0x00FF00FFu) * inv_a + 0x00800080u;
            d_rb = ((d_rb + ((d_rb >> 8) & 0x00FF00FFu)) >> 8) & 0x00FF00FFu;
            uint32_t d_g  = ((d >> 8) & 0x000000FFu) * inv_a + 128u;
            d_g = (d_g + (d_g >> 8)) & 0x0000FF00u;

            dst_row[x] = 0xFF000000u | (d_rb + (sp & 0x00FF00FFu)) | (d_g + (sp & 0x0000FF00u));
        }
    }
}

void svg_blit_for_head(uint32_t *dst_fb, int fb_w, int fb_h,
                       const SvgSprite *sprite,
                       float crown_x, float crown_y,
                       float head_w, float roll_rad,
                       float width_ratio) {
    if (!sprite || sprite->width <= 0 || head_w <= 1.0f) return;
    if (width_ratio <= 0.0f) width_ratio = 2.2f;
    float scale = (head_w * width_ratio) / (float)sprite->width;
    svg_blit_transformed(dst_fb, fb_w, fb_h, sprite, crown_x, crown_y, scale, roll_rad);
}

void svg_blit_dizzy_stars(uint32_t *dst_fb, int fb_w, int fb_h,
                          const SvgSprite *star,
                          float cx, float cy, float head_w,
                          float time_sec, float spin_hz) {
    if (!dst_fb || !star || star->width <= 0 || head_w <= 1.0f) return;
    if (spin_hz <= 0.0f) spin_hz = 1.6f;

    enum { NUM_STARS = 3 };
    const float rx = head_w * 0.85f;            /* horizontal orbit radius */
    const float ry = head_w * 0.28f;            /* vertical orbit radius (ellipse) */
    const float center_y = cy - head_w * 0.30f; /* orbit floats above the crown */
    const float base_scale = (head_w * 0.60f) / (float)star->width;

    const float w = 2.0f * (float)M_PI;
    float px[NUM_STARS], py[NUM_STARS], depth[NUM_STARS];
    for (int k = 0; k < NUM_STARS; k++) {
        float phase = w * (time_sec * spin_hz) + (float)k * (w / (float)NUM_STARS);
        px[k]    = cx + rx * cosf(phase);
        py[k]    = center_y + ry * sinf(phase);
        depth[k] = sinf(phase); /* -1 = behind head, +1 = in front */
    }

    /* Draw back-to-front (selection sort over 3 elements) */
    int   order[NUM_STARS];
    char  done[NUM_STARS] = {0};
    for (int i = 0; i < NUM_STARS; i++) {
        int best = -1;
        for (int k = 0; k < NUM_STARS; k++) {
            if (done[k]) continue;
            if (best < 0 || depth[k] < depth[best]) best = k;
        }
        done[best] = 1;
        order[i] = best;
    }

    for (int i = 0; i < NUM_STARS; i++) {
        int   k     = order[i];
        float d01   = (depth[k] + 1.0f) * 0.5f;               /* 0 back .. 1 front */
        float scale = base_scale * (0.70f + 0.55f * d01);     /* fake perspective */
        float spin  = w * (time_sec * spin_hz * 3.0f) + (float)k * 1.7f;
        svg_blit_transformed(dst_fb, fb_w, fb_h, star, px[k], py[k], scale, spin);
    }
}

void svg_blit_pelican_orbit(uint32_t *dst_fb, int fb_w, int fb_h,
                            const SvgSprite *body, const SvgSprite *wheel,
                            float cx, float cy, float head_w,
                            float time_sec) {
    if (!dst_fb || !body || body->width <= 0 || head_w <= 1.0f) return;

    enum { NUM_PELICANS = 3 };
    const float spin_hz = 0.8f;                         /* half the stars' cadence: lazy orbit */
    const float rx = head_w * 0.85f;                    /* horizontal orbit radius */
    const float ry = head_w * 0.28f;                    /* vertical orbit radius (ellipse) */
    const float center_y = cy - head_w * 0.30f;         /* orbit floats above the crown */
    /* Same world size as a dizzy star: sprite spans head_w * 0.6 */
    const float base_scale = (head_w * 0.60f) / (float)body->width;
    const float axle_off = 110.0f;                      /* axle offset in body SVG units */

    const float w = 2.0f * (float)M_PI;
    float px[NUM_PELICANS], py[NUM_PELICANS], depth[NUM_PELICANS];
    for (int k = 0; k < NUM_PELICANS; k++) {
        float phase = w * (time_sec * spin_hz) + (float)k * (w / (float)NUM_PELICANS);
        px[k]    = cx + rx * cosf(phase);
        py[k]    = center_y + ry * sinf(phase);
        depth[k] = sinf(phase); /* -1 = behind head, +1 = in front */
    }

    /* Draw back-to-front (selection sort over 3 elements) */
    int   order[NUM_PELICANS];
    char  done[NUM_PELICANS] = {0};
    for (int i = 0; i < NUM_PELICANS; i++) {
        int best = -1;
        for (int k = 0; k < NUM_PELICANS; k++) {
            if (done[k]) continue;
            if (best < 0 || depth[k] < depth[best]) best = k;
        }
        done[best] = 1;
        order[i] = best;
    }

    for (int i = 0; i < NUM_PELICANS; i++) {
        int   k     = order[i];
        float d01   = (depth[k] + 1.0f) * 0.5f;               /* 0 back .. 1 front */
        float scale = base_scale * (0.70f + 0.55f * d01);     /* fake perspective */
        if (wheel) {
            float woff = axle_off * scale;
            float roll = w * (time_sec * spin_hz * 3.0f) + (float)k * 1.7f;
            svg_blit_transformed(dst_fb, fb_w, fb_h, wheel, px[k] - woff, py[k], scale, roll);
            svg_blit_transformed(dst_fb, fb_w, fb_h, wheel, px[k] + woff, py[k], scale, roll);
        }
        svg_blit_transformed(dst_fb, fb_w, fb_h, body, px[k], py[k], scale, 0.0f);
    }
}

/* =========================================================================
 * Multi-Head 1-Euro Filter Tracker & Smoother
 * ========================================================================= */
static inline float one_euro_alpha(float cutoff_hz, float dt) {
    float tau = 1.0f / (2.0f * (float)M_PI * cutoff_hz);
    return 1.0f / (1.0f + tau / dt);
}

static float one_euro_step(OneEuro1D *f, float x, float dt,
                           float min_cutoff, float beta, float d_cutoff) {
    if (!f->initialized) {
        f->x_hat = x;
        f->dx_hat = 0.0f;
        f->initialized = 1;
        return x;
    }
    if (dt < 1e-4f) dt = 1e-4f;
    if (dt > 0.5f)  dt = 0.5f;

    float dx = (x - f->x_hat) / dt;
    float a_d = one_euro_alpha(d_cutoff, dt);
    f->dx_hat = a_d * dx + (1.0f - a_d) * f->dx_hat;

    float cutoff = min_cutoff + beta * fabsf(f->dx_hat);
    float a = one_euro_alpha(cutoff, dt);
    f->x_hat = a * x + (1.0f - a) * f->x_hat;
    return f->x_hat;
}

void head_tracker_init(HeadTracker *t, float min_cutoff, float beta,
                       float d_cutoff, int max_missed_frames) {
    if (!t) return;
    memset(t, 0, sizeof(*t));
    t->next_id = 1;
    t->min_cutoff = (min_cutoff > 0.0f) ? min_cutoff : 1.5f;
    t->beta       = (beta >= 0.0f)      ? beta       : 0.015f;
    t->d_cutoff   = (d_cutoff > 0.0f)   ? d_cutoff   : 1.0f;
    t->max_missed_frames = (max_missed_frames >= 0) ? max_missed_frames : 4;
}

int head_tracker_update(HeadTracker *t,
                        const HeadDetection *dets, int num_dets,
                        double timestamp_sec,
                        HeadDetection *out_heads, int max_out) {
    if (!t) return 0;
    if (num_dets < 0) num_dets = 0;
    if (num_dets > HEAD_TRACKER_MAX) num_dets = HEAD_TRACKER_MAX;

    int det_used[HEAD_TRACKER_MAX] = {0};
    int trk_matched[HEAD_TRACKER_MAX] = {0};

    /* Greedy nearest-neighbor matching normalized by head width */
    for (int iter = 0; iter < num_dets; iter++) {
        int best_ti = -1;
        int best_di = -1;
        float best_cost = 1.6f; /* max normalized distance threshold */

        for (int ti = 0; ti < HEAD_TRACKER_MAX; ti++) {
            TrackedHead *tr = &t->tracks[ti];
            if (!tr->active || trk_matched[ti]) continue;

            for (int di = 0; di < num_dets; di++) {
                if (det_used[di]) continue;
                float dx = dets[di].cx - tr->cx;
                float dy = dets[di].cy - tr->cy;
                float ref_w = 0.5f * (tr->head_w + dets[di].head_w);
                if (ref_w < 20.0f) ref_w = 20.0f;
                float dist_norm = sqrtf(dx * dx + dy * dy) / ref_w;
                if (dist_norm < best_cost) {
                    best_cost = dist_norm;
                    best_ti = ti;
                    best_di = di;
                }
            }
        }

        if (best_ti < 0) break;

        TrackedHead *tr = &t->tracks[best_ti];
        const HeadDetection *d = &dets[best_di];
        float dt = (float)(timestamp_sec - tr->last_ts);
        if (dt <= 0.0f) dt = 1.0f / 30.0f;

        tr->cx     = one_euro_step(&tr->f_cx,  d->cx,            dt, t->min_cutoff, t->beta, t->d_cutoff);
        tr->cy     = one_euro_step(&tr->f_cy,  d->cy,            dt, t->min_cutoff, t->beta, t->d_cutoff);
        tr->head_w = one_euro_step(&tr->f_w,   d->head_w,        dt, t->min_cutoff, t->beta, t->d_cutoff);
        float sr   = one_euro_step(&tr->f_sin, sinf(d->roll_rad), dt, t->min_cutoff * 0.8f, t->beta, t->d_cutoff);
        float cr   = one_euro_step(&tr->f_cos, cosf(d->roll_rad), dt, t->min_cutoff * 0.8f, t->beta, t->d_cutoff);
        tr->roll_rad = atan2f(sr, cr);
        tr->score = d->score;
        tr->missed_frames = 0;
        tr->last_ts = timestamp_sec;

        trk_matched[best_ti] = 1;
        det_used[best_di] = 1;
    }

    /* Age unmatched tracks (brief occlusion hold) */
    for (int ti = 0; ti < HEAD_TRACKER_MAX; ti++) {
        TrackedHead *tr = &t->tracks[ti];
        if (!tr->active || trk_matched[ti]) continue;
        tr->missed_frames++;
        if (tr->missed_frames > t->max_missed_frames) {
            tr->active = 0;
        }
    }

    /* Spawn new tracks for unmatched detections */
    for (int di = 0; di < num_dets; di++) {
        if (det_used[di]) continue;
        int slot = -1;
        for (int ti = 0; ti < HEAD_TRACKER_MAX; ti++) {
            if (!t->tracks[ti].active) {
                slot = ti;
                break;
            }
        }
        if (slot < 0) break;

        TrackedHead *tr = &t->tracks[slot];
        const HeadDetection *d = &dets[di];
        memset(tr, 0, sizeof(*tr));
        tr->id = t->next_id++;
        tr->active = 1;
        tr->missed_frames = 0;
        tr->last_ts = timestamp_sec;
        tr->cx     = one_euro_step(&tr->f_cx,  d->cx,             1.0f / 30.0f, t->min_cutoff, t->beta, t->d_cutoff);
        tr->cy     = one_euro_step(&tr->f_cy,  d->cy,             1.0f / 30.0f, t->min_cutoff, t->beta, t->d_cutoff);
        tr->head_w = one_euro_step(&tr->f_w,   d->head_w,         1.0f / 30.0f, t->min_cutoff, t->beta, t->d_cutoff);
        float sr   = one_euro_step(&tr->f_sin, sinf(d->roll_rad), 1.0f / 30.0f, t->min_cutoff, t->beta, t->d_cutoff);
        float cr   = one_euro_step(&tr->f_cos, cosf(d->roll_rad), 1.0f / 30.0f, t->min_cutoff, t->beta, t->d_cutoff);
        tr->roll_rad = atan2f(sr, cr);
        tr->score = d->score;
    }

    /* Emit active tracks */
    int count = 0;
    for (int ti = 0; ti < HEAD_TRACKER_MAX && count < max_out; ti++) {
        const TrackedHead *tr = &t->tracks[ti];
        if (!tr->active) continue;
        if (out_heads) {
            out_heads[count].cx = tr->cx;
            out_heads[count].cy = tr->cy;
            out_heads[count].head_w = tr->head_w;
            out_heads[count].roll_rad = tr->roll_rad;
            out_heads[count].score = tr->score;
        }
        count++;
    }
    return count;
}

/* =========================================================================
 * Verification Snapshot Helper: Binary PPM (P6)
 * ========================================================================= */
int save_xrgb_ppm(const char *path, const uint32_t *fb, int w, int h) {
    if (!path || !fb || w <= 0 || h <= 0) return -1;
    FILE *fp = fopen(path, "wb");
    if (!fp) return -2;

    fprintf(fp, "P6\n%d %d\n255\n", w, h);
    uint8_t *row = (uint8_t *)malloc((size_t)w * 3);
    if (!row) {
        fclose(fp);
        return -3;
    }

    for (int y = 0; y < h; y++) {
        const uint32_t *src = fb + (size_t)y * (size_t)w;
        uint8_t *dst = row;
        for (int x = 0; x < w; x++) {
            uint32_t p = src[x];
            dst[0] = (uint8_t)((p >> 16) & 0xFFu); /* R */
            dst[1] = (uint8_t)((p >>  8) & 0xFFu); /* G */
            dst[2] = (uint8_t)( p        & 0xFFu); /* B */
            dst += 3;
        }
        if (fwrite(row, 1, (size_t)w * 3, fp) != (size_t)w * 3) {
            free(row);
            fclose(fp);
            return -4;
        }
    }

    free(row);
    fclose(fp);
    return 0;
}
