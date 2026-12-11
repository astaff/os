/* SPDX-License-Identifier: MIT */
#ifndef PW_ISP_NV12_OVERLAY_H
#define PW_ISP_NV12_OVERLAY_H

#include <stdbool.h>
#include <stdint.h>

typedef enum {
	NV12_OVERLAY_NONE     = 0,
	NV12_OVERLAY_REINDEER = 1,
	NV12_OVERLAY_SANTA    = 2,
	NV12_OVERLAY_STARS    = 3,
	NV12_OVERLAY_PELICAN  = 4,
} Nv12OverlayKind;

typedef struct Nv12Overlay Nv12Overlay;

/* Create overlay manager: loads SVGs only (does NOT open /dev/accel/accel0). */
Nv12Overlay *nv12_overlay_create(const char *asset_dir,
				 const char *mode_path,
				 const char *status_path,
				 const char *camera_label);

/* Unload ANE engine (if loaded), free sprites, and destroy overlay manager. */
void nv12_overlay_destroy(Nv12Overlay *ov);

/* Poll mode_path for changes; immediately unloads ANE if switched to NONE. */
bool nv12_overlay_poll_mode(Nv12Overlay *ov);

/* Current overlay mode. */
Nv12OverlayKind nv12_overlay_mode(const Nv12Overlay *ov);
const char *nv12_overlay_mode_name(Nv12OverlayKind k);

/* Explicitly unload H16 ANE programs and reset head tracker (call BEFORE closing ISP!). */
void nv12_overlay_unload(Nv12Overlay *ov);

/* Write JSON status file for the toolbar widget. */
void nv12_overlay_write_status(Nv12Overlay *ov, bool streaming, double fps);

/*
 * Apply active overlay in-place on a linear NV12 frame (Rec.709 limited range).
 * No-op when mode == NONE. Lazily loads H16 ANE on first active call (must be
 * called AFTER apple-isp has already attached its ANE peer endpoint).
 */
void nv12_overlay_apply(Nv12Overlay *ov,
			uint8_t *y_plane, uint8_t *uv_plane,
			int width, int height, int stride);

#endif /* PW_ISP_NV12_OVERLAY_H */
