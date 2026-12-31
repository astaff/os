#pragma once

#include "agx_runtime.h"
#include "agx_policy.h"
#include <atomic>
#include <charconv>
#include <cstdio>
#include <cstdlib>
#include <cstring>

namespace agb {
inline bool enabled(const char *key) {
    const char *value = std::getenv(key);
    return value && std::strcmp(value, "1") == 0;
}

inline const bool runtime = enabled("AGB_RUNTIME");
inline const bool kernels = enabled("AGB_KERNELS");
inline const bool draft = kernels && enabled("AGB_DRAFT");
inline const bool trace = enabled("AGB_TRACE");
// The CPU reference in test-backend-ops inherits its parent's affinity.
inline const bool no_pin = enabled("AGB_NO_PIN");
inline const bool stock_wait = enabled("AGB_STOCK_WAIT");
inline const int event_us = [] {
    const char *value = std::getenv("AGB_EVENT_US");
    if (!runtime || !value) return -1;
    const char *end = value + std::strlen(value);
    int us = -1;
    auto parsed = std::from_chars(value, end, us);
    if (stock_wait || parsed.ec != std::errc{} || parsed.ptr != end || us < 0 || us > 60000) {
        std::fprintf(stderr, "Expected AGB_EVENT_US in 0..60000 and Blood waits enabled\n");
        std::abort();
    }
    return us;
}();

inline int wait(uint64_t device, uint64_t point, uint64_t estimate_us) {
    return event_us < 0 ? agb_wait(device, point, estimate_us)
                        : agb_wait_event(device, point, estimate_us, uint64_t(event_us));
}

struct Stats {
    std::atomic<unsigned> acquired{}, freed{}, submits{}, waits{}, q4{}, q5{}, q6{}, projections{}, gate_joins{};
    std::atomic<unsigned> paired{}, direct{}, grouped{}, host_syncs{};
    ~Stats() {
        if (trace) {
            std::fprintf(stderr, "[agb] alloc=%u free=%u submit=%u wait=%u q4=%u q5=%u q6=%u projections=%u gate_joins=%u paired=%u direct=%u grouped=%u host_syncs=%u\n",
                         acquired.load(), freed.load(), submits.load(), waits.load(),
                         q4.load(), q5.load(), q6.load(), projections.load(), gate_joins.load(),
                         paired.load(), direct.load(), grouped.load(), host_syncs.load());
        }
    }
};
inline Stats stats;

// Never silently continue after a trap. A successful ioctl may be in flight.
inline void check_runtime() {
    if (agbrt_last_trap_code()) {
        std::fprintf(stderr, "[agb] runtime trap %d\n", agbrt_last_trap_code());
        std::abort();
    }
}
} // namespace agb

struct agx_drm_device;
struct agx_bo;
void agb_finish_before_reuse(agx_drm_device *dev, uint64_t point, uint64_t native_timeout = UINT64_MAX);
agx_bo *agb_alloc_tensor(agx_drm_device *dev, size_t bytes, uint32_t kind);
