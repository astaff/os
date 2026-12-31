/*
 * screen-record-zoom: Critically damped spring-camera auto-zoom renderer.
 *
 * Reads raw RGB24 frames from stdin, applies Screen-Studio-style auto-zoom
 * driven by screen-record-telemetry JSONL events (mouse clicks, typing bursts,
 * smooth cursor follow with deadzone, 3.0s idle zoom-out), and writes sub-pixel
 * bilinearly cropped/scaled RGB24 frames to stdout (multithreaded across CPU cores).
 *
 * Also supports --check-active: parses events and exits 0 if auto-zoom has
 * active zoom segments, or 1 if the recording was completely idle (skip re-encode).
 */
#define _GNU_SOURCE
#include <math.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

typedef enum {
    EV_MOVE = 1,
    EV_CLICK = 2,
    EV_KEY = 3,
} EventType;

typedef struct {
    double t;
    EventType type;
    double x;
    double y;
    bool has_xy;
} Event;

typedef struct {
    Event *items;
    size_t len;
    size_t cap;
} EventList;

static void events_push(EventList *list, Event ev) {
    if (list->len == list->cap) {
        size_t ncap = list->cap ? list->cap * 2 : 256;
        Event *n = realloc(list->items, ncap * sizeof(Event));
        if (!n) return;
        list->items = n;
        list->cap = ncap;
    }
    list->items[list->len++] = ev;
}

static bool parse_double_field(const char *line, const char *key, double *out) {
    const char *p = strstr(line, key);
    if (!p) return false;
    p += strlen(key);
    char *end = NULL;
    double v = strtod(p, &end);
    if (end == p) return false;
    *out = v;
    return true;
}

static void load_events(const char *path, EventList *list,
                        double offset_x, double offset_y,
                        int src_w, int src_h) {
    FILE *f = fopen(path, "r");
    if (!f) return;

    char line[512];
    while (fgets(line, sizeof(line), f)) {
        double t = 0.0;
        if (!parse_double_field(line, "\"t\":", &t)) continue;

        Event ev = {0};
        ev.t = t;
        if (strstr(line, "\"e\":\"move\"")) {
            ev.type = EV_MOVE;
        } else if (strstr(line, "\"e\":\"click\"")) {
            ev.type = EV_CLICK;
        } else if (strstr(line, "\"e\":\"key\"")) {
            ev.type = EV_KEY;
        } else {
            continue;
        }

        double x = 0.0, y = 0.0;
        if (parse_double_field(line, "\"x\":", &x) &&
            parse_double_field(line, "\"y\":", &y)) {
            x -= offset_x;
            y -= offset_y;
            /* Ignore events outside a cropped recording region. */
            if (x < -16.0 || y < -16.0 || x > (double)src_w + 16.0 || y > (double)src_h + 16.0) {
                if (ev.type != EV_KEY) continue;
            } else {
                if (x < 0.0) x = 0.0;
                if (y < 0.0) y = 0.0;
                if (x > (double)src_w) x = (double)src_w;
                if (y > (double)src_h) y = (double)src_h;
                ev.x = x;
                ev.y = y;
                ev.has_xy = true;
            }
        }
        events_push(list, ev);
    }
    fclose(f);
}

typedef struct {
    double crop_x;
    double crop_y;
    double crop_w;
    double crop_h;
    double zoom;
} FrameCam;

/*
 * Build per-frame camera trajectory using a critically damped spring-damper
 * with 150ms lookahead, click clustering, typing hold, deadzone cursor follow,
 * and 3.0s idle zoom-out.
 */
