/*
 * TETHER devctl commands and payload structs for /dev/wdt0 (wdt-i6300esb) and
 * /dev/tether0 (devp-ivshmem).
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Payload structs use fixed-width types and explicit padding with no QNX headers, so host
 * unit tests and tools can include this header directly. The QNX devctl command numbers
 * are exposed only under __QNXNTO__.
 */
#ifndef TETHER_DEVCTL_H
#define TETHER_DEVCTL_H

#include <stdint.h>

#include "tether_bridge.h"
#include "tether_ktrace.h"

/* ---- /dev/wdt0 (wdt-i6300esb) ---- */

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

/* ---- /dev/tether0 (devp-ivshmem) ---- */

#define TETHER_DEV_PATH "/dev/tether0"

#define TETHER_STATS_VERSION       1u
#define TETHER_MODE_POLLING        0u
#define TETHER_INTERARRIVAL_BINS   16u
#define TETHER_INTERARRIVAL_BIN_NS 250000ull  /* 250 us per bin; bin 15 is >= 3.75 ms */
#define TETHER_EVENT_MAX_BYTES     512u       /* up to 511 text bytes + NUL */

struct tether_wait_req {
    /*
     * in: last frame number seen by caller (0 = any frame). A cached frame whose number differs
     * from last_frame is returned at once; frame numbers restart from 1 after a host restart,
     * so a caller holding an older, higher number gets the new frame immediately.
     */
    uint64_t last_frame;
    uint32_t timeout_us;        /* in: 0 = non-blocking (EAGAIN if none), >0 = max wait us */
    uint32_t reserved;
};

struct tether_wait_resp {
    uint64_t frame_no;          /* out: host_seq / 2 of the captured frame */
    uint64_t skipped_since_last;/* out: frames skipped since req.last_frame (0 if last_frame==0) */
    uint64_t captured_mono_ns;  /* out: guest monotonic timestamp when driver captured the frame */
    struct tether_state state;  /* out: seqlocked snapshot of plant state */
};

/*
 * Shared in/out buffer for TETHER_WAIT_FRAME. Because TETHER_WAIT_FRAME uses __DIOTF with
 * sizeof(struct tether_wait_resp), the caller passes a buffer at least that large holding
 * struct tether_wait_req at byte 0 and receives struct tether_wait_resp back in place.
 */
union tether_wait_io {
    struct tether_wait_req  req;
    struct tether_wait_resp resp;
};

struct tether_stats {
    uint32_t version;           /* TETHER_STATS_VERSION = 1 */
    uint32_t mode;              /* TETHER_MODE_POLLING = 0 (GATE-01) */
    uint32_t host_present;      /* 1 if magic/version match on last poll, else 0 */
    uint32_t reserved;
    uint64_t ticks;
    uint64_t frames;
    uint64_t skipped;
    uint64_t busy;
    uint64_t host_restarts;
    uint64_t no_host_ticks;
    uint64_t wait_timeouts;
    uint64_t cmds;
    uint64_t evring_drops;
    uint64_t evring_resets;
    uint64_t last_frame_no;
    uint64_t interarrival_max_ns;
    uint64_t tick_late_max_ns;
    uint64_t interarrival_hist[TETHER_INTERARRIVAL_BINS];
};

_Static_assert(sizeof(struct tether_wait_req) == 16, "tether_wait_req size");
_Static_assert(sizeof(struct tether_wait_resp) == 88, "tether_wait_resp size");
_Static_assert(sizeof(union tether_wait_io) == sizeof(struct tether_wait_resp), "tether_wait_io size");
_Static_assert(sizeof(struct tether_stats) == 248, "tether_stats size");

#if defined(__QNXNTO__)
#include <devctl.h>

/* /dev/wdt0 devctls (0xA0..0xA5) */
#define WDT_SET_TIMEOUT    __DIOTF(_DCMD_MISC, 0xA0, struct wdt_timeout)
#define WDT_KICK           __DION(_DCMD_MISC, 0xA1)
#define WDT_GET_STATUS     __DIOF(_DCMD_MISC, 0xA2, struct wdt_status)
#define WDT_GET_BOOT_CAUSE __DIOF(_DCMD_MISC, 0xA3, struct wdt_boot_cause)
#define WDT_ENABLE         __DION(_DCMD_MISC, 0xA4)
#define WDT_DISABLE        __DION(_DCMD_MISC, 0xA5)

/* /dev/tether0 devctls (0xB0..0xB4) */
/*
 * TETHER_WAIT_FRAME reads struct tether_wait_req from byte 0 of the caller's buffer and writes
 * struct tether_wait_resp back into the same buffer; callers must pass a buffer of at least
 * sizeof(struct tether_wait_resp) bytes (for example union tether_wait_io).
 */
#define TETHER_WAIT_FRAME  __DIOTF(_DCMD_MISC, 0xB0, struct tether_wait_resp)
/*
 * TETHER_PUT_CMD replaces the plan's TETHER_RING: in polling mode (GATE-01), writing the
 * seqlocked command block IS the signal to the host and advances hdr.guest_seq by 2.
 */
#define TETHER_PUT_CMD     __DIOT(_DCMD_MISC,  0xB1, struct tether_cmd)
#define TETHER_SET_FLAGS   __DIOT(_DCMD_MISC,  0xB2, uint32_t)
#define TETHER_EVENT       __DIOT(_DCMD_MISC,  0xB3, char[TETHER_EVENT_MAX_BYTES])
#define TETHER_GET_STATS         __DIOF(_DCMD_MISC,  0xB4, struct tether_stats)
#define TETHER_GET_AUTOPSY       __DIOF(_DCMD_MISC,  0xB5, struct tether_autopsy_pair)
#define TETHER_SNAP_PAUSE        __DIOF(_DCMD_MISC,  0xB6, struct tether_autopsy_report)
#define TETHER_READ_KTRACE_CHUNK __DIOTF(_DCMD_MISC, 0xB7, struct tether_ktrace_chunk)
#endif /* __QNXNTO__ */

#endif /* TETHER_DEVCTL_H */
