/* SPDX-License-Identifier: MIT */
#ifndef VK_DEWARP_H
#define VK_DEWARP_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <vulkan/vulkan.h>

#define VK_DEWARP_PLATFORM_DIR  "/sys/bus/platform/devices"
#define VK_DEWARP_DIST_SIZE     4376u
#define DRM_FORMAT_MOD_LINEAR   0ULL

struct isp_lens_calib {
	uint32_t version;
	double fx_mm;
	double fy_mm;
	double fwd_poly[8];
	double pitch_mm;
	uint32_t active_w;
	uint32_t active_h;
	float cx_px;
	float cy_px;
	bool from_sysfs;
	char sysfs_path[256];
};

struct dewarp_config {
	double zoom;    /* >= 1.0, default 1.0 */
	double pan_x;   /* [-1.0, 1.0] */
	double pan_y;   /* [-1.0, 1.0] */
	bool bypass;
	bool flip_h;
};

struct sensor_crop {
	double x;
	double y;
	double w;
	double h;
};

struct vk_dewarp_push {
	float fwd[8];
	uint32_t out_w;
	uint32_t out_h;
	uint32_t flags;
	uint32_t _pad;
	float x0_mm;
	float y0_mm;
	float dx_step_mm;
	float dy_step_mm;
	float u_bias;
	float v_bias;
	float u_scale;
	float v_scale;
};

struct vk_in_buf {
	uint32_t width;
	uint32_t height;
	uint32_t stride;
	VkDeviceMemory mem;
	VkImage y_img;
	VkImage uv_img;
	VkImageView y_view;
	VkImageView uv_view;
	VkDescriptorSet desc_set; /* only used if pre-allocated; usually updated per dispatch */
};

struct vk_out_buf {
	uint32_t width;
	uint32_t height;
	uint32_t stride;
	size_t size;
	int dmabuf_fd;
	void *mapped;
	VkDeviceMemory mem;
	VkImage y_img;
	VkImage uv_img;
	VkImageView y_view;
	VkImageView uv_view;
};

struct vk_gpu_nv12 {
	VkDeviceMemory mem;
	VkImage y_img;
	VkImage uv_img;
	VkImageView y_view;
	VkImageView uv_view;
};

struct vk_dewarp_ctx {
	VkInstance inst;
	VkPhysicalDevice pdev;
	VkDevice dev;
	uint32_t queue_family;
	VkQueue queue;
	char device_name[VK_MAX_PHYSICAL_DEVICE_NAME_SIZE];

	VkPhysicalDeviceMemoryProperties mem_props;
	PFN_vkGetMemoryFdKHR pfn_get_memory_fd;
	PFN_vkGetMemoryFdPropertiesKHR pfn_get_memory_fd_props;

	VkSampler linear_sampler;
	VkDescriptorSetLayout dsl;
	VkPipelineLayout pipe_layout;
	VkShaderModule shader;
	VkPipeline pipeline;

	VkDescriptorSetLayout tnr_dsl;
	VkPipelineLayout tnr_pipe_layout;
	VkShaderModule tnr_shader;
	VkPipeline tnr_pipeline;

	VkDescriptorPool desc_pool;
	VkDescriptorSet desc_set;
	VkDescriptorSet tnr_desc_set;

	/* Device-local GPU images for Pass 1 -> Pass 2 temporal IIR ping-pong */
	uint32_t tnr_w;
	uint32_t tnr_h;
	struct vk_gpu_nv12 tnr_cur;
	struct vk_gpu_nv12 tnr_hist[2];
	uint32_t tnr_hist_idx;
	bool tnr_valid;

	VkCommandPool cmd_pool;
	VkCommandBuffer cmd_buf;
	VkFence fence;

	bool gpu_timestamps;
	float timestamp_period_ns;
	VkQueryPool query_pool;
};

/* Discover /sys/bus/platform/devices/<dev>.isp/distortion_data dynamically */
bool isp_discover_distortion_path(char *out, size_t out_sz);

/* Load factory distortion calibration from sysfs (or IMX958 fallback if absent) */
void isp_lens_calib_load(struct isp_lens_calib *cal, const char *sysfs_path);

/* Compute active-sensor crop ROI corresponding to V4L2 capture size */
struct sensor_crop isp_sensor_crop_for_mode(const struct isp_lens_calib *cal,
					    uint32_t src_w, uint32_t src_h);

/* Solve maximum inscribed rectilinear horizontal span (mm) for given crop & output aspect */
double isp_solve_base_span_x_mm(const struct isp_lens_calib *cal,
				const struct sensor_crop *crop,
				uint32_t out_w, uint32_t out_h);

/* Compute shader push constants from calibration, crop, output dims, and live config */
void isp_build_push_constants(struct vk_dewarp_push *pc,
			      const struct isp_lens_calib *cal,
			      const struct sensor_crop *crop,
			      double base_span_x_mm,
			      uint32_t out_w, uint32_t out_h,
			      const struct dewarp_config *cfg);

/* Vulkan context lifecycle */
int vk_dewarp_init(struct vk_dewarp_ctx *ctx);
void vk_dewarp_destroy(struct vk_dewarp_ctx *ctx);

/* Import V4L2 VIDIOC_EXPBUF NV12 DMA-BUF fd (dups fd internally; caller keeps ownership) */
int vk_dewarp_import_in(struct vk_dewarp_ctx *ctx, struct vk_in_buf *in,
			int dmabuf_fd, uint32_t width, uint32_t height,
			uint32_t stride, size_t buf_size);
void vk_dewarp_free_in(struct vk_dewarp_ctx *ctx, struct vk_in_buf *in);

/* Allocate linear 64B-aligned exportable NV12 DMA-BUF output buffer (also CPU-mapped) */
int vk_dewarp_alloc_out(struct vk_dewarp_ctx *ctx, struct vk_out_buf *out,
			uint32_t width, uint32_t height);
void vk_dewarp_free_out(struct vk_dewarp_ctx *ctx, struct vk_out_buf *out);

/* Reset temporal history (call on stream open/close or live framing change) */
void vk_dewarp_reset_history(struct vk_dewarp_ctx *ctx);

/* Execute single-submit NV12 -> NV12 dewarp + motion-adaptive temporal IIR; returns 0 on success.
 * If gpu_ms_out != NULL and timestamps are supported, writes GPU execution time in ms. */
int vk_dewarp_dispatch(struct vk_dewarp_ctx *ctx,
		       const struct vk_in_buf *in,
		       const struct vk_out_buf *out,
		       const struct vk_dewarp_push *pc,
		       double *gpu_ms_out);

static inline uint32_t align_up_u32(uint32_t v, uint32_t a)
{
	return (v + a - 1u) & ~(a - 1u);
}

#endif /* VK_DEWARP_H */
