// Host-only fault injection. Compile the same private driver and address
// allocator as the plugin, but replace ioctl at link time. No GPU is opened.
#if defined(__GNUC__) && !defined(__clang__)
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wsubobject-linkage"
#endif
#include "agx-drm.cpp"
#if defined(__GNUC__) && !defined(__clang__)
#pragma GCC diagnostic pop
#endif
#include <cassert>
#include <cstdarg>

static constexpr int fake_fd = -901;
static constexpr uint64_t va = 0x18000000;
static unsigned long fail;
static int timestamps, unbinds, closes, waits, queries;

extern "C" int __wrap_ioctl(int fd, unsigned long request, ...) {
    assert(fd == fake_fd);
    va_list args;
    va_start(args, request);
    auto *data = va_arg(args, void *);
    va_end(args);
    if (request == AGX_IOCTL_DRM_SYNCOBJ_TIMELINE_WAIT) {
        auto *arg = static_cast<agx_drm_syncobj_timeline_wait *>(data);
        assert(arg->count_handles == 1 && arg->timeout_nsec == INT64_MAX);
        assert(*reinterpret_cast<const uint64_t *>(arg->points) == 5);
        assert(*reinterpret_cast<const uint32_t *>(arg->handles) == 42);
        assert(arg->flags == AGX_DRM_SYNCOBJ_WAIT_ALL);
        ++waits;
    } else if (request == IOCTL_ASAHI_GET_PARAMS) {
        auto *arg = static_cast<asahi_get_params *>(data);
        assert(arg->param_group == ASAHI_PARAM_GROUP_VM_STATUS);
        ++queries;
    } else if (request == IOCTL_ASAHI_GEM_BIND_OBJECT) {
        auto *arg = static_cast<asahi_gem_bind_object *>(data);
        assert(arg->op == ASAHI_BIND_OBJECT_OP_UNBIND && arg->object_handle == 16);
        ++timestamps;
    } else if (request == IOCTL_ASAHI_VM_BIND) {
        auto *arg = static_cast<asahi_vm_bind *>(data);
        auto *op = reinterpret_cast<asahi_gem_bind_op *>(arg->userptr);
        assert(arg->num_binds == 1 && op->flags == ASAHI_BIND_UNBIND);
        assert(op->addr == va && op->range == AGX_PAGE_SIZE);
        ++unbinds;
    } else {
        assert(request == AGX_IOCTL_DRM_GEM_CLOSE);
        assert(static_cast<agx_drm_gem_close *>(data)->handle == 77);
        ++closes;
    }
    if (request != fail) return 0;
    errno = EIO;
    return -1;
}

// This test never records a dispatch.
extern "C" int32_t agb_emit_barrier(uint64_t) { std::abort(); }
extern "C" int32_t agb_emit_pack(uint64_t, uint32_t, uint32_t) { std::abort(); }
extern "C" int32_t agb_emit_route(uint64_t, uint32_t, uint32_t, uint64_t) { std::abort(); }
extern "C" int32_t agb_emit_dot(uint64_t, uint32_t, uint32_t, uint32_t) { std::abort(); }

int main() {
    assert(agb::runtime);
    {
        agx_drm_device test{};
        test.fd = fake_fd;
        test.syncobj = 42;
        test.submitted_timeline = test.timeline_value = 5;
        test.info.has_vm_status = true;
        auto sync = [&](uint64_t pt) {
            return agb_sync(reinterpret_cast<uint64_t>(&test), pt, test.submitted_timeline);
        };
        assert(sync(6) == -EINVAL && waits == 0);
        fail = AGX_IOCTL_DRM_SYNCOBJ_TIMELINE_WAIT;
        assert(sync(5) == -EIO && waits == 1 && !queries && !test.completed_timeline);
        fail = IOCTL_ASAHI_GET_PARAMS;
        assert(sync(5) == -EIO && waits == 2 && queries == 1 && test.completed_timeline == 5);
        // Even a cached completion must check the VM status before reuse.
        assert(sync(5) == -EIO && waits == 2 && queries == 2);
        int32_t vm_error = -EFAULT;
        test.vm_mirror_word = &vm_error;
        assert(sync(5) == -EFAULT && waits == 2 && queries == 2);
        fail = 0;
        vm_error = 0;
        agx_drm_sync_all(&test);
        assert(waits == 2 && queries == 2);
        std::puts("PASS failed wait, unavailable VM status and sticky VM error block host reuse");
    }
    agx_drm_device dev{};
    dev.fd = fake_fd;
    const auto d = reinterpret_cast<uint64_t>(&dev);
    const auto q = dev.blood_queue = agb_open(d, 42);
    assert(q);
    auto &arena = dev.va_slc_pin;
    arena.init(va, 2 * AGX_PAGE_SIZE);  // one allocation plus its guard
    auto *bo = new agx_bo{};
    bo->dev = &dev;
    bo->gpu_va = arena.alloc(AGX_PAGE_SIZE, AGX_PAGE_SIZE);
    assert(bo->gpu_va == va);
    bo->alloc_size = bo->size = AGX_PAGE_SIZE;
    bo->policy = AGX_CACHE_SLC_PIN;
    bo->handle = 77;
    bo->ts_obj_handle = 16;
    dev.slc_pin_bytes = AGX_PAGE_SIZE;
    assert(agb_track(&dev, bo) == bo);
    const auto key = bo->blood_owner, addr = reinterpret_cast<uint64_t>(bo);
    assert(key);
    for (auto rejected : {IOCTL_ASAHI_GEM_BIND_OBJECT, IOCTL_ASAHI_VM_BIND}) {
        fail = rejected;
        assert(agb_release(key, d, addr, q) == -EIO);
        assert(agb_close(q, d) == -EBUSY);
        assert(dev.slc_pin_bytes == AGX_PAGE_SIZE && !closes);
        assert(bo->blood_owner == key && arena.alloc(AGX_PAGE_SIZE, AGX_PAGE_SIZE) == 0);
    }
    // A successful timestamp detach followed by a failed VM detach must
    // retry just the VM operation. The very same handle can then retire.
    fail = 0;
    assert(agb_release(key, d, addr, q) == 1);
    assert(timestamps == 2 && unbinds == 2 && closes == 1);
    assert(agb_release(key, d, addr, q) == -EINVAL);
    assert(dev.slc_pin_bytes == 0 && arena.alloc(AGX_PAGE_SIZE, AGX_PAGE_SIZE) == va);
    assert(agb_close(q, d) == 1 && agbrt_last_trap_code() == 0);
    puts("PASS injected timestamp and VM unbind errors preserve handle, address and byte count until retry");
}
