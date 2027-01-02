/* SPDX-License-Identifier: MIT */
#define _GNU_SOURCE
#include "vk_dewarp.h"
#include "dewarp_nv12_spv.h"
#include "temporal_nv12_spv.h"

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

/* ── Factory lens distortion calibration & framing math ────────────────── */

static void read_le(const uint8_t *buf, size_t off, void *dst, size_t n)
{
	memcpy(dst, buf + off, n);
}

bool isp_discover_distortion_path(char *out, size_t out_sz)
{
	if (!out || out_sz == 0)
		return false;
	out[0] = '\0';

	DIR *dir = opendir(VK_DEWARP_PLATFORM_DIR);
	if (!dir)
		return false;

	char best[256] = { 0 };
	struct dirent *ent;
	while ((ent = readdir(dir)) != NULL) {
		size_t len = strlen(ent->d_name);
		if (len <= 4 || strcmp(ent->d_name + len - 4, ".isp") != 0)
			continue;
		char cand[256];
		int n = snprintf(cand, sizeof(cand), "%s/%s/distortion_data",
				 VK_DEWARP_PLATFORM_DIR, ent->d_name);
		if (n < 0 || (size_t)n >= sizeof(cand))
			continue;
		if (access(cand, R_OK) == 0) {
			if (!best[0] || strcmp(cand, best) < 0)
				snprintf(best, sizeof(best), "%s", cand);
		}
	}
	closedir(dir);

	if (!best[0])
		return false;
	snprintf(out, out_sz, "%s", best);
	return true;
}

void isp_lens_calib_load(struct isp_lens_calib *cal, const char *sysfs_path)
{
	/* IMX958 Center Stage factory defaults from 0x7002 */
	*cal = (struct isp_lens_calib){
		.version = 0xc306u,
		.fx_mm = 1.36194229126,
		.fy_mm = 1.36710000000,
		.fwd_poly = {
			0.0,
			-8.877541542,
			2.816967487,
			17.08634567,
			-15.78312492,
			4.700843934,
			-0.1947962366,
			-0.0787893816,
		},
		.pitch_mm = 0.00089990234375,
		.active_w = 3040u,
		.active_h = 2880u,
		.cx_px = 1522.678f,
		.cy_px = 1357.872f,
		.from_sysfs = false,
		.sysfs_path = { 0 },
	};

	char discovered[256] = { 0 };
	const char *path = NULL;
	if (sysfs_path && sysfs_path[0]) {
		path = sysfs_path;
	} else if (isp_discover_distortion_path(discovered, sizeof(discovered))) {
		path = discovered;
	} else {
		return;
	}
	int fd = open(path, O_RDONLY | O_CLOEXEC);
	if (fd < 0)
		return;

	uint8_t raw[VK_DEWARP_DIST_SIZE];
	size_t total = 0;
	while (total < sizeof(raw)) {
		ssize_t r = read(fd, raw + total, sizeof(raw) - total);
		if (r < 0) {
			if (errno == EINTR)
				continue;
			break;
		}
		if (r == 0)
			break;
		total += (size_t)r;
	}
	close(fd);

	if (total < 0x0898u) {
		fprintf(stderr, "pw-isp-dewarp: %s too short (%zu B), using IMX958 factory defaults\n",
			path, total);
		return;
	}

	struct isp_lens_calib tmp;
	memset(&tmp, 0, sizeof(tmp));
	double cx_mm = 0.0, cy_mm = 0.0;
	read_le(raw, 0x0010u, &tmp.version, sizeof(tmp.version));
	read_le(raw, 0x0014u, &tmp.fx_mm, sizeof(tmp.fx_mm));
	read_le(raw, 0x001cu, &tmp.fy_mm, sizeof(tmp.fy_mm));
	read_le(raw, 0x0024u, &cx_mm, sizeof(cx_mm));
	read_le(raw, 0x002cu, &cy_mm, sizeof(cy_mm));
	read_le(raw, 0x0044u, tmp.fwd_poly, sizeof(tmp.fwd_poly));
	read_le(raw, 0x06f0u, &tmp.pitch_mm, sizeof(tmp.pitch_mm));
	read_le(raw, 0x0880u, &tmp.active_w, sizeof(tmp.active_w));
	read_le(raw, 0x0884u, &tmp.active_h, sizeof(tmp.active_h));
	read_le(raw, 0x0890u, &tmp.cx_px, sizeof(tmp.cx_px));
	read_le(raw, 0x0894u, &tmp.cy_px, sizeof(tmp.cy_px));

	/*
	 * Before CISP_CMD_CH_CAMERA_CONFIG_SELECT(6), firmware populates the
	 * optical constants (fx/fy/cx_mm/cy_mm/fwd_poly/pitch_mm) but leaves
	 * the per-config pixel coordinates (+0x880/+0x890) unset. Derive them
	 * from cx_mm/cy_mm/pitch_mm if needed so probe-time sysfs blobs work.
	 */
	if ((tmp.active_w < 640u || tmp.active_w > 16384u ||
	     tmp.active_h < 480u || tmp.active_h > 16384u ||
	     tmp.cx_px <= 0.0f || tmp.cy_px <= 0.0f) &&
	    isfinite(cx_mm) && isfinite(cy_mm) &&
	    isfinite(tmp.pitch_mm) && tmp.pitch_mm > 1e-6 && tmp.pitch_mm < 0.1) {
		tmp.active_w = cal->active_w;
		tmp.active_h = cal->active_h;
		tmp.cx_px = (float)((double)(tmp.active_w / 2u - 1u) + cx_mm / tmp.pitch_mm);
		tmp.cy_px = (float)((double)(tmp.active_h / 2u + 71u) + cy_mm / tmp.pitch_mm);
	}

	bool ok = isfinite(tmp.fx_mm) && tmp.fx_mm > 0.1 && tmp.fx_mm < 100.0 &&
		  isfinite(tmp.fy_mm) && tmp.fy_mm > 0.1 && tmp.fy_mm < 100.0 &&
		  isfinite(tmp.pitch_mm) && tmp.pitch_mm > 1e-6 && tmp.pitch_mm < 0.1 &&
		  tmp.active_w >= 640u && tmp.active_w <= 16384u &&
		  tmp.active_h >= 480u && tmp.active_h <= 16384u &&
		  isfinite(tmp.cx_px) && tmp.cx_px > 0.0f && tmp.cx_px < (float)tmp.active_w &&
		  isfinite(tmp.cy_px) && tmp.cy_px > 0.0f && tmp.cy_px < (float)tmp.active_h;
	for (int i = 0; i < 8 && ok; i++) {
		if (!isfinite(tmp.fwd_poly[i]))
			ok = false;
	}

	if (!ok) {
		fprintf(stderr, "pw-isp-dewarp: %s failed sanity check, using IMX958 factory defaults\n",
			path);
		return;
	}

	tmp.from_sysfs = true;
	snprintf(tmp.sysfs_path, sizeof(tmp.sysfs_path), "%s", path);
	*cal = tmp;
}

struct sensor_crop isp_sensor_crop_for_mode(const struct isp_lens_calib *cal,
					    uint32_t src_w, uint32_t src_h)
{
	/* Full active sensor readout: 1:1 zero-loss mapping */
	if (src_w == cal->active_w && src_h == cal->active_h) {
		return (struct sensor_crop){
			.x = 0.0,
			.y = 0.0,
			.w = (double)cal->active_w,
			.h = (double)cal->active_h,
		};
	}

	/* IMX958 preset0 1920x1080 fallback crop inside 3040x2880 active array */
	if (src_w == 1920u && src_h == 1080u &&
	    cal->active_w == 3040u && cal->active_h == 2880u) {
		return (struct sensor_crop){
			.x = 176.0,
			.y = 684.0,
			.w = 2688.0,
			.h = 1512.0,
		};
	}

	/* IMX958 2688x2688 square preset inside 3040x2880 active array */
	if (src_w == 2688u && src_h == 2688u &&
	    cal->active_w == 3040u && cal->active_h == 2880u) {
		return (struct sensor_crop){
			.x = 176.0,
			.y = 96.0,
			.w = 2688.0,
			.h = 2688.0,
		};
	}

	/* Generic centered aspect-preserving crop fallback */
	double aw = (double)cal->active_w;
	double ah = (double)cal->active_h;
	double src_ar = (double)src_w / (double)src_h;
	double act_ar = aw / ah;
	double cw, ch;
	if (src_ar >= act_ar) {
		cw = aw;
		ch = aw / src_ar;
	} else {
		ch = ah;
		cw = ah * src_ar;
	}
	return (struct sensor_crop){
		.x = 0.5 * (aw - cw),
		.y = 0.5 * (ah - ch),
		.w = cw,
		.h = ch,
	};
}

