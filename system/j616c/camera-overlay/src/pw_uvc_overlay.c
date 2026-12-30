/*
 * pw_uvc_overlay.c — Generalized hotplug PipeWire camera overlay daemon for
 *                    external USB UVC webcams (any vendor/model).
 *
 * Dynamically discovers every attached V4L2 USB UVC capture device
 * (driver == "uvcvideo", V4L2_CAP_VIDEO_CAPTURE | V4L2_CAP_STREAMING),
 * publishes a PipeWire Video/Source using the camera's real hardware name,
 * keeps the physical camera and pose engine 100% idle when no app is
 * streaming, and lazily loads 4-thread ARMv8.2-FP16 NEON YOLO26n-pose +
 * SVG overlays when `$XDG_RUNTIME_DIR/cam-overlay.mode` != "none".
 *
 * Never opens `/dev/accel/accel0`, leaving Apple H16 ANE dedicated to
 * `apple-isp` hardware MLVNR.
 */

#define _GNU_SOURCE
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/videodev2.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#include "ane_pose_engine.h"
#include "pw_vcam.h"
#include "svg_overlay.h"
#include "v4l2_cam.h"

#define MAX_UVC_SLOTS 4
#define MAX_VIDEO_IDX 32

typedef enum {
    CAM_OVERLAY_NONE     = 0,
    CAM_OVERLAY_REINDEER = 1,
    CAM_OVERLAY_SANTA    = 2,
    CAM_OVERLAY_STARS    = 3,
    CAM_OVERLAY_PELICAN  = 4,
} CamOverlayKind;

typedef struct {
    SvgSprite spr_reindeer;
    SvgSprite spr_santa;
    SvgSprite spr_stars;
    SvgSprite spr_pelican_body;
    SvgSprite spr_pelican_wheel;
    bool      has_reindeer;
    bool      has_santa;
    bool      has_stars;
    bool      has_pelican_body;
    bool      has_pelican_wheel;
    char      asset_dir[256];
    char      mode_path[256];
    char      status_path[256];
    int       req_w;
    int       req_h;
    int       req_fps;
    int       threads;
    int       mirror;
    float     conf_thresh;
    double    boot_sec;
} OverlayShared;

typedef struct {
    char dev_path[64];
    char bus_info[64];
    char card_name[128];
    int  video_idx;
} UvcDiscovered;

typedef struct {
    bool               in_use;
    int                video_idx;
    char               dev_path[64];
    char               bus_info[64];
    char               card_name[128];
    char               node_name[96];
    PwVcam            *vcam;
    pthread_t          thread;
    bool               thread_started;
    _Atomic int        stop;
    _Atomic int        streaming;
    _Atomic uint64_t   fps_x10;
    _Atomic uint64_t   infer_us;
    OverlayShared     *shared;
} UvcSlot;

static _Atomic int g_stop = 0;

static void on_signal(int sig) {
    (void)sig;
    atomic_store_explicit(&g_stop, 1, memory_order_relaxed);
}

static double mono_sec(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec * 1e-9;
}

static const char *overlay_name(CamOverlayKind k) {
    switch (k) {
        case CAM_OVERLAY_REINDEER: return "reindeer";
        case CAM_OVERLAY_SANTA:    return "santa";
        case CAM_OVERLAY_STARS:    return "stars";
        case CAM_OVERLAY_PELICAN:  return "pelican";
        default:                   return "none";
    }
}