static FrameCam *solve_camera(const EventList *evs, int src_w, int src_h,
                              double fps, int n_frames, double zoom_max,
                              double idle_timeout, bool *out_any_zoom) {
    FrameCam *cams = calloc((size_t)n_frames, sizeof(FrameCam));
    if (!cams) return NULL;

    double duration = (double)n_frames / fps;
    double dt = 1.0 / fps;
    double center_x = (double)src_w * 0.5;
    double center_y = (double)src_h * 0.5;

    /* Critically damped spring parameters (zero overshoot, smooth velocity inheritance). */
    const double k_zoom = 24.0;
    const double c_zoom = 2.0 * sqrt(k_zoom);
    const double k_pos = 34.0;
    const double c_pos = 2.0 * sqrt(k_pos);
    const double lookahead = 0.15;

    /* Current spring state */
    double zoom = 1.0, v_zoom = 0.0;
    double cx = center_x, v_cx = 0.0;
    double cy = center_y, v_cy = 0.0;

    /* Target & action state */
    bool zoomed = false;
    double target_zoom = 1.0;
    double target_x = center_x;
    double target_y = center_y;
    double last_action_t = -100.0;
    double last_click_t = -100.0;
    double last_click_x = center_x;
    double last_click_y = center_y;
    double last_cursor_x = center_x;
    double last_cursor_y = center_y;
    bool have_cursor = false;

    /* Typing burst detection (2+ keys within 1.0s) */
    double prev_key_t = -100.0;
    /* Track active pointer sweep to avoid zooming out mid-drag/point */
    double last_pan_x = center_x;
    double last_pan_y = center_y;

    /* Ignore final 0.25s keystrokes (the Cmd+Shift+6 stop shortcut itself). */
    double stop_guard_t = duration - 0.25;

    size_t ev_idx = 0;
    bool any_zoom = false;

    for (int f = 0; f < n_frames; f++) {
        double t = (double)f * dt;
        double t_peek = t + lookahead;

        while (ev_idx < evs->len && evs->items[ev_idx].t <= t_peek) {
            const Event *e = &evs->items[ev_idx++];

            if (e->has_xy) {
                last_cursor_x = e->x;
                last_cursor_y = e->y;
                have_cursor = true;
            }

            if (e->type == EV_CLICK) {
                double px = e->has_xy ? e->x : last_cursor_x;
                double py = e->has_xy ? e->y : last_cursor_y;

                /* Cluster rapid nearby clicks to keep the camera calm. */
                double dist = hypot(px - target_x, py - target_y);
                if (zoomed && (e->t - last_click_t) < 1.5 && dist < (double)src_w * 0.18) {
                    target_x = target_x * 0.5 + px * 0.5;
                    target_y = target_y * 0.5 + py * 0.5;
                } else {
                    target_x = px;
                    target_y = py;
                }
                last_click_t = e->t;
                last_click_x = px;
                last_click_y = py;
                last_pan_x = px;
                last_pan_y = py;
                last_action_t = e->t;
                zoomed = true;
                target_zoom = zoom_max;
                any_zoom = true;
            } else if (e->type == EV_KEY) {
                if (e->t >= stop_guard_t) continue;

                bool burst = (e->t - prev_key_t) <= 1.0;
                prev_key_t = e->t;

                if (zoomed || burst) {
                    if (!zoomed) {
                        /* Zoom into last click (text field/terminal) or current cursor. */
                        if ((e->t - last_click_t) <= 10.0) {
                            target_x = last_click_x;
                            target_y = last_click_y;
                        } else if (have_cursor) {
                            target_x = last_cursor_x;
                            target_y = last_cursor_y;
                        } else {
                            target_x = center_x;
                            target_y = center_y;
                        }
                    }
                    last_action_t = e->t;
                    zoomed = true;
                    target_zoom = zoom_max;
                    any_zoom = true;
                }
            } else if (e->type == EV_MOVE && e->has_xy && zoomed) {
                /* While zoomed, gently follow the cursor once it leaves the inner 45% comfort box. */
                double cur_vw = (double)src_w / zoom_max;
                double cur_vh = (double)src_h / zoom_max;
                double dead_x = cur_vw * 0.225;
                double dead_y = cur_vh * 0.225;

                double dx = e->x - target_x;
                double dy = e->y - target_y;
                if (fabs(dx) > dead_x) {
                    target_x += (dx > 0.0) ? (dx - dead_x) : (dx + dead_x);
                }
                if (fabs(dy) > dead_y) {
                    target_y += (dy > 0.0) ? (dy - dead_y) : (dy + dead_y);
                }

                /* Intentional pointer sweep refreshes the idle timer so we don't zoom out mid-gesture. */
                if (hypot(e->x - last_pan_x, e->y - last_pan_y) > (double)src_w * 0.05) {
                    last_pan_x = e->x;
                    last_pan_y = e->y;
                    last_action_t = e->t;
                }
            }
        }

        /* Idle zoom-out after idle_timeout seconds of inactivity. */
        if (zoomed && (t - last_action_t) >= idle_timeout) {
            zoomed = false;
            target_zoom = 1.0;
            target_x = center_x;
            target_y = center_y;
        }

        /* Clamp target position inside the zoomed viewport bounds before integrating. */
        double tz = target_zoom < 1.0 ? 1.0 : target_zoom;
        double tv_w = (double)src_w / tz;
        double tv_h = (double)src_h / tz;
        double clamped_tx = fmax(tv_w * 0.5, fmin((double)src_w - tv_w * 0.5, target_x));
        double clamped_ty = fmax(tv_h * 0.5, fmin((double)src_h - tv_h * 0.5, target_y));

        /* Sub-step integration (4x) for rock-solid spring stability at any framerate. */
        const int sub = 4;
        double sdt = dt / (double)sub;
        for (int s = 0; s < sub; s++) {
            double a_z = -k_zoom * (zoom - tz) - c_zoom * v_zoom;
            v_zoom += a_z * sdt;
            zoom += v_zoom * sdt;
            if (zoom < 1.0) { zoom = 1.0; v_zoom = 0.0; }

            double a_x = -k_pos * (cx - clamped_tx) - c_pos * v_cx;
            v_cx += a_x * sdt;
            cx += v_cx * sdt;

            double a_y = -k_pos * (cy - clamped_ty) - c_pos * v_cy;
            v_cy += a_y * sdt;
            cy += v_cy * sdt;
        }

        double vw = (double)src_w / zoom;
        double vh = (double)src_h / zoom;
        double fcx = fmax(vw * 0.5, fmin((double)src_w - vw * 0.5, cx));
        double fcy = fmax(vh * 0.5, fmin((double)src_h - vh * 0.5, cy));

        cams[f].crop_x = fcx - vw * 0.5;
        cams[f].crop_y = fcy - vh * 0.5;
        cams[f].crop_w = vw;
        cams[f].crop_h = vh;
        cams[f].zoom = zoom;
    }

    if (out_any_zoom) *out_any_zoom = any_zoom;
    return cams;
}

