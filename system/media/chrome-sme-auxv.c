// SPDX-License-Identifier: MIT
// Process-local workaround candidate for the pinned Chrome executable only.
#define _GNU_SOURCE
#include <errno.h>
#include <stdatomic.h>
#include <stddef.h>
#include <string.h>
#include <sys/auxv.h>
#include <unistd.h>

#if defined(__aarch64__)
#include <asm/hwcap.h>
#elif defined(CHROME_SME_TEST_HOST)
// Test harness only. Shipping builds obtain the actual AArch64 kernel UAPI.
#define HWCAP_SVE (1UL << 22)
#define HWCAP2_SME (1UL << 23)
#else
#error "This workaround is for AArch64; CHROME_SME_TEST_HOST is tests only"
#endif

#ifndef CHROME_SME_EXECUTABLE
#error "The package must supply the canonical Chrome ELF path"
#endif

_Static_assert(HWCAP_SVE == (1UL << 22), "Unexpected kernel HWCAP_SVE ABI");
_Static_assert(HWCAP2_SME == (1UL << 23), "Unexpected kernel HWCAP2_SME ABI");

// glibc exports this implementation separately from its weak getauxval alias.
// Direct delegation avoids dynamic-loader lookup and recursive interposition.
extern unsigned long __getauxval(unsigned long type);

// 0=unknown, 1=other executable, 2=the pinned Chrome executable. A fork inherits
// the correct identity; exec loads a new instance. No heap, locks or environment.
static _Atomic unsigned int identity;

static int is_pinned_chrome(void) {
    unsigned int cached = atomic_load_explicit(&identity, memory_order_relaxed);
    if (cached == 0) {
        char executable[4096];
        const size_t expected = sizeof(CHROME_SME_EXECUTABLE) - 1;
        ssize_t count = readlink("/proc/self/exe", executable, sizeof(executable));
        cached = count == (ssize_t)expected && expected <= sizeof(executable) &&
                 memcmp(executable, CHROME_SME_EXECUTABLE, expected) == 0 ? 2 : 1;
        atomic_store_explicit(&identity, cached, memory_order_relaxed);
    }
    return cached == 2;
}

__attribute__((constructor)) static void cache_identity(void) {
    const int saved_errno = errno;
    (void)is_pinned_chrome();
    errno = saved_errno;
}

__attribute__((visibility("default")))
unsigned long getauxval(unsigned long type) {
    unsigned long value = __getauxval(type);
    const int result_errno = errno;
    if (type == AT_HWCAP2 && (value & HWCAP2_SME) && is_pinned_chrome() &&
        !(__getauxval(AT_HWCAP) & HWCAP_SVE)) {
        value &= ~HWCAP2_SME;
    }
    errno = result_errno;
    return value;
}