static bool parse_mode_str(const char *s, CamOverlayKind *out) {
    if (!s) return false;
    char buf[32];
    size_t n = 0;
    while (*s && isspace((unsigned char)*s)) s++;
    while (*s && !isspace((unsigned char)*s) && n + 1 < sizeof(buf)) {
        buf[n++] = (char)tolower((unsigned char)*s++);
    }
    buf[n] = '\0';
    if (n == 0) return false;

    if (strcmp(buf, "none") == 0 || strcmp(buf, "off") == 0 || strcmp(buf, "0") == 0) {
        *out = CAM_OVERLAY_NONE;
        return true;
    }
    if (strcmp(buf, "reindeer") == 0 || strcmp(buf, "antlers") == 0 || strcmp(buf, "1") == 0) {
        *out = CAM_OVERLAY_REINDEER;
        return true;
    }
    if (strcmp(buf, "santa") == 0 || strcmp(buf, "hat") == 0 || strcmp(buf, "2") == 0) {
        *out = CAM_OVERLAY_SANTA;
        return true;
    }
    if (strcmp(buf, "stars") == 0 || strcmp(buf, "dizzy") == 0 ||
        strcmp(buf, "looney") == 0 || strcmp(buf, "3") == 0) {
        *out = CAM_OVERLAY_STARS;
        return true;
    }
    if (strcmp(buf, "pelican") == 0 || strcmp(buf, "bike") == 0 ||
        strcmp(buf, "bicycle") == 0 || strcmp(buf, "4") == 0) {
        *out = CAM_OVERLAY_PELICAN;
        return true;
    }
    return false;
}

static CamOverlayKind read_mode_file(const char *path) {
    if (!path || !path[0]) return CAM_OVERLAY_NONE;
    FILE *f = fopen(path, "r");
    if (!f) return CAM_OVERLAY_NONE;
    char buf[64];
    CamOverlayKind kind = CAM_OVERLAY_NONE;
    if (fgets(buf, sizeof(buf), f)) {
        parse_mode_str(buf, &kind);
    }
    fclose(f);
    return kind;
}

static bool mode_has_sprite(const OverlayShared *sh, CamOverlayKind k) {
    switch (k) {
        case CAM_OVERLAY_REINDEER: return sh->has_reindeer;
        case CAM_OVERLAY_SANTA:    return sh->has_santa;
        case CAM_OVERLAY_STARS:    return sh->has_stars;
        case CAM_OVERLAY_PELICAN:  return sh->has_pelican_body;
        default:                   return false;
    }
}

/* Trim whitespace and collapse UVC duplicate "Name: Name..." card strings. */
static void clean_card_name(const char *raw, int video_idx, char *out, size_t out_sz) {
    char tmp[128];
    snprintf(tmp, sizeof(tmp), "%s", raw ? raw : "");
    size_t len = strlen(tmp);
    while (len > 0 && isspace((unsigned char)tmp[len - 1])) {
        tmp[--len] = '\0';
    }
    char *colon = strstr(tmp, ": ");
    if (colon && colon > tmp) {
        size_t prefix_len = (size_t)(colon - tmp);
        const char *rest = colon + 2;
        size_t cmp_len = strlen(rest);
        if (cmp_len > prefix_len) cmp_len = prefix_len;
        if (cmp_len >= 4 && strncasecmp(tmp, rest, cmp_len) == 0) {
            *colon = '\0';
            len = prefix_len;
        }
    }
    if (len == 0) {
        snprintf(out, out_sz, "USB Camera (video%d)", video_idx);
    } else {
        snprintf(out, out_sz, "%s", tmp);
    }
}

static int xioctl(int fd, unsigned long req, void *arg) {
    int r;
    do {
        r = ioctl(fd, req, arg);
    } while (r == -1 && errno == EINTR);
    return r;
}

