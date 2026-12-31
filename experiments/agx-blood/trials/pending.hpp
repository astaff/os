// Debug-only check for retiring a GPU address between recording and submission.
// One instance per DRM device. No borrowed pointer is dereferenced by the checker.
#pragma once
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <map>
#include <mutex>
#include <string>

class PendingAddresses {
    struct Source {
        std::string kernel;
        size_t offset;
    };
    struct Recording {
        size_t launches = 0;
        std::map<uint64_t, Source> words;
    };
    std::mutex lock;
    std::map<const void *, Recording> streams;

public:
    // Push constants have no pointer type metadata. Consider every 64-bit value
    // starting on a four-byte boundary, including addresses inside a mapping.
    void record(const void *stream, const char *kernel, const void *args, size_t size, uint64_t grid) {
        std::lock_guard<std::mutex> guard(lock);
        Recording &r = streams[stream];
        ++r.launches;
        if (grid) r.words.try_emplace(grid, Source{kernel, SIZE_MAX});
        for (size_t off = 0; args && off + 8 <= size; off += 4) {
            uint64_t value;
            std::memcpy(&value, static_cast<const uint8_t *>(args) + off, 8);
            if (value) r.words.try_emplace(value, Source{kernel, off});
        }
    }

    void finish(const void *stream, bool submitted) {
        std::lock_guard<std::mutex> guard(lock);
        auto it = streams.find(stream);
        if (it == streams.end()) return;
        const auto &r = it->second;
        std::fprintf(stderr, "[pending] %s launches=%zu words=%zu\n",
                     submitted ? "submit" : "cancel", r.launches, r.words.size());
        streams.erase(it);
    }

    void before_unbind(const char *label, uint64_t base, size_t size) {
        if (!base || !size) return;
        std::lock_guard<std::mutex> guard(lock);
        for (const auto &entry : streams) {
            const auto &r = entry.second;
            auto it = r.words.lower_bound(base);
            if (it == r.words.end() || it->first - base >= size) continue;
            const auto &source = it->second;
            std::fprintf(stderr, "[pending] blocked buffer=%s bytes=%zu kernel=%s field=%s offset=%zu "
                         "interior=%llu launches=%zu\n", label, size, source.kernel.c_str(),
                         source.offset == SIZE_MAX ? "grid" : "push",
                         source.offset == SIZE_MAX ? 0 : source.offset,
                         (unsigned long long)(it->first - base), r.launches);
            std::fflush(stderr);
            // End only the diagnostic process. Never unbind or submit a suspect recording.
            std::_Exit(86);
        }
    }
};
