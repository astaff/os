// Included after the private DRM device definition. The Blood command is
// read synchronously by ioctl while both borrowed slices remain alive.
#include <sys/auxv.h>
#include <asm/hwcap.h>
namespace {
struct AgbPacket { asahi_cmd_header header; asahi_cmd_compute compute; };
static_assert(sizeof(AgbPacket) == 136 && sizeof(asahi_cmd_header) == 8);
static_assert(offsetof(AgbPacket, compute) == 8 && sizeof(asahi_cmd_compute) == 128);
static_assert(offsetof(asahi_cmd_compute, flags) == 0);
static_assert(offsetof(asahi_cmd_compute, cdm_ctrl_stream_base) == 8);
static_assert(offsetof(asahi_cmd_compute, cdm_ctrl_stream_end) == 16);
static_assert(offsetof(asahi_cmd_compute, ts) == 48 && sizeof(asahi_timestamp) == 8);
static_assert(sizeof(asahi_sync) == 16 && offsetof(asahi_sync, timeline_value) == 8);
static_assert(ASAHI_CMD_COMPUTE == 1 && ASAHI_BARRIER_NONE == 65535 && ASAHI_SYNC_TIMELINE_SYNCOBJ == 1);
static_assert(AGX_BO_SLC_PIN == 1 && AGX_BO_SLC_STREAM == 2 && AGX_BO_READONLY == 16 && AGX_BO_WRITEBACK == 32);

} // namespace

extern "C" uint64_t agb_os_alloc(uint64_t device, uint64_t bytes, uint32_t flags, uint32_t kind) {
    auto *dev = reinterpret_cast<agx_drm_device *>(device);
    const char *label = kind == 4 ? "agb_gemm_f16" : kind == 5 ? "agb_gemm_splitk" :
                        kind == 3 ? "agb_codes" : kind == 1 ? "agx_repack" : kind == 2 ? "agx_host" : "agx_buf";
    auto *bo = agb_native_alloc(dev, bytes, flags, label);
    if (bo && agb::trace) ++agb::stats.acquired;
    return reinterpret_cast<uint64_t>(bo);
}

extern "C" int32_t agb_os_try_free(uint64_t device, uint64_t bo) {
    int rc = agb_native_free(reinterpret_cast<agx_drm_device *>(device), reinterpret_cast<agx_bo *>(bo));
    if (!rc && agb::trace) ++agb::stats.freed;
    return rc;
}

extern "C" void agb_os_discard(uint64_t device, uint64_t bo) {
    if (int rc = agb_os_try_free(device, bo)) {
        AGX_LOG_ERROR("Cannot discard unpublished GPU buffer (%d)", rc);
        std::abort();
    }
}

// Serialize ownership transfers with publication and retirement of the queue.
// The four fixed mappings used to bootstrap the device stay driver-owned.
agx_bo *agb_alloc_tensor(agx_drm_device *dev, size_t bytes, uint32_t kind) {
    std::lock_guard<std::mutex> lock(dev->submit_mutex);
    uint64_t borrowed = 0;
    auto key = agb_acquire(dev->blood_queue, reinterpret_cast<uint64_t>(dev), bytes, kind, &borrowed);
    agb::check_runtime();
    if (!key || !borrowed) return nullptr;
    auto *bo = reinterpret_cast<agx_bo *>(borrowed);
    bo->blood_owner = key;
    return bo;
}

static agx_bo *agb_track(agx_drm_device *dev, agx_bo *bo) {
    if (!bo || !agb::runtime) return bo;
    std::lock_guard<std::mutex> lock(dev->submit_mutex);
    if (agb::trace) ++agb::stats.acquired;
    auto key = agb_adopt(dev->blood_queue, reinterpret_cast<uint64_t>(dev), reinterpret_cast<uint64_t>(bo));
    agb::check_runtime();
    if (!key) return nullptr; // Blood already freed the unclaimed BO.
    bo->blood_owner = key;
    return bo;
}

agx_bo *agx_bo_alloc(agx_drm_device *dev, size_t size, uint32_t flags, const char *label) {
    return agb_track(dev, agb_native_alloc(dev, size, flags, label));
}

void agx_bo_free(agx_drm_device *dev, agx_bo *bo) {
    if (!bo) return;
    if (!agb::runtime) {
        agb_native_free(dev, bo);
        return;
    }
    if (!dev || dev != bo->dev || !bo->blood_owner) std::abort();
    std::lock_guard<std::mutex> lock(dev->submit_mutex);
    int rc = agb_release(bo->blood_owner, reinterpret_cast<uint64_t>(dev),
                         reinterpret_cast<uint64_t>(bo), dev->blood_queue);
    agb::check_runtime();
    if (rc != 1) {
        AGX_LOG_ERROR("Blood refused buffer retirement (%d), stopping before reuse", rc);
        std::abort();
    }
}

extern "C" int32_t agb_os_submit(uint64_t device, const uint64_t *packet, size_t words,
                                const uint64_t *signal, size_t nsignal) {
    auto *dev = reinterpret_cast<agx_drm_device *>(device);
    if (words != 17 || nsignal != 2) return -EINVAL;
    asahi_submit sub{};
    sub.syncs = reinterpret_cast<uint64_t>(signal);
    sub.cmdbuf = reinterpret_cast<uint64_t>(packet);
    sub.queue_id = dev->queue_id;
    sub.out_sync_count = 1;
    sub.cmdbuf_size = sizeof(AgbPacket);
    if (drm_ioctl_retry(dev->fd, IOCTL_ASAHI_SUBMIT, &sub) != 0) return -errno;
    if (agb::trace) ++agb::stats.submits;
    return 0;
}

extern "C" int32_t agb_os_wait(uint64_t device, uint64_t point, uint64_t timeout) {
    return agx_drm_wait_timeline(reinterpret_cast<agx_drm_device *>(device), point, timeout);
}

// Used by ggml callbacks without an error return. A failed wait must
// never make a staging slot available or expose incomplete host data.
void agb_finish_before_reuse(agx_drm_device *dev, uint64_t point, uint64_t native_timeout) {
    if (!agb::runtime) {
        (void) agx_drm_wait_timeline(dev, point, native_timeout);
        return;
    }
    const uint64_t published = dev ? dev->submitted_timeline.load(std::memory_order_acquire) : 0;
    const auto rc = agb_sync(reinterpret_cast<uint64_t>(dev), point, published);
    agb::check_runtime();
    if (agb::trace) ++agb::stats.host_syncs;
    if (rc != 1) {
        AGX_LOG_ERROR("Host synchronization failed for timeline %llu (%d)", (unsigned long long) point, rc);
        std::abort();
    }
}

extern "C" uint64_t agb_os_now_us() { return monotonic_now_ns() / 1000; }
extern "C" void agb_os_relax(uint32_t kind) {
    // Only use the second WFE if Linux advertises periodic timer events.
    // The caller rechecks the fence after spurious wakes and timeouts.
    static const bool event_stream = (getauxval(AT_HWCAP) & HWCAP_EVTSTRM) != 0;
    if (kind == 1 && event_stream) {
        __asm__ __volatile__("sevl; wfe; wfe" ::: "memory");
        return;
    }
    for (int i = 0; i < 32; ++i) __asm__ __volatile__("yield" ::: "memory");
}
