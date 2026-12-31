/* SPDX-License-Identifier: MIT */
/*
 * pw-isp-dewarp: Zero-copy DMA-BUF + single-pass Vulkan Compute Shader
 * (NV12 -> NV12) PipeWire factory lens-dewarp daemon for Apple Silicon
 * ultra-wide Center Stage cameras (J616c / M4 Max / Honeykrisp AGX3).
 *
 * Pipeline:
 *   V4L2 (/dev/video0 NV12, VIDIOC_EXPBUF DMA-BUF)
 *     -> Vulkan VK_EXT_external_memory_dma_buf + DRM_FORMAT_MOD_LINEAR
 *        (R8_UNORM Y + R8G8_UNORM UV, hardware bilinear sampling)
 *     -> Single-pass GLSL compute shader evaluating Apple 0x7002 factory
 *        8-term even radial distortion polynomial directly in sensor mm
 *     -> Vulkan exportable linear NV12 DMA-BUF (64B-aligned stride)
 *     -> PipeWire SPA_DATA_DmaBuf (0 CPU copies!) or SPA_DATA_MemFd fallback
 */
#define _GNU_SOURCE
#include "vk_dewarp.h"

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <getopt.h>
#include <limits.h>
#include <linux/videodev2.h>
#include <math.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#include <pipewire/pipewire.h>
#include <spa/param/buffers.h>
#include <spa/param/video/format-utils.h>
#include <spa/pod/builder.h>

#define V4L2_BUFS 4u

struct v4l2_dmabuf_slot {
	int dmabuf_fd;
	size_t length;
	struct vk_in_buf vk_in;
};

struct pw_out_slot {
	bool is_dmabuf;
	bool removed;
	int refcount;

	struct vk_out_buf vk_out;

	int memfd;
	void *memfd_ptr;
	size_t memfd_size;
	uint32_t width;
	uint32_t height;
	uint32_t stride;
};

struct app_state {
	const char *req_video_dev; /* NULL = auto-discover apple-isp capture node */
	char video_dev[64];
	const char *node_desc;
	const char *config_path;
	const char *dist_path;

	uint32_t req_in_w, req_in_h; /* 0 = auto (prefer active_w x active_h, else 1920x1080) */
	uint32_t in_w, in_h, fps;
	uint32_t out_w, out_h, out_stride;
	bool verbose;

	struct isp_lens_calib calib;
	struct sensor_crop crop;
	double base_span_x_mm;
	struct dewarp_config cfg;
	struct vk_dewarp_push pc;
	time_t cfg_mtime;

	/* Vulkan context (protected by vk_mtx for cross-thread buffer lifecycle) */
	pthread_mutex_t vk_mtx;
	struct vk_dewarp_ctx vk;
	struct vk_out_buf shm_scratch; /* reusable GPU output for MemFd SHM fallback */

	/* PipeWire state */
	struct pw_thread_loop *loop;
	struct pw_context *ctx;
	struct pw_core *core;
	struct pw_stream *stream;
	struct spa_hook listener;
	bool use_dmabuf;

	atomic_bool quit;
	atomic_bool streaming;
	atomic_int exit_rc;
	pthread_t worker;
	bool worker_started;

	/* V4L2 state (owned exclusively by worker_fn or bench) */
	int v4l2_fd;
	uint32_t v4l2_stride;
	size_t v4l2_sizeimage;
	struct v4l2_dmabuf_slot vbufs[V4L2_BUFS];
	uint32_t n_vbufs;
};

static struct app_state *g_app = NULL;

static void on_sig(int sig)
{
	(void)sig;
	if (g_app)
		atomic_store(&g_app->quit, true);
}

static double now_ms(void)
{
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (double)ts.tv_sec * 1e3 + (double)ts.tv_nsec * 1e-6;
}

static int xioctl(int fd, unsigned long req, void *arg)
{
	int r;
	do {
		r = ioctl(fd, req, arg);
	} while (r == -1 && errno == EINTR);
	return r;
}

/* ── Live config reload ────────────────────────────────────────────────── */

static bool load_config_file(const char *path, struct dewarp_config *cfg, time_t *mtime_out)
{
	if (!path || !path[0])
		return false;
	struct stat st;
	if (stat(path, &st) != 0)
		return false;
	if (mtime_out && *mtime_out == st.st_mtime)
		return false;

	FILE *f = fopen(path, "r");
	if (!f)
		return false;

	struct dewarp_config nc = *cfg;
	char line[256];
	while (fgets(line, sizeof(line), f)) {
		char *s = line;
		while (*s == ' ' || *s == '\t') s++;
		if (*s == '#' || *s == '\n' || *s == '\0')
			continue;
		char key[64];
		double val = 0.0;
		if (sscanf(s, "%63[^= \t] = %lf", key, &val) == 2) {
			if (strcmp(key, "zoom") == 0) nc.zoom = val;
			else if (strcmp(key, "pan_x") == 0) nc.pan_x = val;
			else if (strcmp(key, "pan_y") == 0) nc.pan_y = val;
			else if (strcmp(key, "bypass") == 0) nc.bypass = (val != 0.0);
			else if (strcmp(key, "flip_h") == 0) nc.flip_h = (val != 0.0);
		}
	}
	fclose(f);

	if (!isfinite(nc.zoom) || nc.zoom < 1.0) nc.zoom = 1.0;
	if (nc.zoom > 8.0) nc.zoom = 8.0;
	if (!isfinite(nc.pan_x)) nc.pan_x = 0.0;
	if (!isfinite(nc.pan_y)) nc.pan_y = 0.0;
	if (nc.pan_x < -1.0) nc.pan_x = -1.0;
	if (nc.pan_x >  1.0) nc.pan_x =  1.0;
	if (nc.pan_y < -1.0) nc.pan_y = -1.0;
	if (nc.pan_y >  1.0) nc.pan_y =  1.0;

	*cfg = nc;
	if (mtime_out)
		*mtime_out = st.st_mtime;
	return true;
}

static void refresh_geometry_locked(struct app_state *app)
{
	if (app->in_w == 0 || app->in_h == 0 || app->out_w == 0 || app->out_h == 0)
		return;
	app->crop = isp_sensor_crop_for_mode(&app->calib, app->in_w, app->in_h);
	app->base_span_x_mm = isp_solve_base_span_x_mm(&app->calib, &app->crop,
						       app->out_w, app->out_h);
	isp_build_push_constants(&app->pc, &app->calib, &app->crop,
				 app->base_span_x_mm, app->out_w, app->out_h, &app->cfg);
	vk_dewarp_reset_history(&app->vk);
}

/* ── V4L2 capture + DMA-BUF export ─────────────────────────────────────── */

