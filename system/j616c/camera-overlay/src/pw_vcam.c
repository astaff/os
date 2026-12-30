/*
 * pw_vcam.c — Lean, zero-header native PipeWire Virtual Camera ("ANE Cam")
 *             via dlopen("libpipewire-0.3.so.0").
 *
 * Exposes a standard PipeWire Video/Source (media.role=Camera) streaming BGRx
 * (matching XRGB8888 little-endian directly with zero color conversion).
 * Tracks PW_STREAM_STATE_STREAMING so the daemon keeps the physical camera
 * and H16 ANE completely idle when no client is watching.
 */

#define _GNU_SOURCE
#include "pw_vcam.h"

#include <dlfcn.h>
#include <errno.h>
#include <glob.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

/* =========================================================================
 * Minimal PipeWire 0.3 / 1.x & SPA Pod ABI Definitions (verified on PW 1.6.8)
 * ========================================================================= */
#define PW_ID_ANY                 0xffffffffu
#define PW_DIRECTION_OUTPUT       1
#define PW_VERSION_STREAM_EVENTS  2u

#define PW_STREAM_STATE_ERROR     (-1)
#define PW_STREAM_STATE_UNCONNECTED 0
#define PW_STREAM_STATE_CONNECTING  1
#define PW_STREAM_STATE_PAUSED      2
#define PW_STREAM_STATE_STREAMING   3

#define PW_STREAM_FLAG_MAP_BUFFERS (1u << 2)
#define PW_STREAM_FLAG_DRIVER      (1u << 3)

/* SPA Pod Types */
#define SPA_TYPE_Id          3u
#define SPA_TYPE_Int         4u
#define SPA_TYPE_Rectangle   10u
#define SPA_TYPE_Fraction    11u
#define SPA_TYPE_Object      15u
#define SPA_TYPE_Choice      19u

#define SPA_CHOICE_Range     1u

/* SPA Param & Format IDs (verified via pw_type_info) */
#define SPA_PARAM_EnumFormat           3u
#define SPA_PARAM_Format               4u
#define SPA_PARAM_Buffers              5u

#define SPA_TYPE_OBJECT_Format         0x40003u
#define SPA_TYPE_OBJECT_ParamBuffers   0x40004u

#define SPA_FORMAT_mediaType           1u
#define SPA_FORMAT_mediaSubtype        2u
#define SPA_MEDIA_TYPE_video           2u
#define SPA_MEDIA_SUBTYPE_raw          1u

#define SPA_FORMAT_VIDEO_format        0x20001u
#define SPA_FORMAT_VIDEO_size          0x20003u
#define SPA_FORMAT_VIDEO_framerate     0x20004u

#define SPA_VIDEO_FORMAT_BGRA          12u

#define SPA_PARAM_BUFFERS_buffers      1u
#define SPA_PARAM_BUFFERS_blocks       2u
#define SPA_PARAM_BUFFERS_size         3u
#define SPA_PARAM_BUFFERS_stride       4u
#define SPA_PARAM_BUFFERS_align        5u
#define SPA_PARAM_BUFFERS_dataType     6u

#define SPA_DATA_MemPtr                1u
#define SPA_DATA_MemFd                 2u

typedef struct {
    uint32_t offset;
    uint32_t size;
    int32_t  stride;
    int32_t  flags;
} SpaChunk;

typedef struct {
    uint32_t  type;
    uint32_t  flags;
    int64_t   fd;
    uint32_t  mapoffset;
    uint32_t  maxsize;
    void     *data;
    SpaChunk *chunk;
} SpaData;

typedef struct {
    uint32_t n_metas;
    uint32_t n_datas;
    void    *metas;
    SpaData *datas;
} SpaBuffer;

typedef struct {
    SpaBuffer *buffer;
    void      *user_data;
    uint64_t   size;
    uint64_t   requested;
    uint64_t   time;
} PwBuffer;

typedef struct {
    uint32_t version;
    void (*destroy)(void *data);
    void (*state_changed)(void *data, int old_state, int new_state, const char *error);
    void (*control_info)(void *data, uint32_t id, const void *control);
    void (*io_changed)(void *data, uint32_t id, void *area, uint32_t size);
    void (*param_changed)(void *data, uint32_t id, const void *param);
    void (*add_buffer)(void *data, PwBuffer *buffer);
    void (*remove_buffer)(void *data, PwBuffer *buffer);
    void (*process)(void *data);
    void (*drained)(void *data);
    void (*command)(void *data, const void *command);
    void (*trigger_done)(void *data);
} PwStreamEvents;

