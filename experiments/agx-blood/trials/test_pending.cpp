#include "pending.hpp"

// Fake streams and address values. No GPU access.
int main(int argc, char **argv) {
    PendingAddresses first, second;
    int a = 0, b = 1;
    constexpr uint64_t base = 0x5000000000ull;
    constexpr size_t bytes = 16384;
    uint64_t addr = base + bytes - 1;
    uint8_t push[12] = {};
    std::memcpy(push + 4, &addr, sizeof(addr));
    first.record(&a, "reader", push, sizeof(push), 0);
    first.record(&b, "indirect", nullptr, 0, base + bytes);
    // Other devices and nonoverlapping mappings can be retired.
    second.before_unbind("other_device", base, bytes * 2);
    first.before_unbind("before", base - bytes, bytes);
    first.before_unbind("after", base + 2 * bytes, bytes);
    first.before_unbind("empty", addr, 0);
    if (argc == 2 && !std::strcmp(argv[1], "push")) first.before_unbind("push", base, bytes);
    // Successful submission transfers this check to the timeline policy.
    first.finish(&a, true);
    first.before_unbind("after_submit", base, bytes);
    if (argc == 2 && !std::strcmp(argv[1], "grid")) first.before_unbind("grid", base + bytes, bytes);
    // Cancelling another stream drops just its recording.
    first.finish(&b, false);
    first.before_unbind("after_cancel", base, bytes * 2);
    first.record(&a, "short", push, sizeof(push) - 1, 0);
    first.before_unbind("truncated", base, bytes);
    first.finish(&a, false);
}
