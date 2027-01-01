// Fault injection without a GPU. Link the very same archive as the backend.
#include "agx_runtime.h"
#include <atomic>
#include <cassert>
#include <cerrno>
#include <cstdint>
#include <cstdio>
#include <thread>
#include <initializer_list>

static int submits, waits, frees, attempts, submit_rc, wait_rc, unbind_rc;
static uint64_t clock_us, timeout, first_timeout;
static int event_sleeps, fast_polls, complete_after;
static bool clock_stopped;
static bool fail_alloc, expected_busy;
static uint64_t expected_point = 1;
static uint64_t expected_wait = 2, expected_unbind;
static std::atomic<bool> pause_wait{}, inside_wait{}, pause_alloc{}, inside_alloc{};
static std::atomic<bool> pause_unbind{}, inside_unbind{};

extern "C" uint64_t agb_os_alloc(uint64_t dev, uint64_t bytes, uint32_t flags, uint32_t kind) {
    assert(dev == 10);
    assert((bytes == 65536 && flags == 49 && kind == 1) ||
           (bytes == 36 * 1024 * 1024 && flags == 33 && kind == 4) ||
           (bytes == 16 * 1024 * 1024 && flags == 33 && kind == 5));
    if (pause_alloc) {
        inside_alloc = true;
        while (pause_alloc) std::this_thread::yield();
    }
    return fail_alloc ? 0 : 90;
}

extern "C" int32_t agb_os_try_free(uint64_t dev, uint64_t bo) {
    assert(dev == 10 && (expected_unbind ? bo == expected_unbind : (bo == 90 || bo == 91)));
    ++attempts;
    if (pause_unbind) {
        inside_unbind = true;
        while (pause_unbind) std::this_thread::yield();
    }
    if (unbind_rc) return unbind_rc;
    ++frees;
    return 0;
}

extern "C" void agb_os_discard(uint64_t dev, uint64_t bo) {
    assert(agb_os_try_free(dev, bo) == 0);
}

extern "C" int agb_os_submit(uint64_t dev, const uint64_t *cmd, size_t nc, const uint64_t *sync, size_t ns) {
    ++submits;
    assert(dev == 10 && nc == 17 && ns == 2);
    assert(cmd[0] == (expected_busy ? 0x0000ffff00800001ULL : 0xffffffff00800001ULL));
    assert(cmd[1] == 0 && cmd[2] == 4096 && cmd[3] == 8192);
    assert(cmd[7] == 17 && cmd[8] == 0x800000011ULL);
    for (size_t i = 4; i < 17; ++i) if (i != 7 && i != 8) assert(cmd[i] == 0);
    assert(sync[0] == 0xb00000001ULL && sync[1] == expected_point);
    return submit_rc;
}

extern "C" int agb_os_wait(uint64_t dev, uint64_t pt, uint64_t ns) {
    assert(dev == 10 && pt == expected_wait);
    if (!waits++) first_timeout = ns;
    timeout = ns;
    if (pause_wait) {
        inside_wait = true;
        while (pause_wait) std::this_thread::yield();
    }
    return complete_after && waits >= complete_after ? 0 : wait_rc;
}

extern "C" uint64_t agb_os_now_us() { return clock_us; }
extern "C" void agb_os_relax(uint32_t kind) {
    assert(kind <= 1);
    ++(kind ? event_sleeps : fast_polls);
    if (!clock_stopped) clock_us += 100;
}