/* =========================================================================
 * Tiny SPA Pod Binary Writer (8-byte padded, zero external headers)
 * ========================================================================= */
typedef struct {
    uint8_t *buf;
    uint32_t cap;
    uint32_t off;
} PodWriter;

static void pod_u32(PodWriter *w, uint32_t v) {
    if (w->off + 4 <= w->cap) {
        memcpy(w->buf + w->off, &v, 4);
    }
    w->off += 4;
}

static void pod_pad8(PodWriter *w) {
    while (w->off & 7u) {
        if (w->off < w->cap) w->buf[w->off] = 0;
        w->off++;
    }
}

static uint32_t pod_obj_begin(PodWriter *w, uint32_t obj_type, uint32_t obj_id) {
    uint32_t start = w->off;
    pod_u32(w, 0);        /* placeholder body size */
    pod_u32(w, SPA_TYPE_Object);
    pod_u32(w, obj_type);
    pod_u32(w, obj_id);
    return start;
}

static void pod_obj_end(PodWriter *w, uint32_t start) {
    uint32_t body_sz = w->off - (start + 8u);
    memcpy(w->buf + start, &body_sz, 4);
    pod_pad8(w);
}

static void pod_prop_id(PodWriter *w, uint32_t key, uint32_t val) {
    pod_u32(w, key);
    pod_u32(w, 0); /* flags */
    pod_u32(w, 4); /* value size */
    pod_u32(w, SPA_TYPE_Id);
    pod_u32(w, val);
    pod_pad8(w);
}

static void pod_prop_int(PodWriter *w, uint32_t key, int32_t val) {
    pod_u32(w, key);
    pod_u32(w, 0);
    pod_u32(w, 4);
    pod_u32(w, SPA_TYPE_Int);
    pod_u32(w, (uint32_t)val);
    pod_pad8(w);
}

static void pod_prop_int_range(PodWriter *w, uint32_t key, int32_t defv, int32_t minv, int32_t maxv) {
    pod_u32(w, key);
    pod_u32(w, 0);
    /* Choice pod: header(8) + choice_type(4) + choice_flags(4) + child_pod(8) + 3*int(12) = 28 body */
    pod_u32(w, 28);
    pod_u32(w, SPA_TYPE_Choice);
    pod_u32(w, SPA_CHOICE_Range);
    pod_u32(w, 0);
    pod_u32(w, 4);
    pod_u32(w, SPA_TYPE_Int);
    pod_u32(w, (uint32_t)defv);
    pod_u32(w, (uint32_t)minv);
    pod_u32(w, (uint32_t)maxv);
    pod_pad8(w);
}

static void pod_prop_rect(PodWriter *w, uint32_t key, uint32_t width, uint32_t height) {
    pod_u32(w, key);
    pod_u32(w, 0);
    pod_u32(w, 8);
    pod_u32(w, SPA_TYPE_Rectangle);
    pod_u32(w, width);
    pod_u32(w, height);
    pod_pad8(w);
}

static void pod_prop_frac(PodWriter *w, uint32_t key, uint32_t num, uint32_t denom) {
    pod_u32(w, key);
    pod_u32(w, 0);
    pod_u32(w, 8);
    pod_u32(w, SPA_TYPE_Fraction);
    pod_u32(w, num);
    pod_u32(w, denom);
    pod_pad8(w);
}

/* =========================================================================
 * Dynamic libpipewire-0.3 Function Table
 * ========================================================================= */
typedef void  (*PwInitFn)(int *, char ***);
typedef void *(*PwThreadLoopNewFn)(const char *, const void *);
typedef void *(*PwThreadLoopGetLoopFn)(void *);
typedef int   (*PwThreadLoopStartFn)(void *);
typedef void  (*PwThreadLoopStopFn)(void *);
typedef void  (*PwThreadLoopDestroyFn)(void *);
typedef void  (*PwThreadLoopLockFn)(void *);
typedef void  (*PwThreadLoopUnlockFn)(void *);
typedef void *(*PwPropertiesNewFn)(const char *, ...);
typedef void *(*PwStreamNewSimpleFn)(void *, const char *, void *, const PwStreamEvents *, void *);
typedef int   (*PwStreamConnectFn)(void *, int, uint32_t, uint32_t, const void **, uint32_t);
typedef int   (*PwStreamUpdateParamsFn)(void *, const void **, uint32_t);
typedef PwBuffer *(*PwStreamDequeueBufferFn)(void *);
typedef int   (*PwStreamQueueBufferFn)(void *, PwBuffer *);
typedef int   (*PwStreamTriggerProcessFn)(void *);
typedef void  (*PwStreamDestroyFn)(void *);