static bool v4l2_has_framesize(int fd, uint32_t pixfmt, uint32_t w, uint32_t h)
{
	struct v4l2_frmsizeenum fse;
	memset(&fse, 0, sizeof(fse));
	fse.pixel_format = pixfmt;
	for (fse.index = 0; xioctl(fd, VIDIOC_ENUM_FRAMESIZES, &fse) == 0; fse.index++) {
		if (fse.type == V4L2_FRMSIZE_TYPE_DISCRETE) {
			if (fse.discrete.width == w && fse.discrete.height == h)
				return true;
		} else if (fse.type == V4L2_FRMSIZE_TYPE_STEPWISE ||
			   fse.type == V4L2_FRMSIZE_TYPE_CONTINUOUS) {
			if (w >= fse.stepwise.min_width && w <= fse.stepwise.max_width &&
			    h >= fse.stepwise.min_height && h <= fse.stepwise.max_height)
				return true;
		}
	}
	return false;
}

static void v4l2_close_dev(struct app_state *app)
{
	if (app->v4l2_fd < 0)
		return;
	enum v4l2_buf_type type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
	xioctl(app->v4l2_fd, VIDIOC_STREAMOFF, &type);

	pthread_mutex_lock(&app->vk_mtx);
	if (app->vk.dev)
		vkDeviceWaitIdle(app->vk.dev);
	for (uint32_t i = 0; i < app->n_vbufs; i++) {
		vk_dewarp_free_in(&app->vk, &app->vbufs[i].vk_in);
		if (app->vbufs[i].dmabuf_fd >= 0) {
			close(app->vbufs[i].dmabuf_fd);
			app->vbufs[i].dmabuf_fd = -1;
		}
	}
	pthread_mutex_unlock(&app->vk_mtx);

	app->n_vbufs = 0;
	close(app->v4l2_fd);
	app->v4l2_fd = -1;
}

static int resolve_apple_isp_dev(char *out, size_t out_sz)
{
	DIR *dir = opendir("/sys/class/video4linux");
	if (!dir)
		return -errno;

	int best_num = INT_MAX;
	struct dirent *ent;
	while ((ent = readdir(dir)) != NULL) {
		if (strncmp(ent->d_name, "video", 5) != 0)
			continue;
		char *end = NULL;
		long num = strtol(ent->d_name + 5, &end, 10);
		if (!end || *end != '\0' || num < 0 || num >= INT_MAX)
			continue;

		char name_path[256];
		snprintf(name_path, sizeof(name_path),
			 "/sys/class/video4linux/%s/name", ent->d_name);
		FILE *nf = fopen(name_path, "r");
		if (!nf)
			continue;
		char name[64] = { 0 };
		bool match = (fgets(name, sizeof(name), nf) != NULL);
		fclose(nf);
		if (!match)
			continue;
		name[strcspn(name, "\r\n")] = '\0';
		if (strcmp(name, "apple-isp") != 0)
			continue;

		char dev_path[64];
		snprintf(dev_path, sizeof(dev_path), "/dev/%s", ent->d_name);
		int fd = open(dev_path, O_RDWR | O_NONBLOCK | O_CLOEXEC);
		if (fd < 0)
			continue;
		struct v4l2_capability cap;
		memset(&cap, 0, sizeof(cap));
		bool is_cap = false;
		if (xioctl(fd, VIDIOC_QUERYCAP, &cap) == 0) {
			uint32_t caps = (cap.capabilities & V4L2_CAP_DEVICE_CAPS)
				? cap.device_caps
				: cap.capabilities;
			is_cap = (caps & V4L2_CAP_VIDEO_CAPTURE) != 0;
		}
		close(fd);
		if (is_cap && (int)num < best_num) {
			best_num = (int)num;
			snprintf(out, out_sz, "%s", dev_path);
		}
	}
	closedir(dir);
	return best_num < INT_MAX ? 0 : -ENOENT;
}