/* Scan /dev/video0..31 for all attached USB UVC capture devices (deduped by bus_info). */
static int discover_uvc_cameras(UvcDiscovered *out, int max_out) {
    int count = 0;
    for (int idx = 0; idx < MAX_VIDEO_IDX && count < max_out; idx++) {
        char dev[64];
        snprintf(dev, sizeof(dev), "/dev/video%d", idx);
        int fd = open(dev, O_RDWR | O_NONBLOCK);
        if (fd < 0) continue;

        struct v4l2_capability cap;
        memset(&cap, 0, sizeof(cap));
        int ok = (xioctl(fd, VIDIOC_QUERYCAP, &cap) == 0);
        close(fd);
        if (!ok) continue;

        if (strcmp((const char *)cap.driver, "uvcvideo") != 0) continue;
        uint32_t caps = (cap.capabilities & V4L2_CAP_DEVICE_CAPS)
                        ? cap.device_caps : cap.capabilities;
        if (!(caps & V4L2_CAP_VIDEO_CAPTURE) || !(caps & V4L2_CAP_STREAMING)) continue;

        /* Skip duplicate capture nodes sharing the same USB bus_info. */
        bool dup = false;
        for (int j = 0; j < count; j++) {
            if (out[j].bus_info[0] &&
                strcmp(out[j].bus_info, (const char *)cap.bus_info) == 0) {
                dup = true;
                break;
            }
        }
        if (dup) continue;

        UvcDiscovered *d = &out[count++];
        memset(d, 0, sizeof(*d));
        snprintf(d->dev_path, sizeof(d->dev_path), "%s", dev);
        snprintf(d->bus_info, sizeof(d->bus_info), "%s", (const char *)cap.bus_info);
        d->video_idx = idx;

        /* Prefer sysfs USB product name if cleaner, else cleaned V4L2 card name. */
        char sys_prod[128] = {0};
        char spath[128];
        snprintf(spath, sizeof(spath), "/sys/class/video4linux/video%d/device/../product", idx);
        FILE *fp = fopen(spath, "r");
        if (fp) {
            if (!fgets(sys_prod, sizeof(sys_prod), fp)) sys_prod[0] = '\0';
            fclose(fp);
        }
        const char *best = ((const char *)cap.card)[0] ? (const char *)cap.card : sys_prod;
        clean_card_name(best, idx, d->card_name, sizeof(d->card_name));
    }
    return count;
}

typedef struct {
    AnePoseEngine *eng;
    uint32_t       img_size;
    uint16_t      *in_buf;
    double         last_fail_sec;
} LazyNeonPose;

static void lazy_pose_unload(LazyNeonPose *p) {
    if (!p) return;
    if (p->eng) {
        ane_pose_destroy(p->eng);
        p->eng = NULL;
    }
    p->in_buf = NULL;
    p->img_size = 0;
}

static bool lazy_pose_ensure(LazyNeonPose *p, const OverlayShared *sh) {
    if (p->eng) return true;
    double now = mono_sec();
    if (p->last_fail_sec > 0.0 && (now - p->last_fail_sec) < 5.0) return false;

    char bundle[384], weights[384];
    snprintf(bundle, sizeof(bundle), "%s/yolo26n_pose_320.aneb", sh->asset_dir);
    snprintf(weights, sizeof(weights), "%s/yolo26n_pose_weights.fp16", sh->asset_dir);
    if (access(bundle, R_OK) != 0) {
        p->last_fail_sec = now;
        return false;
    }

    AnePoseConfig cfg;
    ane_pose_default_config(&cfg);
    cfg.mode = ANE_MODE_NEON;
    cfg.num_threads = sh->threads;
    cfg.weights_path = (access(weights, R_OK) == 0) ? weights : NULL;

    AnePoseEngine *eng = ane_pose_init_ex(bundle, &cfg);
    if (!eng) {
        p->last_fail_sec = now;
        return false;
    }
    uint32_t h = 0, w = 0, row = 0;
    uint16_t *in = ane_pose_get_input_buf(eng, &h, &w, &row);
    uint32_t sz = ane_pose_img_size(eng);
    if (!in || h != sz || w != sz || row != sz || sz == 0 || sz > 1024) {
        ane_pose_destroy(eng);
        p->last_fail_sec = now;
        return false;
    }

    p->eng = eng;
    p->in_buf = in;
    p->img_size = sz;
    p->last_fail_sec = 0.0;
    fprintf(stderr, "pw-uvc-overlay: lazy NEON pose engine loaded (%ux%u, %dT)\n",
            sz, sz, sh->threads);
    return true;
}

