/*
 * Host unit tests for wdt_core.c against the fake_esb device model and a fake monotonic clock.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Build and run: make -C drivers/wdt-i6300esb/test check
 */
#include <errno.h>
#include <inttypes.h>
#include <stdio.h>

#include "esb_hw.h"
#include "fake_esb.h"
#include "tether_devctl.h"
#include "wdt_core.h"

static int failures;
static int checks;
static unsigned total_accesses_audited;
static unsigned lock_bit_violations;
static unsigned freerun_bit_violations;
static unsigned unexpected_cfg_offset_violations;

#define CHECK(cond) do { \
    checks++; \
    if (!(cond)) { failures++; printf("  FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); } \
} while (0)

#define MS(x) ((uint64_t)(x) * 1000000ull)
#define SEC(x) ((uint64_t)(x) * 1000000000ull)

struct test_env {
    struct fake_esb f;
    struct esb_io   io;
    uint64_t        clk_ns;
};

static uint64_t fake_now_ns(void *ctx)
{
    const struct test_env *env = (const struct test_env *)ctx;
    return env->clk_ns;
}

static void advance(struct test_env *env, uint64_t ns)
{
    fake_esb_advance(&env->f, ns);
    env->clk_ns += ns;
}

/*
 * Audit every recorded device access for:
 *   - any config write to LOCK (0x68) with bit 0 (LOCK) or bit 2 (FREERUN) set;
 *   - any config write to an offset other than 0x60 or 0x68;
 * then reset nlog so long scenarios cannot overflow FAKE_ESB_LOG_MAX (256).
 * Note: f->cfg_writes[] and f->cfg_writes_total are never reset here.
 */
static void audit_no_lock_bit(struct fake_esb *f)
{
    CHECK(f->nlog < (unsigned)FAKE_ESB_LOG_MAX);
    for (unsigned i = 0; i < f->nlog; i++) {
        const struct fake_esb_access *a = &f->log[i];
        total_accesses_audited++;
        if (a->kind == 'W') {
            if (a->off != ESB_CFG_CONFIG && a->off != ESB_CFG_LOCK) {
                unexpected_cfg_offset_violations++;
            }
            if (a->off == ESB_CFG_LOCK && (a->val & ESB_LOCK_LOCKED) != 0u) {
                lock_bit_violations++;
            }
            if (a->off == ESB_CFG_LOCK && (a->val & ESB_LOCK_FREERUN) != 0u) {
                freerun_bit_violations++;
            }
        }
    }
    f->nlog = 0;
}

/* Sum config writes across every offset in [0, FAKE_ESB_CFG_SIZE) other than 0x60 and 0x68. */
static unsigned other_cfg_writes(const struct fake_esb *f)
{
    unsigned sum = 0u;
    for (unsigned off = 0u; off < FAKE_ESB_CFG_SIZE; off++) {
        if (off != ESB_CFG_CONFIG && off != ESB_CFG_LOCK) {
            sum += f->cfg_writes[off];
        }
    }
    return sum;
}

static void setup_power_on(struct test_env *env)
{
    fake_esb_power_on(&env->f);
    fake_esb_bind(&env->f, &env->io);
    env->clk_ns = 0u;
}

/* (a) Boot cause: cached across calls, hardware flag cleared; power-on gives NORMAL. */
static void test_boot_cause(void)
{
    puts("boot_cause");
    struct test_env env;
    struct wdt_core c;
    struct wdt_boot_cause bc;
    struct wdt_status st;

    /* After a watchdog reset (prev_reboot_flag survives fake_esb_vm_reset, QEMU-WDT-08). */
    setup_power_on(&env);
    env.f.prev_reboot_flag = 1;
    fake_esb_vm_reset(&env.f);

    CHECK(wdt_core_init(&c, &env.io, NULL, fake_now_ns, &env) == 0);
    wdt_core_boot_cause(&c, &bc);
    CHECK(bc.cause == WDT_BOOT_WATCHDOG);
    CHECK(bc.raw == 0x1200u);
    CHECK(bc.reserved == 0u);

    /* Hardware flag must be cleared so the next boot reports honestly. */
    CHECK(env.f.prev_reboot_flag == 0);
    int hw_by_wdt = 1;
    uint16_t hw_raw = 0xffffu;
    esb_read_boot_cause(&env.io, &hw_by_wdt, &hw_raw);
    CHECK(hw_by_wdt == 0 && hw_raw == 0u);

    /* Second query still returns the cached WATCHDOG cause. */
    bc.cause = 99u;
    bc.raw = 0u;
    wdt_core_boot_cause(&c, &bc);
    CHECK(bc.cause == WDT_BOOT_WATCHDOG && bc.raw == 0x1200u);

    wdt_core_status(&c, &st);
    CHECK(st.boot_cause == WDT_BOOT_WATCHDOG && st.boot_raw == 0x1200u);
    CHECK(env.f.cfg_writes[ESB_CFG_CONFIG] == 1u);
    CHECK(env.f.cfg_writes[ESB_CFG_LOCK] == 1u);
    CHECK(env.f.cfg_writes_total == 2u);
    audit_no_lock_bit(&env.f);

    /* Power-on with no flag gives NORMAL. */
    setup_power_on(&env);
    CHECK(wdt_core_init(&c, &env.io, NULL, fake_now_ns, &env) == 0);
    wdt_core_boot_cause(&c, &bc);
    CHECK(bc.cause == WDT_BOOT_NORMAL && bc.raw == 0u);
    audit_no_lock_bit(&env.f);

    /* With arming off, start-up does not touch hardware enable state even if already enabled. */
    setup_power_on(&env);
    env.f.enabled = 1;
    const struct wdt_core_cfg no_arm = { 0, 0u, 0u };
    CHECK(wdt_core_init(&c, &env.io, &no_arm, fake_now_ns, &env) == 0);
    CHECK(env.f.enabled == 1);
    CHECK(c.armed == 0);
    CHECK(env.f.cfg_writes_total == 0u);
    audit_no_lock_bit(&env.f);
}

/*
 * (b) CODELAB-03 start-up sequence and zero runtime config writes:
 *     exactly one 0x60 write and one 0x68 write (enable bit 1 only) in the required order at
 *     start-up, followed by zero config writes (and zero config reads) across KICK, GET_STATUS,
 *     GET_BOOT_CAUSE, ENABLE, SET_TIMEOUT, and DISABLE.
 */
static void test_startup_single_cfg_writes_and_zero_runtime_cfg(void)
{
    puts("startup_single_cfg_writes_and_zero_runtime_cfg");
    struct test_env env;
    struct wdt_core c;
    struct wdt_status st;
    struct wdt_boot_cause bc;
    struct wdt_timeout to;
    struct esb_timing exp;

    setup_power_on(&env);
    CHECK(esb_compute_timing(WDT_DEFAULT_STAGE_US, WDT_DEFAULT_STAGE_US, &exp) == 0);

    CHECK(wdt_core_init(&c, &env.io, NULL, fake_now_ns, &env) == 0);

    /* Exact start-up access order: boot-cause read+clear -> 0x60 -> preloads -> 0x68. */
    CHECK(env.f.nlog == 13u);
    CHECK(env.f.log[0].kind == 'r' && env.f.log[0].width == 2u && env.f.log[0].off == ESB_MMIO_RELOAD);
    CHECK(env.f.log[1].kind == 'w' && env.f.log[1].width == 2u &&
          env.f.log[1].off == ESB_MMIO_RELOAD && env.f.log[1].val == ESB_UNLOCK1);
    CHECK(env.f.log[2].kind == 'w' && env.f.log[2].width == 2u &&
          env.f.log[2].off == ESB_MMIO_RELOAD && env.f.log[2].val == ESB_UNLOCK2);
    CHECK(env.f.log[3].kind == 'w' && env.f.log[3].width == 2u &&
          env.f.log[3].off == ESB_MMIO_RELOAD && env.f.log[3].val == ESB_RELOAD_FLAG);
    /* 1. ONE 16-bit config write to 0x60 (1 MHz scale + reboot enabled + int disabled). */
    CHECK(env.f.log[4].kind == 'W' && env.f.log[4].width == 2u &&
          env.f.log[4].off == ESB_CFG_CONFIG &&
          env.f.log[4].val == (ESB_CONFIG_INT_DISABLED | ESB_CONFIG_SCALE_1MHZ));
    CHECK((env.f.log[4].val & ESB_CONFIG_NO_REBOOT) == 0u);
    /* 2. BAR0 MMIO preload writes for stage 1 and stage 2 (with unlock sequences). */
    CHECK(env.f.log[5].kind == 'w' && env.f.log[5].off == ESB_MMIO_RELOAD && env.f.log[5].val == ESB_UNLOCK1);
    CHECK(env.f.log[6].kind == 'w' && env.f.log[6].off == ESB_MMIO_RELOAD && env.f.log[6].val == ESB_UNLOCK2);
    CHECK(env.f.log[7].kind == 'w' && env.f.log[7].width == 4u &&
          env.f.log[7].off == ESB_MMIO_TIMER1 && env.f.log[7].val == exp.preload1);
    CHECK(env.f.log[8].kind == 'w' && env.f.log[8].off == ESB_MMIO_RELOAD && env.f.log[8].val == ESB_UNLOCK1);
    CHECK(env.f.log[9].kind == 'w' && env.f.log[9].off == ESB_MMIO_RELOAD && env.f.log[9].val == ESB_UNLOCK2);
    CHECK(env.f.log[10].kind == 'w' && env.f.log[10].width == 4u &&
          env.f.log[10].off == ESB_MMIO_TIMER2 && env.f.log[10].val == exp.preload2);
    /* 3. ONE 8-bit config write to 0x68 setting ONLY ESB_LOCK_ENABLE (bit 1). */
    CHECK(env.f.log[11].kind == 'R' && env.f.log[11].width == 1u && env.f.log[11].off == ESB_CFG_LOCK);
    CHECK(env.f.log[12].kind == 'W' && env.f.log[12].width == 1u &&
          env.f.log[12].off == ESB_CFG_LOCK && env.f.log[12].val == ESB_LOCK_ENABLE);
    CHECK((env.f.log[12].val & ESB_LOCK_LOCKED) == 0u);
    CHECK((env.f.log[12].val & ESB_LOCK_FREERUN) == 0u);

    CHECK(env.f.cfg_writes[ESB_CFG_CONFIG] == 1u);
    CHECK(env.f.cfg_writes[ESB_CFG_LOCK] == 1u);
    CHECK(other_cfg_writes(&env.f) == 0u);
    CHECK(env.f.cfg_writes_total == 2u);
    CHECK(env.f.enabled == 1 && env.f.locked == 0 && env.f.free_run == 0 && env.f.reboot_enabled == 1);
    unsigned cfg_reads_after_init = env.f.cfg_reads_total;
    audit_no_lock_bit(&env.f);

    /* Full runtime sequence across every devctl operation: zero config reads or writes allowed. */
    wdt_core_status(&c, &st);
    CHECK(st.armed == 1u && st.timing_set == 1u);
    wdt_core_boot_cause(&c, &bc);
    CHECK(bc.cause == WDT_BOOT_NORMAL);
    CHECK(wdt_core_enable(&c) == 0);
    CHECK(wdt_core_set_timeout(&c, 500000u, 500000u, &to) == 0);
    CHECK(wdt_core_set_timeout(&c, 250000u, 250000u, &to) == -EPERM);
    CHECK(wdt_core_set_timeout(&c, 2000000u, 2000000u, &to) == -EPERM);
    CHECK(wdt_core_set_timeout(&c, 0u, 500000u, &to) == -EINVAL);
    CHECK(wdt_core_disable(&c) == -EPERM);

    for (int i = 0; i < 30; i++) {
        advance(&env, MS(100));
        int log_it = 0;
        CHECK(wdt_core_kick(&c, &log_it) == 0);
        wdt_core_status(&c, &st);
        CHECK(wdt_core_enable(&c) == 0);
        CHECK(wdt_core_disable(&c) == -EPERM);
        if (env.f.nlog >= 128u) {
            audit_no_lock_bit(&env.f);
        }
    }
    audit_no_lock_bit(&env.f);

    CHECK(env.f.bites == 0u);
    CHECK(env.f.cfg_writes[ESB_CFG_CONFIG] == 1u);
    CHECK(env.f.cfg_writes[ESB_CFG_LOCK] == 1u);
    CHECK(other_cfg_writes(&env.f) == 0u);
    CHECK(env.f.cfg_writes_total == 2u);
    CHECK(env.f.cfg_reads_total == cfg_reads_after_init);
}

/* (c) Arming off (-n): zero config writes at start-up and zero config writes afterwards. */
static void test_arming_off_zero_cfg_writes(void)
{
    puts("arming_off_zero_cfg_writes");
    struct test_env env;
    struct wdt_core c;
    struct wdt_timeout to;
    struct wdt_status st;

    setup_power_on(&env);
    const struct wdt_core_cfg no_arm = { 0, 0u, 0u };
    CHECK(wdt_core_init(&c, &env.io, &no_arm, fake_now_ns, &env) == 0);

    CHECK(c.armed == 0 && c.timing_set == 0);
    CHECK(env.f.enabled == 0 && env.f.timer_running == 0);
    CHECK(env.f.cfg_writes[ESB_CFG_CONFIG] == 0u);
    CHECK(env.f.cfg_writes[ESB_CFG_LOCK] == 0u);
    CHECK(other_cfg_writes(&env.f) == 0u);
    CHECK(env.f.cfg_writes_total == 0u);
    CHECK(env.f.cfg_reads_total == 0u);
    audit_no_lock_bit(&env.f);

    CHECK(wdt_core_enable(&c) == -EPERM);
    CHECK(wdt_core_disable(&c) == -EPERM);
    CHECK(wdt_core_set_timeout(&c, 500000u, 500000u, &to) == -EPERM);
    CHECK(wdt_core_set_timeout(&c, 0u, 500000u, &to) == -EINVAL);
    CHECK(env.f.nlog == 0u);

    int log_it = 0;
    CHECK(wdt_core_kick(&c, &log_it) == 0);
    wdt_core_status(&c, &st);
    CHECK(st.armed == 0u && st.timing_set == 0u && st.kicks == 1u);

    advance(&env, SEC(10));
    CHECK(env.f.bites == 0u);
    CHECK(env.f.cfg_writes_total == 0u);
    CHECK(env.f.cfg_reads_total == 0u);
    audit_no_lock_bit(&env.f);
}

/* (d) Bad timeouts return -EINVAL with zero device accesses (both at init and at runtime). */
static void test_bad_timeouts(void)
{
    puts("bad_timeouts");
    struct test_env env;
    struct wdt_core c;
    struct wdt_timeout out;

    /* Invalid start-up timeouts with arm = 1 fail before touching hardware. */
    setup_power_on(&env);
    struct wdt_core_cfg bad = { 1, 0u, 500000u };
    CHECK(wdt_core_init(&c, &env.io, &bad, fake_now_ns, &env) == -EINVAL);
    CHECK(env.f.nlog == 0u && env.f.cfg_writes_total == 0u);

    bad.stage1_us = 500000u;
    bad.stage2_us = 0u;
    CHECK(wdt_core_init(&c, &env.io, &bad, fake_now_ns, &env) == -EINVAL);
    CHECK(env.f.nlog == 0u && env.f.cfg_writes_total == 0u);

    bad.stage1_us = 2000000000ull;
    bad.stage2_us = 500000u;
    CHECK(wdt_core_init(&c, &env.io, &bad, fake_now_ns, &env) == -EINVAL);
    CHECK(env.f.nlog == 0u && env.f.cfg_writes_total == 0u);

    bad.stage1_us = 500000u;
    bad.stage2_us = 2000000000ull;
    CHECK(wdt_core_init(&c, &env.io, &bad, fake_now_ns, &env) == -EINVAL);
    CHECK(env.f.nlog == 0u && env.f.cfg_writes_total == 0u);

    /* Invalid runtime WDT_SET_TIMEOUT requests on an armed instance also return -EINVAL. */
    CHECK(wdt_core_init(&c, &env.io, NULL, fake_now_ns, &env) == 0);
    audit_no_lock_bit(&env.f);

    unsigned before = env.f.nlog;
    CHECK(wdt_core_set_timeout(&c, 0u, 500000u, &out) == -EINVAL);
    CHECK(env.f.nlog == before);
    CHECK(wdt_core_set_timeout(&c, 500000u, 0u, &out) == -EINVAL);
    CHECK(env.f.nlog == before);
    CHECK(wdt_core_set_timeout(&c, 2000000000ull, 500000u, &out) == -EINVAL);
    CHECK(env.f.nlog == before);
    CHECK(wdt_core_set_timeout(&c, 500000u, 2000000000ull, &out) == -EINVAL);
    CHECK(env.f.nlog == before);
    CHECK(env.f.cfg_writes_total == 2u);
}

/* (e) Start-up timeouts program preloads/scale; runtime SET_TIMEOUT matches or returns -EPERM. */
static void test_good_timeouts(void)
{
    puts("good_timeouts");
    struct test_env env;
    struct wdt_core c;
    struct wdt_timeout out;
    struct esb_timing exp;

    setup_power_on(&env);
    const struct wdt_core_cfg cfg_1mhz = { 1, 500000u, 500000u };
    CHECK(esb_compute_timing(500000u, 500000u, &exp) == 0);
    CHECK(wdt_core_init(&c, &env.io, &cfg_1mhz, fake_now_ns, &env) == 0);
    audit_no_lock_bit(&env.f);

    /* Matching SET_TIMEOUT (as kicker sends) succeeds with zero device accesses. */
    CHECK(wdt_core_set_timeout(&c, 500000u, 500000u, &out) == 0);
    CHECK(env.f.nlog == 0u);
    CHECK(out.stage1_us == 500000u && out.stage2_us == 500000u);
    CHECK(out.stage1_ns >= 500000ull * 1000ull);
    CHECK(out.stage2_ns >= 500000ull * 1000ull);
    CHECK(out.stage1_ns == esb_preload_to_ns(exp.preload1, exp.scale));
    CHECK(out.stage2_ns == esb_preload_to_ns(exp.preload2, exp.scale));
    CHECK(out.scale == WDT_SCALE_1MHZ);
    CHECK(out.reserved == 0u);
    CHECK(c.timing_set == 1 && c.armed == 1);
    CHECK(c.timing.preload1 == exp.preload1 && c.timing.preload2 == exp.preload2);
    CHECK(env.f.preload1 == exp.preload1 && env.f.preload2 == exp.preload2);
    CHECK(env.f.scale_1mhz == 1);

    /* Different timeouts (same scale or different scale) return -EPERM with zero device access. */
    CHECK(wdt_core_set_timeout(&c, 400000u, 500000u, &out) == -EPERM);
    CHECK(wdt_core_set_timeout(&c, 500000u, 600000u, &out) == -EPERM);
    CHECK(wdt_core_set_timeout(&c, 2000000u, 2000000u, &out) == -EPERM);
    CHECK(env.f.nlog == 0u);
    CHECK(env.f.preload1 == exp.preload1 && env.f.preload2 == exp.preload2);
    CHECK(env.f.cfg_writes_total == 2u);

    /* Also verify 1 kHz fallback at start-up for a stage longer than 1 MHz max (~1.007 s). */
    setup_power_on(&env);
    const struct wdt_core_cfg cfg_1khz = { 1, 2000000u, 2000000u };
    CHECK(esb_compute_timing(2000000u, 2000000u, &exp) == 0);
    CHECK(wdt_core_init(&c, &env.io, &cfg_1khz, fake_now_ns, &env) == 0);
    audit_no_lock_bit(&env.f);

    CHECK(wdt_core_set_timeout(&c, 2000000u, 2000000u, &out) == 0);
    CHECK(out.scale == WDT_SCALE_1KHZ);
    CHECK(out.stage1_ns >= 2000000ull * 1000ull);
    CHECK(out.stage2_ns >= 2000000ull * 1000ull);
    CHECK(env.f.scale_1mhz == 0);
    CHECK(wdt_core_set_timeout(&c, 500000u, 500000u, &out) == -EPERM);
    CHECK(env.f.nlog == 0u);
    CHECK(env.f.cfg_writes_total == 2u);
}

/* (f) ENABLE is a no-op when armed at start-up, and returns -EPERM when arming was off. */
static void test_enable_rules(void)
{
    puts("enable_rules");
    struct test_env env;
    struct wdt_core c;

    setup_power_on(&env);
    advance(&env, MS(150));
    CHECK(wdt_core_init(&c, &env.io, NULL, fake_now_ns, &env) == 0);
    audit_no_lock_bit(&env.f);

    advance(&env, MS(50));
    CHECK(wdt_core_enable(&c) == 0);
    CHECK(env.f.nlog == 0u);
    CHECK(c.armed == 1 && env.f.enabled == 1);
    CHECK(c.armed_at_ns == MS(150));
    CHECK(env.f.cfg_writes_total == 2u);

    setup_power_on(&env);
    const struct wdt_core_cfg no_arm = { 0, 0u, 0u };
    CHECK(wdt_core_init(&c, &env.io, &no_arm, fake_now_ns, &env) == 0);
    audit_no_lock_bit(&env.f);

    CHECK(wdt_core_enable(&c) == -EPERM);
    CHECK(env.f.enabled == 0);
    CHECK(c.armed == 0);
    CHECK(env.f.nlog == 0u);
    CHECK(env.f.cfg_writes_total == 0u);
}

/* (g) Kicks hold off the bite; stopping kicks bites at stage1 + stage2. */
static void test_kicks_and_bite(void)
{
    puts("kicks_and_bite");
    struct test_env env;
    struct wdt_core c;
    struct wdt_timeout out;

    setup_power_on(&env);
    CHECK(wdt_core_init(&c, &env.io, NULL, fake_now_ns, &env) == 0);
    CHECK(wdt_core_set_timeout(&c, 500000u, 500000u, &out) == 0);
    CHECK(wdt_core_enable(&c) == 0);
    audit_no_lock_bit(&env.f);

    /* Kick every 100 ms for 5 s: 0 bites. */
    for (int i = 0; i < 50; i++) {
        advance(&env, MS(100));
        int log_it = 0;
        CHECK(wdt_core_kick(&c, &log_it) == 0);
        if (env.f.nlog >= 128u) {
            audit_no_lock_bit(&env.f);
        }
    }
    CHECK(env.f.bites == 0u);
    CHECK(env.f.stage1_expiries == 0u);
    audit_no_lock_bit(&env.f);

    /* Stop kicking: 0 bites before total - step, 1 bite by total + step. */
    uint64_t total = out.stage1_ns + out.stage2_ns;
    uint64_t step = MS(10);
    advance(&env, total - step);
    CHECK(env.f.bites == 0u);
    advance(&env, 2u * step);
    CHECK(env.f.bites == 1u);
    CHECK(env.f.cfg_writes_total == 2u);
    audit_no_lock_bit(&env.f);
}

/* (h) DISABLE returns -EPERM ("nowayout in practice" without setting LOCK bit 0) and timer bites. */
static void test_disable(void)
{
    puts("disable");
    struct test_env env;
    struct wdt_core c;

    setup_power_on(&env);
    CHECK(wdt_core_init(&c, &env.io, NULL, fake_now_ns, &env) == 0);
    CHECK(env.f.enabled == 1 && c.armed == 1 && env.f.locked == 0);
    audit_no_lock_bit(&env.f);

    CHECK(wdt_core_disable(&c) == -EPERM);
    CHECK(env.f.nlog == 0u);
    CHECK(env.f.cfg_writes_total == 2u);
    CHECK(env.f.enabled == 1 && c.armed == 1 && env.f.locked == 0);

    advance(&env, SEC(2));
    CHECK(env.f.bites == 1u);
    audit_no_lock_bit(&env.f);
}

/* (i) Kick-log limiter: first kick logs, <= 3 more in 25 s, enable no-op does not spam logs. */
static void test_kick_log_limiter(void)
{
    puts("kick_log_limiter");
    struct test_env env;
    struct wdt_core c;

    setup_power_on(&env);
    CHECK(wdt_core_init(&c, &env.io, NULL, fake_now_ns, &env) == 0);

    /* First kick right after start-up arming (even at t == 0) must log. */
    int log_it = 0;
    CHECK(wdt_core_kick(&c, &log_it) == 0);
    CHECK(log_it == 1);
    audit_no_lock_bit(&env.f);

    /* Kicks every 100 ms for 25 s log at most 3 more times (exactly 2: at 10 s and 20 s). */
    int extra_logs = 0;
    for (int i = 0; i < 250; i++) {
        advance(&env, MS(100));
        log_it = 0;
        CHECK(wdt_core_kick(&c, &log_it) == 0);
        if (log_it) {
            extra_logs++;
        }
        if (env.f.nlog >= 128u) {
            audit_no_lock_bit(&env.f);
        }
    }
    CHECK(extra_logs <= 3);
    CHECK(extra_logs == 2);
    CHECK(env.f.bites == 0u);

    /* No-op WDT_ENABLE (only 5 s since last log) leaves rate limiting intact. */
    advance(&env, MS(100));
    CHECK(wdt_core_enable(&c) == 0);
    log_it = 1;
    CHECK(wdt_core_kick(&c, &log_it) == 0);
    CHECK(log_it == 0);

    /* A fresh driver start-up logs its first kick immediately, then suppresses follow-ups. */
    setup_power_on(&env);
    CHECK(wdt_core_init(&c, &env.io, NULL, fake_now_ns, &env) == 0);
    log_it = 0;
    CHECK(wdt_core_kick(&c, &log_it) == 0);
    CHECK(log_it == 1);
    advance(&env, MS(100));
    log_it = 1;
    CHECK(wdt_core_kick(&c, &log_it) == 0);
    CHECK(log_it == 0);
    audit_no_lock_bit(&env.f);
}

/* (j) Status reflects armed, kicks, timestamps, preloads and timeouts. */
static void test_status(void)
{
    puts("status");
    struct test_env env;
    struct wdt_core c;
    struct wdt_timeout to;
    struct wdt_status st;

    /* Unarmed start-up (-n). */
    setup_power_on(&env);
    const struct wdt_core_cfg no_arm = { 0, 0u, 0u };
    CHECK(wdt_core_init(&c, &env.io, &no_arm, fake_now_ns, &env) == 0);

    wdt_core_status(&c, &st);
    CHECK(st.version == WDT_STATUS_VERSION);
    CHECK(st.armed == 0u && st.timing_set == 0u && st.kicks == 0u);
    CHECK(st.last_kick_mono_ns == 0u && st.armed_at_mono_ns == 0u);
    CHECK(st.boot_cause == WDT_BOOT_NORMAL && st.boot_raw == 0u && st.reserved == 0u);
    audit_no_lock_bit(&env.f);

    /* Armed start-up with custom stage1/stage2. */
    setup_power_on(&env);
    advance(&env, MS(250));
    const struct wdt_core_cfg cfg = { 1, 400000u, 600000u };
    CHECK(wdt_core_init(&c, &env.io, &cfg, fake_now_ns, &env) == 0);
    uint64_t armed_t = env.clk_ns;
    CHECK(wdt_core_set_timeout(&c, 400000u, 600000u, &to) == 0);
    CHECK(wdt_core_enable(&c) == 0);

    advance(&env, MS(125));
    CHECK(wdt_core_kick(&c, NULL) == 0);
    advance(&env, MS(125));
    CHECK(wdt_core_kick(&c, NULL) == 0);
    uint64_t last_kick_t = env.clk_ns;

    wdt_core_status(&c, &st);
    CHECK(st.version == WDT_STATUS_VERSION);
    CHECK(st.armed == 1u);
    CHECK(st.timing_set == 1u);
    CHECK(st.scale == to.scale);
    CHECK(st.preload1 == c.timing.preload1 && st.preload2 == c.timing.preload2);
    CHECK(st.stage1_ns == to.stage1_ns && st.stage2_ns == to.stage2_ns);
    CHECK(st.kicks == 2u);
    CHECK(st.armed_at_mono_ns == armed_t);
    CHECK(st.last_kick_mono_ns == last_kick_t);

    /* Refused DISABLE leaves armed == 1 in status. */
    CHECK(wdt_core_disable(&c) == -EPERM);
    wdt_core_status(&c, &st);
    CHECK(st.armed == 1u && st.kicks == 2u);
    CHECK(env.f.cfg_writes_total == 2u);
    audit_no_lock_bit(&env.f);
}

/* (k) Kick while disarmed (-n) still writes the hardware BAR0 kick and returns 0. */
static void test_kick_while_disarmed(void)
{
    puts("kick_while_disarmed");
    struct test_env env;
    struct wdt_core c;

    setup_power_on(&env);
    const struct wdt_core_cfg no_arm = { 0, 0u, 0u };
    CHECK(wdt_core_init(&c, &env.io, &no_arm, fake_now_ns, &env) == 0);
    audit_no_lock_bit(&env.f);

    CHECK(c.armed == 0);
    int log_it = 0;
    CHECK(wdt_core_kick(&c, &log_it) == 0);
    CHECK(c.armed == 0);
    CHECK(c.kicks == 1u);
    /* Verify the exact unlock + kick sequence hit BAR0 MMIO with zero config writes. */
    CHECK(env.f.nlog == 3u);
    CHECK(env.f.log[0].kind == 'w' && env.f.log[0].width == 2u &&
          env.f.log[0].off == ESB_MMIO_RELOAD && env.f.log[0].val == ESB_UNLOCK1);
    CHECK(env.f.log[1].kind == 'w' && env.f.log[1].width == 2u &&
          env.f.log[1].off == ESB_MMIO_RELOAD && env.f.log[1].val == ESB_UNLOCK2);
    CHECK(env.f.log[2].kind == 'w' && env.f.log[2].width == 2u &&
          env.f.log[2].off == ESB_MMIO_RELOAD && env.f.log[2].val == ESB_RELOAD_KICK);
    CHECK(env.f.cfg_writes_total == 0u);
    audit_no_lock_bit(&env.f);

    /* Restarted-driver scenario: hardware was armed, new driver starts with -n (armed == 0). */
    setup_power_on(&env);
    CHECK(wdt_core_init(&c, &env.io, NULL, fake_now_ns, &env) == 0);
    CHECK(env.f.cfg_writes_total == 2u);
    CHECK(wdt_core_init(&c, &env.io, &no_arm, fake_now_ns, &env) == 0);
    CHECK(c.armed == 0 && env.f.enabled == 1);
    CHECK(env.f.cfg_writes_total == 2u);
    for (int i = 0; i < 20; i++) {
        advance(&env, MS(100));
        CHECK(wdt_core_kick(&c, NULL) == 0);
    }
    CHECK(env.f.bites == 0u);
    CHECK(env.f.cfg_writes_total == 2u);
    audit_no_lock_bit(&env.f);
}

int main(void)
{
    test_boot_cause();
    test_startup_single_cfg_writes_and_zero_runtime_cfg();
    test_arming_off_zero_cfg_writes();
    test_bad_timeouts();
    test_good_timeouts();
    test_enable_rules();
    test_kicks_and_bite();
    test_disable();
    test_kick_log_limiter();
    test_status();
    test_kick_while_disarmed();

    /* (l) Global check: LOCK bit 0 and FREERUN bit 2 were never written, and only 0x60/0x68 hit. */
    puts("lock_bit_never_set");
    CHECK(total_accesses_audited > 0u);
    CHECK(lock_bit_violations == 0u);
    CHECK(freerun_bit_violations == 0u);
    CHECK(unexpected_cfg_offset_violations == 0u);

    printf("%d checks, %d failures\n", checks, failures);
    return failures == 0 ? 0 : 1;
}