static void eval_forward_map(const struct isp_lens_calib *cal,
			     double dx_mm, double dy_mm,
			     double *sx_out, double *sy_out)
{
	double r2 = dx_mm * dx_mm + dy_mm * dy_mm;
	double p = cal->fwd_poly[7];
	for (int k = 6; k >= 0; k--)
		p = p * r2 + cal->fwd_poly[k];
	double sc = 1.0 + 0.01 * p;
	*sx_out = (double)cal->cx_px + (dx_mm * sc) / cal->pitch_mm;
	*sy_out = (double)cal->cy_px + (dy_mm * sc) / cal->pitch_mm;
}

static bool rect_maps_inside(const struct isp_lens_calib *cal,
			     const struct sensor_crop *crop,
			     double half_x_mm, double half_y_mm,
			     double shift_x_mm, double shift_y_mm)
{
	const double margin = 0.5;
	const double xmin = crop->x + margin;
	const double xmax = crop->x + crop->w - 1.0 - margin;
	const double ymin = crop->y + margin;
	const double ymax = crop->y + crop->h - 1.0 - margin;

	/* Also stay inside the lens circular image circle (~1.35 mm distorted radius;
	 * 0x7002 +0x019c ref_radius_mm = 1.3744 mm -> 1527 px) so corners never vignette. */
	const double max_r_px = 1.35 / cal->pitch_mm;

	/* Verify perimeter and centerlines stay cleanly inside the crop ROI and image circle */
	for (int i = 0; i <= 64; i++) {
		double t = -1.0 + 2.0 * (double)i / 64.0;
		double sx, sy;

		/* Top, mid, bottom horizontal sweeps */
		for (int j = -1; j <= 1; j++) {
			eval_forward_map(cal, shift_x_mm + t * half_x_mm,
					 shift_y_mm + (double)j * half_y_mm, &sx, &sy);
			if (sx < xmin || sx > xmax || sy < ymin || sy > ymax)
				return false;
			if (hypot(sx - (double)cal->cx_px, sy - (double)cal->cy_px) > max_r_px)
				return false;
		}
		/* Left and right vertical sweeps */
		for (int j = -1; j <= 1; j += 2) {
			eval_forward_map(cal, shift_x_mm + (double)j * half_x_mm,
					 shift_y_mm + t * half_y_mm, &sx, &sy);
			if (sx < xmin || sx > xmax || sy < ymin || sy > ymax)
				return false;
			if (hypot(sx - (double)cal->cx_px, sy - (double)cal->cy_px) > max_r_px)
				return false;
		}
	}

	/* Verify radial monotonicity along all 4 corner rays (prevents polynomial fold-back) */
	for (int cx = -1; cx <= 1; cx += 2) {
		for (int cy = -1; cy <= 1; cy += 2) {
			double tx = shift_x_mm + (double)cx * half_x_mm;
			double ty = shift_y_mm + (double)cy * half_y_mm;
			double prev_r = -1.0;
			for (int i = 1; i <= 48; i++) {
				double f = (double)i / 48.0;
				double sx, sy;
				eval_forward_map(cal, f * tx, f * ty, &sx, &sy);
				double r = hypot(sx - (double)cal->cx_px, sy - (double)cal->cy_px);
				if (r <= prev_r)
					return false;
				prev_r = r;
			}
		}
	}
	return true;
}

double isp_solve_base_span_x_mm(const struct isp_lens_calib *cal,
				const struct sensor_crop *crop,
				uint32_t out_w, uint32_t out_h)
{
	double aspect = (double)out_w / (double)out_h;
	double fy_over_fx = cal->fy_mm / cal->fx_mm;
	double lo = 0.05;
	double hi = 10.0;

	for (int iter = 0; iter < 64; iter++) {
		double mid = 0.5 * (lo + hi);
		double hx = 0.5 * mid;
		double hy = (hx / aspect) * fy_over_fx;
		if (rect_maps_inside(cal, crop, hx, hy, 0.0, 0.0))
			lo = mid;
		else
			hi = mid;
	}
	return lo;
}

void isp_build_push_constants(struct vk_dewarp_push *pc,
			      const struct isp_lens_calib *cal,
			      const struct sensor_crop *crop,
			      double base_span_x_mm,
			      uint32_t out_w, uint32_t out_h,
			      const struct dewarp_config *cfg)
{
	double zoom = cfg->zoom;
	if (!isfinite(zoom) || zoom < 1.0)
		zoom = 1.0;
	if (zoom > 8.0)
		zoom = 8.0;

	double pan_x = cfg->pan_x;
	double pan_y = cfg->pan_y;
	if (!isfinite(pan_x)) pan_x = 0.0;
	if (!isfinite(pan_y)) pan_y = 0.0;
	if (pan_x < -1.0) pan_x = -1.0;
	if (pan_x >  1.0) pan_x =  1.0;
	if (pan_y < -1.0) pan_y = -1.0;
	if (pan_y >  1.0) pan_y =  1.0;

	double span_x_mm = base_span_x_mm / zoom;
	double dx_per_px = span_x_mm / (double)out_w;
	double dy_per_px = dx_per_px * (cal->fy_mm / cal->fx_mm);
	double half_x_mm = 0.5 * span_x_mm;
	double half_y_mm = 0.5 * dy_per_px * (double)out_h;

	/* Compute exact safe pan shift in mm along requested direction */
	double shift_x_mm = 0.0;
	double shift_y_mm = 0.0;
	if (fabs(pan_x) > 1e-6) {
		double sgn = pan_x > 0.0 ? 1.0 : -1.0;
		double lo = 0.0, hi = base_span_x_mm;
		for (int i = 0; i < 32; i++) {
			double mid = 0.5 * (lo + hi);
			if (rect_maps_inside(cal, crop, half_x_mm, half_y_mm, sgn * mid, 0.0))
				lo = mid;
			else
				hi = mid;
		}
		shift_x_mm = pan_x * lo;
	}
	if (fabs(pan_y) > 1e-6) {
		double sgn = pan_y > 0.0 ? 1.0 : -1.0;
		double lo = 0.0, hi = base_span_x_mm;
		for (int i = 0; i < 32; i++) {
			double mid = 0.5 * (lo + hi);
			if (rect_maps_inside(cal, crop, half_x_mm, half_y_mm, shift_x_mm, sgn * mid))
				lo = mid;
			else
				hi = mid;
		}
		shift_y_mm = pan_y * lo;
	}

	memset(pc, 0, sizeof(*pc));
	for (int i = 0; i < 8; i++)
		pc->fwd[i] = (float)cal->fwd_poly[i];
	pc->out_w = out_w;
	pc->out_h = out_h;
	pc->flags = (cfg->bypass ? 1u : 0u) | (cfg->flip_h ? 2u : 0u);

	if (cfg->flip_h) {
		pc->dx_step_mm = (float)(-dx_per_px);
		pc->x0_mm = (float)(half_x_mm + shift_x_mm);
	} else {
		pc->dx_step_mm = (float)(dx_per_px);
		pc->x0_mm = (float)(-half_x_mm + shift_x_mm);
	}
	pc->dy_step_mm = (float)dy_per_px;
	pc->y0_mm = (float)(-half_y_mm + shift_y_mm);

	pc->u_bias = (float)(((double)cal->cx_px - crop->x) / crop->w);
	pc->v_bias = (float)(((double)cal->cy_px - crop->y) / crop->h);
	pc->u_scale = (float)(1.0 / (cal->pitch_mm * crop->w));
	pc->v_scale = (float)(1.0 / (cal->pitch_mm * crop->h));
}

/* ── Vulkan helpers ────────────────────────────────────────────────────── */

static bool pdev_has_extensions(VkPhysicalDevice pdev, const char *const *req, uint32_t nreq)
{
	uint32_t count = 0;
	vkEnumerateDeviceExtensionProperties(pdev, NULL, &count, NULL);
	if (count == 0)
		return false;
	VkExtensionProperties *exts = calloc(count, sizeof(*exts));
	if (!exts)
		return false;
	vkEnumerateDeviceExtensionProperties(pdev, NULL, &count, exts);

	bool all_found = true;
	for (uint32_t r = 0; r < nreq; r++) {
		bool found = false;
		for (uint32_t i = 0; i < count; i++) {
			if (strcmp(exts[i].extensionName, req[r]) == 0) {
				found = true;
				break;
			}
		}
		if (!found) {
			all_found = false;
			break;
		}
	}
	free(exts);
	return all_found;
}