// Inject failure at any boundary of a multi-chunk recording.
// Non-dense paths elide the leading reuse barrier on the first chunk (wave
// scheduling already inserts a strong USC barrier before a routed op).
static int emitted, fail_at;
static int emit(uint64_t encoder, unsigned phase, unsigned first = 0, unsigned count = 0) {
    if (encoder == 26 || encoder == 27) {
        // First chunk: route, pack, barrier, dot (4). Later chunks: barrier, route, pack, barrier, dot (5).
        const unsigned sequence[] = {0, 5, 1, 2, 3};
        const unsigned pos = unsigned(emitted + 1);
        assert(sequence[pos % 5] == phase);
        const unsigned chunk = 2048;
        const unsigned index = pos / 5;
        const unsigned tokens = index == 2u ? 1u : chunk;
        const unsigned blocks_per_tok = encoder == 26 ? 16u : 8u;
        if (phase == 5 || phase == 1 || phase == 3) {
            assert(first == index * chunk);
            assert(count == (phase == 1 ? tokens * blocks_per_tok : tokens));
        }
        return ++emitted == fail_at ? -EIO : 0;
    }
    if (encoder == 25) {
        const unsigned pos = unsigned(emitted + 1);
        assert(pos % 5 == phase);
        assert(first == (phase == 1 || phase == 3 || phase == 4 ? pos / 5 : 0u));
        assert(count == (phase == 1 ? 8u : phase >= 3 ? 1u : 0u));
        return ++emitted == fail_at ? -EIO : 0;
    }
    if (encoder == 24) {
        assert(emitted % 4 == int(phase));
        assert(!first && count == (phase == 1 ? 624u : phase == 3 ? 1u : 0u));
    } else {
        assert(encoder == 23);
        const unsigned pos = unsigned(emitted + 1);
        assert(pos % 4 == phase);
        if (phase & 1) {
            const auto index = pos / 4;
            assert(first == index * 2048u);
            assert(count == (index == 2 ? 1u : 2048u) * (phase == 1 ? 16u : 1u));
        }
    }
    return ++emitted == fail_at ? -EIO : 0;
}
extern "C" int32_t agb_emit_barrier(uint64_t encoder) {
    if (encoder == 24) return emit(encoder, emitted % 4 == 0 ? 0 : 2);
    const unsigned stride = encoder >= 25 ? 5u : 4u;
    const unsigned pos = unsigned(emitted + 1);
    return emit(encoder, pos % stride == 0 ? 0 : 2);
}
extern "C" int32_t agb_emit_route(uint64_t encoder, uint32_t first, uint32_t count, uint64_t offset) {
    assert(count <= 2048 && offset == 8519680 && offset + 4ull * (8 * count + 1 + ((count * 8 + 15) / 16) + 256) <= 8590340);
    return emit(encoder, 5, first, count);
}
extern "C" int32_t agb_emit_pack(uint64_t encoder, uint32_t first, uint32_t blocks) {
    return emit(encoder, 1, first, blocks);
}
extern "C" int32_t agb_emit_dot(uint64_t encoder, uint32_t first, uint32_t count, uint32_t index) {
    assert(index == 0 || (encoder == 25 && index == 1));
    return emit(encoder, 3 + index, first, count);
}

// Compare the real Blood queue with a simple host model. The fake device
// recycles the same 32 native addresses, sometimes before an older release
// is retried. A failed submission must not make a later wait target a hole.
static void check_history() {
    uint64_t active[32] = {}, stale[32] = {}, published = 0;
    uint64_t q = agb_open(10, 11), other = agb_open(10, 12);
    assert(q && other && q != other);
    int owned = 0, issued = 0, initial_frees = frees;
    expected_wait = 0;
    complete_after = wait_rc = unbind_rc = 0;
    uint32_t seed = 123456789;
    for (int step = 0; step < 32768; ++step) {
        seed = seed * 1664525u + 1013904223u;
        unsigned slot = seed >> 27;
        const unsigned action = (seed >> 16) & 15u;
        expected_unbind = 100 + slot;
        const int prev_waits = waits, prev_attempts = attempts;
        if (action < 4) {
            submit_rc = action == 0 ? -EIO : 0;
            expected_busy = published > 0 && (seed & 1u);
            expected_point = published + 1;
            uint64_t completed = published - unsigned(expected_busy);
            int rc = agb_submit(q, 10, 4096, 8192, published, completed, 0, 17, 0, 8, &published);
            if (!submit_rc) ++expected_wait;
            assert(rc == (submit_rc ? -EIO : 1) && published == expected_wait);
        } else if (action == 4 && owned) {
            assert(agb_close(q, 10) == -EBUSY);
        } else if (!active[slot]) {
            active[slot] = agb_adopt(q, 10, expected_unbind);
            assert(active[slot] && active[slot] != stale[slot]);
            ++issued;
            ++owned;
        } else if (action == 5) {
            assert(agb_release(active[slot], 10, expected_unbind, other) == -EINVAL);
        } else if (action == 6) {
            assert(agb_release(active[slot], 10, expected_unbind + 1, q) == -EINVAL);
        } else {
            wait_rc = action == 7 && published ? -ETIMEDOUT : 0;
            unbind_rc = action == 8 ? -EIO : 0;
            int rc = agb_release(active[slot], 10, expected_unbind, q);
            assert(waits == prev_waits + int(published != 0));
            assert(attempts == prev_attempts + int(!wait_rc));
            assert(rc == (wait_rc ? wait_rc : unbind_rc ? unbind_rc : 1));
            if (rc == 1) {
                stale[slot] = active[slot];
                active[slot] = 0;
                --owned;
            }
            wait_rc = unbind_rc = 0;
        }
        if (stale[slot]) {
            int before = attempts;
            assert(agb_release(stale[slot], 10, expected_unbind, q) == -EINVAL && attempts == before);
        }
        assert(frees - initial_frees == issued - owned && agbrt_last_trap_code() == 0);
    }
    for (unsigned i = 0; i < 32; ++i) {
        expected_unbind = 100 + i;
        if (active[i]) assert(agb_release(active[i], 10, expected_unbind, q) == 1);
    }
    assert(frees == initial_frees + issued && agb_close(q, 10) == 1 && agb_close(other, 10) == 1);
    printf("PASS 32768 operations, %d recycled allocations, %llu published submissions\n",
           issued, (unsigned long long) published);
}

