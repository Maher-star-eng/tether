/*
 * fake_esb: host-side model of the QEMU i6300esb watchdog (see fake_esb.h).
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 */
#include "fake_esb.h"

#include <string.h>

static void log_access(struct fake_esb *f, char kind, unsigned width, unsigned off, uint32_t val)
{
    if (f->nlog < FAKE_ESB_LOG_MAX) {
        f->log[f->nlog].kind = kind;
        f->log[f->nlog].width = width;
        f->log[f->nlog].off = off;
        f->log[f->nlog].val = val;
        f->nlog++;
    }
}

static void stop_timer(struct fake_esb *f)
{
    f->timer_running = 0;
}

/* Start a stage; does nothing while disabled (QEMU-WDT-04, -11, -12). */
static void start_stage(struct fake_esb *f, int stage)
{
    if (!f->enabled) {
        return;
    }
    f->stage = stage;
    uint64_t preload = stage <= 1 ? f->preload1 : f->preload2;
    f->deadline_ns = f->now_ns + preload * (f->scale_1mhz ? 960ull : 983040ull);
    f->timer_running = 1;
}

void fake_esb_vm_reset(struct fake_esb *f)
{
    stop_timer(f);
    f->reboot_enabled = 1;
    f->scale_1mhz = 0;
    f->int_type = 0;
    f->free_run = 0;
    f->locked = 0;
    f->enabled = 0;
    f->preload1 = ESB_PRELOAD_MAX;
    f->preload2 = ESB_PRELOAD_MAX;
    f->stage = 1;
    f->unlock_state = 0;
    /* prev_reboot_flag deliberately kept (QEMU-WDT-08). */
}

void fake_esb_power_on(struct fake_esb *f)
{
    memset(f, 0, sizeof *f);
    fake_esb_vm_reset(f);
}

static void expire(struct fake_esb *f)
{
    if (f->stage == 1) {
        f->stage1_expiries++;
        start_stage(f, 2);   /* stage 1 has no guest-visible effect (QEMU-WDT-09) */
        return;
    }
    stop_timer(f);
    if (f->reboot_enabled) {
        f->prev_reboot_flag = 1;
        f->bites++;
        fake_esb_vm_reset(f);   /* the watchdog action resets the VM (QEMU-ACT-01) */
    }
    if (f->free_run) {
        start_stage(f, 1);
    }
}

void fake_esb_advance(struct fake_esb *f, uint64_t ns)
{
    uint64_t end = f->now_ns + ns;
    while (f->timer_running && f->deadline_ns <= end) {
        f->now_ns = f->deadline_ns;
        expire(f);
    }
    f->now_ns = end;
}

uint32_t fake_esb_mmio_read(struct fake_esb *f, unsigned off, unsigned width)
{
    uint32_t v = 0;
    if (width == 2 && off == ESB_MMIO_RELOAD) {
        v = f->prev_reboot_flag ? 0x1200u : 0u;   /* only 16-bit reads see it (QEMU-WDT-08) */
    }
    log_access(f, 'r', width, off, v);
    return v;
}

void fake_esb_mmio_write(struct fake_esb *f, unsigned off, unsigned width, uint32_t val)
{
    log_access(f, 'w', width, off, val);
    if (off == ESB_MMIO_RELOAD && val == ESB_UNLOCK1) {
        f->unlock_state = 1;
        return;
    }
    if (off == ESB_MMIO_RELOAD && val == ESB_UNLOCK2 && f->unlock_state == 1) {
        f->unlock_state = 2;
        return;
    }
    if (width == 1 || f->unlock_state != 2) {
        return;   /* 8-bit writes only take part in unlocking */
    }
    if (width == 2 && off == ESB_MMIO_RELOAD) {
        if (val & ESB_RELOAD_KICK) {
            start_stage(f, 1);
        }
        if (val & (ESB_RELOAD_FLAG | 0x1000u)) {
            f->prev_reboot_flag = 0;
        }
    } else if (width == 4 && off == ESB_MMIO_TIMER1) {
        f->preload1 = val & ESB_PRELOAD_MAX;
    } else if (width == 4 && off == ESB_MMIO_TIMER2) {
        f->preload2 = val & ESB_PRELOAD_MAX;
    }
    f->unlock_state = 0;   /* any 16- or 32-bit write consumes the unlock (QEMU-WDT-06, -07) */
}