static void *uvc_slot_worker(void *arg) {
    UvcSlot *slot = (UvcSlot *)arg;
    const OverlayShared *sh = slot->shared;

    size_t work_fb_cap = (size_t)sh->req_w * (size_t)sh->req_h;
    uint32_t *work_fb = (uint32_t *)malloc(work_fb_cap * sizeof(uint32_t));
    if (!work_fb) return NULL;

    V4l2Cam cam;
    memset(&cam, 0, sizeof(cam));
    bool cam_open = false;

    LazyNeonPose pose;
    memset(&pose, 0, sizeof(pose));

    HeadTracker tracker;
    head_tracker_init(&tracker, 0.7f, 0.012f, 1.0f, 5);

    uint64_t last_seq = 0;
    int idle_timeouts = 0;
    int win_frames = 0;
    double win_start = mono_sec();
    CamOverlayKind cur_mode = CAM_OVERLAY_NONE;

    while (!atomic_load_explicit(&slot->stop, memory_order_relaxed) &&
           !atomic_load_explicit(&g_stop, memory_order_relaxed)) {
        if (!pw_vcam_is_streaming(slot->vcam)) {
            if (cam_open) {
                fprintf(stderr, "pw-uvc-overlay: '%s' idle — closing %s\n",
                        slot->card_name, slot->dev_path);
                lazy_pose_unload(&pose);
                v4l2_cam_close(&cam);
                cam_open = false;
                last_seq = 0;
                idle_timeouts = 0;
                head_tracker_init(&tracker, 0.7f, 0.012f, 1.0f, 5);
                atomic_store_explicit(&slot->streaming, 0, memory_order_relaxed);
                atomic_store_explicit(&slot->fps_x10, 0, memory_order_relaxed);
                atomic_store_explicit(&slot->infer_us, 0, memory_order_relaxed);
            }
            pw_vcam_wait_streaming(slot->vcam, 200);
            continue;
        }

        if (!cam_open) {
            int rc = -1;
            for (int attempt = 0; attempt < 10; attempt++) {
                if (atomic_load_explicit(&slot->stop, memory_order_relaxed) ||
                    atomic_load_explicit(&g_stop, memory_order_relaxed)) break;
                rc = v4l2_cam_open(&cam, slot->dev_path, sh->req_w, sh->req_h, sh->mirror);
                if (rc == 0) break;
                usleep(100000);
            }
            if (rc != 0) {
                usleep(300000);
                continue;
            }
            cam_open = true;
            last_seq = 0;
            idle_timeouts = 0;
            win_frames = 0;
            win_start = mono_sec();
            atomic_store_explicit(&slot->streaming, 1, memory_order_relaxed);
            char fstr[5];
            v4l2_pixfmt_to_str(cam.pixfmt, fstr);
            fprintf(stderr, "pw-uvc-overlay: streaming %s (%dx%d %s) -> '%s'\n",
                    slot->dev_path, cam.width, cam.height, fstr, slot->card_name);
        }

        CamOverlayKind next_mode = read_mode_file(sh->mode_path);
        if (next_mode != cur_mode) {
            cur_mode = next_mode;
            if (cur_mode == CAM_OVERLAY_NONE) {
                lazy_pose_unload(&pose);
                head_tracker_init(&tracker, 0.7f, 0.012f, 1.0f, 5);
                atomic_store_explicit(&slot->infer_us, 0, memory_order_relaxed);
            }
        }

        uint64_t seq = 0;
        double frame_ts = 0.0;
        const uint32_t *src = v4l2_cam_wait_frame(&cam, last_seq, 200, &seq, &frame_ts);
        if (!src || seq <= last_seq) {
            int err = atomic_load_explicit(&cam.thread_error, memory_order_acquire);
            if (err != 0 || ++idle_timeouts >= 15) {
                fprintf(stderr, "pw-uvc-overlay: capture %s on %s (err=%d: %s) — reopening\n",
                        err ? "error" : "stall", slot->dev_path, err,
                        err ? strerror(err) : "frame timeout");
                v4l2_cam_close(&cam);
                cam_open = false;
                last_seq = 0;
                idle_timeouts = 0;
                atomic_store_explicit(&slot->streaming, 0, memory_order_relaxed);
                atomic_store_explicit(&slot->fps_x10, 0, memory_order_relaxed);
                usleep(250000);
            }
            continue;
        }
        idle_timeouts = 0;
        last_seq = seq;

        int fw = cam.width;
        int fh = cam.height;
        size_t need = (size_t)fw * (size_t)fh;
        if (need > work_fb_cap) {
            uint32_t *grown = (uint32_t *)realloc(work_fb, need * sizeof(uint32_t));
            if (!grown) continue;
            work_fb = grown;
            work_fb_cap = need;
        }

        if (cur_mode == CAM_OVERLAY_NONE || !mode_has_sprite(sh, cur_mode)) {
            pw_vcam_push_frame(slot->vcam, src, fw, fh);
        } else {
            memcpy(work_fb, src, (size_t)fw * (size_t)fh * sizeof(uint32_t));
            if (lazy_pose_ensure(&pose, sh)) {
                double t0 = mono_sec();
                LetterboxInfo lb;
                xrgb8888_to_letterbox_f16_nchw(work_fb, fw, fh,
                                               (__fp16 *)pose.in_buf,
                                               (int)pose.img_size, &lb);
                AneHeadPose poses[16];
                AneInferTiming timing;
                memset(&timing, 0, sizeof(timing));
                int n = ane_pose_infer(pose.eng, pose.in_buf, sh->conf_thresh,
                                       poses, 16, &timing);
                double inf_us = (mono_sec() - t0) * 1e6;
                atomic_store_explicit(&slot->infer_us, (uint64_t)inf_us, memory_order_relaxed);

                HeadDetection dets[16];
                int nd = 0;
                float inv_s = (lb.scale > 1e-6f) ? (1.0f / lb.scale) : 1.0f;
                for (int i = 0; i < n && nd < 16; i++) {
                    if (!poses[i].has_head) continue;
                    dets[nd].cx       = (poses[i].head_cx - (float)lb.pad_x) * inv_s;
                    dets[nd].cy       = (poses[i].head_cy - (float)lb.pad_y) * inv_s;
                    dets[nd].head_w   = poses[i].head_w * inv_s;
                    dets[nd].roll_rad = poses[i].roll_rad;
                    dets[nd].score    = poses[i].score;
                    nd++;
                }

                HeadDetection smoothed[16];
                int ns = head_tracker_update(&tracker, dets, nd, frame_ts, smoothed, 16);
                float t_anim = (float)(mono_sec() - sh->boot_sec);

                for (int i = 0; i < ns; i++) {
                    if (cur_mode == CAM_OVERLAY_STARS) {
                        svg_blit_dizzy_stars(work_fb, fw, fh, &sh->spr_stars,
                                             smoothed[i].cx, smoothed[i].cy,
                                             smoothed[i].head_w, t_anim, 1.55f);
                    } else if (cur_mode == CAM_OVERLAY_PELICAN) {
                        svg_blit_pelican_orbit(work_fb, fw, fh,
                                               &sh->spr_pelican_body,
                                               sh->has_pelican_wheel ? &sh->spr_pelican_wheel : NULL,
                                               smoothed[i].cx, smoothed[i].cy,
                                               smoothed[i].head_w, t_anim);
                    } else if (cur_mode == CAM_OVERLAY_SANTA) {
                        svg_blit_for_head(work_fb, fw, fh, &sh->spr_santa,
                                          smoothed[i].cx, smoothed[i].cy,
                                          smoothed[i].head_w, smoothed[i].roll_rad, 1.85f);
                    } else if (cur_mode == CAM_OVERLAY_REINDEER) {
                        svg_blit_for_head(work_fb, fw, fh, &sh->spr_reindeer,
                                          smoothed[i].cx, smoothed[i].cy,
                                          smoothed[i].head_w, smoothed[i].roll_rad, 2.25f);
                    }
                }
            }
            pw_vcam_push_frame(slot->vcam, work_fb, fw, fh);
        }

        win_frames++;
        double now = mono_sec();
        if (now - win_start >= 1.0) {
            double fps = (double)win_frames / (now - win_start);
            atomic_store_explicit(&slot->fps_x10, (uint64_t)(fps * 10.0), memory_order_relaxed);
            win_frames = 0;
            win_start = now;
        }
    }

    lazy_pose_unload(&pose);
    if (cam_open) v4l2_cam_close(&cam);
    atomic_store_explicit(&slot->streaming, 0, memory_order_relaxed);
    free(work_fb);
    return NULL;
}