struct PwVcam {
    void *dl;
    PwInitFn                 pw_init;
    PwThreadLoopNewFn        pw_thread_loop_new;
    PwThreadLoopGetLoopFn    pw_thread_loop_get_loop;
    PwThreadLoopStartFn      pw_thread_loop_start;
    PwThreadLoopStopFn       pw_thread_loop_stop;
    PwThreadLoopDestroyFn    pw_thread_loop_destroy;
    PwThreadLoopLockFn       pw_thread_loop_lock;
    PwThreadLoopUnlockFn     pw_thread_loop_unlock;
    PwPropertiesNewFn        pw_properties_new;
    PwStreamNewSimpleFn      pw_stream_new_simple;
    PwStreamConnectFn        pw_stream_connect;
    PwStreamUpdateParamsFn   pw_stream_update_params;
    PwStreamDequeueBufferFn  pw_stream_dequeue_buffer;
    PwStreamQueueBufferFn    pw_stream_queue_buffer;
    PwStreamTriggerProcessFn pw_stream_trigger_process;
    PwStreamDestroyFn        pw_stream_destroy;

    void *loop;
    void *stream;
    PwStreamEvents events;

    int width;
    int height;
    int fps;
    int stride;

    /* Staging buffer protected by mutex so process() callback is instant */
    pthread_mutex_t mu;
    pthread_cond_t  state_cv;
    uint32_t       *stage_fb;
    int             has_frame;
    _Atomic int     streaming;
};

static int load_pipewire_lib(PwVcam *v) {
    void *dl = dlopen("libpipewire-0.3.so.0", RTLD_LAZY | RTLD_LOCAL);
    if (!dl) dl = dlopen("libpipewire-0.3.so", RTLD_LAZY | RTLD_LOCAL);
    if (!dl) {
        glob_t g;
        memset(&g, 0, sizeof(g));
        if (glob("/nix/store/*pipewire*/lib/libpipewire-0.3.so.0", 0, NULL, &g) == 0) {
            for (size_t i = 0; i < g.gl_pathc && !dl; i++) {
                dl = dlopen(g.gl_pathv[i], RTLD_LAZY | RTLD_LOCAL);
            }
        }
        globfree(&g);
    }
    if (!dl) {
        fprintf(stderr, "pw_vcam: failed to dlopen libpipewire-0.3.so.0\n");
        return -1;
    }

#define LOAD_SYM(field, sym) do { \
    v->field = (typeof(v->field))dlsym(dl, sym); \
    if (!v->field) { \
        fprintf(stderr, "pw_vcam: missing symbol %s\n", sym); \
        dlclose(dl); \
        return -1; \
    } \
} while (0)

    v->dl = dl;
    v->pw_init                  = (PwInitFn)dlsym(dl, "pw_init");
    v->pw_thread_loop_new       = (PwThreadLoopNewFn)dlsym(dl, "pw_thread_loop_new");
    v->pw_thread_loop_get_loop  = (PwThreadLoopGetLoopFn)dlsym(dl, "pw_thread_loop_get_loop");
    v->pw_thread_loop_start     = (PwThreadLoopStartFn)dlsym(dl, "pw_thread_loop_start");
    v->pw_thread_loop_stop      = (PwThreadLoopStopFn)dlsym(dl, "pw_thread_loop_stop");
    v->pw_thread_loop_destroy   = (PwThreadLoopDestroyFn)dlsym(dl, "pw_thread_loop_destroy");
    v->pw_thread_loop_lock      = (PwThreadLoopLockFn)dlsym(dl, "pw_thread_loop_lock");
    v->pw_thread_loop_unlock    = (PwThreadLoopUnlockFn)dlsym(dl, "pw_thread_loop_unlock");
    v->pw_properties_new        = (PwPropertiesNewFn)dlsym(dl, "pw_properties_new");
    v->pw_stream_new_simple     = (PwStreamNewSimpleFn)dlsym(dl, "pw_stream_new_simple");
    v->pw_stream_connect        = (PwStreamConnectFn)dlsym(dl, "pw_stream_connect");
    v->pw_stream_update_params  = (PwStreamUpdateParamsFn)dlsym(dl, "pw_stream_update_params");
    v->pw_stream_dequeue_buffer = (PwStreamDequeueBufferFn)dlsym(dl, "pw_stream_dequeue_buffer");
    v->pw_stream_queue_buffer   = (PwStreamQueueBufferFn)dlsym(dl, "pw_stream_queue_buffer");
    v->pw_stream_trigger_process= (PwStreamTriggerProcessFn)dlsym(dl, "pw_stream_trigger_process");
    v->pw_stream_destroy        = (PwStreamDestroyFn)dlsym(dl, "pw_stream_destroy");
