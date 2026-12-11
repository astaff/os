#ifndef CAM_OVERLAY_PW_VCAM_H
#define CAM_OVERLAY_PW_VCAM_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct PwVcam PwVcam;

/*
 * Create a native PipeWire Virtual Camera (media.class=Video/Source,
 * media.role=Camera) streaming BGRA/BGRx at width x height @ fps.
 * - node_name: unique PipeWire node.name (e.g. "cam_overlay.uvc_video1").
 * - desc: human-readable display name shown in apps (node.description / node.nick).
 */
PwVcam *pw_vcam_create_named(const char *node_name, const char *desc, int width, int height, int fps);

/* Convenience wrapper with default node_name. */
PwVcam *pw_vcam_create(const char *name, int width, int height, int fps);

/* Stop PipeWire thread loop, destroy stream, and free resources. */
void pw_vcam_destroy(PwVcam *vcam);

/* Returns 1 while a client (browser/OBS/portal) is actively streaming, 0 when idle. */
int pw_vcam_is_streaming(const PwVcam *vcam);

/* Block up to timeout_ms waiting for streaming state to become 1 (returns 1 if streaming, 0 on timeout). */
int pw_vcam_wait_streaming(PwVcam *vcam, int timeout_ms);

/* Push one width x height XRGB8888 ([B,G,R,X] LE) frame to PipeWire subscribers. */
int pw_vcam_push_frame(PwVcam *vcam, const uint32_t *xrgb_pixels, int width, int height);

#ifdef __cplusplus
}
#endif

#endif /* CAM_OVERLAY_PW_VCAM_H */
