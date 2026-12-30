#ifndef REINDEER_V4L2_CAM_H
#define REINDEER_V4L2_CAM_H

#include <stdint.h>
#include <stddef.h>
#include <stdatomic.h>
#include <pthread.h>

#ifdef __cplusplus
extern "C" {
#endif

#define V4L2_CAM_NUM_MMAP_BUFS 4

typedef struct {
    void  *start;
    size_t length;
} V4l2MmapBuf;

typedef struct {
    int          fd;
    char         dev_path[64];
    uint32_t     pixfmt;         /* V4L2_PIX_FMT_NV12 or V4L2_PIX_FMT_YUYV */
    int          width;
    int          height;
    int          bytesperline;
    int          sizeimage;

    V4l2MmapBuf  mmap_bufs[V4L2_CAM_NUM_MMAP_BUFS];
    int          num_mmap_bufs;

    /* Lock-free triple-buffered XRGB8888 latest-frame handoff */
    uint32_t    *slots[3];
    uint64_t     slot_seq[3];
    double       slot_ts[3];
    uint32_t     write_idx;      /* producer-only */
    uint32_t     read_idx;       /* consumer-only */
    _Atomic uint32_t shared_slot;/* bit 31 = new-frame flag, bits 0..1 = slot idx */
    _Atomic uint32_t frame_futex;/* low 32 bits of frames_captured for instant futex wakeup */
    _Atomic uint64_t frames_captured;
    _Atomic int      mirror;     /* 1 = horizontal mirror flip (selfie default) */
    _Atomic int      running;
    _Atomic int      thread_error;

    pthread_t    thread;
    int          thread_started;

    /* Optional dlopen'd libturbojpeg for full-30fps 720p/1080p MJPG webcams */
    void        *tj_dl;
    void        *tj_handle;
    int        (*tj_decompress2)(void *, const unsigned char *, unsigned long,
                                 unsigned char *, int, int, int, int, int);
    int        (*tj_get_error_code)(void *);
    int        (*tj_destroy)(void *);
} V4l2Cam;

typedef struct {
    float scale;
    int   pad_x;
    int   pad_y;
    int   new_w;
    int   new_h;
    int   src_w;
    int   src_h;
    int   dst_size;
} LetterboxInfo;

/*
 * Open V4L2 camera, negotiate NV12 (preferred) or YUYV at req_w x req_h,
 * map 4 MMAP buffers, and start the lock-free latest-frame capture thread.
 * - dev_path: e.g. "/dev/video0", "/dev/video1", or NULL to auto-probe video0 then video1.
 * - req_w / req_h: preferred resolution (e.g. 1280x720 or 640x480; <=0 defaults to 1280x720).
 * - mirror: 1 to horizontally mirror (natural selfie webcam), 0 for unmirrored.
 * Returns 0 on success, negative error code on failure.
 */
int  v4l2_cam_open(V4l2Cam *cam, const char *dev_path, int req_w, int req_h, int mirror);

/* Stop capture thread, stream off, unmap buffers, free slots, close fd. */
void v4l2_cam_close(V4l2Cam *cam);

/*
 * Lock-free acquisition of the freshest XRGB8888 framebuffer (width * height uint32_t).
 * Returns pointer owned by consumer until the next acquire call (or NULL if no frame yet).
 */
const uint32_t *v4l2_cam_acquire_latest(V4l2Cam *cam, uint64_t *out_seq, double *out_ts);

/*
 * Wait up to timeout_ms for a frame newer than `last_seq`, then acquire it.
 * Returns pointer to XRGB8888 buffer (or NULL on timeout/error).
 */
const uint32_t *v4l2_cam_wait_frame(V4l2Cam *cam, uint64_t last_seq, int timeout_ms,
                                    uint64_t *out_seq, double *out_ts);

/* Toggle horizontal mirror live (thread-safe). */
void v4l2_cam_set_mirror(V4l2Cam *cam, int mirror);

/* Human-readable 4CC string (e.g. "NV12", "YUYV") into caller's 5-byte buffer. */
void v4l2_pixfmt_to_str(uint32_t pixfmt, char out[5]);

/* =========================================================================
 * ARM NEON Color Conversion & Letterbox Kernels
 * ========================================================================= */

/* NV12 (Y plane + interleaved UV plane) -> XRGB8888 ([B,G,R,0xFF] LE). */
void nv12_to_xrgb8888_neon(const uint8_t *y_plane, int y_stride,
                           const uint8_t *uv_plane, int uv_stride,
                           uint32_t *dst_xrgb, int width, int height,
                           int mirror);

/* YUYV (4:2:2 packed Y0 U Y1 V) -> XRGB8888 ([B,G,R,0xFF] LE). */
void yuyv_to_xrgb8888_neon(const uint8_t *src_yuyv, int src_stride,
                           uint32_t *dst_xrgb, int width, int height,
                           int mirror);

/*
 * Fast NEON bilinear downscale + /255.0f from XRGB8888 directly into
 * planar RGB [3, dst_size, dst_size] __fp16 with gray (114/255) letterbox padding.
 */
void xrgb8888_to_letterbox_f16_nchw(const uint32_t *src_xrgb, int src_w, int src_h,
                                    __fp16 *dst_nchw, int dst_size,
                                    LetterboxInfo *out_info);

#ifdef __cplusplus
}
#endif

#endif /* REINDEER_V4L2_CAM_H */
