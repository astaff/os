/* SPDX-License-Identifier: MIT */
/*
 * nv12_overlay.c — Zero-regression lazy NEON YOLO26n-pose + direct NV12
 *                  SVG alpha-blending for pw-isp-dewarp ("MacBook Pro Camera").
 *
 * Key invariant:
 *   Runs YOLO26n-pose in pure ARMv8.2-FP16 NEON on M4 Max P-cores (~11 ms /
 *   70 FPS) and NEVER opens /dev/accel/accel0, leaving H16 ANE exclusively to
 *   apple-isp (preventing ANE peer quarantine/ISP freeze on mode toggles).
 */
#define _GNU_SOURCE
#include "nv12_overlay.h"
#include "ane_pose_engine.h"
#include "svg_overlay.h"

#include <ctype.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

struct Nv12Overlay {
	char asset_dir[256];
	char mode_path[256];
	char status_path[256];
	char camera_label[64];

	struct timespec mode_mtime;
	Nv12OverlayKind mode;

	SvgSprite spr_reindeer;
	SvgSprite spr_santa;
	SvgSprite spr_stars;
	SvgSprite spr_pelican_body;
	SvgSprite spr_pelican_wheel;
	bool has_reindeer;
	bool has_santa;
	bool has_stars;
	bool has_pelican_body;
	bool has_pelican_wheel;

	AnePoseEngine *pose;
	uint16_t *in_buf;
	uint32_t img_size;
	double last_fail_sec;
	double boot_sec;
	double last_inf_ms;

	HeadTracker tracker;
};

static double mono_sec(void)
{
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (double)ts.tv_sec + (double)ts.tv_nsec * 1e-9;
}

const char *nv12_overlay_mode_name(Nv12OverlayKind k)
{
	switch (k) {
	case NV12_OVERLAY_REINDEER: return "reindeer";
	case NV12_OVERLAY_SANTA:    return "santa";
	case NV12_OVERLAY_STARS:    return "stars";
	case NV12_OVERLAY_PELICAN:  return "pelican";
	default:                    return "none";
	}
}

static bool parse_mode_str(const char *s, Nv12OverlayKind *out)
{
	if (!s || !out)
		return false;
	char buf[32];
	size_t n = 0;
	while (s[n] && n + 1 < sizeof(buf)) {
		if (isspace((unsigned char)s[n]))
			break;
		buf[n] = (char)tolower((unsigned char)s[n]);
		n++;
	}
	buf[n] = '\0';
	if (strcmp(buf, "none") == 0 || strcmp(buf, "off") == 0 || strcmp(buf, "0") == 0) {
		*out = NV12_OVERLAY_NONE;
		return true;
	}
	if (strcmp(buf, "reindeer") == 0 || strcmp(buf, "antlers") == 0 || strcmp(buf, "1") == 0) {
		*out = NV12_OVERLAY_REINDEER;
		return true;
	}
	if (strcmp(buf, "santa") == 0 || strcmp(buf, "hat") == 0 || strcmp(buf, "2") == 0) {
		*out = NV12_OVERLAY_SANTA;
		return true;
	}
	if (strcmp(buf, "stars") == 0 || strcmp(buf, "dizzy") == 0 ||
	    strcmp(buf, "looney") == 0 || strcmp(buf, "3") == 0) {
		*out = NV12_OVERLAY_STARS;
		return true;
	}
	if (strcmp(buf, "pelican") == 0 || strcmp(buf, "bike") == 0 ||
	    strcmp(buf, "bicycle") == 0 || strcmp(buf, "4") == 0) {
		*out = NV12_OVERLAY_PELICAN;
		return true;
	}
	return false;
}

static bool mode_has_sprite(const Nv12Overlay *ov, Nv12OverlayKind k)
{
	switch (k) {
	case NV12_OVERLAY_REINDEER: return ov->has_reindeer;
	case NV12_OVERLAY_SANTA:    return ov->has_santa;
	case NV12_OVERLAY_STARS:    return ov->has_stars;
	case NV12_OVERLAY_PELICAN:  return ov->has_pelican_body;
	default:                    return false;
	}
}