uint32_t fake_esb_cfg_read(struct fake_esb *f, unsigned off, unsigned width)
{
    uint32_t v = 0;
    f->cfg_reads_total++;
    if (off == ESB_CFG_CONFIG && width == 2) {
        v = (f->reboot_enabled ? 0u : ESB_CONFIG_NO_REBOOT) |
            (f->scale_1mhz ? ESB_CONFIG_SCALE_1MHZ : 0u) | f->int_type;
    } else if (off == ESB_CFG_LOCK && width == 1) {
        v = (f->free_run ? ESB_LOCK_FREERUN : 0u) | (f->locked ? ESB_LOCK_LOCKED : 0u) |
            (f->enabled ? ESB_LOCK_ENABLE : 0u);
    }
    log_access(f, 'R', width, off, v);
    return v;
}

void fake_esb_cfg_write(struct fake_esb *f, unsigned off, unsigned width, uint32_t val)
{
    f->cfg_writes_total++;
    if (off < FAKE_ESB_CFG_SIZE) {
        f->cfg_writes[off]++;
    }
    log_access(f, 'W', width, off, val);
    if (off == ESB_CFG_CONFIG && width == 2) {
        f->reboot_enabled = (val & ESB_CONFIG_NO_REBOOT) == 0;
        f->scale_1mhz = (val & ESB_CONFIG_SCALE_1MHZ) != 0;
        f->int_type = val & ESB_CONFIG_INT_MASK;
    } else if (off == ESB_CFG_LOCK && width == 1 && !f->locked) {
        int was_enabled = f->enabled;
        f->locked = (val & ESB_LOCK_LOCKED) != 0;
        f->free_run = (val & ESB_LOCK_FREERUN) != 0;
        f->enabled = (val & ESB_LOCK_ENABLE) != 0;
        if (!was_enabled && f->enabled) {
            start_stage(f, 1);
        } else if (!f->enabled) {
            stop_timer(f);
        }
    }
}

/* ---- struct esb_io adapters ---- */
static int io_cfg_rd8(void *ctx, unsigned off, uint8_t *val)
{
    *val = (uint8_t)fake_esb_cfg_read(ctx, off, 1);
    return 0;
}
static int io_cfg_rd16(void *ctx, unsigned off, uint16_t *val)
{
    *val = (uint16_t)fake_esb_cfg_read(ctx, off, 2);
    return 0;
}
static int io_cfg_wr8(void *ctx, unsigned off, uint8_t val)
{
    fake_esb_cfg_write(ctx, off, 1, val);
    return 0;
}
static int io_cfg_wr16(void *ctx, unsigned off, uint16_t val)
{
    fake_esb_cfg_write(ctx, off, 2, val);
    return 0;
}
static uint16_t io_mmio_rd16(void *ctx, unsigned off)
{
    return (uint16_t)fake_esb_mmio_read(ctx, off, 2);
}
static void io_mmio_wr16(void *ctx, unsigned off, uint16_t val)
{
    fake_esb_mmio_write(ctx, off, 2, val);
}
static void io_mmio_wr32(void *ctx, unsigned off, uint32_t val)
{
    fake_esb_mmio_write(ctx, off, 4, val);
}

void fake_esb_bind(struct fake_esb *f, struct esb_io *io)
{
    io->ctx = f;
    io->cfg_rd8 = io_cfg_rd8;
    io->cfg_rd16 = io_cfg_rd16;
    io->cfg_wr8 = io_cfg_wr8;
    io->cfg_wr16 = io_cfg_wr16;
    io->mmio_rd16 = io_mmio_rd16;
    io->mmio_wr16 = io_mmio_wr16;
    io->mmio_wr32 = io_mmio_wr32;
}
