#pragma once
#include <algorithm>
#include <cstdint>
#include <vector>

// Test-only independent decoder of routes.blood. Each chunk addresses its
// own slice of the original table. The caller verifies storage bounds.
inline bool check_routes(const uint32_t *codes, const uint32_t *ids, uint32_t stride, uint32_t tokens) {
    if (!tokens || tokens > 1024 || stride < 8) return false;
    const uint32_t slots = tokens * 8;
    const uint32_t tiles = codes[slots];
    if (!tiles || tiles > tokens + 256) return false;
    std::vector<unsigned> seen(slots);
    for (uint32_t i = 0; i < slots; ++i) {
        const uint32_t id = codes[i] >> 16, pos = codes[i] & 65535;
        if (pos >= slots || seen[pos]++ || id != std::min(256u, ids[(pos / 8) * stride + pos % 8])) return false;
        if (i && (codes[i - 1] >> 16) > id) return false;
    }
    uint32_t expected = 0;
    for (uint32_t i = 0; i < tiles; ++i) {
        const uint32_t word = codes[slots + 1 + i];
        const uint32_t count = (word >> 28) + 1, id = (word >> 16) & 511, first = word & 65535;
        if (first != expected || !count || count > 16 || first + count > slots) return false;
        for (unsigned j = 0; j < count; ++j) {
            if ((codes[first + j] >> 16) != id) return false;
        }
        expected += count;
        if (count < 16 && expected < slots && (codes[expected] >> 16) == id) return false;
    }
    return expected == slots;
}