int main() {
    auto cap = agb_scratch_bytes();
    assert(cap == 8519680);
    assert(agb_record(23, 1, 512, 8, 1) == -ENOSPC);
    assert(agb_record(23, cap, 513, 8, 1) == -EINVAL);
    assert(agb_record(23, cap, 512, 8, 8193) == -EINVAL);
    assert(!emitted);
    for (fail_at = 1; fail_at <= 12; ++fail_at) {
        emitted = 0;
        auto rc = agb_record(23, cap, 512, 8, 4097);
        if (fail_at < 12) assert(rc == -EIO && emitted == fail_at);
        else assert(rc == 1 && emitted == 11);
    }
    emitted = 0;
    assert(agb_record(24, 624 * 68 - 1, 19968, 1, 1) == -ENOSPC);
    assert(agb_record(24, cap, 19968, 8, 1) == -EINVAL);
    assert(agb_record(24, cap, 19968, 1, 2) == -EINVAL);
    assert(!emitted);
    for (fail_at = 1; fail_at <= 5; ++fail_at) {
        emitted = 0;
        auto rc = agb_record(24, 624 * 68, 19968, 1, 1);
        if (fail_at < 5) assert(rc == -EIO && emitted == fail_at);
        else assert(rc == 1 && emitted == 4);
    }
    emitted = 0;
    assert(agb_record_pair(25, cap, 0) == -EINVAL);
    assert(agb_record_pair(25, cap, 9) == -EINVAL);
    assert(agb_record_pair(25, 8 * 260 - 1, 2) == -ENOSPC);
    assert(!emitted);
    for (fail_at = 1; fail_at <= 10; ++fail_at) {
        emitted = 0;
        auto rc = agb_record_pair(25, 8 * 260, 2);
        if (fail_at < 10) assert(rc == -EIO && emitted == fail_at);
        else assert(rc == 1 && emitted == 9);
    }
    emitted = 0;
    const auto grouped = agb_grouped_bytes();
    assert(grouped == cap + 70660);
    assert(agb_record_grouped(26, grouped - 1, 512, 8, 256) == -ENOSPC);
    assert(agb_record_grouped(26, grouped, 512, 1, 256) == -EINVAL);
    assert(agb_record_grouped(26, grouped, 2048, 8, 256) == -EINVAL);
    assert(!emitted);
    for (auto enc : {26u, 27u}) {
        for (fail_at = 1; fail_at <= 15; ++fail_at) {
            emitted = 0;
            int rc = enc == 26 ? agb_record_grouped(enc, grouped, 512, 8, 4097)
                               : agb_record_grouped(enc, grouped, 2048, 1, 4097);
            if (fail_at <= 14) assert(rc == -EIO && emitted == fail_at);
            else assert(rc == 1 && emitted == 14);
        }
    }
    puts("PASS bounded scratch, producer/barrier/read ordering and 56 injected recording failures");
    assert(!agb_open(0, 11) && !agb_open(10, 0));
    uint64_t q = agb_open(10, 11), other = agb_open(10, 12);
    assert(q && other && q != other);
    uint64_t borrowed = 99;
    fail_alloc = true;
    assert(!agb_acquire(q, 10, 65536, 1, &borrowed) && !borrowed);
    fail_alloc = false;
    assert(!agb_acquire(q, 10, UINT64_MAX, 1, &borrowed));
    assert(!agb_acquire(q, 10, 65536, 33, &borrowed));
    assert(!agb_acquire(q, 17, 65536, 1, &borrowed) && !borrowed);
    assert(!agb_acquire(0, 10, 65536, 1, &borrowed) && !borrowed);
    uint64_t key = agb_acquire(q, 10, 65536, 1, &borrowed);
    assert(key && borrowed == 90);
    assert(agb_close(q, 10) == -EBUSY && !waits);
    assert(agb_close(q, 99) == -EINVAL);
    assert(agb_close(key, 10) == -EINVAL);
    uint64_t last = 0;
    auto submit = [&](uint64_t previous, uint64_t completed, uint64_t end = 8192) {
        return agb_submit(q, 10, 4096, end, previous, completed, 0, 17, 0, 8, &last);
    };
    assert(submit(0, 0, 4096) == -EINVAL);
    assert(submit(1, 0) == -EINVAL && submit(0, 1) == -EINVAL && !submits);
    assert(submit(UINT64_MAX, 0) == -EINVAL);
    submit_rc = -EIO;
    assert(submit(0, 0) == -EIO && last == 0);
    submit_rc = 1;
    assert(submit(0, 0) == -EIO && last == 0);
    submit_rc = 0;
    assert(submit(0, 0) == 1 && last == 1);
    assert(submit(0, 0) == -EINVAL && last == 1);
    expected_busy = true;
    expected_point = 2;
    assert(submit(1, 0) == 1 && last == 2);
    assert(submits == 4);
    waits = 0;
    assert(agb_sync(0, 2, 2) == -EINVAL && agb_sync(10, 0, 2) == -EINVAL);
    assert(agb_sync(10, 3, 2) == -EINVAL && !waits);
    assert(agb_sync(10, 2, last) == 1 && waits == 1 && timeout == UINT64_MAX);
    assert(agb_sync(10, 2, last + 1) == 1 && waits == 2);
    for (int error : {-ETIME, -ETIMEDOUT}) {
        wait_rc = error;
        assert(agb_sync(10, 2, last) == error);
        waits = 0;
        assert(agb_wait(10, 2, 10000) == error && waits == 8);
        assert(first_timeout == 9700000 && timeout == UINT64_MAX);
        waits = event_sleeps = fast_polls = 0;
        assert(agb_wait_event(0, 2, 0, 2000) == -EINVAL);
        assert(agb_wait_event(10, 0, 0, 2000) == -EINVAL);
        assert(agb_wait_event(10, 2, 0, 60001) == -EINVAL && !waits);
        assert(agb_wait_event(10, 2, 10000, 0) == error && waits == 1 && timeout == UINT64_MAX);
        waits = 0;
        assert(agb_wait_event(10, 2, 10000, 2000) == error && waits == 23);
        assert(first_timeout == 8000000 && timeout == UINT64_MAX);
        assert(event_sleeps == 20 && !fast_polls);
        waits = event_sleeps = fast_polls = 0;
        complete_after = 19;
        assert(agb_wait_event(10, 2, 1400, 3000) == 1 && waits == 19);
        assert(event_sleeps == 11 && fast_polls == 7);
        complete_after = waits = 0;
        clock_stopped = true;
        assert(agb_wait_event(10, 2, 100, 5000) == error && waits == 4097 && timeout == UINT64_MAX);
        clock_stopped = false;
        waits = 0;
        assert(agb_wait_event(10, 2, UINT64_MAX, 100) == error && first_timeout == 1000000000);
        assert(agb_release(key, 10, borrowed, q) == error && frees == 0);
    }
    assert(agb_release(key, 11, borrowed, q) == -EINVAL && frees == 0);
    assert(agb_release(key, 10, 91, q) == -EINVAL && frees == 0);
    assert(agb_release(key, 10, borrowed, other) == -EINVAL && frees == 0);
    assert(agb_close(other, 10) == 1);
    for (int error : {-EIO, 1}) {
        wait_rc = error;
        assert(agb_sync(10, 2, last) == -EIO);
        assert(agb_wait(10, 2, 0) == -EIO);
        assert(agb_wait_event(10, 2, 0, 3200) == -EIO);
        assert(agb_wait_event(10, 2, 10000, 3200) == -EIO);
        assert(agb_release(key, 10, borrowed, q) == -EIO && frees == 0);
    }
    assert(agb_close(q, 10) == -EBUSY);
    wait_rc = 0;
    assert(!attempts);
    for (int error : {-EIO, -EBUSY, 1}) {
        unbind_rc = error;
        assert(agb_release(key, 10, borrowed, q) == (error < 0 ? error : -EIO));
        assert(frees == 0 && agb_close(q, 10) == -EBUSY);
    }
    assert(attempts == 3);
    unbind_rc = 0;
    pause_wait = true;
    pause_unbind = true;
    std::thread worker([&] {
        assert(agb_release(key, 10, borrowed, q) == 1);
        assert(agbrt_last_trap_code() == 0);
    });
    while (!inside_wait) std::this_thread::yield();
    assert(agb_release(key, 10, borrowed, q) == -EBUSY && frees == 0);
    assert(agb_close(q, 10) == -EBUSY);
    assert(submit(2, 2) == -EBUSY && submits == 4);
    pause_wait = false;
    while (!inside_unbind) std::this_thread::yield();
    assert(agb_release(key, 10, borrowed, q) == -EBUSY && frees == 0);
    assert(agb_close(q, 10) == -EBUSY);
    assert(submit(2, 2) == -EBUSY && submits == 4);
    pause_unbind = false;
    worker.join();
    assert(agb_release(key, 10, borrowed, q) == -EINVAL && frees == 1);
    // Recycling a native address must not bring an old generation back to life.
    for (int i = 0; i < 1024; ++i) {
        auto fresh = agb_adopt(q, 10, 90);
        assert(fresh && fresh != key);
        assert(agb_release(key, 10, 90, q) == -EINVAL);
        assert(agb_release(fresh, 10, 90, q) == 1);
    }
    assert(frees == 1025);
    wait_rc = -EIO;
    assert(agb_close(q, 10) == -EIO);
    wait_rc = 0;
    assert(agb_close(q, 10) == 1 && agb_close(q, 10) == -EINVAL);
    assert(submit(2, 2) == -EINVAL && submits == 4);
    assert(!agb_acquire(q, 10, 65536, 1, &borrowed) && !borrowed && frees == 1025);
    // A failed adoption still retires the native object it received.
    assert(!agb_adopt(q, 10, 91) && frees == 1026);
    auto cold = agb_open(10, 13);
    assert(cold);
    pause_alloc = true;
    std::thread creator([&] { key = agb_acquire(cold, 10, 65536, 1, &borrowed); });
    while (!inside_alloc) std::this_thread::yield();
    assert(agb_close(cold, 10) == -EBUSY);
    pause_alloc = false;
    creator.join();
    assert(key && borrowed == 90 && agb_close(cold, 10) == -EBUSY);
    assert(agb_release(key, 10, borrowed, cold) == 1 && frees == 1027);
    assert(agb_close(cold, 10) == 1);
    auto gemm = agb_open(10, 13);
    assert(gemm);
    assert(!agb_acquire(gemm, 10, 36 * 1024 * 1024 + 1, 4, &borrowed) && !borrowed);
    assert(!agb_acquire(gemm, 10, 16 * 1024 * 1024 + 1, 5, &borrowed) && !borrowed);
    for (unsigned kind : {4u, 5u}) {
        key = agb_acquire(gemm, 10, kind == 4 ? 262144 : 2129920, kind, &borrowed);
        assert(key && borrowed == 90 && agb_close(gemm, 10) == -EBUSY);
        assert(agb_release(key, 10, borrowed, gemm) == 1);
    }
    assert(agb_close(gemm, 10) == 1 && frees == 1029);
    assert(agbrt_last_trap_code() == 0);
    puts("PASS ownership, GEMM scratch, failed submission, timeouts, VM error, failed unbind, concurrent release, 1024 handle generations");
    check_history();
}