/* ── Direct Rec.709 limited-range NV12 -> 320x320 FP16 NCHW letterbox ──── */

typedef struct {
	float scale;
	int pad_x;
	int pad_y;
	int new_w;
	int new_h;
} Nv12Letterbox;

static inline float clamp01(float v)
{
	if (v < 0.0f) return 0.0f;
	if (v > 1.0f) return 1.0f;
	return v;
}

static void nv12_to_letterbox_f16_nchw(const uint8_t *y_plane, const uint8_t *uv_plane,
				       int src_w, int src_h, int stride,
				       __fp16 *dst_nchw, int dst_size,
				       Nv12Letterbox *out_lb)
{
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

	out_lb->scale = scale;
	out_lb->pad_x = pad_x;
	out_lb->pad_y = pad_y;
	out_lb->new_w = new_w;
	out_lb->new_h = new_h;

	const size_t plane_el = (size_t)dst_size * (size_t)dst_size;
	__fp16 *plane_r = dst_nchw;
	__fp16 *plane_g = dst_nchw + plane_el;
	__fp16 *plane_b = dst_nchw + 2u * plane_el;
	const __fp16 pad_val = (__fp16)(114.0f / 255.0f);

	for (size_t i = 0; i < (size_t)pad_y * (size_t)dst_size; i++) {
		plane_r[i] = pad_val;
		plane_g[i] = pad_val;
		plane_b[i] = pad_val;
	}
	int bot_y = pad_y + new_h;
	for (size_t i = (size_t)bot_y * (size_t)dst_size; i < plane_el; i++) {
		plane_r[i] = pad_val;
		plane_g[i] = pad_val;
		plane_b[i] = pad_val;
	}

	int x_map[1024];
	const float x_ratio = (float)src_w / (float)new_w;
	const float y_ratio = (float)src_h / (float)new_h;
	for (int dx = 0; dx < new_w; dx++) {
		int sx = (int)(((float)dx + 0.5f) * x_ratio);
		if (sx >= src_w) sx = src_w - 1;
		x_map[dx] = sx;
	}

	/* Rec.709 limited-range YUV -> normalized RGB [0, 1] */
	const float c_y  = 1.16438356f / 255.0f;
	const float c_rv = 1.79274107f / 255.0f;
	const float c_gu = -0.21324861f / 255.0f;
	const float c_gv = -0.53290933f / 255.0f;
	const float c_bu = 2.11240179f / 255.0f;

	for (int dy = 0; dy < new_h; dy++) {
		int sy = (int)(((float)dy + 0.5f) * y_ratio);
		if (sy >= src_h) sy = src_h - 1;
		const uint8_t *y_row  = y_plane  + (size_t)sy * (size_t)stride;
		const uint8_t *uv_row = uv_plane + (size_t)(sy >> 1) * (size_t)stride;

		size_t row_off = (size_t)(pad_y + dy) * (size_t)dst_size;
		__fp16 *dr = plane_r + row_off;
		__fp16 *dg = plane_g + row_off;
		__fp16 *db = plane_b + row_off;

		for (int x = 0; x < pad_x; x++) {
			dr[x] = pad_val;
			dg[x] = pad_val;
			db[x] = pad_val;
		}
		for (int dx = 0; dx < new_w; dx++) {
			int sx = x_map[dx];
			int ux = sx & ~1;
			float yv = ((float)y_row[sx] - 16.0f) * c_y;
			float u  = (float)uv_row[ux]     - 128.0f;
			float v  = (float)uv_row[ux + 1] - 128.0f;
			dr[pad_x + dx] = (__fp16)clamp01(yv + c_rv * v);
			dg[pad_x + dx] = (__fp16)clamp01(yv + c_gu * u + c_gv * v);
			db[pad_x + dx] = (__fp16)clamp01(yv + c_bu * u);
		}
		for (int x = pad_x + new_w; x < dst_size; x++) {
			dr[x] = pad_val;
			dg[x] = pad_val;
			db[x] = pad_val;
		}
	}
}