static bool pdev_supports_linear_mod_format(VkPhysicalDevice pdev, VkFormat fmt,
					    VkFormatFeatureFlags req_features)
{
	VkDrmFormatModifierPropertiesListEXT list = {
		.sType = VK_STRUCTURE_TYPE_DRM_FORMAT_MODIFIER_PROPERTIES_LIST_EXT,
	};
	VkFormatProperties2 fp2 = {
		.sType = VK_STRUCTURE_TYPE_FORMAT_PROPERTIES_2,
		.pNext = &list,
	};
	vkGetPhysicalDeviceFormatProperties2(pdev, fmt, &fp2);
	if (list.drmFormatModifierCount == 0)
		return false;

	VkDrmFormatModifierPropertiesEXT *mods = calloc(list.drmFormatModifierCount, sizeof(*mods));
	if (!mods)
		return false;
	list.pDrmFormatModifierProperties = mods;
	vkGetPhysicalDeviceFormatProperties2(pdev, fmt, &fp2);

	bool ok = false;
	for (uint32_t i = 0; i < list.drmFormatModifierCount; i++) {
		if (mods[i].drmFormatModifier == DRM_FORMAT_MOD_LINEAR &&
		    (mods[i].drmFormatModifierTilingFeatures & req_features) == req_features) {
			ok = true;
			break;
		}
	}
	free(mods);
	return ok;
}

static int find_mem_type(const VkPhysicalDeviceMemoryProperties *mp,
			 uint32_t type_bits, VkMemoryPropertyFlags req_flags,
			 VkMemoryPropertyFlags pref_flags)
{
	int fallback = -1;
	for (uint32_t i = 0; i < mp->memoryTypeCount; i++) {
		if (!(type_bits & (1u << i)))
			continue;
		VkMemoryPropertyFlags f = mp->memoryTypes[i].propertyFlags;
		if ((f & req_flags) != req_flags)
			continue;
		if ((f & pref_flags) == pref_flags)
			return (int)i;
		if (fallback < 0)
			fallback = (int)i;
	}
	return fallback;
}

static int transition_pair_to_general(struct vk_dewarp_ctx *ctx, VkImage y_img, VkImage uv_img)
{
	VkResult vr = vkResetCommandBuffer(ctx->cmd_buf, 0);
	if (vr != VK_SUCCESS)
		return -EIO;

	VkCommandBufferBeginInfo bi = {
		.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO,
		.flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT,
	};
	if (vkBeginCommandBuffer(ctx->cmd_buf, &bi) != VK_SUCCESS)
		return -EIO;

	VkImageMemoryBarrier bars[2] = {
		{
			.sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER,
			.srcAccessMask = 0,
			.dstAccessMask = VK_ACCESS_SHADER_READ_BIT | VK_ACCESS_SHADER_WRITE_BIT,
			.oldLayout = VK_IMAGE_LAYOUT_UNDEFINED,
			.newLayout = VK_IMAGE_LAYOUT_GENERAL,
			.srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
			.dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
			.image = y_img,
			.subresourceRange = { VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1 },
		},
		{
			.sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER,
			.srcAccessMask = 0,
			.dstAccessMask = VK_ACCESS_SHADER_READ_BIT | VK_ACCESS_SHADER_WRITE_BIT,
			.oldLayout = VK_IMAGE_LAYOUT_UNDEFINED,
			.newLayout = VK_IMAGE_LAYOUT_GENERAL,
			.srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
			.dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
			.image = uv_img,
			.subresourceRange = { VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1 },
		},
	};
	vkCmdPipelineBarrier(ctx->cmd_buf,
			     VK_PIPELINE_STAGE_TOP_OF_PIPE_BIT,
			     VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT,
			     0, 0, NULL, 0, NULL, 2, bars);

	if (vkEndCommandBuffer(ctx->cmd_buf) != VK_SUCCESS)
		return -EIO;

	vkResetFences(ctx->dev, 1, &ctx->fence);
	VkSubmitInfo si = {
		.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO,
		.commandBufferCount = 1,
		.pCommandBuffers = &ctx->cmd_buf,
	};
	if (vkQueueSubmit(ctx->queue, 1, &si, ctx->fence) != VK_SUCCESS)
		return -EIO;
	if (vkWaitForFences(ctx->dev, 1, &ctx->fence, VK_TRUE, UINT64_MAX) != VK_SUCCESS)
		return -EIO;
	return 0;
}

static VkResult create_nv12_plane_images(VkDevice dev,
					 uint32_t width, uint32_t height, uint32_t stride,
					 VkImageUsageFlags usage,
					 VkImage *y_img_out, VkImage *uv_img_out)
{
	VkSubresourceLayout lay_y = {
		.offset = 0,
		.size = 0,
		.rowPitch = stride,
	};
	VkSubresourceLayout lay_uv = {
		.offset = (VkDeviceSize)stride * height,
		.size = 0,
		.rowPitch = stride,
	};
	VkImageDrmFormatModifierExplicitCreateInfoEXT mod_y = {
		.sType = VK_STRUCTURE_TYPE_IMAGE_DRM_FORMAT_MODIFIER_EXPLICIT_CREATE_INFO_EXT,
		.drmFormatModifier = DRM_FORMAT_MOD_LINEAR,
		.drmFormatModifierPlaneCount = 1,
		.pPlaneLayouts = &lay_y,
	};
	VkImageDrmFormatModifierExplicitCreateInfoEXT mod_uv = {
		.sType = VK_STRUCTURE_TYPE_IMAGE_DRM_FORMAT_MODIFIER_EXPLICIT_CREATE_INFO_EXT,
		.drmFormatModifier = DRM_FORMAT_MOD_LINEAR,
		.drmFormatModifierPlaneCount = 1,
		.pPlaneLayouts = &lay_uv,
	};
	VkExternalMemoryImageCreateInfo emi_y = {
		.sType = VK_STRUCTURE_TYPE_EXTERNAL_MEMORY_IMAGE_CREATE_INFO,
		.pNext = &mod_y,
		.handleTypes = VK_EXTERNAL_MEMORY_HANDLE_TYPE_DMA_BUF_BIT_EXT,
	};
	VkExternalMemoryImageCreateInfo emi_uv = {
		.sType = VK_STRUCTURE_TYPE_EXTERNAL_MEMORY_IMAGE_CREATE_INFO,
		.pNext = &mod_uv,
		.handleTypes = VK_EXTERNAL_MEMORY_HANDLE_TYPE_DMA_BUF_BIT_EXT,
	};

	VkImageCreateInfo ici = {
		.sType = VK_STRUCTURE_TYPE_IMAGE_CREATE_INFO,
		.pNext = &emi_y,
		.imageType = VK_IMAGE_TYPE_2D,
		.format = VK_FORMAT_R8_UNORM,
		.extent = { width, height, 1 },
		.mipLevels = 1,
		.arrayLayers = 1,
		.samples = VK_SAMPLE_COUNT_1_BIT,
		.tiling = VK_IMAGE_TILING_DRM_FORMAT_MODIFIER_EXT,
		.usage = usage,
		.sharingMode = VK_SHARING_MODE_EXCLUSIVE,
		.initialLayout = VK_IMAGE_LAYOUT_UNDEFINED,
	};
	VkResult vr = vkCreateImage(dev, &ici, NULL, y_img_out);
	if (vr != VK_SUCCESS)
		return vr;

	ici.pNext = &emi_uv;
	ici.format = VK_FORMAT_R8G8_UNORM;
	ici.extent = (VkExtent3D){ width / 2u, height / 2u, 1 };
	vr = vkCreateImage(dev, &ici, NULL, uv_img_out);
	if (vr != VK_SUCCESS) {
		vkDestroyImage(dev, *y_img_out, NULL);
		*y_img_out = VK_NULL_HANDLE;
		return vr;
	}
	return VK_SUCCESS;
}

static VkResult create_plane_view(VkDevice dev, VkImage img, VkFormat fmt, VkImageView *view_out)
{
	VkImageViewCreateInfo vci = {
		.sType = VK_STRUCTURE_TYPE_IMAGE_VIEW_CREATE_INFO,
		.image = img,
		.viewType = VK_IMAGE_VIEW_TYPE_2D,
		.format = fmt,
		.subresourceRange = { VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1 },
	};
	return vkCreateImageView(dev, &vci, NULL, view_out);
}

static void free_gpu_nv12(struct vk_dewarp_ctx *ctx, struct vk_gpu_nv12 *g)
{
	if (!ctx->dev || !g)
		return;
	if (g->uv_view) vkDestroyImageView(ctx->dev, g->uv_view, NULL);
	if (g->y_view)  vkDestroyImageView(ctx->dev, g->y_view, NULL);
	if (g->uv_img)  vkDestroyImage(ctx->dev, g->uv_img, NULL);
	if (g->y_img)   vkDestroyImage(ctx->dev, g->y_img, NULL);
	if (g->mem)     vkFreeMemory(ctx->dev, g->mem, NULL);
	memset(g, 0, sizeof(*g));
}