static int v4l2_open_dev(struct app_state *app)
{
	for (uint32_t i = 0; i < V4L2_BUFS; i++)
		app->vbufs[i].dmabuf_fd = -1;

	if (app->req_video_dev && app->req_video_dev[0]) {
		snprintf(app->video_dev, sizeof(app->video_dev), "%s", app->req_video_dev);
	} else if (resolve_apple_isp_dev(app->video_dev, sizeof(app->video_dev)) < 0) {
		fprintf(stderr, "pw-isp-dewarp: no apple-isp V4L2 capture node found\n");
		return -ENOENT;
	}

	app->v4l2_fd = open(app->video_dev, O_RDWR | O_NONBLOCK | O_CLOEXEC);
	if (app->v4l2_fd < 0) {
		fprintf(stderr, "pw-isp-dewarp: open(%s): %s\n", app->video_dev, strerror(errno));
		return -errno;
	}

	/* Re-try sysfs distortion calibration if pw-isp-dewarp started before
	 * modular apple_isp finished probing 580000000.isp. */
	if (!app->calib.from_sysfs) {
		pthread_mutex_lock(&app->vk_mtx);
		isp_lens_calib_load(&app->calib, app->dist_path);
		pthread_mutex_unlock(&app->vk_mtx);
	}

	uint32_t want_w = app->req_in_w;
	uint32_t want_h = app->req_in_h;
	if (want_w == 0 || want_h == 0) {
		if (v4l2_has_framesize(app->v4l2_fd, V4L2_PIX_FMT_NV12,
				       app->calib.active_w, app->calib.active_h)) {
			want_w = app->calib.active_w;
			want_h = app->calib.active_h;
		} else {
			want_w = 1920u;
			want_h = 1080u;
		}
	}

	struct v4l2_format fmt;
	memset(&fmt, 0, sizeof(fmt));
	fmt.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
	fmt.fmt.pix.width = want_w;
	fmt.fmt.pix.height = want_h;
	fmt.fmt.pix.pixelformat = V4L2_PIX_FMT_NV12;
	fmt.fmt.pix.field = V4L2_FIELD_NONE;
	if (xioctl(app->v4l2_fd, VIDIOC_S_FMT, &fmt) < 0) {
		fprintf(stderr, "pw-isp-dewarp: VIDIOC_S_FMT(%ux%u NV12): %s\n",
			want_w, want_h, strerror(errno));
		goto err;
	}
	if (fmt.fmt.pix.pixelformat != V4L2_PIX_FMT_NV12) {
		fprintf(stderr, "pw-isp-dewarp: V4L2 returned non-NV12 pixfmt 0x%08x\n",
			fmt.fmt.pix.pixelformat);
		goto err;
	}

	app->in_w = fmt.fmt.pix.width;
	app->in_h = fmt.fmt.pix.height;
	app->v4l2_stride = fmt.fmt.pix.bytesperline ? fmt.fmt.pix.bytesperline : app->in_w;
	app->v4l2_sizeimage = fmt.fmt.pix.sizeimage;

	struct v4l2_streamparm sp;
	memset(&sp, 0, sizeof(sp));
	sp.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
	sp.parm.capture.timeperframe.numerator = 1;
	sp.parm.capture.timeperframe.denominator = app->fps;
	xioctl(app->v4l2_fd, VIDIOC_S_PARM, &sp);

	struct v4l2_requestbuffers req;
	memset(&req, 0, sizeof(req));
	req.count = V4L2_BUFS;
	req.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
	req.memory = V4L2_MEMORY_MMAP;
	if (xioctl(app->v4l2_fd, VIDIOC_REQBUFS, &req) < 0 || req.count < 2) {
		fprintf(stderr, "pw-isp-dewarp: VIDIOC_REQBUFS: %s\n", strerror(errno));
		goto err;
	}
	app->n_vbufs = req.count > V4L2_BUFS ? V4L2_BUFS : req.count;

	for (uint32_t i = 0; i < app->n_vbufs; i++) {
		struct v4l2_buffer buf;
		memset(&buf, 0, sizeof(buf));
		buf.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
		buf.memory = V4L2_MEMORY_MMAP;
		buf.index = i;
		if (xioctl(app->v4l2_fd, VIDIOC_QUERYBUF, &buf) < 0) {
			fprintf(stderr, "pw-isp-dewarp: VIDIOC_QUERYBUF[%u]: %s\n", i, strerror(errno));
			goto err;
		}
		app->vbufs[i].length = buf.length;

		struct v4l2_exportbuffer eb;
		memset(&eb, 0, sizeof(eb));
		eb.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
		eb.index = i;
		eb.plane = 0;
		eb.flags = O_CLOEXEC | O_RDONLY;
		if (xioctl(app->v4l2_fd, VIDIOC_EXPBUF, &eb) < 0) {
			eb.flags = O_CLOEXEC | O_RDWR;
			if (xioctl(app->v4l2_fd, VIDIOC_EXPBUF, &eb) < 0) {
				fprintf(stderr, "pw-isp-dewarp: VIDIOC_EXPBUF[%u]: %s\n",
					i, strerror(errno));
				goto err;
			}
		}
		app->vbufs[i].dmabuf_fd = eb.fd;

		pthread_mutex_lock(&app->vk_mtx);
		int rc = vk_dewarp_import_in(&app->vk, &app->vbufs[i].vk_in,
					     eb.fd, app->in_w, app->in_h,
					     app->v4l2_stride, buf.length);
		pthread_mutex_unlock(&app->vk_mtx);
		if (rc < 0)
			goto err;

		if (xioctl(app->v4l2_fd, VIDIOC_QBUF, &buf) < 0) {
			fprintf(stderr, "pw-isp-dewarp: VIDIOC_QBUF[%u]: %s\n", i, strerror(errno));
			goto err;
		}
	}

	enum v4l2_buf_type type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
	if (xioctl(app->v4l2_fd, VIDIOC_STREAMON, &type) < 0) {
		fprintf(stderr, "pw-isp-dewarp: VIDIOC_STREAMON: %s\n", strerror(errno));
		goto err;
	}

	pthread_mutex_lock(&app->vk_mtx);
	refresh_geometry_locked(app);
	pthread_mutex_unlock(&app->vk_mtx);

	fprintf(stderr,
		"pw-isp-dewarp: V4L2 %s %ux%u (stride=%u, crop=%.0f,%.0f %.0fx%.0f) -> %ux%u "
		"(span=%.4f mm, HFOV=%.1f deg, zoom=%.2f, %s)\n",
		app->video_dev, app->in_w, app->in_h, app->v4l2_stride,
		app->crop.x, app->crop.y, app->crop.w, app->crop.h,
		app->out_w, app->out_h,
		app->base_span_x_mm,
		2.0 * atan((0.5 * app->base_span_x_mm / app->cfg.zoom) / app->calib.fx_mm) * 180.0 / M_PI,
		app->cfg.zoom,
		app->use_dmabuf ? "DMA-BUF zero-copy" : "MemFd");
	return 0;

err:
	v4l2_close_dev(app);
	return -EIO;
}

/* ── PipeWire output buffer lifecycle ──────────────────────────────────── */

static void slot_destroy_locked(struct app_state *app, struct pw_out_slot *slot)
{
	if (!slot)
		return;
	if (slot->is_dmabuf) {
		if (app->vk.dev)
			vkDeviceWaitIdle(app->vk.dev);
		vk_dewarp_free_out(&app->vk, &slot->vk_out);
	} else {
		if (slot->memfd_ptr && slot->memfd_ptr != MAP_FAILED)
			munmap(slot->memfd_ptr, slot->memfd_size);
		if (slot->memfd >= 0)
			close(slot->memfd);
	}
	free(slot);
}

static int ensure_shm_scratch_locked(struct app_state *app, uint32_t w, uint32_t h)
{
	if (app->shm_scratch.mem != VK_NULL_HANDLE &&
	    app->shm_scratch.width == w && app->shm_scratch.height == h)
		return 0;

	if (app->shm_scratch.mem != VK_NULL_HANDLE) {
		vkDeviceWaitIdle(app->vk.dev);
		vk_dewarp_free_out(&app->vk, &app->shm_scratch);
	}
	return vk_dewarp_alloc_out(&app->vk, &app->shm_scratch, w, h);
}