/* ── Direct premultiplied-BGRA -> Rec.709 limited-range NV12 blitter ───── */

static inline void clip_1d(float p0, float dp, float lo, float hi,
			   float *t_min, float *t_max)
{
	if (fabsf(dp) < 1e-8f) {
		if (p0 < lo || p0 > hi) {
			*t_min = 1.0f;
			*t_max = 0.0f;
		}
		return;
	}
	float inv = 1.0f / dp;
	float t0 = (lo - p0) * inv;
	float t1 = (hi - p0) * inv;
	if (t0 > t1) {
		float tmp = t0;
		t0 = t1;
		t1 = tmp;
	}
	if (t0 > *t_min) *t_min = t0;
	if (t1 < *t_max) *t_max = t1;
}

static inline uint8_t clamp_u8(int v, int lo, int hi)
{
	if (v < lo) return (uint8_t)lo;
	if (v > hi) return (uint8_t)hi;
	return (uint8_t)v;
}

static void blit_sprite_nv12(uint8_t *y_plane, uint8_t *uv_plane,
			     int fb_w, int fb_h, int stride,
			     const SvgSprite *sprite,
			     float dst_anchor_x, float dst_anchor_y,
			     float scale, float angle_rad)
{
	if (!y_plane || !uv_plane || !sprite || !sprite->pixels ||
	    sprite->nonzero_alpha_pixels == 0 || scale <= 1e-3f)
		return;

	const float c = cosf(angle_rad);
	const float s = sinf(angle_rad);
	const float sc = scale * c;
	const float ss = scale * s;
	const float ax = sprite->anchor_x;
	const float ay = sprite->anchor_y;

	const float lx0 = (float)sprite->bbox_min_x - ax;
	const float ly0 = (float)sprite->bbox_min_y - ay;
	const float lx1 = (float)(sprite->bbox_max_x + 1) - ax;
	const float ly1 = (float)(sprite->bbox_max_y + 1) - ay;

	float cx[4] = {
		dst_anchor_x + lx0 * sc - ly0 * ss,
		dst_anchor_x + lx1 * sc - ly0 * ss,
		dst_anchor_x + lx0 * sc - ly1 * ss,
		dst_anchor_x + lx1 * sc - ly1 * ss,
	};
	float cy[4] = {
		dst_anchor_y + lx0 * ss + ly0 * sc,
		dst_anchor_y + lx1 * ss + ly0 * sc,
		dst_anchor_y + lx0 * ss + ly1 * sc,
		dst_anchor_y + lx1 * ss + ly1 * sc,
	};

	float fmin_x = cx[0], fmax_x = cx[0], fmin_y = cy[0], fmax_y = cy[0];
	for (int i = 1; i < 4; i++) {
		if (cx[i] < fmin_x) fmin_x = cx[i];
		if (cx[i] > fmax_x) fmax_x = cx[i];
		if (cy[i] < fmin_y) fmin_y = cy[i];
		if (cy[i] > fmax_y) fmax_y = cy[i];
	}

	int y0 = (int)floorf(fmin_y);
	int y1 = (int)ceilf(fmax_y);
	int xb0 = (int)floorf(fmin_x);
	int xb1 = (int)ceilf(fmax_x);
	if (y0 < 0) y0 = 0;
	if (y1 > fb_h) y1 = fb_h;
	if (xb0 < 0) xb0 = 0;
	if (xb1 > fb_w) xb1 = fb_w;
	if (y0 >= y1 || xb0 >= xb1)
		return;

	const float inv_scale = 1.0f / scale;
	const float ux =  c * inv_scale;
	const float uy =  s * inv_scale;
	const float vx = -uy;
	const float vy =  ux;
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

		float fx0 = (float)xb0;
		float fx1 = (float)(xb1 - 1);
		clip_1d(u_at_0, ux, u_lo, u_hi, &fx0, &fx1);
		clip_1d(v_at_0, vx, v_lo, v_hi, &fx0, &fx1);

		int xs = (int)ceilf(fx0);
		int xe = (int)floorf(fx1);
		if (xs < xb0) xs = xb0;
		if (xe >= xb1) xe = xb1 - 1;
		if (xs > xe)
			continue;

		int32_t u_fp = (int32_t)((u_at_0 + (float)xs * ux) * 65536.0f);
		int32_t v_fp = (int32_t)((v_at_0 + (float)xs * vx) * 65536.0f);

		uint8_t *restrict y_row = y_plane + (size_t)y * (size_t)stride;
		const bool even_y = ((y & 1) == 0);
		uint8_t *restrict uv_row = even_y ? (uv_plane + (size_t)(y >> 1) * (size_t)stride) : NULL;

		for (int x = xs; x <= xe; x++) {
			int sx = u_fp >> 16;
			int sy = v_fp >> 16;
			u_fp += du_fp;
			v_fp += dv_fp;

			if ((unsigned)(sx - bmin_x) > (unsigned)(bmax_x - bmin_x) ||
			    (unsigned)(sy - bmin_y) > (unsigned)(bmax_y - bmin_y))
				continue;

			uint32_t sp = src_px[sy * sw + sx];
			int a = (int)(sp >> 24);
			if (a == 0)
				continue;

			/* Premultiplied [B, G, R, A] -> exact Rec.709 limited-range YUV blend */
			int bp = (int)( sp        & 0xFFu);
			int gp = (int)((sp >>  8) & 0xFFu);
			int rp = (int)((sp >> 16) & 0xFFu);
			int inv_a = 255 - a;

			int y_src_a = (16 * a + 127) / 255 + ((47 * rp + 157 * gp + 16 * bp + 128) >> 8);
			int y_out = y_src_a + ((int)y_row[x] * inv_a + 127) / 255;
			y_row[x] = clamp_u8(y_out, 16, 235);

			if (even_y && ((x & 1) == 0)) {
				int u_src_a = (128 * a + 127) / 255 + ((-26 * rp - 86 * gp + 112 * bp + 128) >> 8);
				int v_src_a = (128 * a + 127) / 255 + ((112 * rp - 102 * gp - 10 * bp + 128) >> 8);
				int u_out = u_src_a + ((int)uv_row[x]     * inv_a + 127) / 255;
				int v_out = v_src_a + ((int)uv_row[x + 1] * inv_a + 127) / 255;
				uv_row[x]     = clamp_u8(u_out, 16, 240);
				uv_row[x + 1] = clamp_u8(v_out, 16, 240);
			}
		}
	}
}