static int alloc_gpu_nv12(struct vk_dewarp_ctx *ctx, struct vk_gpu_nv12 *g,
			  uint32_t width, uint32_t height)
{
	memset(g, 0, sizeof(*g));
	VkImageCreateInfo ici = {
		.sType = VK_STRUCTURE_TYPE_IMAGE_CREATE_INFO,
		.imageType = VK_IMAGE_TYPE_2D,
		.format = VK_FORMAT_R8_UNORM,
		.extent = { width, height, 1 },
		.mipLevels = 1,
		.arrayLayers = 1,
		.samples = VK_SAMPLE_COUNT_1_BIT,
		.tiling = VK_IMAGE_TILING_OPTIMAL,
		.usage = VK_IMAGE_USAGE_STORAGE_BIT,
		.sharingMode = VK_SHARING_MODE_EXCLUSIVE,
		.initialLayout = VK_IMAGE_LAYOUT_UNDEFINED,
	};
	if (vkCreateImage(ctx->dev, &ici, NULL, &g->y_img) != VK_SUCCESS)
		return -EIO;

	ici.format = VK_FORMAT_R8G8_UNORM;
	ici.extent = (VkExtent3D){ width / 2u, height / 2u, 1 };
	if (vkCreateImage(ctx->dev, &ici, NULL, &g->uv_img) != VK_SUCCESS) {
		free_gpu_nv12(ctx, g);
		return -EIO;
	}

	VkMemoryRequirements ry, ruv;
	vkGetImageMemoryRequirements(ctx->dev, g->y_img, &ry);
	vkGetImageMemoryRequirements(ctx->dev, g->uv_img, &ruv);
	uint32_t common = ry.memoryTypeBits & ruv.memoryTypeBits;
	int mti = find_mem_type(&ctx->mem_props, common, 0,
				VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT);
	if (mti < 0) {
		free_gpu_nv12(ctx, g);
		return -ENOMEM;
	}

	VkDeviceSize uv_off = (ry.size + ruv.alignment - 1u) & ~(ruv.alignment - 1u);
	VkDeviceSize total = uv_off + ruv.size;
	VkMemoryAllocateInfo mai = {
		.sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO,
		.allocationSize = total,
		.memoryTypeIndex = (uint32_t)mti,
	};
	if (vkAllocateMemory(ctx->dev, &mai, NULL, &g->mem) != VK_SUCCESS) {
		free_gpu_nv12(ctx, g);
		return -ENOMEM;
	}
	if (vkBindImageMemory(ctx->dev, g->y_img, g->mem, 0) != VK_SUCCESS ||
	    vkBindImageMemory(ctx->dev, g->uv_img, g->mem, uv_off) != VK_SUCCESS ||
	    create_plane_view(ctx->dev, g->y_img, VK_FORMAT_R8_UNORM, &g->y_view) != VK_SUCCESS ||
	    create_plane_view(ctx->dev, g->uv_img, VK_FORMAT_R8G8_UNORM, &g->uv_view) != VK_SUCCESS ||
	    transition_pair_to_general(ctx, g->y_img, g->uv_img) < 0) {
		free_gpu_nv12(ctx, g);
		return -EIO;
	}
	return 0;
}

static int ensure_tnr_images(struct vk_dewarp_ctx *ctx, uint32_t w, uint32_t h)
{
	if (ctx->tnr_w == w && ctx->tnr_h == h && ctx->tnr_cur.mem != VK_NULL_HANDLE)
		return 0;
	free_gpu_nv12(ctx, &ctx->tnr_cur);
	free_gpu_nv12(ctx, &ctx->tnr_hist[0]);
	free_gpu_nv12(ctx, &ctx->tnr_hist[1]);
	ctx->tnr_w = 0;
	ctx->tnr_h = 0;
	ctx->tnr_valid = false;
	ctx->tnr_hist_idx = 0;

	if (alloc_gpu_nv12(ctx, &ctx->tnr_cur, w, h) < 0 ||
	    alloc_gpu_nv12(ctx, &ctx->tnr_hist[0], w, h) < 0 ||
	    alloc_gpu_nv12(ctx, &ctx->tnr_hist[1], w, h) < 0) {
		free_gpu_nv12(ctx, &ctx->tnr_cur);
		free_gpu_nv12(ctx, &ctx->tnr_hist[0]);
		free_gpu_nv12(ctx, &ctx->tnr_hist[1]);
		return -ENOMEM;
	}
	ctx->tnr_w = w;
	ctx->tnr_h = h;
	return 0;
}

void vk_dewarp_reset_history(struct vk_dewarp_ctx *ctx)
{
	if (!ctx)
		return;
	ctx->tnr_valid = false;
}

/* ── Public Vulkan lifecycle ───────────────────────────────────────────── */

