/*
 * test_wdt_lab_host.c: Host-only unit test for the codelab's wrong-vs-right width lesson.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Uses drivers/wdt-i6300esb/test/fake_esb.c (which models QEMU 8.2.2's exact-width
 * i6300esb_config_write rules) so readers without QNX SDP can verify the mechanism in <1 s.
 */
#include <assert.h>
#include <stdio.h>

#include "esb_hw.h"
#include "fake_esb.h"

/* Simulates config writes arriving at QEMU as 4-byte writes (ENV-06). */
static int widened_cfg_wr8(void *ctx, unsigned off, uint8_t val)
{
    fake_esb_cfg_write((struct fake_esb *)ctx, off, 4u, val);
    return 0;
}

static int widened_cfg_wr16(void *ctx, unsigned off, uint16_t val)
{
    fake_esb_cfg_write((struct fake_esb *)ctx, off, 4u, val);
    return 0;
}

int main(void)
{
    struct fake_esb dev;
    struct esb_io io_exact;
    struct esb_timing tm;

    assert(esb_compute_timing(500000u, 500000u, &tm) == 0);

    /* 1. Wrong width (4-byte config writes): returns 0 ("OK"), never starts timer, 0 bites after 3 s. */
    fake_esb_power_on(&dev);
    fake_esb_bind(&dev, &io_exact);
    struct esb_io io_widened = io_exact;
    io_widened.cfg_wr8 = widened_cfg_wr8;
    io_widened.cfg_wr16 = widened_cfg_wr16;

    assert(esb_set_timing(&io_widened, &tm) == 0);
    assert(esb_enable(&io_widened) == 0);
    assert(dev.timer_running == 0);
    fake_esb_advance(&dev, 3000000000ull);
    assert(dev.bites == 0u);

    /* 2. Exact width (2-byte at 0x60, 1-byte at 0x68): timer starts, bites at ~1.0 s, sets 0x1200. */
    fake_esb_power_on(&dev);
    fake_esb_bind(&dev, &io_exact);
    assert(esb_set_timing(&io_exact, &tm) == 0);
    assert(esb_enable(&io_exact) == 0);
    assert(dev.timer_running == 1);
    fake_esb_advance(&dev, 500000000ull);
    assert(dev.bites == 0u);
    esb_kick(&io_exact); /* kicking reloads stage 1 */
    fake_esb_advance(&dev, 900000000ull);
    assert(dev.bites == 0u);
    fake_esb_advance(&dev, 200000000ull); /* 1.1 s after last kick -> bite! */
    assert(dev.bites == 1u);

    int by_wdt = 0;
    uint16_t raw = 0;
    esb_read_boot_cause(&io_exact, &by_wdt, &raw);
    assert(by_wdt == 1);
    assert(raw == 0x1200u);

    printf("codelab host test: 12 checks, 0 failures (4-byte config -> 0 bites; exact 2B/1B -> bite + 0x1200)\n");
    return 0;
}