static void write_uvc_status(const OverlayShared *sh, const UvcSlot slots[MAX_UVC_SLOTS]) {
    if (!sh->status_path[0]) return;
    CamOverlayKind mode = read_mode_file(sh->mode_path);
    bool any_streaming = false;
    const char *active_cam = "";
    double fps = 0.0;
    double infer_ms = 0.0;

    for (int i = 0; i < MAX_UVC_SLOTS; i++) {
        if (!slots[i].in_use) continue;
        if (atomic_load_explicit(&slots[i].streaming, memory_order_relaxed)) {
            any_streaming = true;
            active_cam = slots[i].card_name;
            fps = (double)atomic_load_explicit(&slots[i].fps_x10, memory_order_relaxed) / 10.0;
            infer_ms = (double)atomic_load_explicit(&slots[i].infer_us, memory_order_relaxed) / 1000.0;
            break;
        }
    }

    char tmp[320];
    snprintf(tmp, sizeof(tmp), "%s.tmp", sh->status_path);
    FILE *f = fopen(tmp, "w");
    if (!f) return;
    fprintf(f, "{\"mode\":\"%s\",\"streaming\":%s,\"camera\":\"%s\",\"fps\":%.1f,\"infer_ms\":%.2f}\n",
            overlay_name(mode), any_streaming ? "true" : "false",
            active_cam, fps, infer_ms);
    fclose(f);
    rename(tmp, sh->status_path);
}