static void blit_for_head_nv12(uint8_t *y_plane, uint8_t *uv_plane,
			       int w, int h, int stride,
			       const SvgSprite *sp,
			       float cx, float cy, float head_w,
			       float roll_rad, float width_ratio)
{
	if (!sp || sp->width <= 0 || head_w <= 1.0f)
		return;
	float scale = (head_w * width_ratio) / (float)sp->width;
	blit_sprite_nv12(y_plane, uv_plane, w, h, stride, sp, cx, cy, scale, roll_rad);
}

static void blit_dizzy_stars_nv12(uint8_t *y_plane, uint8_t *uv_plane,
				  int w, int h, int stride,
				  const SvgSprite *star,
				  float cx, float cy, float head_w,
				  float time_sec, float spin_hz)
{
	if (!star || star->width <= 0 || head_w <= 1.0f)
		return;
	enum { NUM_STARS = 3 };
	const float rx = head_w * 0.85f;
	const float ry = head_w * 0.28f;
	const float center_y = cy - head_w * 0.30f;
	const float base_scale = (head_w * 0.60f) / (float)star->width;
	const float twopi = 2.0f * (float)M_PI;

	float px[NUM_STARS], py[NUM_STARS], depth[NUM_STARS];
	for (int k = 0; k < NUM_STARS; k++) {
		float phase = twopi * (time_sec * spin_hz) + (float)k * (twopi / (float)NUM_STARS);
		px[k] = cx + rx * cosf(phase);
		py[k] = center_y + ry * sinf(phase);
		depth[k] = sinf(phase);
	}

	int order[NUM_STARS];
	bool done[NUM_STARS] = { false };
	for (int i = 0; i < NUM_STARS; i++) {
		int best = -1;
		for (int k = 0; k < NUM_STARS; k++) {
			if (!done[k] && (best < 0 || depth[k] < depth[best]))
				best = k;
		}
		done[best] = true;
		order[i] = best;
	}

	for (int i = 0; i < NUM_STARS; i++) {
		int k = order[i];
		float d01 = (depth[k] + 1.0f) * 0.5f;
		float scale = base_scale * (0.70f + 0.55f * d01);
		float spin = twopi * (time_sec * spin_hz * 3.0f) + (float)k * 1.7f;
		blit_sprite_nv12(y_plane, uv_plane, w, h, stride, star,
				 px[k], py[k], scale, spin);
	}
}