static void on_add_buffer(void *userdata, struct pw_buffer *pw_b)
{
	struct app_state *app = userdata;
	struct spa_buffer *sb = pw_b->buffer;
	if (!sb || sb->n_datas < 1)
		return;

	struct pw_out_slot *slot = calloc(1, sizeof(*slot));
	if (!slot)
		return;
	slot->refcount = 1;
	slot->memfd = -1;
	slot->vk_out.dmabuf_fd = -1;
	slot->is_dmabuf = app->use_dmabuf;
	slot->width = app->out_w;
	slot->height = app->out_h;
	slot->stride = app->out_stride;

	struct spa_data *d = &sb->datas[0];

	if (slot->is_dmabuf) {
		pthread_mutex_lock(&app->vk_mtx);
		int rc = vk_dewarp_alloc_out(&app->vk, &slot->vk_out, slot->width, slot->height);
		pthread_mutex_unlock(&app->vk_mtx);
		if (rc < 0) {
			free(slot);
			return;
		}
		d->type = SPA_DATA_DmaBuf;
		d->flags = SPA_DATA_FLAG_READABLE;
		d->fd = slot->vk_out.dmabuf_fd;
		d->mapoffset = 0;
		d->maxsize = (uint32_t)slot->vk_out.size;
		d->data = NULL;
	} else {
		size_t sz = (size_t)slot->stride * slot->height * 3u / 2u;
		int fd = memfd_create("pw-isp-dewarp", MFD_CLOEXEC);
		if (fd < 0 || ftruncate(fd, (off_t)sz) < 0) {
			if (fd >= 0) close(fd);
			free(slot);
			return;
		}
		void *ptr = mmap(NULL, sz, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
		if (ptr == MAP_FAILED) {
			close(fd);
			free(slot);
			return;
		}
		slot->memfd = fd;
		slot->memfd_ptr = ptr;
		slot->memfd_size = sz;

		d->type = SPA_DATA_MemFd;
		d->flags = SPA_DATA_FLAG_READWRITE;
		d->fd = fd;
		d->mapoffset = 0;
		d->maxsize = (uint32_t)sz;
		d->data = ptr;
	}

	pw_b->user_data = slot;
}

static void on_remove_buffer(void *userdata, struct pw_buffer *pw_b)
{
	struct app_state *app = userdata;
	struct pw_out_slot *slot = pw_b->user_data;
	pw_b->user_data = NULL;
	if (!slot)
		return;

	pthread_mutex_lock(&app->vk_mtx);
	slot->removed = true;
	if (--slot->refcount == 0)
		slot_destroy_locked(app, slot);
	pthread_mutex_unlock(&app->vk_mtx);
}

static void on_state_changed(void *userdata, enum pw_stream_state old,
			     enum pw_stream_state state, const char *error)
{
	struct app_state *app = userdata;
	(void)old;
	if (error)
		fprintf(stderr, "pw-isp-dewarp: stream error: %s\n", error);
	atomic_store(&app->streaming, state == PW_STREAM_STATE_STREAMING);
}

static void on_param_changed(void *userdata, uint32_t id, const struct spa_pod *param)
{
	struct app_state *app = userdata;
	if (!param || id != SPA_PARAM_Format)
		return;

	struct spa_video_info_raw info;
	memset(&info, 0, sizeof(info));
	if (spa_format_video_raw_parse(param, &info) < 0)
		return;

	if (info.size.width > 0 && info.size.height > 0) {
		app->out_w = info.size.width & ~1u;
		app->out_h = info.size.height & ~1u;
	}
	app->out_stride = align_up_u32(app->out_w, 64u);

	const struct spa_pod_prop *mod_prop =
		spa_pod_find_prop(param, NULL, SPA_FORMAT_VIDEO_modifier);
	app->use_dmabuf = (mod_prop != NULL) &&
			  ((info.flags & SPA_VIDEO_FLAG_MODIFIER) != 0) &&
			  (info.modifier == DRM_FORMAT_MOD_LINEAR);

	pthread_mutex_lock(&app->vk_mtx);
	refresh_geometry_locked(app);
	pthread_mutex_unlock(&app->vk_mtx);

	uint32_t frame_bytes = app->out_stride * app->out_h * 3u / 2u;
	uint32_t data_types = app->use_dmabuf
		? (1u << SPA_DATA_DmaBuf)
		: (1u << SPA_DATA_MemFd);

	fprintf(stderr, "pw-isp-dewarp: negotiated %ux%u NV12 stride=%u mode=%s\n",
		app->out_w, app->out_h, app->out_stride,
		app->use_dmabuf ? "SPA_DATA_DmaBuf (linear zero-copy)" : "SPA_DATA_MemFd");

	uint8_t buf[512];
	struct spa_pod_builder b = SPA_POD_BUILDER_INIT(buf, sizeof(buf));
	const struct spa_pod *params[1];
	params[0] = spa_pod_builder_add_object(
		&b, SPA_TYPE_OBJECT_ParamBuffers, SPA_PARAM_Buffers,
		SPA_PARAM_BUFFERS_buffers, SPA_POD_CHOICE_RANGE_Int(4, 2, 8),
		SPA_PARAM_BUFFERS_blocks, SPA_POD_Int(1),
		SPA_PARAM_BUFFERS_size, SPA_POD_Int((int32_t)frame_bytes),
		SPA_PARAM_BUFFERS_stride, SPA_POD_Int((int32_t)app->out_stride),
		SPA_PARAM_BUFFERS_align, SPA_POD_Int(64),
		SPA_PARAM_BUFFERS_dataType, SPA_POD_CHOICE_FLAGS_Int((int32_t)data_types));

	pw_stream_update_params(app->stream, params, 1);
}

static const struct pw_stream_events stream_events = {
	PW_VERSION_STREAM_EVENTS,
	.state_changed = on_state_changed,
	.param_changed = on_param_changed,
	.add_buffer = on_add_buffer,
	.remove_buffer = on_remove_buffer,
};

/* ── Daemon capture + GPU dispatch thread ──────────────────────────────── */

static void *worker_fn(void *arg)
{
	struct app_state *app = arg;
	uint64_t fnum = 0;
	uint32_t vk_err_streak = 0;

	while (!atomic_load(&app->quit)) {
		if (!atomic_load(&app->streaming)) {
			if (app->v4l2_fd >= 0) {
				fprintf(stderr, "pw-isp-dewarp: client disconnected, closing %s\n",
					app->video_dev);
				v4l2_close_dev(app);
			}
			usleep(20000);
			continue;
		}

		if (app->v4l2_fd < 0) {
			load_config_file(app->config_path, &app->cfg, &app->cfg_mtime);
			if (v4l2_open_dev(app) < 0) {
				usleep(250000);
				continue;
			}
			fnum = 0;
		}

		if ((fnum % 15u) == 0) {
			if (load_config_file(app->config_path, &app->cfg, &app->cfg_mtime)) {
				pthread_mutex_lock(&app->vk_mtx);
				refresh_geometry_locked(app);
				pthread_mutex_unlock(&app->vk_mtx);
				fprintf(stderr,
					"pw-isp-dewarp: reloaded config zoom=%.2f pan=(%.2f,%.2f) bypass=%d flip_h=%d\n",
					app->cfg.zoom, app->cfg.pan_x, app->cfg.pan_y,
					app->cfg.bypass, app->cfg.flip_h);
			}
		}

		struct pollfd pfd = { .fd = app->v4l2_fd, .events = POLLIN };
		int pr = poll(&pfd, 1, 100);
		if (pr <= 0)
			continue;

		struct v4l2_buffer vbuf;
		memset(&vbuf, 0, sizeof(vbuf));
		vbuf.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
		vbuf.memory = V4L2_MEMORY_MMAP;
		if (xioctl(app->v4l2_fd, VIDIOC_DQBUF, &vbuf) < 0) {
			if (errno == EAGAIN)
				continue;
			v4l2_close_dev(app);
			continue;
		}

		/* Dequeue PipeWire buffer and take a reference on its slot */
		struct pw_buffer *pw_b = NULL;
		struct pw_out_slot *slot = NULL;

		pw_thread_loop_lock(app->loop);
		pw_b = pw_stream_dequeue_buffer(app->stream);
		if (pw_b) {
			pthread_mutex_lock(&app->vk_mtx);
			slot = pw_b->user_data;
			if (slot && !slot->removed)
				slot->refcount++;
			else
				slot = NULL;
			pthread_mutex_unlock(&app->vk_mtx);
		}
		pw_thread_loop_unlock(app->loop);

		if (pw_b && slot) {
			double t0 = 0.0, gpu_ms = -1.0;
			bool log_this = app->verbose && (fnum % 60u == 0);
			if (log_this)
				t0 = now_ms();

			pthread_mutex_lock(&app->vk_mtx);
			int rc = -EIO;
			if (!slot->removed) {
				if (slot->is_dmabuf) {
					rc = vk_dewarp_dispatch(&app->vk,
								&app->vbufs[vbuf.index].vk_in,
								&slot->vk_out,
								&app->pc,
								log_this ? &gpu_ms : NULL);
				} else {
					rc = ensure_shm_scratch_locked(app, slot->width, slot->height);
					if (rc == 0) {
						rc = vk_dewarp_dispatch(&app->vk,
									&app->vbufs[vbuf.index].vk_in,
									&app->shm_scratch,
									&app->pc,
									log_this ? &gpu_ms : NULL);
						if (rc == 0) {
							memcpy(slot->memfd_ptr,
							       app->shm_scratch.mapped,
							       slot->memfd_size);
						}
					}
				}
			}
			pthread_mutex_unlock(&app->vk_mtx);

			if (log_this && rc == 0) {
				double wall = now_ms() - t0;
				fprintf(stderr,
					"pw-isp-dewarp: frame %llu wall=%.3f ms gpu=%.3f ms (%s)\n",
					(unsigned long long)fnum, wall, gpu_ms,
					slot->is_dmabuf ? "dmabuf" : "memfd");
			}

			/* Re-acquire loop lock, commit chunk metadata if still live, and drop ref */
			pw_thread_loop_lock(app->loop);
			pthread_mutex_lock(&app->vk_mtx);
			bool alive = !slot->removed;
			if (alive && rc == 0) {
				struct spa_data *d = &pw_b->buffer->datas[0];
				uint32_t sz = slot->is_dmabuf ? (uint32_t)slot->vk_out.size
							      : (uint32_t)slot->memfd_size;
				d->chunk->offset = 0;
				d->chunk->stride = (int32_t)slot->stride;
				d->chunk->size = sz;
			}
			bool destroy_now = (--slot->refcount == 0);
			if (destroy_now)
				slot_destroy_locked(app, slot);
			pthread_mutex_unlock(&app->vk_mtx);

			if (alive)
				pw_stream_queue_buffer(app->stream, pw_b);
			pw_thread_loop_unlock(app->loop);

			if (rc == 0) {
				vk_err_streak = 0;
			} else if (++vk_err_streak >= 15u) {
				fprintf(stderr,
					"pw-isp-dewarp: %u consecutive Vulkan dispatch failures, exiting for restart\n",
					vk_err_streak);
				xioctl(app->v4l2_fd, VIDIOC_QBUF, &vbuf);
				atomic_store(&app->exit_rc, 1);
				atomic_store(&app->quit, true);
				break;
			}
		} else if (pw_b) {
			pw_thread_loop_lock(app->loop);
			pw_stream_queue_buffer(app->stream, pw_b);
			pw_thread_loop_unlock(app->loop);
		}

		xioctl(app->v4l2_fd, VIDIOC_QBUF, &vbuf);
		fnum++;
	}

	v4l2_close_dev(app);
	return NULL;
}

/* ── PipeWire EnumFormat pod builder ───────────────────────────────────── */

static const struct spa_pod *build_nv12_format_pod(struct spa_pod_builder *b,
						   bool with_linear_modifier,
						   uint32_t w, uint32_t h,
						   uint32_t fps)
{
	struct spa_pod_frame f_obj;
	struct spa_rectangle sz = SPA_RECTANGLE(w, h);
	struct spa_fraction fr = SPA_FRACTION(fps, 1);

	spa_pod_builder_push_object(b, &f_obj, SPA_TYPE_OBJECT_Format, SPA_PARAM_EnumFormat);
	spa_pod_builder_add(b,
		SPA_FORMAT_mediaType,    SPA_POD_Id(SPA_MEDIA_TYPE_video),
		SPA_FORMAT_mediaSubtype, SPA_POD_Id(SPA_MEDIA_SUBTYPE_raw),
		SPA_FORMAT_VIDEO_format, SPA_POD_Id(SPA_VIDEO_FORMAT_NV12),
		0);

	if (with_linear_modifier) {
		spa_pod_builder_prop(b, SPA_FORMAT_VIDEO_modifier, SPA_POD_PROP_FLAG_MANDATORY);
		spa_pod_builder_long(b, (int64_t)DRM_FORMAT_MOD_LINEAR);
	}

	/* Discrete scalar SPA_TYPE_Rectangle per pod (matching spa-v4l2):
	 * WebRTC's PipeWireNode::ParseFormat rejects SPA_CHOICE_Enum on size. */
	spa_pod_builder_add(b,
		SPA_FORMAT_VIDEO_size,             SPA_POD_Rectangle(&sz),
		SPA_FORMAT_VIDEO_framerate,        SPA_POD_Fraction(&fr),
		SPA_FORMAT_VIDEO_colorRange,       SPA_POD_Id(SPA_VIDEO_COLOR_RANGE_16_235),
		SPA_FORMAT_VIDEO_colorMatrix,      SPA_POD_Id(SPA_VIDEO_COLOR_MATRIX_BT709),
		SPA_FORMAT_VIDEO_transferFunction, SPA_POD_Id(SPA_VIDEO_TRANSFER_BT709),
		SPA_FORMAT_VIDEO_colorPrimaries,   SPA_POD_Id(SPA_VIDEO_COLOR_PRIMARIES_BT709),
		0);

	return spa_pod_builder_pop(b, &f_obj);
}

/* ── Benchmark & live GPU verification mode ────────────────────────────── */

static int cmp_double(const void *a, const void *b)
{
	double da = *(const double *)a;
	double db = *(const double *)b;
	return (da > db) - (da < db);
}

static int run_bench(struct app_state *app, uint32_t n_frames, const char *dump_path)
{
	const uint32_t warmup = 5u;
	if (n_frames < 1u)
		n_frames = 1u;

	app->use_dmabuf = true;
	app->out_stride = align_up_u32(app->out_w, 64u);

	if (v4l2_open_dev(app) < 0)
		return 1;

	struct vk_out_buf out;
	if (vk_dewarp_alloc_out(&app->vk, &out, app->out_w, app->out_h) < 0) {
		v4l2_close_dev(app);
		return 1;
	}

	double *wall_ms = calloc(n_frames, sizeof(double));
	double *gpu_ms = calloc(n_frames, sizeof(double));
	if (!wall_ms || !gpu_ms) {
		free(wall_ms);
		free(gpu_ms);
		vk_dewarp_free_out(&app->vk, &out);
		v4l2_close_dev(app);
		return 1;
	}

	uint32_t total = warmup + n_frames;
	uint32_t recorded = 0;
	for (uint32_t i = 0; i < total && !atomic_load(&app->quit); i++) {
		struct pollfd pfd = { .fd = app->v4l2_fd, .events = POLLIN };
		int pr = poll(&pfd, 1, 2000);
		if (pr <= 0) {
			fprintf(stderr, "pw-isp-dewarp: V4L2 poll timeout at frame %u\n", i);
			break;
		}
		struct v4l2_buffer vbuf;
		memset(&vbuf, 0, sizeof(vbuf));
		vbuf.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
		vbuf.memory = V4L2_MEMORY_MMAP;
		if (xioctl(app->v4l2_fd, VIDIOC_DQBUF, &vbuf) < 0) {
			fprintf(stderr, "pw-isp-dewarp: VIDIOC_DQBUF: %s\n", strerror(errno));
			break;
		}

		double gms = -1.0;
		double t0 = now_ms();
		int rc = vk_dewarp_dispatch(&app->vk, &app->vbufs[vbuf.index].vk_in,
					    &out, &app->pc, &gms);
		double dt = now_ms() - t0;

		xioctl(app->v4l2_fd, VIDIOC_QBUF, &vbuf);

		if (rc < 0) {
			fprintf(stderr, "pw-isp-dewarp: vk_dewarp_dispatch failed\n");
			break;
		}
		if (i >= warmup) {
			wall_ms[recorded] = dt;
			gpu_ms[recorded] = gms;
			recorded++;
		}
	}

	/* Compute pixel statistics on the last output NV12 frame */
	const uint8_t *y_ptr = (const uint8_t *)out.mapped;
	const uint8_t *uv_ptr = y_ptr + (size_t)out.stride * out.height;
	uint8_t y_min = 255, y_max = 0, u_min = 255, u_max = 0, v_min = 255, v_max = 0;
	double y_sum = 0.0, y_sum2 = 0.0, u_sum = 0.0, v_sum = 0.0, grad_sum = 0.0;
	size_t y_cnt = (size_t)out.width * out.height;
	size_t uv_cnt = (size_t)(out.width / 2u) * (out.height / 2u);

	for (uint32_t y = 0; y < out.height; y++) {
		const uint8_t *row = y_ptr + (size_t)y * out.stride;
		for (uint32_t x = 0; x < out.width; x++) {
			uint8_t v = row[x];
			if (v < y_min) y_min = v;
			if (v > y_max) y_max = v;
			y_sum += v;
			y_sum2 += (double)v * v;
			if (x > 0)
				grad_sum += fabs((double)v - (double)row[x - 1]);
		}
	}
	for (uint32_t y = 0; y < out.height / 2u; y++) {
		const uint8_t *row = uv_ptr + (size_t)y * out.stride;
		for (uint32_t x = 0; x < out.width / 2u; x++) {
			uint8_t u = row[2u * x];
			uint8_t v = row[2u * x + 1u];
			if (u < u_min) u_min = u;
			if (u > u_max) u_max = u;
			if (v < v_min) v_min = v;
			if (v > v_max) v_max = v;
			u_sum += u;
			v_sum += v;
		}
	}
	double y_mean = y_sum / (double)y_cnt;
	double y_std = sqrt(fmax(0.0, y_sum2 / (double)y_cnt - y_mean * y_mean));
	double grad_mean = grad_sum / (double)((size_t)(out.width - 1u) * out.height);

	if (dump_path && dump_path[0]) {
		FILE *f = fopen(dump_path, "wb");
		if (f) {
			fwrite(out.mapped, 1, out.size, f);
			fclose(f);
			printf("dumped_nv12: %s (%zu bytes, %ux%u stride=%u)\n",
			       dump_path, out.size, out.width, out.height, out.stride);
		}
	}

	if (recorded > 0) {
		double w_sum = 0.0, g_sum = 0.0;
		bool has_gpu = true;
		for (uint32_t i = 0; i < recorded; i++) {
			w_sum += wall_ms[i];
			if (gpu_ms[i] < 0.0) has_gpu = false;
			else g_sum += gpu_ms[i];
		}
		qsort(wall_ms, recorded, sizeof(double), cmp_double);
		if (has_gpu)
			qsort(gpu_ms, recorded, sizeof(double), cmp_double);

		uint32_t p50 = recorded / 2u;
		uint32_t p95 = (uint32_t)((recorded - 1u) * 0.95);
		printf("=== pw-isp-dewarp Vulkan Zero-Copy Benchmark ===\n");
		printf("gpu:        %s\n", app->vk.device_name);
		printf("calib:      %s (version=0x%04x active=%ux%u fx=%.5f fy=%.5f pitch=%.8f cx=%.3f cy=%.3f)\n",
		       app->calib.from_sysfs ? "sysfs" : "J616c factory fallback",
		       app->calib.version, app->calib.active_w, app->calib.active_h,
		       app->calib.fx_mm, app->calib.fy_mm, app->calib.pitch_mm,
		       app->calib.cx_px, app->calib.cy_px);
		printf("pipeline:   V4L2 %ux%u (stride=%u, EXPBUF DMA-BUF) -> NV12 %ux%u (stride=%u, DMA-BUF fd=%d)\n",
		       app->in_w, app->in_h, app->v4l2_stride,
		       out.width, out.height, out.stride, out.dmabuf_fd);
		printf("framing:    crop=(%.0f,%.0f %.0fx%.0f) base_span_x=%.4f mm zoom=%.2f HFOV=%.2f deg\n",
		       app->crop.x, app->crop.y, app->crop.w, app->crop.h,
		       app->base_span_x_mm, app->cfg.zoom,
		       2.0 * atan((0.5 * app->base_span_x_mm / app->cfg.zoom) / app->calib.fx_mm) * 180.0 / M_PI);
		printf("wall_ms:    n=%u min=%.3f p50=%.3f mean=%.3f p95=%.3f max=%.3f ms\n",
		       recorded, wall_ms[0], wall_ms[p50], w_sum / recorded,
		       wall_ms[p95], wall_ms[recorded - 1u]);
		if (has_gpu) {
			printf("gpu_ts_ms:  n=%u min=%.3f p50=%.3f mean=%.3f p95=%.3f max=%.3f ms\n",
			       recorded, gpu_ms[0], gpu_ms[p50], g_sum / recorded,
			       gpu_ms[p95], gpu_ms[recorded - 1u]);
		}
		printf("nv12_stats: Y=[%u..%u] mean=%.2f std=%.2f grad=%.2f | U=[%u..%u] mean=%.2f | V=[%u..%u] mean=%.2f\n",
		       y_min, y_max, y_mean, y_std, grad_mean,
		       u_min, u_max, u_sum / (double)uv_cnt,
		       v_min, v_max, v_sum / (double)uv_cnt);
	}

	free(wall_ms);
	free(gpu_ms);
	vk_dewarp_free_out(&app->vk, &out);
	v4l2_close_dev(app);
	return recorded > 0 ? 0 : 1;
}

static void usage(const char *prog)
{
	fprintf(stderr,
		"Usage: %s [options]\n"
		"  --video DEV         V4L2 capture device (default: auto-detect apple-isp)\n"
		"  --desc NAME         PipeWire camera name (default 'MacBook Pro Camera')\n"
		"  --config PATH       Live hot-reload config file (default /run/user/$UID/pw-isp-dewarp.conf)\n"
		"  --distortion PATH   ISP distortion_data sysfs path\n"
		"  --in-w W --in-h H   Force V4L2 capture resolution (default: auto 3040x2880 else 1920x1080)\n"
		"  --out-w W --out-h H Preferred output resolution (default 1920x1080)\n"
		"  --fps N             Capture/output frame rate (default 30)\n"
		"  --zoom VAL          Framing zoom >= 1.0 (default 1.0)\n"
		"  --pan-x VAL         Horizontal pan in [-1, 1] (default 0.0)\n"
		"  --pan-y VAL         Vertical pan in [-1, 1] (default 0.0)\n"
		"  --flip-h            Mirror horizontally\n"
		"  --bypass            Pass-through NV12 without lens dewarp\n"
		"  --bench             Run live V4L2->Vulkan zero-copy GPU benchmark and exit\n"
		"  --frames N          Number of frames in --bench mode (default 60)\n"
		"  --dump-nv12 PATH    Write final NV12 frame in --bench mode\n"
		"  --verbose           Log per-60-frame GPU timings\n"
		"  --help              Show this help\n",
		prog);
}

int main(int argc, char **argv)
{
	struct app_state app;
	memset(&app, 0, sizeof(app));
	app.req_video_dev = NULL;
	snprintf(app.video_dev, sizeof(app.video_dev), "/dev/video0");
	app.node_desc = "MacBook Pro Camera";
	app.dist_path = VK_DEWARP_DEFAULT_SYSFS;
	app.out_w = 1920u;
	app.out_h = 1080u;
	app.out_stride = align_up_u32(app.out_w, 64u);
	app.fps = 30u;
	app.v4l2_fd = -1;
	app.shm_scratch.dmabuf_fd = -1;
	app.cfg = (struct dewarp_config){
		.zoom = 1.0,
		.pan_x = 0.0,
		.pan_y = 0.0,
		.bypass = false,
		.flip_h = false,
	};

	char default_cfg[128];
	snprintf(default_cfg, sizeof(default_cfg), "/run/user/%u/pw-isp-dewarp.conf",
		 (unsigned)getuid());
	app.config_path = default_cfg;

	bool bench_mode = false;
	uint32_t bench_frames = 60u;
	const char *dump_nv12_path = NULL;

	enum {
		OPT_DIST = 1000,
		OPT_IN_W,
		OPT_IN_H,
		OPT_OUT_W,
		OPT_OUT_H,
		OPT_FPS,
		OPT_ZOOM,
		OPT_PAN_X,
		OPT_PAN_Y,
		OPT_FLIP_H,
		OPT_BYPASS,
		OPT_BENCH,
		OPT_FRAMES,
		OPT_DUMP_NV12,
	};

	static const struct option opts[] = {
		{ "video",      required_argument, NULL, 'v' },
		{ "desc",       required_argument, NULL, 'd' },
		{ "config",     required_argument, NULL, 'c' },
		{ "distortion", required_argument, NULL, OPT_DIST },
		{ "in-w",       required_argument, NULL, OPT_IN_W },
		{ "in-h",       required_argument, NULL, OPT_IN_H },
		{ "out-w",      required_argument, NULL, OPT_OUT_W },
		{ "out-h",      required_argument, NULL, OPT_OUT_H },
		{ "fps",        required_argument, NULL, OPT_FPS },
		{ "zoom",       required_argument, NULL, OPT_ZOOM },
		{ "pan-x",      required_argument, NULL, OPT_PAN_X },
		{ "pan-y",      required_argument, NULL, OPT_PAN_Y },
		{ "flip-h",     no_argument,       NULL, OPT_FLIP_H },
		{ "bypass",     no_argument,       NULL, OPT_BYPASS },
		{ "bench",      no_argument,       NULL, OPT_BENCH },
		{ "frames",     required_argument, NULL, OPT_FRAMES },
		{ "dump-nv12",  required_argument, NULL, OPT_DUMP_NV12 },
		{ "verbose",    no_argument,       NULL, 'V' },
		{ "help",       no_argument,       NULL, 'h' },
		{ NULL, 0, NULL, 0 },
	};

	int ch;
	while ((ch = getopt_long(argc, argv, "v:d:c:Vh", opts, NULL)) != -1) {
		switch (ch) {
		case 'v': app.req_video_dev = optarg; break;
		case 'd': app.node_desc = optarg; break;
		case 'c': app.config_path = optarg; break;
		case OPT_DIST:      app.dist_path = optarg; break;
		case OPT_IN_W:      app.req_in_w = (uint32_t)atoi(optarg); break;
		case OPT_IN_H:      app.req_in_h = (uint32_t)atoi(optarg); break;
		case OPT_OUT_W:     app.out_w = (uint32_t)atoi(optarg) & ~1u; break;
		case OPT_OUT_H:     app.out_h = (uint32_t)atoi(optarg) & ~1u; break;
		case OPT_FPS:       app.fps = (uint32_t)atoi(optarg); break;
		case OPT_ZOOM:      app.cfg.zoom = atof(optarg); break;
		case OPT_PAN_X:     app.cfg.pan_x = atof(optarg); break;
		case OPT_PAN_Y:     app.cfg.pan_y = atof(optarg); break;
		case OPT_FLIP_H:    app.cfg.flip_h = true; break;
		case OPT_BYPASS:    app.cfg.bypass = true; break;
		case OPT_BENCH:     bench_mode = true; break;
		case OPT_FRAMES:    bench_frames = (uint32_t)atoi(optarg); break;
		case OPT_DUMP_NV12: dump_nv12_path = optarg; break;
		case 'V':           app.verbose = true; break;
		default:            usage(argv[0]); return ch == 'h' ? 0 : 1;
		}
	}

	if (app.out_w < 64u) app.out_w = 1920u;
	if (app.out_h < 64u) app.out_h = 1080u;
	app.out_stride = align_up_u32(app.out_w, 64u);
	if (app.fps < 1u) app.fps = 30u;

	g_app = &app;
	signal(SIGINT, on_sig);
	signal(SIGTERM, on_sig);
	pthread_mutex_init(&app.vk_mtx, NULL);

	/* Load factory distortion calibration from sysfs or exact J616c fallback */
	isp_lens_calib_load(&app.calib, app.dist_path);
	fprintf(stderr,
		"pw-isp-dewarp: calibration=%s ver=0x%04x active=%ux%u fx=%.5f fy=%.5f pitch=%.8f cx=%.3f cy=%.3f\n",
		app.calib.from_sysfs ? app.dist_path : "J616c factory defaults",
		app.calib.version, app.calib.active_w, app.calib.active_h,
		app.calib.fx_mm, app.calib.fy_mm, app.calib.pitch_mm,
		app.calib.cx_px, app.calib.cy_px);

	if (vk_dewarp_init(&app.vk) < 0) {
		pthread_mutex_destroy(&app.vk_mtx);
		return 1;
	}
	fprintf(stderr, "pw-isp-dewarp: Vulkan compute GPU='%s' (timestamps=%s)\n",
		app.vk.device_name, app.vk.gpu_timestamps ? "yes" : "no");

	if (bench_mode) {
		int rc = run_bench(&app, bench_frames, dump_nv12_path);
		vk_dewarp_destroy(&app.vk);
		pthread_mutex_destroy(&app.vk_mtx);
		return rc;
	}

	/* Load initial live config if already present */
	load_config_file(app.config_path, &app.cfg, &app.cfg_mtime);

	pw_init(&argc, &argv);
	app.loop = pw_thread_loop_new("pw-isp-dewarp", NULL);
	if (!app.loop) {
		fprintf(stderr, "pw-isp-dewarp: failed to create PipeWire loop\n");
		vk_dewarp_destroy(&app.vk);
		pthread_mutex_destroy(&app.vk_mtx);
		return 1;
	}

	app.ctx = pw_context_new(pw_thread_loop_get_loop(app.loop),
				 pw_properties_new(
					 PW_KEY_APP_NAME, "pw-isp-dewarp",
					 NULL),
				 0);
	if (!app.ctx) {
		fprintf(stderr, "pw-isp-dewarp: pw_context_new failed\n");
		pw_thread_loop_destroy(app.loop);
		vk_dewarp_destroy(&app.vk);
		pthread_mutex_destroy(&app.vk_mtx);
		return 1;
	}
	app.core = pw_context_connect(app.ctx, NULL, 0);
	if (!app.core) {
		fprintf(stderr, "pw-isp-dewarp: pw_context_connect failed\n");
		pw_context_destroy(app.ctx);
		pw_thread_loop_destroy(app.loop);
		vk_dewarp_destroy(&app.vk);
		pthread_mutex_destroy(&app.vk_mtx);
		return 1;
	}

	struct pw_properties *props = pw_properties_new(
		PW_KEY_MEDIA_TYPE, "Video",
		PW_KEY_MEDIA_CATEGORY, "Source",
		PW_KEY_MEDIA_ROLE, "Camera",
		PW_KEY_MEDIA_CLASS, "Video/Source",
		PW_KEY_NODE_NAME, "pw_isp_dewarp.apple_isp",
		PW_KEY_NODE_DESCRIPTION, app.node_desc,
		PW_KEY_NODE_NICK, app.node_desc,
		PW_KEY_NODE_PAUSE_ON_IDLE, "false",
		PW_KEY_PRIORITY_SESSION, "2000",
		NULL);

	app.stream = pw_stream_new(app.core, app.node_desc, props);
	if (!app.stream) {
		fprintf(stderr, "pw-isp-dewarp: pw_stream_new failed\n");
		pw_core_disconnect(app.core);
		pw_context_destroy(app.ctx);
		pw_thread_loop_destroy(app.loop);
		vk_dewarp_destroy(&app.vk);
		pthread_mutex_destroy(&app.vk_mtx);
		return 1;
	}
	pw_stream_add_listener(app.stream, &app.listener, &stream_events, &app);

	/* Discrete scalar-size EnumFormat pods (matching spa-v4l2):
	 * each size advertises DRM_FORMAT_MOD_LINEAR (zero-copy DMA-BUF) first,
	 * followed by a modifier-less fallback (SHM MemFd). */
	uint32_t sizes[4][2];
	uint32_t n_sizes = 0;
	sizes[n_sizes][0] = app.out_w; sizes[n_sizes][1] = app.out_h; n_sizes++;
	static const uint32_t std_sizes[3][2] = { {1920, 1080}, {1280, 720}, {640, 480} };
	for (uint32_t i = 0; i < 3; i++) {
		if (std_sizes[i][0] == app.out_w && std_sizes[i][1] == app.out_h)
			continue;
		sizes[n_sizes][0] = std_sizes[i][0];
		sizes[n_sizes][1] = std_sizes[i][1];
		n_sizes++;
	}

	uint8_t pod_buf[4096];
	struct spa_pod_builder b = SPA_POD_BUILDER_INIT(pod_buf, sizeof(pod_buf));
	const struct spa_pod *params[8];
	uint32_t n_params = 0;
	for (uint32_t i = 0; i < n_sizes; i++) {
		params[n_params++] = build_nv12_format_pod(&b, true,  sizes[i][0], sizes[i][1], app.fps);
		params[n_params++] = build_nv12_format_pod(&b, false, sizes[i][0], sizes[i][1], app.fps);
	}

	pw_thread_loop_lock(app.loop);
	if (pw_stream_connect(app.stream, PW_DIRECTION_OUTPUT, PW_ID_ANY,
			      PW_STREAM_FLAG_DRIVER | PW_STREAM_FLAG_ALLOC_BUFFERS,
			      params, n_params) < 0) {
		pw_thread_loop_unlock(app.loop);
		fprintf(stderr, "pw-isp-dewarp: pw_stream_connect failed\n");
		pw_stream_destroy(app.stream);
		pw_core_disconnect(app.core);
		pw_context_destroy(app.ctx);
		pw_thread_loop_destroy(app.loop);
		vk_dewarp_destroy(&app.vk);
		pthread_mutex_destroy(&app.vk_mtx);
		return 1;
	}
	pw_thread_loop_unlock(app.loop);

	pw_thread_loop_start(app.loop);
	pthread_create(&app.worker, NULL, worker_fn, &app);
	app.worker_started = true;

	fprintf(stderr, "pw-isp-dewarp: publishing '%s' (live config: %s)\n",
		app.node_desc, app.config_path);

	while (!atomic_load(&app.quit))
		usleep(50000);

	if (app.worker_started)
		pthread_join(app.worker, NULL);

	pw_thread_loop_stop(app.loop);
	pw_stream_destroy(app.stream);
	pw_core_disconnect(app.core);
	pw_context_destroy(app.ctx);
	pw_thread_loop_destroy(app.loop);

	pthread_mutex_lock(&app.vk_mtx);
	if (app.shm_scratch.mem != VK_NULL_HANDLE)
		vk_dewarp_free_out(&app.vk, &app.shm_scratch);
	vk_dewarp_destroy(&app.vk);
	pthread_mutex_unlock(&app.vk_mtx);
	pthread_mutex_destroy(&app.vk_mtx);

	pw_deinit();
	return atomic_load(&app.exit_rc);
}
