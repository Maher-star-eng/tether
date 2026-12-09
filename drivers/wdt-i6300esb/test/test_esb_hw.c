/*
 * Host unit tests for esb_hw.c against the fake_esb device model.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Build and run: make -C drivers/wdt-i6300esb/test check
 */
#include <errno.h>
#include <inttypes.h>
#include <stdio.h>

#include "esb_hw.h"
#include "fake_esb.h"

static int failures;
static int checks;

#define CHECK(cond) do { \
    checks++; \
    if (!(cond)) { failures++; printf("  FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); } \
} while (0)

#define MS(x) ((uint64_t)(x) * 1000000ull)

static void setup(struct fake_esb *f, struct esb_io *io)
{
    fake_esb_power_on(f);
    fake_esb_bind(f, io);
}

static void test_compute_timing(void)
{
    puts("compute_timing");
    struct esb_timing t;

    CHECK(esb_compute_timing(100000, 100000, &t) == 0);       /* 100 ms + 100 ms */
    CHECK(t.scale == ESB_SCALE_1MHZ);
    CHECK(t.preload1 == 104167u);                              /* ceil(1e8 / 960) */
    CHECK(esb_preload_to_ns(t.preload1, t.scale) >= MS(100));
    CHECK(esb_preload_to_ns(t.preload1, t.scale) < MS(100) + 960u);

    CHECK(esb_compute_timing(2000000, 2000000, &t) == 0);     /* 2 s does not fit 1 MHz */
    CHECK(t.scale == ESB_SCALE_1KHZ);
    CHECK(t.preload1 == 2035u);                                /* ceil(2e9 / 983040) */

    CHECK(esb_compute_timing(500000, 1500000, &t) == 0);      /* one stage too long: both 1 kHz */
    CHECK(t.scale == ESB_SCALE_1KHZ);

    CHECK(esb_compute_timing(1, 1, &t) == 0);                  /* 1000 ns needs 2 counts of 960 ns */
    CHECK(t.preload1 == 2u && t.scale == ESB_SCALE_1MHZ);

    CHECK(esb_compute_timing(0, 100000, &t) == -EINVAL);
    CHECK(esb_compute_timing(100000, 0, &t) == -EINVAL);
    CHECK(esb_compute_timing(2000000000ull, 1000, &t) == -EINVAL); /* 2000 s > 1031 s max */
    CHECK(esb_compute_timing(1000, 1000, NULL) == -EINVAL);
}

static void test_exact_sequences(void)
{
    puts("exact register sequences");
    struct fake_esb f;
    struct esb_io io;
    setup(&f, &io);

    esb_kick(&io);
    CHECK(f.nlog == 3);
    CHECK(f.log[0].kind == 'w' && f.log[0].width == 2 && f.log[0].off == 0x0c && f.log[0].val == 0x80);
    CHECK(f.log[1].kind == 'w' && f.log[1].width == 2 && f.log[1].off == 0x0c && f.log[1].val == 0x86);
    CHECK(f.log[2].kind == 'w' && f.log[2].width == 2 && f.log[2].off == 0x0c && f.log[2].val == 0x100);

    f.nlog = 0;
    struct esb_timing t = { ESB_SCALE_1MHZ, 1000u, 2000u };
    CHECK(esb_set_timing(&io, &t) == 0);
    CHECK(f.nlog == 7);
    CHECK(f.log[0].kind == 'W' && f.log[0].width == 2 && f.log[0].off == 0x60 && f.log[0].val == 0x0007);
    CHECK(f.log[3].kind == 'w' && f.log[3].width == 4 && f.log[3].off == 0x00 && f.log[3].val == 1000u);
    CHECK(f.log[6].kind == 'w' && f.log[6].width == 4 && f.log[6].off == 0x04 && f.log[6].val == 2000u);
    CHECK(f.preload1 == 1000u && f.preload2 == 2000u);
    CHECK(f.scale_1mhz && f.reboot_enabled && f.int_type == 3u);

    f.nlog = 0;
    CHECK(esb_enable(&io) == 0);
    CHECK(f.log[f.nlog - 1].kind == 'W' && f.log[f.nlog - 1].width == 1 &&
          f.log[f.nlog - 1].off == 0x68 && f.log[f.nlog - 1].val == 0x02);
    CHECK(f.enabled && !f.locked);
    CHECK(f.cfg_writes[ESB_CFG_CONFIG] == 1u);
    CHECK(f.cfg_writes[ESB_CFG_LOCK] == 1u);
    CHECK(f.cfg_writes_total == 2u);

    t.preload1 = 0;
    CHECK(esb_set_timing(&io, &t) == -EINVAL);
    t.preload1 = ESB_PRELOAD_MAX + 1u;
    CHECK(esb_set_timing(&io, &t) == -EINVAL);
}

static void test_bite_timing_and_boot_cause(void)
{
    puts("bite timing and boot cause");
    struct fake_esb f;
    struct esb_io io;
    setup(&f, &io);

    struct esb_timing t;
    CHECK(esb_compute_timing(100000, 100000, &t) == 0);
    CHECK(esb_set_timing(&io, &t) == 0);
    CHECK(esb_enable(&io) == 0);

    /* Kicking every 50 ms for 2 s holds off the bite. */
    for (int i = 0; i < 40; i++) {
        fake_esb_advance(&f, MS(50));
        esb_kick(&io);
    }
    CHECK(f.bites == 0u && f.stage1_expiries == 0u);

    /* After the last kick, the bite comes after stage 1 + stage 2 and not before. */
    uint64_t total = esb_preload_to_ns(t.preload1, t.scale) + esb_preload_to_ns(t.preload2, t.scale);
    fake_esb_advance(&f, total - 1u);
    CHECK(f.bites == 0u);
    CHECK(f.stage1_expiries == 1u);
    fake_esb_advance(&f, 1u);
    CHECK(f.bites == 1u);

    /* The VM reset leaves the device disabled with default settings, flag set. */
    struct esb_state st;
    CHECK(esb_read_state(&io, &st) == 0);
    CHECK(!st.enabled && !st.locked && st.reboot_enabled && st.scale == ESB_SCALE_1KHZ);

    int by_wdt = 0;
    uint16_t raw = 0;
    esb_read_boot_cause(&io, &by_wdt, &raw);
    CHECK(by_wdt == 1 && raw == 0x1200u);

    esb_clear_boot_cause(&io);
    esb_read_boot_cause(&io, &by_wdt, &raw);
    CHECK(by_wdt == 0 && raw == 0u);

    /* The flag also survives a normal VM reset without a bite... */
    f.prev_reboot_flag = 1;
    fake_esb_vm_reset(&f);
    esb_read_boot_cause(&io, &by_wdt, NULL);
    CHECK(by_wdt == 1);
}

static void test_disable_and_lock(void)
{
    puts("disable and lock");
    struct fake_esb f;
    struct esb_io io;
    setup(&f, &io);

    struct esb_timing t = { ESB_SCALE_1MHZ, 1000u, 1000u };
    CHECK(esb_set_timing(&io, &t) == 0);
    CHECK(esb_enable(&io) == 0);
    CHECK(esb_disable(&io) == 0);
    CHECK(!f.enabled && !f.timer_running);
    fake_esb_advance(&f, MS(1000));
    CHECK(f.bites == 0u);

    /* Someone sets nowayout: esb_hw refuses to touch LOCK, and the device would ignore it anyway. */
    fake_esb_cfg_write(&f, ESB_CFG_LOCK, 1, ESB_LOCK_LOCKED | ESB_LOCK_ENABLE);
    CHECK(esb_disable(&io) == -EPERM);
    CHECK(esb_enable(&io) == -EPERM);
    CHECK(f.enabled && f.locked);
    fake_esb_vm_reset(&f);
    CHECK(!f.locked && !f.enabled);
}

/* The model must punish the same mistakes QEMU does, or the tests above prove nothing. */
static void test_model_rejects_wrong_widths(void)
{
    puts("fake model: wrong access widths");
    struct fake_esb f;
    struct esb_io io;
    setup(&f, &io);

    struct esb_timing t = { ESB_SCALE_1MHZ, 1000u, 1000u };
    CHECK(esb_set_timing(&io, &t) == 0);
    CHECK(esb_enable(&io) == 0);
    fake_esb_advance(&f, 500u * 960u);
    uint64_t deadline = f.deadline_ns;

    /* 32-bit kick after unlock: no kick, and the unlock is used up. */
    fake_esb_mmio_write(&f, 0x0c, 2, 0x80);
    fake_esb_mmio_write(&f, 0x0c, 2, 0x86);
    fake_esb_mmio_write(&f, 0x0c, 4, 0x100);
    CHECK(f.deadline_ns == deadline);
    CHECK(f.unlock_state == 0);

    /* Kick without unlock: ignored. */
    fake_esb_mmio_write(&f, 0x0c, 2, 0x100);
    CHECK(f.deadline_ns == deadline);

    /* 16-bit preload write after unlock: ignored, unlock used up. */
    fake_esb_mmio_write(&f, 0x0c, 2, 0x80);
    fake_esb_mmio_write(&f, 0x0c, 2, 0x86);
    fake_esb_mmio_write(&f, 0x00, 2, 0x1234);
    CHECK(f.preload1 == 1000u && f.unlock_state == 0);

    /* 8-bit writes take part in unlocking but never consume it. */
    fake_esb_mmio_write(&f, 0x0c, 1, 0x80);
    fake_esb_mmio_write(&f, 0x0c, 1, 0x86);
    fake_esb_mmio_write(&f, 0x0c, 1, 0x01);
    CHECK(f.unlock_state == 2);

    /* Boot flag: invisible to 32-bit and 8-bit reads. */
    f.prev_reboot_flag = 1;
    CHECK(fake_esb_mmio_read(&f, 0x0c, 4) == 0u);
    CHECK(fake_esb_mmio_read(&f, 0x0c, 1) == 0u);
    CHECK(fake_esb_mmio_read(&f, 0x0c, 2) == 0x1200u);

    /* CONFIG written 8-bit and LOCK written 16-bit are ignored. */
    fake_esb_cfg_write(&f, ESB_CFG_CONFIG, 1, ESB_CONFIG_NO_REBOOT);
    CHECK(f.reboot_enabled);
    fake_esb_cfg_write(&f, ESB_CFG_LOCK, 2, 0);
    CHECK(f.enabled);
}

int main(void)
{
    test_compute_timing();
    test_exact_sequences();
    test_bite_timing_and_boot_cause();
    test_disable_and_lock();
    test_model_rejects_wrong_widths();
    printf("%d checks, %d failures\n", checks, failures);
    return failures == 0 ? 0 : 1;
}
