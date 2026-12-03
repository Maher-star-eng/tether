/*
 * wdt_core: portable driver state machine for wdt-i6300esb (no QNX headers; host-testable).
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Because QEMU's i6300esb model does not store writes handled by its CONFIG (0x60) and LOCK (0x68)
 * paths (docs/decisions.md QEMU-WDT-03, -04, ENV-06), reading those registers back always yields
 * reset defaults. This layer therefore tracks armed state, scale and timeouts itself, and never
 * reports hardware config read-back as the armed state.
 *
 * The driver never kicks autonomously (the separate kicker process owns health-gated kicking) and
 * never disables the watchdog at start-up or exit.
 */
#ifndef WDT_CORE_H
#define WDT_CORE_H

#include <stdint.h>

#include "esb_hw.h"
#include "tether_devctl.h"

/* Minimum interval between rate-limited kick log entries (10 seconds). */
#define WDT_KICK_LOG_INTERVAL_NS (10ull * 1000000000ull)

struct wdt_core {
    const struct esb_io *io;
    uint64_t (*now_ns)(void *ctx);
    void *clk_ctx;
    int armed;
    int timing_set;
    struct esb_timing timing;
    uint64_t stage1_ns;
    uint64_t stage2_ns;
    uint64_t kicks;
    uint64_t last_kick_ns;
    uint64_t armed_at_ns;
    uint64_t last_log_ns;
    uint64_t kicks_at_last_log;
    int boot_by_watchdog;
    uint16_t boot_raw;
};

/*
 * Initialises driver state without changing hardware enable state.
 * Reads the previous-reboot flag once, caches it for the driver's lifetime, and clears the
 * hardware flag so the next boot reports honestly (QEMU-WDT-08: the flag survives VM resets).
 *
 * Sets armed = 0 ("as far as this driver instance knows"). Note that if the driver restarts
 * while the hardware watchdog is already counting, this instance reports armed = 0 until
 * WDT_ENABLE is called again; kicks are still forwarded to hardware so the restarted driver
 * will not cause a spurious bite.
 *
 * Returns 0 or a negative errno value.
 */
int wdt_core_init(struct wdt_core *c, const struct esb_io *io,
                  uint64_t (*now_ns)(void *ctx), void *clk_ctx);

/*
 * Validates and programs stage-1 and stage-2 timeouts (microseconds).
 * Returns -EINVAL with no device access if either stage is invalid or out of range.
 * If out != NULL, fills actual (rounded-up) nanoseconds and selected scale.
 */
int wdt_core_set_timeout(struct wdt_core *c, uint64_t stage1_us, uint64_t stage2_us,
                         struct wdt_timeout *out);

/*
 * Arms the hardware watchdog (never sets the LOCK bit, QEMU-WDT-04).
 * Returns -EINVAL with no device access if no timeout has been configured yet.
 * Resets the kick-log rate limiter so the first kick after enable is logged.
 */
int wdt_core_enable(struct wdt_core *c);

/* Disarms the hardware watchdog. Returns 0 or a negative errno value. */
int wdt_core_disable(struct wdt_core *c);

/*
 * Kicks the hardware watchdog unconditionally, even when armed == 0 (harmless when hardware
 * is disabled, and prevents a bite after a driver restart). Updates kick counter and timestamp.
 * If log_it != NULL, sets *log_it = 1 on the first kick after enable (or init) and thereafter
 * at most once every WDT_KICK_LOG_INTERVAL_NS.
 */
int wdt_core_kick(struct wdt_core *c, int *log_it);

/* Fills *out from driver-tracked state and cached boot cause (never hardware config read-back). */
void wdt_core_status(const struct wdt_core *c, struct wdt_status *out);

/* Fills *out from the cached boot cause captured during wdt_core_init(). */
void wdt_core_boot_cause(const struct wdt_core *c, struct wdt_boot_cause *out);

#endif /* WDT_CORE_H */