#undef LOAD_SYM

    if (!v->pw_init || !v->pw_thread_loop_new || !v->pw_thread_loop_get_loop ||
        !v->pw_thread_loop_start || !v->pw_thread_loop_stop || !v->pw_thread_loop_destroy ||
        !v->pw_thread_loop_lock || !v->pw_thread_loop_unlock || !v->pw_properties_new ||
        !v->pw_stream_new_simple || !v->pw_stream_connect || !v->pw_stream_update_params ||
        !v->pw_stream_dequeue_buffer || !v->pw_stream_queue_buffer ||
        !v->pw_stream_trigger_process || !v->pw_stream_destroy) {
        fprintf(stderr, "pw_vcam: missing required libpipewire symbols\n");
        dlclose(dl);
        v->dl = NULL;
        return -1;
    }
    return 0;
}

/* =========================================================================
 * PipeWire Stream Callbacks
 * ========================================================================= */
static void on_state_changed(void *userdata, int old_state, int new_state, const char *error) {
    (void)old_state;
    PwVcam *v = (PwVcam *)userdata;
    if (error) {
        fprintf(stderr, "[pw_vcam] stream error: %s\n", error);
    }
    int active = (new_state == PW_STREAM_STATE_STREAMING) ? 1 : 0;
    pthread_mutex_lock(&v->mu);
    atomic_store_explicit(&v->streaming, active, memory_order_release);
    if (!active) {
        v->has_frame = 0;
    }
    pthread_cond_broadcast(&v->state_cv);
    pthread_mutex_unlock(&v->mu);
}

static void on_param_changed(void *userdata, uint32_t id, const void *param) {
    PwVcam *v = (PwVcam *)userdata;
    if (!param || id != SPA_PARAM_Format) return;

    /* Negotiate MemFd/MemPtr buffers sized to exact width * height * 4 */
    uint8_t pod_buf[512];
    PodWriter w = { pod_buf, sizeof(pod_buf), 0 };
    uint32_t obj = pod_obj_begin(&w, SPA_TYPE_OBJECT_ParamBuffers, SPA_PARAM_Buffers);
    pod_prop_int_range(&w, SPA_PARAM_BUFFERS_buffers, 4, 2, 8);
    pod_prop_int(&w, SPA_PARAM_BUFFERS_blocks, 1);
    pod_prop_int(&w, SPA_PARAM_BUFFERS_size, v->stride * v->height);
    pod_prop_int(&w, SPA_PARAM_BUFFERS_stride, v->stride);
    pod_prop_int(&w, SPA_PARAM_BUFFERS_align, 16);
    pod_prop_int(&w, SPA_PARAM_BUFFERS_dataType, (1 << SPA_DATA_MemFd) | (1 << SPA_DATA_MemPtr));
    pod_obj_end(&w, obj);

    const void *params[1] = { pod_buf };
    v->pw_stream_update_params(v->stream, params, 1);
}

static void on_process(void *userdata) {
    PwVcam *v = (PwVcam *)userdata;
    PwBuffer *b = v->pw_stream_dequeue_buffer(v->stream);
    if (!b) return;

    SpaBuffer *buf = b->buffer;
    if (buf && buf->n_datas > 0 && buf->datas[0].data) {
        SpaData *d = &buf->datas[0];
        uint32_t frame_bytes = (uint32_t)(v->stride * v->height);
        if (d->maxsize >= frame_bytes) {
            pthread_mutex_lock(&v->mu);
            if (v->has_frame && v->stage_fb) {
                memcpy(d->data, v->stage_fb, frame_bytes);
            } else {
                memset(d->data, 0, frame_bytes);
            }
            pthread_mutex_unlock(&v->mu);

            d->chunk->offset = 0;
            d->chunk->size   = frame_bytes;
            d->chunk->stride = v->stride;
            d->chunk->flags  = 0;
        }
    }
    v->pw_stream_queue_buffer(v->stream, b);
}

