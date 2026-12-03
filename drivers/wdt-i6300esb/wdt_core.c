/*
 * wdt_core: portable driver state machine for wdt-i6300esb (see wdt_core.h).
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 */
#include "wdt_core.h"

#include <errno.h>
#include <stddef.h>
#include <string.h>

int wdt_core_init(struct wdt_core *c, const struct esb_io *io,
                  uint64_t (*now_ns)(void *ctx), void *clk_ctx)
{
    if (c == NULL || io == NULL || now_ns == NULL) {
        return -EINVAL;
    }

    memset(c, 0, sizeof *c);
    c->io = io;
    c->now_ns = now_ns;
    c->clk_ctx = clk_ctx;

    /*
     * Capture the previous-reboot flag once and clear it in hardware. The flag survives VM
     * resets (QEMU-WDT-08), so clearing it now keeps the next boot's report honest while
     * every client of this driver instance sees the cached boot cause.
     */
    esb_read_boot_cause(io, &c->boot_by_watchdog, &c->boot_raw);
    esb_clear_boot_cause(io);

    /*
     * Do not alter hardware enable state at start-up. armed = 0 means "as far as this
     * instance knows" (a restarted driver reports armed = 0 even if hardware is counting).
     */
    c->armed = 0;
    return 0;
}

int wdt_core_set_timeout(struct wdt_core *c, uint64_t stage1_us, uint64_t stage2_us,
                         struct wdt_timeout *out)
{
    if (c == NULL || c->io == NULL) {
        return -EINVAL;
    }

    struct esb_timing tm;
    int rc = esb_compute_timing(stage1_us, stage2_us, &tm);
    if (rc != 0) {
        return rc;   /* -EINVAL with no device access */
    }

    rc = esb_set_timing(c->io, &tm);
    if (rc != 0) {
        return rc;
    }

    c->timing = tm;
    c->stage1_ns = esb_preload_to_ns(tm.preload1, tm.scale);
    c->stage2_ns = esb_preload_to_ns(tm.preload2, tm.scale);
    c->timing_set = 1;

    if (out != NULL) {
        out->stage1_us = stage1_us;
        out->stage2_us = stage2_us;
        out->stage1_ns = c->stage1_ns;
        out->stage2_ns = c->stage2_ns;
        out->scale = (tm.scale == ESB_SCALE_1MHZ) ? WDT_SCALE_1MHZ : WDT_SCALE_1KHZ;
        out->reserved = 0u;
    }
    return 0;
}

int wdt_core_enable(struct wdt_core *c)
{
    if (c == NULL || c->io == NULL || !c->timing_set) {
        return -EINVAL;
    }

    int rc = esb_enable(c->io);
    if (rc != 0) {
        return rc;
    }

    c->armed = 1;
    c->armed_at_ns = c->now_ns(c->clk_ctx);
    /* Reset the kick-log rate limiter so the first kick after enable is always logged. */
    c->last_log_ns = 0u;
    c->kicks_at_last_log = 0u;
    return 0;
}

int wdt_core_disable(struct wdt_core *c)
{
    if (c == NULL || c->io == NULL) {
        return -EINVAL;
    }

    int rc = esb_disable(c->io);
    if (rc != 0) {
        return rc;
    }

    c->armed = 0;
    return 0;
}

int wdt_core_kick(struct wdt_core *c, int *log_it)
{
    if (c == NULL || c->io == NULL) {
        return -EINVAL;
    }

    /* Always kick hardware, even if armed == 0 (harmless when disabled; safe after restart). */
    esb_kick(c->io);

    uint64_t now = c->now_ns(c->clk_ctx);
    c->kicks++;
    c->last_kick_ns = now;

    /*
     * kicks_at_last_log == 0u marks "no kick logged since init/enable", which works even when
     * now == 0 (e.g. at virtual clock origin in host tests). After the first kick, kicks is >= 1.
     */
    int should_log = 0;
    if (c->kicks_at_last_log == 0u ||
        (now >= c->last_log_ns && (now - c->last_log_ns) >= WDT_KICK_LOG_INTERVAL_NS)) {
        should_log = 1;
        c->last_log_ns = now;
        c->kicks_at_last_log = c->kicks;
    }

    if (log_it != NULL) {
        *log_it = should_log;
    }
    return 0;
}

void wdt_core_status(const struct wdt_core *c, struct wdt_status *out)
{
    if (c == NULL || out == NULL) {
        return;
    }

    memset(out, 0, sizeof *out);
    out->version = WDT_STATUS_VERSION;
    out->armed = c->armed ? 1u : 0u;
    out->timing_set = c->timing_set ? 1u : 0u;
    out->scale = (c->timing_set && c->timing.scale == ESB_SCALE_1MHZ)
                     ? WDT_SCALE_1MHZ
                     : WDT_SCALE_1KHZ;
    out->preload1 = c->timing_set ? c->timing.preload1 : 0u;
    out->preload2 = c->timing_set ? c->timing.preload2 : 0u;
    out->stage1_ns = c->stage1_ns;
    out->stage2_ns = c->stage2_ns;
    out->kicks = c->kicks;
    out->last_kick_mono_ns = c->last_kick_ns;
    out->armed_at_mono_ns = c->armed_at_ns;
    out->boot_cause = c->boot_by_watchdog ? WDT_BOOT_WATCHDOG : WDT_BOOT_NORMAL;
    out->boot_raw = c->boot_raw;
    out->reserved = 0u;
}

void wdt_core_boot_cause(const struct wdt_core *c, struct wdt_boot_cause *out)
{
    if (c == NULL || out == NULL) {
        return;
    }

    out->cause = c->boot_by_watchdog ? WDT_BOOT_WATCHDOG : WDT_BOOT_NORMAL;
    out->raw = c->boot_raw;
    out->reserved = 0u;
}