/* ── Multithreaded sub-pixel bilinear RGB24 crop+scale ─────────────────── */

typedef struct {
    const uint8_t *src;
    uint8_t *dst;
    int src_w;
    int src_h;
    int dst_w;
    int dst_h;
    double crop_x;
    double crop_y;
    double crop_w;
    double crop_h;
    int y0;
    int y1;
} RenderSlice;

static void *render_slice_fn(void *arg) {
    const RenderSlice *s = arg;
    const uint8_t *src = s->src;
    uint8_t *dst = s->dst;
    int sw = s->src_w;
    int sh = s->src_h;
    int dw = s->dst_w;
    int dh = s->dst_h;
    int stride = sw * 3;

    double sx_step = s->crop_w / (double)dw;
    double sy_step = s->crop_h / (double)dh;
    double sx_base = s->crop_x + sx_step * 0.5 - 0.5;
    double sy_base = s->crop_y + sy_step * 0.5 - 0.5;

    /* Precompute X indices & fixed-point weights for this frame slice. */
    int *x0_tab = malloc((size_t)dw * sizeof(int));
    int *x1_tab = malloc((size_t)dw * sizeof(int));
    uint16_t *wx_tab = malloc((size_t)dw * sizeof(uint16_t));
    if (!x0_tab || !x1_tab || !wx_tab) {
        free(x0_tab);
        free(x1_tab);
        free(wx_tab);
        return NULL;
    }

    for (int x = 0; x < dw; x++) {
        double fx = sx_base + (double)x * sx_step;
        if (fx < 0.0) fx = 0.0;
        if (fx > (double)(sw - 1)) fx = (double)(sw - 1);
        int ix = (int)fx;
        int ix1 = (ix + 1 < sw) ? (ix + 1) : ix;
        x0_tab[x] = ix * 3;
        x1_tab[x] = ix1 * 3;
        wx_tab[x] = (uint16_t)llround((fx - (double)ix) * 256.0);
    }

    for (int y = s->y0; y < s->y1; y++) {
        double fy = sy_base + (double)y * sy_step;
        if (fy < 0.0) fy = 0.0;
        if (fy > (double)(sh - 1)) fy = (double)(sh - 1);
        int iy = (int)fy;
        int iy1 = (iy + 1 < sh) ? (iy + 1) : iy;
        uint32_t wy = (uint32_t)llround((fy - (double)iy) * 256.0);
        uint32_t iwy = 256U - wy;

        const uint8_t *row0 = src + (size_t)iy * (size_t)stride;
        const uint8_t *row1 = src + (size_t)iy1 * (size_t)stride;
        uint8_t *out = dst + (size_t)y * (size_t)(dw * 3);

        for (int x = 0; x < dw; x++) {
            int o0 = x0_tab[x];
            int o1 = x1_tab[x];
            uint32_t wx = wx_tab[x];
            uint32_t iwx = 256U - wx;

            uint32_t w00 = iwx * iwy;
            uint32_t w10 = wx * iwy;
            uint32_t w01 = iwx * wy;
            uint32_t w11 = wx * wy;

            const uint8_t *p00 = row0 + o0;
            const uint8_t *p10 = row0 + o1;
            const uint8_t *p01 = row1 + o0;
            const uint8_t *p11 = row1 + o1;

            out[0] = (uint8_t)((p00[0] * w00 + p10[0] * w10 + p01[0] * w01 + p11[0] * w11 + 32768U) >> 16);
            out[1] = (uint8_t)((p00[1] * w00 + p10[1] * w10 + p01[1] * w01 + p11[1] * w11 + 32768U) >> 16);
            out[2] = (uint8_t)((p00[2] * w00 + p10[2] * w10 + p01[2] * w01 + p11[2] * w11 + 32768U) >> 16);
            out += 3;
        }
    }

    free(x0_tab);
    free(x1_tab);
    free(wx_tab);
    return NULL;
}