/* =========================================================================
 * Public API
 * ========================================================================= */
PwVcam *pw_vcam_create_named(const char *node_name, const char *desc, int width, int height, int fps) {
    if (width <= 0) width = 1280;
    if (height <= 0) height = 720;
    if (fps <= 0) fps = 30;
    if (!desc || !desc[0]) desc = "USB Camera";
    if (!node_name || !node_name[0]) node_name = "cam_overlay.uvc";

    PwVcam *v = (PwVcam *)calloc(1, sizeof(*v));
    if (!v) return NULL;

    v->width  = width;
    v->height = height;
    v->fps    = fps;
    v->stride = width * 4;
    atomic_init(&v->streaming, 0);
    pthread_mutex_init(&v->mu, NULL);
    pthread_cond_init(&v->state_cv, NULL);

    if (posix_memalign((void **)&v->stage_fb, 64, (size_t)v->stride * (size_t)v->height) != 0) {
        pw_vcam_destroy(v);
        return NULL;
    }
    memset(v->stage_fb, 0, (size_t)v->stride * (size_t)v->height);

    if (load_pipewire_lib(v) != 0) {
        pw_vcam_destroy(v);
        return NULL;
    }

    int argc = 0;
    char **argv = NULL;
    v->pw_init(&argc, &argv);

    v->loop = v->pw_thread_loop_new("cam-overlay-vcam", NULL);
    if (!v->loop) {
        fprintf(stderr, "pw_vcam: pw_thread_loop_new failed\n");
        pw_vcam_destroy(v);
        return NULL;
    }

    v->events.version       = PW_VERSION_STREAM_EVENTS;
    v->events.state_changed = on_state_changed;
    v->events.param_changed = on_param_changed;
    v->events.process       = on_process;

    v->pw_thread_loop_lock(v->loop);

    void *props = v->pw_properties_new(
        "media.type",       "Video",
        "media.category",   "Source",
        "media.role",       "Camera",
        "media.class",      "Video/Source",
        "node.name",        node_name,
        "node.description", desc,
        "node.nick",        desc,
        "priority.session", "1100",
        NULL
    );

    v->stream = v->pw_stream_new_simple(
        v->pw_thread_loop_get_loop(v->loop),
        desc, props, &v->events, v
    );
    if (!v->stream) {
        v->pw_thread_loop_unlock(v->loop);
        fprintf(stderr, "pw_vcam: pw_stream_new_simple failed\n");
        pw_vcam_destroy(v);
        return NULL;
    }

    uint8_t fmt_pod[512];
    PodWriter w = { fmt_pod, sizeof(fmt_pod), 0 };
    uint32_t obj = pod_obj_begin(&w, SPA_TYPE_OBJECT_Format, SPA_PARAM_EnumFormat);
    pod_prop_id(&w, SPA_FORMAT_mediaType, SPA_MEDIA_TYPE_video);
    pod_prop_id(&w, SPA_FORMAT_mediaSubtype, SPA_MEDIA_SUBTYPE_raw);
    pod_prop_id(&w, SPA_FORMAT_VIDEO_format, SPA_VIDEO_FORMAT_BGRA);
    pod_prop_rect(&w, SPA_FORMAT_VIDEO_size, (uint32_t)v->width, (uint32_t)v->height);
    pod_prop_frac(&w, SPA_FORMAT_VIDEO_framerate, (uint32_t)v->fps, 1u);
    pod_obj_end(&w, obj);

    const void *params[1] = { fmt_pod };
    int rc = v->pw_stream_connect(
        v->stream,
        PW_DIRECTION_OUTPUT,
        PW_ID_ANY,
        PW_STREAM_FLAG_DRIVER | PW_STREAM_FLAG_MAP_BUFFERS,
        params, 1
    );
    v->pw_thread_loop_unlock(v->loop);

    if (rc < 0) {
        fprintf(stderr, "pw_vcam: pw_stream_connect failed: %d\n", rc);
        pw_vcam_destroy(v);
        return NULL;
    }

    if (v->pw_thread_loop_start(v->loop) < 0) {
        fprintf(stderr, "pw_vcam: pw_thread_loop_start failed\n");
        pw_vcam_destroy(v);
        return NULL;
    }

    return v;
}