int vk_dewarp_init(struct vk_dewarp_ctx *ctx)
{
	memset(ctx, 0, sizeof(*ctx));

	VkApplicationInfo ai = {
		.sType = VK_STRUCTURE_TYPE_APPLICATION_INFO,
		.pApplicationName = "pw-isp-dewarp",
		.applicationVersion = VK_MAKE_VERSION(1, 0, 0),
		.apiVersion = VK_API_VERSION_1_2,
	};
	VkInstanceCreateInfo ici = {
		.sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO,
		.pApplicationInfo = &ai,
	};
	if (vkCreateInstance(&ici, NULL, &ctx->inst) != VK_SUCCESS) {
		fprintf(stderr, "pw-isp-dewarp: vkCreateInstance failed\n");
		return -ENODEV;
	}

	uint32_t ndev = 0;
	vkEnumeratePhysicalDevices(ctx->inst, &ndev, NULL);
	if (ndev == 0) {
		fprintf(stderr, "pw-isp-dewarp: no Vulkan physical devices found\n");
		vk_dewarp_destroy(ctx);
		return -ENODEV;
	}
	VkPhysicalDevice *devs = calloc(ndev, sizeof(*devs));
	if (!devs) {
		vk_dewarp_destroy(ctx);
		return -ENOMEM;
	}
	vkEnumeratePhysicalDevices(ctx->inst, &ndev, devs);

	static const char *const req_exts[] = {
		VK_KHR_EXTERNAL_MEMORY_FD_EXTENSION_NAME,
		VK_EXT_EXTERNAL_MEMORY_DMA_BUF_EXTENSION_NAME,
		VK_EXT_IMAGE_DRM_FORMAT_MODIFIER_EXTENSION_NAME,
	};
	const VkFormatFeatureFlags req_feat =
		VK_FORMAT_FEATURE_SAMPLED_IMAGE_BIT |
		VK_FORMAT_FEATURE_SAMPLED_IMAGE_FILTER_LINEAR_BIT |
		VK_FORMAT_FEATURE_STORAGE_IMAGE_BIT;

	int best_score = -1;
	uint32_t best_qf = 0;
	for (uint32_t i = 0; i < ndev; i++) {
		if (!pdev_has_extensions(devs[i], req_exts, 3))
			continue;
		if (!pdev_supports_linear_mod_format(devs[i], VK_FORMAT_R8_UNORM, req_feat) ||
		    !pdev_supports_linear_mod_format(devs[i], VK_FORMAT_R8G8_UNORM, req_feat))
			continue;

		uint32_t nqf = 0;
		vkGetPhysicalDeviceQueueFamilyProperties(devs[i], &nqf, NULL);
		VkQueueFamilyProperties *qfs = calloc(nqf, sizeof(*qfs));
		if (!qfs)
			continue;
		vkGetPhysicalDeviceQueueFamilyProperties(devs[i], &nqf, qfs);
		int qf_idx = -1;
		for (uint32_t q = 0; q < nqf; q++) {
			if (qfs[q].queueFlags & VK_QUEUE_COMPUTE_BIT) {
				qf_idx = (int)q;
				break;
			}
		}
		free(qfs);
		if (qf_idx < 0)
			continue;

		VkPhysicalDeviceProperties props;
		vkGetPhysicalDeviceProperties(devs[i], &props);
		int score = 1;
		if (props.deviceType == VK_PHYSICAL_DEVICE_TYPE_INTEGRATED_GPU)
			score = 100;
		else if (props.deviceType == VK_PHYSICAL_DEVICE_TYPE_DISCRETE_GPU)
			score = 90;
		else if (props.deviceType == VK_PHYSICAL_DEVICE_TYPE_CPU)
			score = 1;

		if (score > best_score) {
			best_score = score;
			ctx->pdev = devs[i];
			best_qf = (uint32_t)qf_idx;
		}
	}
	free(devs);

	if (ctx->pdev == VK_NULL_HANDLE) {
		fprintf(stderr, "pw-isp-dewarp: no Vulkan GPU with DMA-BUF + DRM linear modifier R8/R8G8 support\n");
		vk_dewarp_destroy(ctx);
		return -ENODEV;
	}

	ctx->queue_family = best_qf;
	VkPhysicalDeviceProperties props;
	vkGetPhysicalDeviceProperties(ctx->pdev, &props);
	snprintf(ctx->device_name, sizeof(ctx->device_name), "%s", props.deviceName);
	vkGetPhysicalDeviceMemoryProperties(ctx->pdev, &ctx->mem_props);

	uint32_t nqf = 0;
	vkGetPhysicalDeviceQueueFamilyProperties(ctx->pdev, &nqf, NULL);
	VkQueueFamilyProperties *qfs = calloc(nqf, sizeof(*qfs));
	if (qfs) {
		vkGetPhysicalDeviceQueueFamilyProperties(ctx->pdev, &nqf, qfs);
		if (best_qf < nqf && qfs[best_qf].timestampValidBits > 0 &&
		    props.limits.timestampPeriod > 0.0f) {
			ctx->gpu_timestamps = true;
			ctx->timestamp_period_ns = props.limits.timestampPeriod;
		}
		free(qfs);
	}

	float prio = 1.0f;
	VkDeviceQueueCreateInfo qci = {
		.sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO,
		.queueFamilyIndex = ctx->queue_family,
		.queueCount = 1,
		.pQueuePriorities = &prio,
	};
	VkDeviceCreateInfo dci = {
		.sType = VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO,
		.queueCreateInfoCount = 1,
		.pQueueCreateInfos = &qci,
		.enabledExtensionCount = 3,
		.ppEnabledExtensionNames = req_exts,
	};
	if (vkCreateDevice(ctx->pdev, &dci, NULL, &ctx->dev) != VK_SUCCESS) {
		fprintf(stderr, "pw-isp-dewarp: vkCreateDevice failed\n");
		vk_dewarp_destroy(ctx);
		return -ENODEV;
	}

	vkGetDeviceQueue(ctx->dev, ctx->queue_family, 0, &ctx->queue);
	ctx->pfn_get_memory_fd =
		(PFN_vkGetMemoryFdKHR)vkGetDeviceProcAddr(ctx->dev, "vkGetMemoryFdKHR");
	ctx->pfn_get_memory_fd_props =
		(PFN_vkGetMemoryFdPropertiesKHR)vkGetDeviceProcAddr(ctx->dev, "vkGetMemoryFdPropertiesKHR");
	if (!ctx->pfn_get_memory_fd || !ctx->pfn_get_memory_fd_props) {
		fprintf(stderr, "pw-isp-dewarp: missing VK_KHR_external_memory_fd entrypoints\n");
		vk_dewarp_destroy(ctx);
		return -ENOSYS;
	}

	/* Hardware bilinear sampler for Y and UV planes */
	VkSamplerCreateInfo sci = {
		.sType = VK_STRUCTURE_TYPE_SAMPLER_CREATE_INFO,
		.magFilter = VK_FILTER_LINEAR,
		.minFilter = VK_FILTER_LINEAR,
		.mipmapMode = VK_SAMPLER_MIPMAP_MODE_NEAREST,
		.addressModeU = VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE,
		.addressModeV = VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE,
		.addressModeW = VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE,
		.unnormalizedCoordinates = VK_FALSE,
	};
	if (vkCreateSampler(ctx->dev, &sci, NULL, &ctx->linear_sampler) != VK_SUCCESS)
		goto err;

	/* Descriptor set layout: 0=srcY, 1=srcUV, 2=dstY, 3=dstUV */
	VkDescriptorSetLayoutBinding bindings[4] = {
		{ 0, VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, 1, VK_SHADER_STAGE_COMPUTE_BIT, &ctx->linear_sampler },
		{ 1, VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, 1, VK_SHADER_STAGE_COMPUTE_BIT, &ctx->linear_sampler },
		{ 2, VK_DESCRIPTOR_TYPE_STORAGE_IMAGE,          1, VK_SHADER_STAGE_COMPUTE_BIT, NULL },
		{ 3, VK_DESCRIPTOR_TYPE_STORAGE_IMAGE,          1, VK_SHADER_STAGE_COMPUTE_BIT, NULL },
	};
	VkDescriptorSetLayoutCreateInfo dslci = {
		.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO,
		.bindingCount = 4,
		.pBindings = bindings,
	};
	if (vkCreateDescriptorSetLayout(ctx->dev, &dslci, NULL, &ctx->dsl) != VK_SUCCESS)
		goto err;

	VkPushConstantRange pcr = {
		.stageFlags = VK_SHADER_STAGE_COMPUTE_BIT,
		.offset = 0,
		.size = sizeof(struct vk_dewarp_push),
	};
	VkPipelineLayoutCreateInfo plci = {
		.sType = VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO,
		.setLayoutCount = 1,
		.pSetLayouts = &ctx->dsl,
		.pushConstantRangeCount = 1,
		.pPushConstantRanges = &pcr,
	};
	if (vkCreatePipelineLayout(ctx->dev, &plci, NULL, &ctx->pipe_layout) != VK_SUCCESS)
		goto err;

	VkShaderModuleCreateInfo smci = {
		.sType = VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO,
		.codeSize = sizeof(dewarp_nv12_spv),
		.pCode = dewarp_nv12_spv,
	};
	if (vkCreateShaderModule(ctx->dev, &smci, NULL, &ctx->shader) != VK_SUCCESS)
		goto err;

	VkComputePipelineCreateInfo cpci = {
		.sType = VK_STRUCTURE_TYPE_COMPUTE_PIPELINE_CREATE_INFO,
		.stage = {
			.sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO,
			.stage = VK_SHADER_STAGE_COMPUTE_BIT,
			.module = ctx->shader,
			.pName = "main",
		},
		.layout = ctx->pipe_layout,
	};
	if (vkCreateComputePipelines(ctx->dev, VK_NULL_HANDLE, 1, &cpci, NULL, &ctx->pipeline) != VK_SUCCESS)
		goto err;

	/* Pass 2: Temporal IIR descriptor set layout (8 storage images) & pipeline */
	VkDescriptorSetLayoutBinding tnr_bindings[8];
	for (uint32_t i = 0; i < 8; i++) {
		tnr_bindings[i] = (VkDescriptorSetLayoutBinding){
			.binding = i,
			.descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_IMAGE,
			.descriptorCount = 1,
			.stageFlags = VK_SHADER_STAGE_COMPUTE_BIT,
		};
	}
	VkDescriptorSetLayoutCreateInfo tdslci = {
		.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO,
		.bindingCount = 8,
		.pBindings = tnr_bindings,
	};
	if (vkCreateDescriptorSetLayout(ctx->dev, &tdslci, NULL, &ctx->tnr_dsl) != VK_SUCCESS)
		goto err;

	VkPushConstantRange tpcr = {
		.stageFlags = VK_SHADER_STAGE_COMPUTE_BIT,
		.offset = 0,
		.size = 4u * sizeof(uint32_t),
	};
	VkPipelineLayoutCreateInfo tplci = {
		.sType = VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO,
		.setLayoutCount = 1,
		.pSetLayouts = &ctx->tnr_dsl,
		.pushConstantRangeCount = 1,
		.pPushConstantRanges = &tpcr,
	};
	if (vkCreatePipelineLayout(ctx->dev, &tplci, NULL, &ctx->tnr_pipe_layout) != VK_SUCCESS)
		goto err;

	VkShaderModuleCreateInfo tsmci = {
		.sType = VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO,
		.codeSize = sizeof(temporal_nv12_spv),
		.pCode = temporal_nv12_spv,
	};
	if (vkCreateShaderModule(ctx->dev, &tsmci, NULL, &ctx->tnr_shader) != VK_SUCCESS)
		goto err;

	VkComputePipelineCreateInfo tcpci = {
		.sType = VK_STRUCTURE_TYPE_COMPUTE_PIPELINE_CREATE_INFO,
		.stage = {
			.sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO,
			.stage = VK_SHADER_STAGE_COMPUTE_BIT,
			.module = ctx->tnr_shader,
			.pName = "main",
		},
		.layout = ctx->tnr_pipe_layout,
	};
	if (vkCreateComputePipelines(ctx->dev, VK_NULL_HANDLE, 1, &tcpci, NULL, &ctx->tnr_pipeline) != VK_SUCCESS)
		goto err;

	VkDescriptorPoolSize psizes[2] = {
		{ VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER, 2 },
		{ VK_DESCRIPTOR_TYPE_STORAGE_IMAGE,          10 },
	};
	VkDescriptorPoolCreateInfo dpci = {
		.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO,
		.maxSets = 2,
		.poolSizeCount = 2,
		.pPoolSizes = psizes,
	};
	if (vkCreateDescriptorPool(ctx->dev, &dpci, NULL, &ctx->desc_pool) != VK_SUCCESS)
		goto err;

	VkDescriptorSetLayout dsls[2] = { ctx->dsl, ctx->tnr_dsl };
	VkDescriptorSet dsets[2] = { VK_NULL_HANDLE, VK_NULL_HANDLE };
	VkDescriptorSetAllocateInfo dsai = {
		.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO,
		.descriptorPool = ctx->desc_pool,
		.descriptorSetCount = 2,
		.pSetLayouts = dsls,
	};
	if (vkAllocateDescriptorSets(ctx->dev, &dsai, dsets) != VK_SUCCESS)
		goto err;
	ctx->desc_set = dsets[0];
	ctx->tnr_desc_set = dsets[1];

	VkCommandPoolCreateInfo cmdpci = {
		.sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO,
		.flags = VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT,
		.queueFamilyIndex = ctx->queue_family,
	};
	if (vkCreateCommandPool(ctx->dev, &cmdpci, NULL, &ctx->cmd_pool) != VK_SUCCESS)
		goto err;

	VkCommandBufferAllocateInfo cbai = {
		.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO,
		.commandPool = ctx->cmd_pool,
		.level = VK_COMMAND_BUFFER_LEVEL_PRIMARY,
		.commandBufferCount = 1,
	};
	if (vkAllocateCommandBuffers(ctx->dev, &cbai, &ctx->cmd_buf) != VK_SUCCESS)
		goto err;

	VkFenceCreateInfo fci = { .sType = VK_STRUCTURE_TYPE_FENCE_CREATE_INFO };
	if (vkCreateFence(ctx->dev, &fci, NULL, &ctx->fence) != VK_SUCCESS)
		goto err;

	if (ctx->gpu_timestamps) {
		VkQueryPoolCreateInfo qpci = {
			.sType = VK_STRUCTURE_TYPE_QUERY_POOL_CREATE_INFO,
			.queryType = VK_QUERY_TYPE_TIMESTAMP,
			.queryCount = 2,
		};
		if (vkCreateQueryPool(ctx->dev, &qpci, NULL, &ctx->query_pool) != VK_SUCCESS)
			ctx->gpu_timestamps = false;
	}

	return 0;

err:
	fprintf(stderr, "pw-isp-dewarp: Vulkan pipeline initialization failed\n");
	vk_dewarp_destroy(ctx);
	return -EIO;
}

