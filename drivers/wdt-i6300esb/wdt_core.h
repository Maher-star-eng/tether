/*
 * wdt_core: portable driver state machine for wdt-i6300esb (no QNX headers; host-testable).
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Design rules (docs/decisions.md WDT-01, CODELAB-03, QEMU-WDT-03..-08, ENV-06):
 *   - PCI config registers CONFIG (0x60) and LOCK (0x68) are written AT MOST ONCE, at start-up
 *     inside wdt_core_init() (when arm != 0), before the QNX wrapper unmaps ECAM and drops its
 *     hardware abilities. After wdt_core_init() returns, no runtime operation ever reads or
 *     writes PCI config space; all runtime work uses BAR0 MMIO or cached driver state.
 *   - Never sets the LOCK bit (0x68 bit 0) or free-run (bit 2). Because 0x68 is never written
 *     again after start-up, WDT_DISABLE is refused with -EPERM ("nowayout in practice").
 *   - QEMU's i6300esb model does not store writes handled by its 0x60/0x68 handlers, so this
 *     layer tracks armed state, scale, preloads, and timeouts itself.
 *   - Never kicks autonomously (kicker owns health-gated kicking) and never disarms on exit.
 */
#ifndef WDT_CORE_H
#define WDT_CORE_H

#include <stdint.h>

#include "esb_hw.h"
#include "tether_devctl.h"

/* Minimum interval between rate-limited kick log entries (10 seconds). */
#define WDT_KICK_LOG_INTERVAL_NS (10ull * 1000000000ull)

/* Default per-stage timeout at start-up: 500 ms + 500 ms = 1 s total (matches kicker -T 1000). */
#define WDT_DEFAULT_STAGE_MS 500u
#define WDT_DEFAULT_STAGE_US (500ull * 1000ull)

struct wdt_core_cfg {
    int      arm;       /* 1 = arm at start-up (default), 0 = write neither 0x60 nor 0x68 */
    uint64_t stage1_us; /* stage-1 timeout in microseconds (used when arm != 0) */
    uint64_t stage2_us; /* stage-2 timeout in microseconds (used when arm != 0) */
};

struct wdt_core {
    const struct esb_io *io;
    uint64_t (*now_ns)(void *ctx);
    void *clk_ctx;
    int armed;
    int timing_set;
    struct esb_timing timing;
    uint64_t stage1_us;
    uint64_t stage2_us;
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
 * Initialises driver state and (unless cfg != NULL && cfg->arm == 0) arms the watchdog once:
 *   1. Reads the previous-reboot flag from BAR0 0x0c once, caches it for the driver's lifetime,
 *      and clears the hardware flag via BAR0 0x0c (QEMU-WDT-08: the flag survives VM resets).
 *   2. If arming is enabled (cfg == NULL defaults to arm = 1, stage1 = stage2 = 500 ms):
 *      - writes PCI config 0x60 once (clock scale + reboot enabled + stage-1 interrupt disabled);
 *      - writes BAR0 MMIO preloads for stage 1 and stage 2 (with unlock sequences);
 *      - writes PCI config 0x68 once with ESB_LOCK_ENABLE (bit 1) only (never LOCK or free-run).
 *   3. If arming is disabled (cfg->arm == 0): writes neither 0x60 nor 0x68 (nor BAR0 preloads),
 *      leaving hardware enable state untouched and setting armed = 0, timing_set = 0.
 *
 * If arming is enabled and stage1_us/stage2_us are invalid, returns -EINVAL before any hardware
 * access. Returns 0 on success or a negative errno value.
 */
int wdt_core_init(struct wdt_core *c, const struct esb_io *io,
                  const struct wdt_core_cfg *cfg,
                  uint64_t (*now_ns)(void *ctx), void *clk_ctx);

/*
 * Validates requested stage-1 and stage-2 timeouts (microseconds) with zero config-space access.
 *   - Returns -EINVAL if either stage is 0 or exceeds the 20-bit 1 kHz hardware maximum.
 *   - Succeeds (0) only when the driver was armed at start-up and (stage1_us, stage2_us) equal
 *     the start-up values, filling *out (if non-NULL) with the configured ns and scale.
 *   - Otherwise returns -EPERM: re-timing requires restarting the driver with new options.
 */
int wdt_core_set_timeout(struct wdt_core *c, uint64_t stage1_us, uint64_t stage2_us,
                         struct wdt_timeout *out);

/*
 * Runtime WDT_ENABLE handler (zero config-space access):
 *   - If already armed at start-up, succeeds (0) as a no-op so existing clients (kicker) work.
 *   - If started with arming off, refuses with -EPERM.
 */
int wdt_core_enable(struct wdt_core *c);

/*
 * Runtime WDT_DISABLE handler (zero config-space access):
 * Always refused with -EPERM. Once armed at start-up and hardware permissions are dropped, the
 * watchdog cannot be disarmed without a reboot ("nowayout in practice", with LOCK bit 0 unset).
 */
int wdt_core_disable(struct wdt_core *c);

/*
 * Kicks the hardware watchdog unconditionally via BAR0 MMIO, even when armed == 0 (harmless when
 * hardware is disabled, and prevents a bite after an unarmed restart). Updates kick counter and
 * timestamp. If log_it != NULL, sets *log_it = 1 on the first kick after init and thereafter at
 * most once every WDT_KICK_LOG_INTERVAL_NS.
 */
int wdt_core_kick(struct wdt_core *c, int *log_it);

/* Fills *out from driver-tracked state and cached boot cause (never hardware config read-back). */
void wdt_core_status(const struct wdt_core *c, struct wdt_status *out);

/* Fills *out from the cached boot cause captured from BAR0 0x0c during wdt_core_init(). */
void wdt_core_boot_cause(const struct wdt_core *c, struct wdt_boot_cause *out);

#endif /* WDT_CORE_H */