static void stop_slot(UvcSlot *slot) {
    if (!slot->in_use) return;
    fprintf(stderr, "pw-uvc-overlay: USB webcam removed (%s) — unpublishing '%s'\n",
            slot->dev_path, slot->card_name);
    atomic_store_explicit(&slot->stop, 1, memory_order_relaxed);
    if (slot->thread_started) {
        pthread_join(slot->thread, NULL);
        slot->thread_started = false;
    }
    if (slot->vcam) {
        pw_vcam_destroy(slot->vcam);
        slot->vcam = NULL;
    }
    memset(slot, 0, sizeof(*slot));
}

int main(int argc, char **argv) {
    OverlayShared sh;
    memset(&sh, 0, sizeof(sh));
    sh.req_w = 1280;
    sh.req_h = 720;
    sh.req_fps = 30;
    sh.threads = 4;
    sh.mirror = 0; /* apps/browsers handle selfie mirror themselves */
    sh.conf_thresh = 0.35f;
    sh.boot_sec = mono_sec();

    const char *env_dir = getenv("CAM_OVERLAY_DIR");
#ifdef CAM_OVERLAY_DEFAULT_DIR
    const char *default_dir = CAM_OVERLAY_DEFAULT_DIR;
#else
    const char *default_dir = "/run/current-system/sw/share/cam-overlay";
#endif
    snprintf(sh.asset_dir, sizeof(sh.asset_dir), "%s",
             (env_dir && env_dir[0]) ? env_dir : default_dir);

    const char *rt = getenv("XDG_RUNTIME_DIR");
    if (rt && rt[0]) {
        snprintf(sh.mode_path, sizeof(sh.mode_path), "%s/cam-overlay.mode", rt);
        snprintf(sh.status_path, sizeof(sh.status_path), "%s/cam-overlay-uvc.status", rt);
    } else {
        snprintf(sh.mode_path, sizeof(sh.mode_path), "/tmp/cam-overlay.mode");
        snprintf(sh.status_path, sizeof(sh.status_path), "/tmp/cam-overlay-uvc.status");
    }

    bool list_only = false;
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--asset-dir") == 0 && i + 1 < argc) {
            snprintf(sh.asset_dir, sizeof(sh.asset_dir), "%s", argv[++i]);
        } else if (strcmp(argv[i], "--width") == 0 && i + 1 < argc) {
            sh.req_w = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--height") == 0 && i + 1 < argc) {
            sh.req_h = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--threads") == 0 && i + 1 < argc) {
            sh.threads = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--mirror") == 0) {
            sh.mirror = 1;
        } else if (strcmp(argv[i], "--list") == 0) {
            list_only = true;
        } else if (strcmp(argv[i], "--help") == 0 || strcmp(argv[i], "-h") == 0) {
            printf("Usage: pw-uvc-overlay [--list] [--asset-dir DIR] [--width W] [--height H] [--threads N] [--mirror]\n");
            return 0;
        }
    }

    if (list_only) {
        UvcDiscovered found[MAX_UVC_SLOTS];
        int nfound = discover_uvc_cameras(found, MAX_UVC_SLOTS);
        if (nfound == 0) {
            printf("(no external USB UVC cameras detected)\n");
        } else {
            for (int i = 0; i < nfound; i++) {
                printf("%s\t%s\t%s\n", found[i].dev_path, found[i].bus_info, found[i].card_name);
            }
        }
        return 0;
    }

    signal(SIGINT, on_signal);
    signal(SIGTERM, on_signal);
    signal(SIGPIPE, SIG_IGN);

    char path[384];
    snprintf(path, sizeof(path), "%s/reindeer_horns.svg", sh.asset_dir);
    sh.has_reindeer = (svg_sprite_load(&sh.spr_reindeer, path, 512, 332, 0.5f, 218.0f / 260.0f) == 0);
    snprintf(path, sizeof(path), "%s/santa_hat.svg", sh.asset_dir);
    sh.has_santa = (svg_sprite_load(&sh.spr_santa, path, 512, 332, 0.5f, 202.0f / 260.0f) == 0);
    snprintf(path, sizeof(path), "%s/dizzy_star.svg", sh.asset_dir);
    sh.has_stars = (svg_sprite_load(&sh.spr_stars, path, 200, 200, 0.5f, 0.5f) == 0);
    snprintf(path, sizeof(path), "%s/pelican_bicycle.svg", sh.asset_dir);
    sh.has_pelican_body = (svg_sprite_load(&sh.spr_pelican_body, path, 400, 300, 0.5f, 240.0f / 300.0f) == 0);
    snprintf(path, sizeof(path), "%s/pelican_wheel.svg", sh.asset_dir);
    sh.has_pelican_wheel = (svg_sprite_load(&sh.spr_pelican_wheel, path, 130, 130, 0.5f, 0.5f) == 0);

    fprintf(stderr, "pw-uvc-overlay: hotplug daemon started (assets=%s, mode=%s, sprites=%d%d%d%d%d)\n",
            sh.asset_dir, sh.mode_path,
            sh.has_reindeer, sh.has_santa, sh.has_stars,
            sh.has_pelican_body, sh.has_pelican_wheel);

    UvcSlot slots[MAX_UVC_SLOTS];
    memset(slots, 0, sizeof(slots));
    write_uvc_status(&sh, slots);

    while (!atomic_load_explicit(&g_stop, memory_order_relaxed)) {
        UvcDiscovered found[MAX_UVC_SLOTS];
        int nfound = discover_uvc_cameras(found, MAX_UVC_SLOTS);

        /* Tear down removed devices. */
        for (int s = 0; s < MAX_UVC_SLOTS; s++) {
            if (!slots[s].in_use) continue;
            bool still_here = false;
            for (int f = 0; f < nfound; f++) {
                if (strcmp(slots[s].dev_path, found[f].dev_path) == 0 &&
                    strcmp(slots[s].bus_info, found[f].bus_info) == 0) {
                    still_here = true;
                    break;
                }
            }
            if (!still_here) stop_slot(&slots[s]);
        }

        /* Publish newly attached USB UVC webcams. */
        for (int f = 0; f < nfound; f++) {
            bool already = false;
            for (int s = 0; s < MAX_UVC_SLOTS; s++) {
                if (slots[s].in_use &&
                    strcmp(slots[s].dev_path, found[f].dev_path) == 0 &&
                    strcmp(slots[s].bus_info, found[f].bus_info) == 0) {
                    already = true;
                    break;
                }
            }
            if (already) continue;

            int free_idx = -1;
            for (int s = 0; s < MAX_UVC_SLOTS; s++) {
                if (!slots[s].in_use) {
                    free_idx = s;
                    break;
                }
            }
            if (free_idx < 0) break;

            UvcSlot *slot = &slots[free_idx];
            memset(slot, 0, sizeof(*slot));
            slot->video_idx = found[f].video_idx;
            snprintf(slot->dev_path, sizeof(slot->dev_path), "%s", found[f].dev_path);
            snprintf(slot->bus_info, sizeof(slot->bus_info), "%s", found[f].bus_info);
            snprintf(slot->card_name, sizeof(slot->card_name), "%s", found[f].card_name);
            snprintf(slot->node_name, sizeof(slot->node_name), "cam_overlay.uvc_video%d",
                     found[f].video_idx);
            slot->shared = &sh;
            atomic_init(&slot->stop, 0);
            atomic_init(&slot->streaming, 0);
            atomic_init(&slot->fps_x10, 0);
            atomic_init(&slot->infer_us, 0);

            slot->vcam = pw_vcam_create_named(slot->node_name, slot->card_name,
                                              sh.req_w, sh.req_h, sh.req_fps);
            if (!slot->vcam) {
                fprintf(stderr, "pw-uvc-overlay: failed to publish PipeWire node for %s ('%s')\n",
                        slot->dev_path, slot->card_name);
                continue;
            }
            slot->in_use = true;
            if (pthread_create(&slot->thread, NULL, uvc_slot_worker, slot) != 0) {
                pw_vcam_destroy(slot->vcam);
                memset(slot, 0, sizeof(*slot));
                continue;
            }
            slot->thread_started = true;
            fprintf(stderr, "pw-uvc-overlay: USB webcam attached (%s) — published '%s' (%s)\n",
                    slot->dev_path, slot->card_name, slot->node_name);
        }

        write_uvc_status(&sh, slots);

        /* Sleep ~1s in short increments so SIGTERM exits promptly. */
        for (int t = 0; t < 10 && !atomic_load_explicit(&g_stop, memory_order_relaxed); t++) {
            usleep(100000);
        }
    }

    for (int s = 0; s < MAX_UVC_SLOTS; s++) {
        stop_slot(&slots[s]);
    }
    write_uvc_status(&sh, slots);

    if (sh.has_reindeer) svg_sprite_free(&sh.spr_reindeer);
    if (sh.has_santa)    svg_sprite_free(&sh.spr_santa);
    if (sh.has_stars)    svg_sprite_free(&sh.spr_stars);
    if (sh.has_pelican_body)  svg_sprite_free(&sh.spr_pelican_body);
    if (sh.has_pelican_wheel) svg_sprite_free(&sh.spr_pelican_wheel);
    return 0;
}