static bool read_exact(FILE *f, uint8_t *buf, size_t n) {
    size_t got = 0;
    while (got < n) {
        size_t r = fread(buf + got, 1, n - got, f);
        if (r == 0) return false;
        got += r;
    }
    return true;
}

static bool write_exact(FILE *f, const uint8_t *buf, size_t n) {
    size_t sent = 0;
    while (sent < n) {
        size_t w = fwrite(buf + sent, 1, n - sent, f);
        if (w == 0) return false;
        sent += w;
    }
    return true;
}

int main(int argc, char **argv) {
    const char *events_path = NULL;
    int src_w = 0, src_h = 0, dst_w = 0, dst_h = 0, n_frames = 0;
    double fps = 60.0;
    double offset_x = 0.0, offset_y = 0.0;
    double zoom_max = 1.85;
    double idle_timeout = 3.0;
    bool check_active = false;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--events") == 0 && i + 1 < argc) events_path = argv[++i];
        else if (strcmp(argv[i], "--src-w") == 0 && i + 1 < argc) src_w = atoi(argv[++i]);
        else if (strcmp(argv[i], "--src-h") == 0 && i + 1 < argc) src_h = atoi(argv[++i]);
        else if (strcmp(argv[i], "--dst-w") == 0 && i + 1 < argc) dst_w = atoi(argv[++i]);
        else if (strcmp(argv[i], "--dst-h") == 0 && i + 1 < argc) dst_h = atoi(argv[++i]);
        else if (strcmp(argv[i], "--fps") == 0 && i + 1 < argc) fps = atof(argv[++i]);
        else if (strcmp(argv[i], "--frames") == 0 && i + 1 < argc) n_frames = atoi(argv[++i]);
        else if (strcmp(argv[i], "--offset-x") == 0 && i + 1 < argc) offset_x = atof(argv[++i]);
        else if (strcmp(argv[i], "--offset-y") == 0 && i + 1 < argc) offset_y = atof(argv[++i]);
        else if (strcmp(argv[i], "--zoom") == 0 && i + 1 < argc) zoom_max = atof(argv[++i]);
        else if (strcmp(argv[i], "--idle") == 0 && i + 1 < argc) idle_timeout = atof(argv[++i]);
        else if (strcmp(argv[i], "--check-active") == 0) check_active = true;
    }

    if (!events_path || src_w <= 0 || src_h <= 0 || n_frames <= 0) {
        fprintf(stderr, "Usage: screen-record-zoom --events FILE --src-w W --src-h H --dst-w W --dst-h H --fps FPS --frames N\n");
        return 2;
    }
    if (dst_w <= 0) dst_w = src_w;
    if (dst_h <= 0) dst_h = src_h;
    if (fps <= 0.0) fps = 60.0;

    EventList evs = {0};
    load_events(events_path, &evs, offset_x, offset_y, src_w, src_h);

    bool any_zoom = false;
    FrameCam *cams = solve_camera(&evs, src_w, src_h, fps, n_frames, zoom_max, idle_timeout, &any_zoom);
    free(evs.items);
    if (!cams) return 1;

    if (check_active) {
        free(cams);
        return any_zoom ? 0 : 1;
    }

    size_t src_bytes = (size_t)src_w * (size_t)src_h * 3;
    size_t dst_bytes = (size_t)dst_w * (size_t)dst_h * 3;
    uint8_t *src_buf = malloc(src_bytes);
    uint8_t *dst_buf = malloc(dst_bytes);
    if (!src_buf || !dst_buf) {
        free(src_buf);
        free(dst_buf);
        free(cams);
        return 1;
    }

    long ncpus = sysconf(_SC_NPROCESSORS_ONLN);
    int nthreads = (ncpus > 1) ? (int)(ncpus > 12 ? 12 : ncpus) : 1;
    pthread_t threads[12];
    RenderSlice slices[12];

    for (int f = 0; read_exact(stdin, src_buf, src_bytes); f++) {
        int cf = (f < n_frames) ? f : (n_frames - 1);

        for (int t = 0; t < nthreads; t++) {
            int y0 = (dst_h * t) / nthreads;
            int y1 = (dst_h * (t + 1)) / nthreads;
            slices[t] = (RenderSlice){
                .src = src_buf,
                .dst = dst_buf,
                .src_w = src_w,
                .src_h = src_h,
                .dst_w = dst_w,
                .dst_h = dst_h,
                .crop_x = cams[cf].crop_x,
                .crop_y = cams[cf].crop_y,
                .crop_w = cams[cf].crop_w,
                .crop_h = cams[cf].crop_h,
                .y0 = y0,
                .y1 = y1,
            };
        }
        for (int t = 1; t < nthreads; t++) {
            pthread_create(&threads[t], NULL, render_slice_fn, &slices[t]);
        }
        render_slice_fn(&slices[0]);
        for (int t = 1; t < nthreads; t++) {
            pthread_join(threads[t], NULL);
        }

        if (!write_exact(stdout, dst_buf, dst_bytes)) break;
    }

    free(src_buf);
    free(dst_buf);
    free(cams);
    return 0;
}