static void blit_pelican_orbit_nv12(uint8_t *y_plane, uint8_t *uv_plane,
				    int w, int h, int stride,
				    const SvgSprite *body, const SvgSprite *wheel,
				    float cx, float cy, float head_w,
				    float time_sec)
{
	if (!body || body->width <= 0 || head_w <= 1.0f)
		return;

	enum { NUM_PELICANS = 3 };
	const float spin_hz = 0.8f;				/* half the stars' cadence: lazy orbit */
	const float rx = head_w * 0.85f;
	const float ry = head_w * 0.28f;
	const float center_y = cy - head_w * 0.30f;		/* orbit floats above the crown */
	/* Same world size as a dizzy star: sprite spans head_w * 0.6 */
	const float base_scale = (head_w * 0.60f) / (float)body->width;
	const float axle_off = 110.0f;				/* axle offset in body SVG units */
	const float twopi = 2.0f * (float)M_PI;

	float px[NUM_PELICANS], py[NUM_PELICANS], depth[NUM_PELICANS];
	for (int k = 0; k < NUM_PELICANS; k++) {
		float phase = twopi * (time_sec * spin_hz) + (float)k * (twopi / (float)NUM_PELICANS);
		px[k] = cx + rx * cosf(phase);
		py[k] = center_y + ry * sinf(phase);
		depth[k] = sinf(phase);
	}

	/* Draw back-to-front (selection sort over 3 elements) */
	int order[NUM_PELICANS];
	bool done[NUM_PELICANS] = { false };
	for (int i = 0; i < NUM_PELICANS; i++) {
		int best = -1;
		for (int k = 0; k < NUM_PELICANS; k++) {
			if (!done[k] && (best < 0 || depth[k] < depth[best]))
				best = k;
		}
		done[best] = true;
		order[i] = best;
	}

	for (int i = 0; i < NUM_PELICANS; i++) {
		int k = order[i];
		float d01 = (depth[k] + 1.0f) * 0.5f;
		float scale = base_scale * (0.70f + 0.55f * d01);	/* fake perspective */
		if (wheel) {
			float woff = axle_off * scale;
			float roll = twopi * (time_sec * spin_hz * 3.0f) + (float)k * 1.7f;
			blit_sprite_nv12(y_plane, uv_plane, w, h, stride, wheel,
					    px[k] - woff, py[k], scale, roll);
			blit_sprite_nv12(y_plane, uv_plane, w, h, stride, wheel,
					    px[k] + woff, py[k], scale, roll);
		}
		blit_sprite_nv12(y_plane, uv_plane, w, h, stride, body,
				    px[k], py[k], scale, 0.0f);
	}
}

/* ── Public API ────────────────────────────────────────────────────────── */