PwVcam *pw_vcam_create(const char *name, int width, int height, int fps) {
    return pw_vcam_create_named("cam_overlay.uvc", name, width, height, fps);
}

void pw_vcam_destroy(PwVcam *v) {
    if (!v) return;
    if (v->loop) {
        v->pw_thread_loop_stop(v->loop);
        if (v->stream) {
            v->pw_stream_destroy(v->stream);
            v->stream = NULL;
        }
        v->pw_thread_loop_destroy(v->loop);
        v->loop = NULL;
    }
    free(v->stage_fb);
    pthread_cond_destroy(&v->state_cv);
    pthread_mutex_destroy(&v->mu);
    if (v->dl) {
        dlclose(v->dl);
        v->dl = NULL;
    }
    free(v);
}

int pw_vcam_is_streaming(const PwVcam *v) {
    return v ? atomic_load_explicit(&v->streaming, memory_order_acquire) : 0;
}

int pw_vcam_wait_streaming(PwVcam *v, int timeout_ms) {
    if (!v) return 0;
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    ts.tv_sec  += timeout_ms / 1000;
    ts.tv_nsec += (long)(timeout_ms % 1000) * 1000000L;
    if (ts.tv_nsec >= 1000000000L) {
        ts.tv_sec++;
        ts.tv_nsec -= 1000000000L;
    }

    pthread_mutex_lock(&v->mu);
    while (!atomic_load_explicit(&v->streaming, memory_order_acquire)) {
        int rc = pthread_cond_timedwait(&v->state_cv, &v->mu, &ts);
        if (rc == ETIMEDOUT) break;
    }
    int active = atomic_load_explicit(&v->streaming, memory_order_acquire);
    pthread_mutex_unlock(&v->mu);
    return active;
}

static void blit_letterbox_xrgb(uint32_t *dst, int dw, int dh,
                                const uint32_t *src, int sw, int sh) {
    /* Compute aspect-preserving destination rectangle centered in dst. */
    int out_w, out_h;
    if ((int64_t)sw * dh >= (int64_t)dw * sh) {
        out_w = dw;
        out_h = (int)(((int64_t)sh * dw + sw / 2) / sw);
        if (out_h < 1) out_h = 1;
        if (out_h > dh) out_h = dh;
    } else {
        out_h = dh;
        out_w = (int)(((int64_t)sw * dh + sh / 2) / sh);
        if (out_w < 1) out_w = 1;
        if (out_w > dw) out_w = dw;
    }
    int off_x = (dw - out_w) / 2;
    int off_y = (dh - out_h) / 2;

    /* Fill opaque black background for any letterbox/pillarbox margins. */
    if (out_w != dw || out_h != dh) {
        size_t n = (size_t)dw * (size_t)dh;
        for (size_t i = 0; i < n; i++) dst[i] = 0xFF000000u;
    }

    for (int y = 0; y < out_h; y++) {
        int sy = (int)(((int64_t)y * sh) / out_h);
        const uint32_t *srow = src + (size_t)sy * (size_t)sw;
        uint32_t *drow = dst + (size_t)(off_y + y) * (size_t)dw + (size_t)off_x;
        for (int x = 0; x < out_w; x++) {
            int sx = (int)(((int64_t)x * sw) / out_w);
            drow[x] = srow[sx];
        }
    }
}

int pw_vcam_push_frame(PwVcam *v, const uint32_t *xrgb_pixels, int width, int height) {
    if (!v || !xrgb_pixels || width <= 0 || height <= 0) return -1;
    if (!atomic_load_explicit(&v->streaming, memory_order_acquire)) return 0;

    pthread_mutex_lock(&v->mu);
    if (!atomic_load_explicit(&v->streaming, memory_order_acquire)) {
        pthread_mutex_unlock(&v->mu);
        return 0;
    }
    if (width == v->width && height == v->height) {
        memcpy(v->stage_fb, xrgb_pixels, (size_t)v->stride * (size_t)v->height);
    } else {
        blit_letterbox_xrgb(v->stage_fb, v->width, v->height, xrgb_pixels, width, height);
    }
    v->has_frame = 1;
    pthread_mutex_unlock(&v->mu);

    v->pw_thread_loop_lock(v->loop);
    v->pw_stream_trigger_process(v->stream);
    v->pw_thread_loop_unlock(v->loop);
    return 0;
}
