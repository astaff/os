#ifndef REINDEER_ANE_POSE_ENGINE_H
#define REINDEER_ANE_POSE_ENGINE_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef enum {
    ANE_MODE_HYBRID = 0, /* Auto-dispatch heavy ops -> H16 ANE, small ops -> M4 NEON FP16FML */
    ANE_MODE_ANE    = 1, /* 100% Apple H16 ANE (with Lazy Pose26 Scale Pruning) */
    ANE_MODE_NEON   = 2, /* 100% M4 Max NEON FP16FML (zero /dev/accel/accel0 opens) */
} AneBackendMode;

typedef struct {
    AneBackendMode mode;         /* default: ANE_MODE_HYBRID */
    int            num_threads;  /* NEON P-core threads (default: 4, range 1..12) */
    int            fp16_acc;     /* 0 = exact FP32-acc FP16FML (default), 1 = native FP16 FMA */
    int            lazy_prune;   /* 1 = exact Pose26 scale pruning (default), 0 = disabled */
    const char    *weights_path; /* optional .fp16 sidecar path (NULL = auto-discover) */
} AnePoseConfig;

typedef struct {
    float x1, y1, x2, y2;    /* in model input coords [0..img_size] */
    float score;
    float kpts[17][3];       /* x, y, conf in model input coords */
    /* Derived head pose for antler placement */
    int   has_head;
    float head_cx, head_cy;  /* forehead/crown anchor */
    float head_w;            /* head width in pixels */
    float roll_rad;          /* head tilt angle in radians */
} AneHeadPose;

typedef struct {
    double total_us;
    double ane_ioctl_us;
    double neon_us;
    double im2col_us;
    double glue_us;
    double attn_us;
    double post_us;
    int    used_dmabuf;
    int    ane_ops_run;
    int    neon_ops_run;
    int    ops_skipped;
} AneInferTiming;

typedef struct AnePoseEngine AnePoseEngine;

/* Fill `cfg` with recommended lightning-fast defaults (Hybrid, 4T, FP32-acc, lazy prune). */
void ane_pose_default_config(AnePoseConfig *cfg);

/*
 * Initialize YOLO26n-pose engine with explicit backend configuration.
 * Passing cfg == NULL uses ane_pose_default_config().
 */
AnePoseEngine *ane_pose_init_ex(const char *bundle_path, const AnePoseConfig *cfg);

/* Backwards-compatible initializer using default config. */
AnePoseEngine *ane_pose_init(const char *bundle_path);

/* Free all kernel resources, worker threads, and buffers. */
void ane_pose_destroy(AnePoseEngine *eng);

/* Query loaded bundle metadata and active backend summary. */
uint32_t    ane_pose_img_size(const AnePoseEngine *eng);
int         ane_pose_uses_dmabuf(const AnePoseEngine *eng);
int         ane_pose_num_ane_ops(const AnePoseEngine *eng);
int         ane_pose_num_neon_ops(const AnePoseEngine *eng);
const char *ane_pose_mode_name(const AnePoseEngine *eng);

/*
 * Return pointer to the engine's persistent contiguous FP16 input buffer
 * of shape [3, img_size, img_size] (RGB in [0, 1], stored as IEEE binary16
 * uint16_t elements, row stride = img_size).
 */
uint16_t *ane_pose_get_input_buf(AnePoseEngine *eng,
                                 uint32_t *out_h,
                                 uint32_t *out_w,
                                 uint32_t *out_row_elems);

/*
 * Run one full YOLO26n-pose forward pass (zero heap allocs).
 * Returns number of detected persons (>= 0), or -1 on fatal error.
 */
int ane_pose_infer(AnePoseEngine *eng,
                   const uint16_t *input_nchw_f16,
                   float conf_thresh,
                   AneHeadPose *out_poses,
                   int max_poses,
                   AneInferTiming *out_timing);

/* Compute derived head pose fields (has_head, head_cx/cy, head_w, roll_rad) from kpts. */
void ane_pose_compute_head_geometry(AneHeadPose *p);

#ifdef __cplusplus
}
#endif

#endif /* REINDEER_ANE_POSE_ENGINE_H */