Nv12Overlay *nv12_overlay_create(const char *asset_dir,
				 const char *mode_path,
				 const char *status_path,
				 const char *camera_label)
{
	Nv12Overlay *ov = calloc(1, sizeof(*ov));
	if (!ov)
		return NULL;

	const char *env_dir = getenv("CAM_OVERLAY_DIR");
#ifdef CAM_OVERLAY_DEFAULT_DIR
	const char *default_dir = CAM_OVERLAY_DEFAULT_DIR;
#else
	const char *default_dir = "/run/current-system/sw/share/cam-overlay";
#endif
	const char *dir = (asset_dir && asset_dir[0]) ? asset_dir :
			  (env_dir && env_dir[0]) ? env_dir :
			  default_dir;
	snprintf(ov->asset_dir, sizeof(ov->asset_dir), "%s", dir);

	const char *rt = getenv("XDG_RUNTIME_DIR");
	if (mode_path && mode_path[0]) {
		snprintf(ov->mode_path, sizeof(ov->mode_path), "%s", mode_path);
	} else if (rt && rt[0]) {
		snprintf(ov->mode_path, sizeof(ov->mode_path), "%s/cam-overlay.mode", rt);
	} else {
		snprintf(ov->mode_path, sizeof(ov->mode_path), "/tmp/cam-overlay.mode");
	}

	if (status_path && status_path[0]) {
		snprintf(ov->status_path, sizeof(ov->status_path), "%s", status_path);
	} else if (rt && rt[0]) {
		snprintf(ov->status_path, sizeof(ov->status_path), "%s/cam-overlay-isp.status", rt);
	} else {
		snprintf(ov->status_path, sizeof(ov->status_path), "/tmp/cam-overlay-isp.status");
	}

	snprintf(ov->camera_label, sizeof(ov->camera_label), "%s",
		 (camera_label && camera_label[0]) ? camera_label : "MacBook Pro Camera");

	ov->mode = NV12_OVERLAY_NONE;
	ov->boot_sec = mono_sec();
	head_tracker_init(&ov->tracker, 0.7f, 0.012f, 1.0f, 5);

	char path[384];
	snprintf(path, sizeof(path), "%s/reindeer_horns.svg", ov->asset_dir);
	ov->has_reindeer = (svg_sprite_load(&ov->spr_reindeer, path, 512, 332, 0.5f, 218.0f / 260.0f) == 0);

	snprintf(path, sizeof(path), "%s/santa_hat.svg", ov->asset_dir);
	ov->has_santa = (svg_sprite_load(&ov->spr_santa, path, 512, 332, 0.5f, 202.0f / 260.0f) == 0);

	snprintf(path, sizeof(path), "%s/dizzy_star.svg", ov->asset_dir);
	ov->has_stars = (svg_sprite_load(&ov->spr_stars, path, 200, 200, 0.5f, 0.5f) == 0);

	snprintf(path, sizeof(path), "%s/pelican_bicycle.svg", ov->asset_dir);
	ov->has_pelican_body = (svg_sprite_load(&ov->spr_pelican_body, path, 400, 300, 0.5f, 240.0f / 300.0f) == 0);

	snprintf(path, sizeof(path), "%s/pelican_wheel.svg", ov->asset_dir);
	ov->has_pelican_wheel = (svg_sprite_load(&ov->spr_pelican_wheel, path, 130, 130, 0.5f, 0.5f) == 0);

	nv12_overlay_poll_mode(ov);
	nv12_overlay_write_status(ov, false, 0.0);
	return ov;
}

void nv12_overlay_unload(Nv12Overlay *ov)
{
	if (!ov)
		return;
	if (ov->pose) {
		fprintf(stderr, "pw-isp-dewarp: unloading NEON pose overlay engine\n");
		ane_pose_destroy(ov->pose);
		ov->pose = NULL;
		ov->in_buf = NULL;
		ov->img_size = 0;
	}
	ov->last_inf_ms = 0.0;
	head_tracker_init(&ov->tracker, 0.7f, 0.012f, 1.0f, 5);
}

