/*
 * TETHER devctl commands and payload structs for /dev/wdt0 (wdt-i6300esb).
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Payload structs use fixed-width types and explicit padding with no QNX headers, so host
 * unit tests and tools can include this header directly. The QNX devctl command numbers
 * are exposed only under __QNXNTO__.
 *
 * The /dev/tether0 devctls (TETHER_WAIT_FRAME, TETHER_RING, TETHER_GET_STATS) will be added
 * here with drivers/devp-ivshmem.
 */
#ifndef TETHER_DEVCTL_H
#define TETHER_DEVCTL_H

#include <stdint.h>

#define WDT_DEV_PATH "/dev/wdt0"

#define WDT_STATUS_VERSION 1u

#define WDT_SCALE_1KHZ 0u
#define WDT_SCALE_1MHZ 1u

#define WDT_BOOT_NORMAL   0u
#define WDT_BOOT_WATCHDOG 1u

struct wdt_timeout {
    uint64_t stage1_us;  /* in: requested stage-1 timeout in microseconds */
    uint64_t stage2_us;  /* in: requested stage-2 timeout in microseconds */
    uint64_t stage1_ns;  /* out: actual stage-1 timeout in nanoseconds (rounded up) */
    uint64_t stage2_ns;  /* out: actual stage-2 timeout in nanoseconds (rounded up) */
    uint32_t scale;      /* out: WDT_SCALE_1KHZ (0) or WDT_SCALE_1MHZ (1) */
    uint32_t reserved;
};

struct wdt_status {
    uint32_t version;           /* WDT_STATUS_VERSION = 1 */
    uint32_t armed;             /* driver's own tracked state (not hardware read-back) */
    uint32_t timing_set;
    uint32_t scale;             /* WDT_SCALE_1KHZ (0) or WDT_SCALE_1MHZ (1) */
    uint32_t preload1;
    uint32_t preload2;
    uint64_t stage1_ns;
    uint64_t stage2_ns;
    uint64_t kicks;
    uint64_t last_kick_mono_ns;
    uint64_t armed_at_mono_ns;
    uint32_t boot_cause;        /* WDT_BOOT_NORMAL (0) or WDT_BOOT_WATCHDOG (1) */
    uint16_t boot_raw;          /* raw 16-bit 0x0c read captured at driver start-up */
    uint16_t reserved;
};

struct wdt_boot_cause {
    uint32_t cause;             /* WDT_BOOT_NORMAL (0) or WDT_BOOT_WATCHDOG (1) */
    uint16_t raw;
    uint16_t reserved;
};

_Static_assert(sizeof(struct wdt_timeout) == 40, "wdt_timeout size");
_Static_assert(sizeof(struct wdt_status) == 72, "wdt_status size");
_Static_assert(sizeof(struct wdt_boot_cause) == 8, "wdt_boot_cause size");

#if defined(__QNXNTO__)
#include <devctl.h>

#define WDT_SET_TIMEOUT    __DIOTF(_DCMD_MISC, 0xA0, struct wdt_timeout)
#define WDT_KICK           __DION(_DCMD_MISC, 0xA1)
#define WDT_GET_STATUS     __DIOF(_DCMD_MISC, 0xA2, struct wdt_status)
#define WDT_GET_BOOT_CAUSE __DIOF(_DCMD_MISC, 0xA3, struct wdt_boot_cause)
#define WDT_ENABLE         __DION(_DCMD_MISC, 0xA4)
#define WDT_DISABLE        __DION(_DCMD_MISC, 0xA5)
#endif /* __QNXNTO__ */

#endif /* TETHER_DEVCTL_H */