void vk_dewarp_destroy(struct vk_dewarp_ctx *ctx)
{
	if (ctx->dev) {
		vkDeviceWaitIdle(ctx->dev);
		free_gpu_nv12(ctx, &ctx->tnr_cur);
		free_gpu_nv12(ctx, &ctx->tnr_hist[0]);
		free_gpu_nv12(ctx, &ctx->tnr_hist[1]);
		if (ctx->query_pool)  vkDestroyQueryPool(ctx->dev, ctx->query_pool, NULL);
		if (ctx->fence)       vkDestroyFence(ctx->dev, ctx->fence, NULL);
		if (ctx->cmd_pool)    vkDestroyCommandPool(ctx->dev, ctx->cmd_pool, NULL);
		if (ctx->desc_pool)   vkDestroyDescriptorPool(ctx->dev, ctx->desc_pool, NULL);
		if (ctx->tnr_pipeline)    vkDestroyPipeline(ctx->dev, ctx->tnr_pipeline, NULL);
		if (ctx->tnr_shader)      vkDestroyShaderModule(ctx->dev, ctx->tnr_shader, NULL);
		if (ctx->tnr_pipe_layout) vkDestroyPipelineLayout(ctx->dev, ctx->tnr_pipe_layout, NULL);
		if (ctx->tnr_dsl)         vkDestroyDescriptorSetLayout(ctx->dev, ctx->tnr_dsl, NULL);
		if (ctx->pipeline)    vkDestroyPipeline(ctx->dev, ctx->pipeline, NULL);
		if (ctx->shader)      vkDestroyShaderModule(ctx->dev, ctx->shader, NULL);
		if (ctx->pipe_layout) vkDestroyPipelineLayout(ctx->dev, ctx->pipe_layout, NULL);
		if (ctx->dsl)         vkDestroyDescriptorSetLayout(ctx->dev, ctx->dsl, NULL);
		if (ctx->linear_sampler) vkDestroySampler(ctx->dev, ctx->linear_sampler, NULL);
		vkDestroyDevice(ctx->dev, NULL);
	}
	if (ctx->inst)
		vkDestroyInstance(ctx->inst, NULL);
	memset(ctx, 0, sizeof(*ctx));
}

int vk_dewarp_import_in(struct vk_dewarp_ctx *ctx, struct vk_in_buf *in,
			int dmabuf_fd, uint32_t width, uint32_t height,
			uint32_t stride, size_t buf_size)
{
	memset(in, 0, sizeof(*in));
	in->width = width;
	in->height = height;
	in->stride = stride;

	VkMemoryFdPropertiesKHR fdp = {
		.sType = VK_STRUCTURE_TYPE_MEMORY_FD_PROPERTIES_KHR,
	};
	if (ctx->pfn_get_memory_fd_props(ctx->dev,
					 VK_EXTERNAL_MEMORY_HANDLE_TYPE_DMA_BUF_BIT_EXT,
					 dmabuf_fd, &fdp) != VK_SUCCESS) {
		fprintf(stderr, "pw-isp-dewarp: vkGetMemoryFdPropertiesKHR failed\n");
		return -EINVAL;
	}

	if (create_nv12_plane_images(ctx->dev, width, height, stride,
				     VK_IMAGE_USAGE_SAMPLED_BIT,
				     &in->y_img, &in->uv_img) != VK_SUCCESS) {
		fprintf(stderr, "pw-isp-dewarp: failed to create imported NV12 images\n");
		return -EIO;
	}

	VkMemoryRequirements ry, ruv;
	vkGetImageMemoryRequirements(ctx->dev, in->y_img, &ry);
	vkGetImageMemoryRequirements(ctx->dev, in->uv_img, &ruv);

	uint32_t common_bits = fdp.memoryTypeBits & ry.memoryTypeBits & ruv.memoryTypeBits;
	int mti = find_mem_type(&ctx->mem_props, common_bits, 0,
				VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT);
	if (mti < 0) {
		fprintf(stderr, "pw-isp-dewarp: no compatible Vulkan memory type for V4L2 DMA-BUF (bits=0x%x)\n",
			common_bits);
		vk_dewarp_free_in(ctx, in);
		return -EINVAL;
	}

	VkDeviceSize alloc_sz = ry.size > ruv.size ? ry.size : ruv.size;
	if ((VkDeviceSize)buf_size > alloc_sz)
		alloc_sz = (VkDeviceSize)buf_size;

	int dup_fd = fcntl(dmabuf_fd, F_DUPFD_CLOEXEC, 0);
	if (dup_fd < 0) {
		vk_dewarp_free_in(ctx, in);
		return -errno;
	}

	VkImportMemoryFdInfoKHR imfi = {
		.sType = VK_STRUCTURE_TYPE_IMPORT_MEMORY_FD_INFO_KHR,
		.handleType = VK_EXTERNAL_MEMORY_HANDLE_TYPE_DMA_BUF_BIT_EXT,
		.fd = dup_fd,
	};
	VkMemoryAllocateInfo mai = {
		.sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO,
		.pNext = &imfi,
		.allocationSize = alloc_sz,
		.memoryTypeIndex = (uint32_t)mti,
	};
	if (vkAllocateMemory(ctx->dev, &mai, NULL, &in->mem) != VK_SUCCESS) {
		close(dup_fd);
		fprintf(stderr, "pw-isp-dewarp: vkAllocateMemory(import DMA-BUF) failed\n");
		vk_dewarp_free_in(ctx, in);
		return -EIO;
	}

	if (vkBindImageMemory(ctx->dev, in->y_img, in->mem, 0) != VK_SUCCESS ||
	    vkBindImageMemory(ctx->dev, in->uv_img, in->mem, 0) != VK_SUCCESS) {
		fprintf(stderr, "pw-isp-dewarp: vkBindImageMemory(in) failed\n");
		vk_dewarp_free_in(ctx, in);
		return -EIO;
	}

	if (create_plane_view(ctx->dev, in->y_img, VK_FORMAT_R8_UNORM, &in->y_view) != VK_SUCCESS ||
	    create_plane_view(ctx->dev, in->uv_img, VK_FORMAT_R8G8_UNORM, &in->uv_view) != VK_SUCCESS) {
		vk_dewarp_free_in(ctx, in);
		return -EIO;
	}

	if (transition_pair_to_general(ctx, in->y_img, in->uv_img) < 0) {
		vk_dewarp_free_in(ctx, in);
		return -EIO;
	}
	return 0;
}

void vk_dewarp_free_in(struct vk_dewarp_ctx *ctx, struct vk_in_buf *in)
{
	if (!ctx->dev)
		return;
	if (in->uv_view) vkDestroyImageView(ctx->dev, in->uv_view, NULL);
	if (in->y_view)  vkDestroyImageView(ctx->dev, in->y_view, NULL);
	if (in->uv_img)  vkDestroyImage(ctx->dev, in->uv_img, NULL);
	if (in->y_img)   vkDestroyImage(ctx->dev, in->y_img, NULL);
	if (in->mem)     vkFreeMemory(ctx->dev, in->mem, NULL);
	memset(in, 0, sizeof(*in));
}