void nv12_overlay_destroy(Nv12Overlay *ov)
{
	if (!ov)
		return;
	nv12_overlay_unload(ov);
	nv12_overlay_write_status(ov, false, 0.0);
	if (ov->has_reindeer) svg_sprite_free(&ov->spr_reindeer);
	if (ov->has_santa)    svg_sprite_free(&ov->spr_santa);
	if (ov->has_stars)    svg_sprite_free(&ov->spr_stars);
	if (ov->has_pelican_body)  svg_sprite_free(&ov->spr_pelican_body);
	if (ov->has_pelican_wheel) svg_sprite_free(&ov->spr_pelican_wheel);
	free(ov);
}

Nv12OverlayKind nv12_overlay_mode(const Nv12Overlay *ov)
{
	return ov ? ov->mode : NV12_OVERLAY_NONE;
}

bool nv12_overlay_poll_mode(Nv12Overlay *ov)
{
	if (!ov || !ov->mode_path[0])
		return false;
	struct stat st;
	if (stat(ov->mode_path, &st) != 0)
		return false;
	if (st.st_mtim.tv_sec == ov->mode_mtime.tv_sec &&
	    st.st_mtim.tv_nsec == ov->mode_mtime.tv_nsec)
		return false;

	ov->mode_mtime = st.st_mtim;
	FILE *f = fopen(ov->mode_path, "r");
	if (!f)
		return false;
	char buf[64];
	bool changed = false;
	if (fgets(buf, sizeof(buf), f)) {
		Nv12OverlayKind next = ov->mode;
		if (parse_mode_str(buf, &next) && next != ov->mode) {
			ov->mode = next;
			changed = true;
			fprintf(stderr, "pw-isp-dewarp: overlay mode -> %s\n",
				nv12_overlay_mode_name(ov->mode));
			if (ov->mode == NV12_OVERLAY_NONE)
				nv12_overlay_unload(ov);
		}
	}
	fclose(f);
	return changed;
}

void nv12_overlay_write_status(Nv12Overlay *ov, bool streaming, double fps)
{
	if (!ov || !ov->status_path[0])
		return;
	char tmp[320];
	snprintf(tmp, sizeof(tmp), "%s.tmp", ov->status_path);
	FILE *f = fopen(tmp, "w");
	if (!f)
		return;
	fprintf(f, "{\"mode\":\"%s\",\"streaming\":%s,\"camera\":\"%s\",\"fps\":%.1f,\"infer_ms\":%.2f}\n",
		nv12_overlay_mode_name(ov->mode),
		streaming ? "true" : "false",
		streaming ? ov->camera_label : "",
		fps,
		ov->last_inf_ms);
	fclose(f);
	rename(tmp, ov->status_path);
}

static bool ensure_pose_loaded(Nv12Overlay *ov)
{
	if (ov->pose)
		return true;
	double now = mono_sec();
	if (ov->last_fail_sec > 0.0 && (now - ov->last_fail_sec) < 5.0)
		return false;

	char bundle[384];
	char weights[384];
	snprintf(bundle, sizeof(bundle), "%s/yolo26n_pose_320.aneb", ov->asset_dir);
	snprintf(weights, sizeof(weights), "%s/yolo26n_pose_weights.fp16", ov->asset_dir);
	if (access(bundle, R_OK) != 0) {
		ov->last_fail_sec = now;
		return false;
	}

	AnePoseConfig cfg;
	ane_pose_default_config(&cfg);
	cfg.mode = ANE_MODE_NEON;
	cfg.num_threads = 4;
	cfg.weights_path = (access(weights, R_OK) == 0) ? weights : NULL;

	AnePoseEngine *eng = ane_pose_init_ex(bundle, &cfg);
	if (!eng) {
		fprintf(stderr, "pw-isp-dewarp: lazy NEON pose overlay init failed (will retry)\n");
		ov->last_fail_sec = now;
		return false;
	}

	uint32_t h = 0, w = 0, row = 0;
	uint16_t *in = ane_pose_get_input_buf(eng, &h, &w, &row);
	uint32_t sz = ane_pose_img_size(eng);
	if (!in || h != sz || w != sz || row != sz || sz == 0 || sz > 1024) {
		ane_pose_destroy(eng);
		ov->last_fail_sec = now;
		return false;
	}

	ov->pose = eng;
	ov->in_buf = in;
	ov->img_size = sz;
	ov->last_fail_sec = 0.0;
	fprintf(stderr, "pw-isp-dewarp: lazy NEON pose overlay loaded (%ux%u, %dT, H16 ANE untouched)\n",
		sz, sz, cfg.num_threads);
	return true;
}

