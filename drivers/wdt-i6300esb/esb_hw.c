/*
 * esb_hw: register sequences for the Intel 6300ESB watchdog (see esb_hw.h).
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 */
#include "esb_hw.h"

#include <errno.h>
#include <stddef.h>

uint64_t esb_preload_to_ns(uint32_t preload, enum esb_scale scale)
{
    return (uint64_t)preload *
           (scale == ESB_SCALE_1MHZ ? ESB_NS_PER_COUNT_1MHZ : ESB_NS_PER_COUNT_1KHZ);
}

/* Smallest preload whose timeout is >= us microseconds; 0 if it does not fit in 20 bits. */
static uint32_t preload_for(uint64_t us, uint64_t ns_per_count)
{
    if (us > UINT64_MAX / 1000u) {
        return 0;
    }
    uint64_t ns = us * 1000u;
    uint64_t counts = (ns + ns_per_count - 1u) / ns_per_count;
    return (counts == 0u || counts > ESB_PRELOAD_MAX) ? 0u : (uint32_t)counts;
}

int esb_compute_timing(uint64_t stage1_us, uint64_t stage2_us, struct esb_timing *out)
{
    if (out == NULL || stage1_us == 0u || stage2_us == 0u) {
        return -EINVAL;
    }
    uint32_t p1 = preload_for(stage1_us, ESB_NS_PER_COUNT_1MHZ);
    uint32_t p2 = preload_for(stage2_us, ESB_NS_PER_COUNT_1MHZ);
    if (p1 != 0u && p2 != 0u) {
        out->scale = ESB_SCALE_1MHZ;
        out->preload1 = p1;
        out->preload2 = p2;
        return 0;
    }
    p1 = preload_for(stage1_us, ESB_NS_PER_COUNT_1KHZ);
    p2 = preload_for(stage2_us, ESB_NS_PER_COUNT_1KHZ);
    if (p1 != 0u && p2 != 0u) {
        out->scale = ESB_SCALE_1KHZ;
        out->preload1 = p1;
        out->preload2 = p2;
        return 0;
    }
    return -EINVAL;
}

static void unlock(const struct esb_io *io)
{
    io->mmio_wr16(io->ctx, ESB_MMIO_RELOAD, ESB_UNLOCK1);
    io->mmio_wr16(io->ctx, ESB_MMIO_RELOAD, ESB_UNLOCK2);
}

int esb_read_state(const struct esb_io *io, struct esb_state *st)
{
    if (io == NULL || st == NULL) {
        return -EINVAL;
    }
    int rc = io->cfg_rd16(io->ctx, ESB_CFG_CONFIG, &st->config);
    if (rc != 0) {
        return rc;
    }
    rc = io->cfg_rd8(io->ctx, ESB_CFG_LOCK, &st->lock);
    if (rc != 0) {
        return rc;
    }
    st->enabled = (st->lock & ESB_LOCK_ENABLE) != 0;
    st->locked = (st->lock & ESB_LOCK_LOCKED) != 0;
    st->reboot_enabled = (st->config & ESB_CONFIG_NO_REBOOT) == 0;
    st->scale = (st->config & ESB_CONFIG_SCALE_1MHZ) ? ESB_SCALE_1MHZ : ESB_SCALE_1KHZ;
    return 0;
}

int esb_set_timing(const struct esb_io *io, const struct esb_timing *t)
{
    if (io == NULL || t == NULL || t->preload1 == 0u || t->preload2 == 0u ||
        t->preload1 > ESB_PRELOAD_MAX || t->preload2 > ESB_PRELOAD_MAX) {
        return -EINVAL;
    }
    uint16_t config = ESB_CONFIG_INT_DISABLED;           /* reboot stays enabled: bit 5 clear */
    if (t->scale == ESB_SCALE_1MHZ) {
        config |= ESB_CONFIG_SCALE_1MHZ;
    }
    int rc = io->cfg_wr16(io->ctx, ESB_CFG_CONFIG, config);
    if (rc != 0) {
        return rc;
    }
    unlock(io);
    io->mmio_wr32(io->ctx, ESB_MMIO_TIMER1, t->preload1);
    unlock(io);
    io->mmio_wr32(io->ctx, ESB_MMIO_TIMER2, t->preload2);
    return 0;
}

static int write_lock(const struct esb_io *io, uint8_t value)
{
    uint8_t lock = 0;
    int rc = io->cfg_rd8(io->ctx, ESB_CFG_LOCK, &lock);
    if (rc != 0) {
        return rc;
    }
    if (lock & ESB_LOCK_LOCKED) {
        return -EPERM;
    }
    return io->cfg_wr8(io->ctx, ESB_CFG_LOCK, value);
}

int esb_enable(const struct esb_io *io)
{
    return io == NULL ? -EINVAL : write_lock(io, ESB_LOCK_ENABLE);
}

int esb_disable(const struct esb_io *io)
{
    return io == NULL ? -EINVAL : write_lock(io, 0u);
}

void esb_kick(const struct esb_io *io)
{
    unlock(io);
    io->mmio_wr16(io->ctx, ESB_MMIO_RELOAD, ESB_RELOAD_KICK);
}

void esb_read_boot_cause(const struct esb_io *io, int *by_watchdog, uint16_t *raw)
{
    uint16_t v = io->mmio_rd16(io->ctx, ESB_MMIO_RELOAD);
    if (raw != NULL) {
        *raw = v;
    }
    if (by_watchdog != NULL) {
        *by_watchdog = (v & ESB_RELOAD_FLAG) != 0;
    }
}

void esb_clear_boot_cause(const struct esb_io *io)
{
    unlock(io);
    io->mmio_wr16(io->ctx, ESB_MMIO_RELOAD, ESB_RELOAD_FLAG);
}
