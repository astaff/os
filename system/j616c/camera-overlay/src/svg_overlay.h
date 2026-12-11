#ifndef REINDEER_SVG_OVERLAY_H
#define REINDEER_SVG_OVERLAY_H

#include <stdint.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

/* =========================================================================
 * SVG Sprite (premultiplied BGRA8888 / Cairo ARGB32 little-endian)
 * ========================================================================= */
typedef struct {
    uint32_t *pixels;           /* width * height premultiplied [B, G, R, A] */
    int       width;
    int       height;
    float     anchor_x;         /* default anchor X in sprite pixels */
    float     anchor_y;         /* default anchor Y in sprite pixels */
    /* Tight bounding box of non-zero alpha pixels (inclusive) for fast blit */
    int       bbox_min_x;
    int       bbox_min_y;
    int       bbox_max_x;
    int       bbox_max_y;
    size_t    nonzero_alpha_pixels;
} SvgSprite;

/*
 * Rasterize any .svg file at startup via dlopen(librsvg-2.so.2 + libcairo.so.2).
 * - target_w / target_h: output sprite size (pass <= 0 to default to 512 x 332).
 * - anchor_norm_x / anchor_norm_y: anchor in [0,1] normalized sprite coords
 *   (e.g. 0.5f, 230.0f/260.0f for reindeer_horns.svg; pass < 0 for defaults).
 * Returns 0 on success, negative error code on failure.
 */
int  svg_sprite_load(SvgSprite *out, const char *svg_path,
                     int target_w, int target_h,
                     float anchor_norm_x, float anchor_norm_y);

void svg_sprite_free(SvgSprite *sprite);

/*
 * Blazing-fast rotated + scaled premultiplied-alpha blitter onto an XRGB8888
 * framebuffer (uint32_t, little-endian [B, G, R, X]).
 * Places sprite's (anchor_x, anchor_y) at (dst_anchor_x, dst_anchor_y),
 * scaled by `scale` and rotated clockwise by `angle_rad` radians.
 */
void svg_blit_transformed(uint32_t *dst_fb, int fb_w, int fb_h,
                          const SvgSprite *sprite,
                          float dst_anchor_x, float dst_anchor_y,
                          float scale, float angle_rad);

/*
 * Convenience helper for placing antlers on a detected head crown.
 * width_ratio: desired antler span / head_w (if <= 0, defaults to 2.2f).
 */
void svg_blit_for_head(uint32_t *dst_fb, int fb_w, int fb_h,
                       const SvgSprite *sprite,
                       float crown_x, float crown_y,
                       float head_w, float roll_rad,
                       float width_ratio);

/*
 * Looney Tunes dizzy-star flourish: orbits NUM stars around a point just
 * above the head crown on an ellipse, with fake perspective (stars shrink
 * and draw first when "behind" the head, grow and draw last when in front).
 * Each star also spins about its own axis. The star sprite should be loaded
 * with a center anchor (0.5, 0.5).
 * - time_sec: monotonic clock, drives orbit phase + spin.
 * - spin_hz:  orbits per second (defaults to 1.6 if <= 0).
 */
void svg_blit_dizzy_stars(uint32_t *dst_fb, int fb_w, int fb_h,
                          const SvgSprite *star,
                          float cx, float cy, float head_w,
                          float time_sec, float spin_hz);

/*
 * Pelican-riding-a-bicycle swarm: NUM_PELICANS riders orbit a point just
 * above the head crown on an ellipse with fake perspective (same flourish as
 * svg_blit_dizzy_stars), each scaled to the dizzy-star world size
 * (head_w * 0.6) and kept upright. The wheel sprite (center anchor) is drawn
 * at the axle offsets and spins; pass wheel == NULL for bodies only.
 * - time_sec: monotonic clock, drives the orbit phase.
 */
void svg_blit_pelican_orbit(uint32_t *dst_fb, int fb_w, int fb_h,
                            const SvgSprite *body, const SvgSprite *wheel,
                            float cx, float cy, float head_w,
                            float time_sec);

/* =========================================================================
 * Multi-Head 1-Euro Filter Tracker & Smoother
 * ========================================================================= */
#define HEAD_TRACKER_MAX 16

typedef struct {
    float cx;         /* crown / head anchor X in pixels */
    float cy;         /* crown / head anchor Y in pixels */
    float head_w;     /* head width in pixels */
    float roll_rad;   /* head roll angle in radians (clockwise) */
    float score;      /* detection confidence [0..1] */
} HeadDetection;

typedef struct {
    float x_hat;
    float dx_hat;
    int   initialized;
} OneEuro1D;

typedef struct {
    int       id;
    int       active;
    int       missed_frames;
    float     cx;
    float     cy;
    float     head_w;
    float     roll_rad;
    float     score;
    double    last_ts;
    OneEuro1D f_cx;
    OneEuro1D f_cy;
    OneEuro1D f_w;
    OneEuro1D f_sin;
    OneEuro1D f_cos;
} TrackedHead;

typedef struct {
    TrackedHead tracks[HEAD_TRACKER_MAX];
    int         next_id;
    float       min_cutoff;         /* Hz, lower = smoother when still (e.g. 1.5) */
    float       beta;               /* speed coefficient, higher = less lag (e.g. 0.015) */
    float       d_cutoff;           /* derivative cutoff Hz (e.g. 1.0) */
    int         max_missed_frames;  /* brief occlusion hold frames (e.g. 4) */
} HeadTracker;

void head_tracker_init(HeadTracker *t, float min_cutoff, float beta,
                       float d_cutoff, int max_missed_frames);

/*
 * Match new detections to existing tracks, update 1-Euro filters, hold brief
 * occlusions, and copy active smoothed heads into `out_heads` (up to max_out).
 * Returns the number of active smoothed heads written to `out_heads`.
 */
int head_tracker_update(HeadTracker *t,
                        const HeadDetection *dets, int num_dets,
                        double timestamp_sec,
                        HeadDetection *out_heads, int max_out);

/* =========================================================================
 * Debug / Verification Helper
 * ========================================================================= */
/* Save XRGB8888 framebuffer ([B,G,R,X] LE) to binary PPM (P6) file. */
int save_xrgb_ppm(const char *path, const uint32_t *fb, int w, int h);

#ifdef __cplusplus
}
#endif

#endif /* REINDEER_SVG_OVERLAY_H */