void nv12_overlay_apply(Nv12Overlay *ov,
			uint8_t *y_plane, uint8_t *uv_plane,
			int width, int height, int stride)
{
	if (!ov || !y_plane || !uv_plane || width <= 0 || height <= 0)
		return;
	if (ov->mode == NV12_OVERLAY_NONE || !mode_has_sprite(ov, ov->mode))
		return;
	if (!ensure_pose_loaded(ov))
		return;

	double t0 = mono_sec();
	Nv12Letterbox lb;
	nv12_to_letterbox_f16_nchw(y_plane, uv_plane, width, height, stride,
				   (__fp16 *)ov->in_buf, (int)ov->img_size, &lb);

	AneHeadPose poses[16];
	AneInferTiming timing;
	memset(&timing, 0, sizeof(timing));
	int n_poses = ane_pose_infer(ov->pose, NULL, 0.35f, poses, 16, &timing);
	double t1 = mono_sec();
	ov->last_inf_ms = (t1 - t0) * 1e3;
	if (n_poses < 0)
		return;

	HeadDetection dets[16];
	int n_dets = 0;
	float inv_scale = 1.0f / lb.scale;
	for (int i = 0; i < n_poses && n_dets < 16; i++) {
		if (!poses[i].has_head)
			continue;
		dets[n_dets].cx       = (poses[i].head_cx - (float)lb.pad_x) * inv_scale;
		dets[n_dets].cy       = (poses[i].head_cy - (float)lb.pad_y) * inv_scale;
		dets[n_dets].head_w   = poses[i].head_w * inv_scale;
		dets[n_dets].roll_rad = poses[i].roll_rad;
		dets[n_dets].score    = poses[i].score;
		n_dets++;
	}

	HeadDetection tracked[16];
	int n_tracked = head_tracker_update(&ov->tracker, dets, n_dets, t1, tracked, 16);
	if (n_tracked <= 0)
		return;

	if (ov->mode == NV12_OVERLAY_PELICAN) {
		float tsec = (float)(t1 - ov->boot_sec);
		for (int i = 0; i < n_tracked; i++) {
			blit_pelican_orbit_nv12(y_plane, uv_plane, width, height, stride,
						  &ov->spr_pelican_body,
						  ov->has_pelican_wheel ? &ov->spr_pelican_wheel : NULL,
						  tracked[i].cx, tracked[i].cy,
						  tracked[i].head_w, tsec);
		}
	} else if (ov->mode == NV12_OVERLAY_STARS) {
		float tsec = (float)(t1 - ov->boot_sec);
		for (int i = 0; i < n_tracked; i++) {
			blit_dizzy_stars_nv12(y_plane, uv_plane, width, height, stride,
					      &ov->spr_stars,
					      tracked[i].cx, tracked[i].cy,
					      tracked[i].head_w, tsec, 1.6f);
		}
	} else {
		const SvgSprite *sp = (ov->mode == NV12_OVERLAY_SANTA) ? &ov->spr_santa : &ov->spr_reindeer;
		float ratio = (ov->mode == NV12_OVERLAY_SANTA) ? 2.04f : 2.0f;
		for (int i = 0; i < n_tracked; i++) {
			blit_for_head_nv12(y_plane, uv_plane, width, height, stride,
					   sp, tracked[i].cx, tracked[i].cy,
					   tracked[i].head_w, tracked[i].roll_rad, ratio);
		}
	}
}