int vk_dewarp_alloc_out(struct vk_dewarp_ctx *ctx, struct vk_out_buf *out,
			uint32_t width, uint32_t height)
{
	memset(out, 0, sizeof(*out));
	out->dmabuf_fd = -1;
	out->width = width & ~1u;
	out->height = height & ~1u;
	out->stride = align_up_u32(out->width, 64u);

	if (create_nv12_plane_images(ctx->dev, out->width, out->height, out->stride,
				     VK_IMAGE_USAGE_STORAGE_BIT | VK_IMAGE_USAGE_SAMPLED_BIT,
				     &out->y_img, &out->uv_img) != VK_SUCCESS) {
		fprintf(stderr, "pw-isp-dewarp: failed to create output NV12 images\n");
		return -EIO;
	}

	VkMemoryRequirements ry, ruv;
	vkGetImageMemoryRequirements(ctx->dev, out->y_img, &ry);
	vkGetImageMemoryRequirements(ctx->dev, out->uv_img, &ruv);

	uint32_t common_bits = ry.memoryTypeBits & ruv.memoryTypeBits;
	int mti = find_mem_type(&ctx->mem_props, common_bits,
				VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT |
				VK_MEMORY_PROPERTY_HOST_COHERENT_BIT,
				VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT |
				VK_MEMORY_PROPERTY_HOST_CACHED_BIT);
	if (mti < 0) {
		fprintf(stderr, "pw-isp-dewarp: no coherent host-visible Vulkan memory for output DMA-BUF\n");
		vk_dewarp_free_out(ctx, out);
		return -ENOMEM;
	}

	VkDeviceSize nv12_sz = (VkDeviceSize)out->stride * out->height * 3u / 2u;
	VkDeviceSize alloc_sz = ry.size > ruv.size ? ry.size : ruv.size;
	if (nv12_sz > alloc_sz)
		alloc_sz = nv12_sz;
	out->size = (size_t)nv12_sz;

	VkExportMemoryAllocateInfo emai = {
		.sType = VK_STRUCTURE_TYPE_EXPORT_MEMORY_ALLOCATE_INFO,
		.handleTypes = VK_EXTERNAL_MEMORY_HANDLE_TYPE_DMA_BUF_BIT_EXT,
	};
	VkMemoryAllocateInfo mai = {
		.sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO,
		.pNext = &emai,
		.allocationSize = alloc_sz,
		.memoryTypeIndex = (uint32_t)mti,
	};
	if (vkAllocateMemory(ctx->dev, &mai, NULL, &out->mem) != VK_SUCCESS) {
		fprintf(stderr, "pw-isp-dewarp: vkAllocateMemory(export DMA-BUF) failed\n");
		vk_dewarp_free_out(ctx, out);
		return -ENOMEM;
	}

	if (vkBindImageMemory(ctx->dev, out->y_img, out->mem, 0) != VK_SUCCESS ||
	    vkBindImageMemory(ctx->dev, out->uv_img, out->mem, 0) != VK_SUCCESS) {
		fprintf(stderr, "pw-isp-dewarp: vkBindImageMemory(out) failed\n");
		vk_dewarp_free_out(ctx, out);
		return -EIO;
	}

	VkMemoryGetFdInfoKHR gfi = {
		.sType = VK_STRUCTURE_TYPE_MEMORY_GET_FD_INFO_KHR,
		.memory = out->mem,
		.handleType = VK_EXTERNAL_MEMORY_HANDLE_TYPE_DMA_BUF_BIT_EXT,
	};
	if (ctx->pfn_get_memory_fd(ctx->dev, &gfi, &out->dmabuf_fd) != VK_SUCCESS ||
	    out->dmabuf_fd < 0) {
		fprintf(stderr, "pw-isp-dewarp: vkGetMemoryFdKHR failed\n");
		vk_dewarp_free_out(ctx, out);
		return -EIO;
	}
	fcntl(out->dmabuf_fd, F_SETFD, FD_CLOEXEC);

	if (vkMapMemory(ctx->dev, out->mem, 0, alloc_sz, 0, &out->mapped) != VK_SUCCESS) {
		fprintf(stderr, "pw-isp-dewarp: vkMapMemory(out) failed\n");
		vk_dewarp_free_out(ctx, out);
		return -EIO;
	}

	if (create_plane_view(ctx->dev, out->y_img, VK_FORMAT_R8_UNORM, &out->y_view) != VK_SUCCESS ||
	    create_plane_view(ctx->dev, out->uv_img, VK_FORMAT_R8G8_UNORM, &out->uv_view) != VK_SUCCESS) {
		vk_dewarp_free_out(ctx, out);
		return -EIO;
	}

	if (transition_pair_to_general(ctx, out->y_img, out->uv_img) < 0) {
		vk_dewarp_free_out(ctx, out);
		return -EIO;
	}
	return 0;
}

void vk_dewarp_free_out(struct vk_dewarp_ctx *ctx, struct vk_out_buf *out)
{
	if (out->dmabuf_fd >= 0) {
		close(out->dmabuf_fd);
		out->dmabuf_fd = -1;
	}
	if (ctx->dev) {
		if (out->mapped && out->mem) {
			vkUnmapMemory(ctx->dev, out->mem);
			out->mapped = NULL;
		}
		if (out->uv_view) vkDestroyImageView(ctx->dev, out->uv_view, NULL);
		if (out->y_view)  vkDestroyImageView(ctx->dev, out->y_view, NULL);
		if (out->uv_img)  vkDestroyImage(ctx->dev, out->uv_img, NULL);
		if (out->y_img)   vkDestroyImage(ctx->dev, out->y_img, NULL);
		if (out->mem)     vkFreeMemory(ctx->dev, out->mem, NULL);
	}
	memset(out, 0, sizeof(*out));
	out->dmabuf_fd = -1;
}

int vk_dewarp_dispatch(struct vk_dewarp_ctx *ctx,
		       const struct vk_in_buf *in,
		       const struct vk_out_buf *out,
		       const struct vk_dewarp_push *pc,
		       double *gpu_ms_out)
{
	if (ensure_tnr_images(ctx, out->width, out->height) < 0)
		return -ENOMEM;

	struct vk_gpu_nv12 *prev_h = &ctx->tnr_hist[ctx->tnr_hist_idx];
	struct vk_gpu_nv12 *next_h = &ctx->tnr_hist[ctx->tnr_hist_idx ^ 1u];

	/* Pass 1 descriptors: in(Y,UV) -> tnr_cur(Y,UV) */
	VkDescriptorImageInfo imgs1[4] = {
		{ .sampler = ctx->linear_sampler, .imageView = in->y_view,          .imageLayout = VK_IMAGE_LAYOUT_GENERAL },
		{ .sampler = ctx->linear_sampler, .imageView = in->uv_view,         .imageLayout = VK_IMAGE_LAYOUT_GENERAL },
		{ .sampler = VK_NULL_HANDLE,      .imageView = ctx->tnr_cur.y_view, .imageLayout = VK_IMAGE_LAYOUT_GENERAL },
		{ .sampler = VK_NULL_HANDLE,      .imageView = ctx->tnr_cur.uv_view,.imageLayout = VK_IMAGE_LAYOUT_GENERAL },
	};
	/* Pass 2 descriptors: cur(Y,UV) + prev(Y,UV) -> out(Y,UV) + next(Y,UV) */
	VkDescriptorImageInfo imgs2[8] = {
		{ .imageView = ctx->tnr_cur.y_view,  .imageLayout = VK_IMAGE_LAYOUT_GENERAL },
		{ .imageView = ctx->tnr_cur.uv_view, .imageLayout = VK_IMAGE_LAYOUT_GENERAL },
		{ .imageView = prev_h->y_view,       .imageLayout = VK_IMAGE_LAYOUT_GENERAL },
		{ .imageView = prev_h->uv_view,      .imageLayout = VK_IMAGE_LAYOUT_GENERAL },
		{ .imageView = out->y_view,          .imageLayout = VK_IMAGE_LAYOUT_GENERAL },
		{ .imageView = out->uv_view,         .imageLayout = VK_IMAGE_LAYOUT_GENERAL },
		{ .imageView = next_h->y_view,       .imageLayout = VK_IMAGE_LAYOUT_GENERAL },
		{ .imageView = next_h->uv_view,      .imageLayout = VK_IMAGE_LAYOUT_GENERAL },
	};
	VkWriteDescriptorSet writes[12];
	for (uint32_t i = 0; i < 4; i++) {
		writes[i] = (VkWriteDescriptorSet){
			.sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET,
			.dstSet = ctx->desc_set,
			.dstBinding = i,
			.descriptorCount = 1,
			.descriptorType = i < 2 ? VK_DESCRIPTOR_TYPE_COMBINED_IMAGE_SAMPLER
						: VK_DESCRIPTOR_TYPE_STORAGE_IMAGE,
			.pImageInfo = &imgs1[i],
		};
	}
	for (uint32_t i = 0; i < 8; i++) {
		writes[4 + i] = (VkWriteDescriptorSet){
			.sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET,
			.dstSet = ctx->tnr_desc_set,
			.dstBinding = i,
			.descriptorCount = 1,
			.descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_IMAGE,
			.pImageInfo = &imgs2[i],
		};
	}
	vkUpdateDescriptorSets(ctx->dev, 12, writes, 0, NULL);

	if (vkResetCommandBuffer(ctx->cmd_buf, 0) != VK_SUCCESS)
		return -EIO;

	VkCommandBufferBeginInfo bi = {
		.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO,
		.flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT,
	};
	if (vkBeginCommandBuffer(ctx->cmd_buf, &bi) != VK_SUCCESS)
		return -EIO;

	/* Invalidate GPU caches for freshly DMA-written V4L2 input planes */
	VkImageMemoryBarrier pre[2] = {
		{
			.sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER,
			.srcAccessMask = VK_ACCESS_MEMORY_WRITE_BIT,
			.dstAccessMask = VK_ACCESS_SHADER_READ_BIT,
			.oldLayout = VK_IMAGE_LAYOUT_GENERAL,
			.newLayout = VK_IMAGE_LAYOUT_GENERAL,
			.srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
			.dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
			.image = in->y_img,
			.subresourceRange = { VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1 },
		},
		{
			.sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER,
			.srcAccessMask = VK_ACCESS_MEMORY_WRITE_BIT,
			.dstAccessMask = VK_ACCESS_SHADER_READ_BIT,
			.oldLayout = VK_IMAGE_LAYOUT_GENERAL,
			.newLayout = VK_IMAGE_LAYOUT_GENERAL,
			.srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
			.dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
			.image = in->uv_img,
			.subresourceRange = { VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1 },
		},
	};
	vkCmdPipelineBarrier(ctx->cmd_buf,
			     VK_PIPELINE_STAGE_ALL_COMMANDS_BIT,
			     VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT,
			     0, 0, NULL, 0, NULL, 2, pre);

	bool record_ts = (gpu_ms_out != NULL && ctx->gpu_timestamps);
	if (record_ts) {
		vkCmdResetQueryPool(ctx->cmd_buf, ctx->query_pool, 0, 2);
		vkCmdWriteTimestamp(ctx->cmd_buf, VK_PIPELINE_STAGE_TOP_OF_PIPE_BIT,
				    ctx->query_pool, 0);
	}

	uint32_t gx = ((out->width >> 1) + 15u) / 16u;
	uint32_t gy = ((out->height >> 1) + 15u) / 16u;

	/* Pass 1: Rectilinear dewarp + 5x5 bilateral spatial denoise */
	vkCmdBindPipeline(ctx->cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, ctx->pipeline);
	vkCmdBindDescriptorSets(ctx->cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE,
				ctx->pipe_layout, 0, 1, &ctx->desc_set, 0, NULL);
	vkCmdPushConstants(ctx->cmd_buf, ctx->pipe_layout, VK_SHADER_STAGE_COMPUTE_BIT,
			   0, sizeof(*pc), pc);
	vkCmdDispatch(ctx->cmd_buf, gx, gy, 1);

	/* Pass 1 -> Pass 2 barrier on tnr_cur */
	VkImageMemoryBarrier mid[2] = {
		{
			.sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER,
			.srcAccessMask = VK_ACCESS_SHADER_WRITE_BIT,
			.dstAccessMask = VK_ACCESS_SHADER_READ_BIT,
			.oldLayout = VK_IMAGE_LAYOUT_GENERAL,
			.newLayout = VK_IMAGE_LAYOUT_GENERAL,
			.srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
			.dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
			.image = ctx->tnr_cur.y_img,
			.subresourceRange = { VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1 },
		},
		{
			.sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER,
			.srcAccessMask = VK_ACCESS_SHADER_WRITE_BIT,
			.dstAccessMask = VK_ACCESS_SHADER_READ_BIT,
			.oldLayout = VK_IMAGE_LAYOUT_GENERAL,
			.newLayout = VK_IMAGE_LAYOUT_GENERAL,
			.srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
			.dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
			.image = ctx->tnr_cur.uv_img,
			.subresourceRange = { VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1 },
		},
	};
	vkCmdPipelineBarrier(ctx->cmd_buf,
			     VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT,
			     VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT,
			     0, 0, NULL, 0, NULL, 2, mid);

	/* Pass 2: Motion-adaptive 3x3 patch temporal IIR */
	uint32_t tpc[4] = { out->width, out->height, ctx->tnr_valid ? 0u : 1u, 0u };
	vkCmdBindPipeline(ctx->cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE, ctx->tnr_pipeline);
	vkCmdBindDescriptorSets(ctx->cmd_buf, VK_PIPELINE_BIND_POINT_COMPUTE,
				ctx->tnr_pipe_layout, 0, 1, &ctx->tnr_desc_set, 0, NULL);
	vkCmdPushConstants(ctx->cmd_buf, ctx->tnr_pipe_layout, VK_SHADER_STAGE_COMPUTE_BIT,
			   0, sizeof(tpc), tpc);
	vkCmdDispatch(ctx->cmd_buf, gx, gy, 1);

	if (record_ts) {
		vkCmdWriteTimestamp(ctx->cmd_buf, VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT,
				    ctx->query_pool, 1);
	}

	/* Make GPU writes visible to DMA-BUF/host reads and next-frame history reads */
	VkImageMemoryBarrier post[4] = {
		{
			.sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER,
			.srcAccessMask = VK_ACCESS_SHADER_WRITE_BIT,
			.dstAccessMask = VK_ACCESS_HOST_READ_BIT | VK_ACCESS_MEMORY_READ_BIT,
			.oldLayout = VK_IMAGE_LAYOUT_GENERAL,
			.newLayout = VK_IMAGE_LAYOUT_GENERAL,
			.srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
			.dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
			.image = out->y_img,
			.subresourceRange = { VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1 },
		},
		{
			.sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER,
			.srcAccessMask = VK_ACCESS_SHADER_WRITE_BIT,
			.dstAccessMask = VK_ACCESS_HOST_READ_BIT | VK_ACCESS_MEMORY_READ_BIT,
			.oldLayout = VK_IMAGE_LAYOUT_GENERAL,
			.newLayout = VK_IMAGE_LAYOUT_GENERAL,
			.srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
			.dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
			.image = out->uv_img,
			.subresourceRange = { VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1 },
		},
		{
			.sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER,
			.srcAccessMask = VK_ACCESS_SHADER_WRITE_BIT,
			.dstAccessMask = VK_ACCESS_SHADER_READ_BIT,
			.oldLayout = VK_IMAGE_LAYOUT_GENERAL,
			.newLayout = VK_IMAGE_LAYOUT_GENERAL,
			.srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
			.dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
			.image = next_h->y_img,
			.subresourceRange = { VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1 },
		},
		{
			.sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER,
			.srcAccessMask = VK_ACCESS_SHADER_WRITE_BIT,
			.dstAccessMask = VK_ACCESS_SHADER_READ_BIT,
			.oldLayout = VK_IMAGE_LAYOUT_GENERAL,
			.newLayout = VK_IMAGE_LAYOUT_GENERAL,
			.srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
			.dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
			.image = next_h->uv_img,
			.subresourceRange = { VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1 },
		},
	};
	vkCmdPipelineBarrier(ctx->cmd_buf,
			     VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT,
			     VK_PIPELINE_STAGE_HOST_BIT | VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT | VK_PIPELINE_STAGE_ALL_COMMANDS_BIT,
			     0, 0, NULL, 0, NULL, 4, post);

	if (vkEndCommandBuffer(ctx->cmd_buf) != VK_SUCCESS)
		return -EIO;

	vkResetFences(ctx->dev, 1, &ctx->fence);
	VkSubmitInfo si = {
		.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO,
		.commandBufferCount = 1,
		.pCommandBuffers = &ctx->cmd_buf,
	};
	if (vkQueueSubmit(ctx->queue, 1, &si, ctx->fence) != VK_SUCCESS)
		return -EIO;
	if (vkWaitForFences(ctx->dev, 1, &ctx->fence, VK_TRUE, UINT64_MAX) != VK_SUCCESS)
		return -EIO;

	ctx->tnr_hist_idx ^= 1u;
	ctx->tnr_valid = true;

	if (record_ts) {
		uint64_t ts[2] = { 0, 0 };
		if (vkGetQueryPoolResults(ctx->dev, ctx->query_pool, 0, 2, sizeof(ts), ts,
					  sizeof(uint64_t), VK_QUERY_RESULT_64_BIT) == VK_SUCCESS &&
		    ts[1] >= ts[0]) {
			*gpu_ms_out = (double)(ts[1] - ts[0]) * (double)ctx->timestamp_period_ns * 1e-6;
		} else {
			*gpu_ms_out = -1.0;
		}
	}
	return 0;
}
