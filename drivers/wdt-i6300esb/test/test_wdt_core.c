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
 * Audit every recorded device access for any config write to LOCK (0x68) with bit 0 set,
 * then reset nlog so long scenarios cannot overflow FAKE_ESB_LOG_MAX (256).
 */
static void audit_no_lock_bit(struct fake_esb *f)
{
    CHECK(f->nlog < (unsigned)FAKE_ESB_LOG_MAX);
    for (unsigned i = 0; i < f->nlog; i++) {
        const struct fake_esb_access *a = &f->log[i];
        total_accesses_audited++;
        if (a->kind == 'W' && a->off == ESB_CFG_LOCK && (a->val & ESB_LOCK_LOCKED) != 0u) {
            lock_bit_violations++;
        }
    }
    f->nlog = 0;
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

    CHECK(wdt_core_init(&c, &env.io, fake_now_ns, &env) == 0);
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
    audit_no_lock_bit(&env.f);

    /* Power-on with no flag gives NORMAL. */
    setup_power_on(&env);
    CHECK(wdt_core_init(&c, &env.io, fake_now_ns, &env) == 0);
    wdt_core_boot_cause(&c, &bc);
    CHECK(bc.cause == WDT_BOOT_NORMAL && bc.raw == 0u);

    /* Start-up does not touch hardware enable state (even if already enabled before restart). */
    env.f.enabled = 1;
    CHECK(wdt_core_init(&c, &env.io, fake_now_ns, &env) == 0);
    CHECK(env.f.enabled == 1);
    CHECK(c.armed == 0);
    audit_no_lock_bit(&env.f);
}

/* (b) Bad timeouts return -EINVAL with zero device accesses. */
static void test_bad_timeouts(void)
{
    puts("bad_timeouts");
    struct test_env env;
    struct wdt_core c;
    struct wdt_timeout out;

    setup_power_on(&env);
    CHECK(wdt_core_init(&c, &env.io, fake_now_ns, &env) == 0);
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
    CHECK(c.timing_set == 0);
}

/* (c) Good timeouts compute and program expected preloads, actual ns, and scale. */
static void test_good_timeouts(void)
{
    puts("good_timeouts");
    struct test_env env;
    struct wdt_core c;
    struct wdt_timeout out;
    struct esb_timing exp;

    setup_power_on(&env);
    CHECK(wdt_core_init(&c, &env.io, fake_now_ns, &env) == 0);

    CHECK(esb_compute_timing(500000u, 500000u, &exp) == 0);
    CHECK(wdt_core_set_timeout(&c, 500000u, 500000u, &out) == 0);
    CHECK(out.stage1_us == 500000u && out.stage2_us == 500000u);
    CHECK(out.stage1_ns >= 500000ull * 1000ull);
    CHECK(out.stage2_ns >= 500000ull * 1000ull);
    CHECK(out.stage1_ns == esb_preload_to_ns(exp.preload1, exp.scale));
    CHECK(out.stage2_ns == esb_preload_to_ns(exp.preload2, exp.scale));
    CHECK(out.scale == WDT_SCALE_1MHZ);
    CHECK(out.reserved == 0u);
    CHECK(c.timing_set == 1);
    CHECK(c.timing.preload1 == exp.preload1 && c.timing.preload2 == exp.preload2);
    CHECK(env.f.preload1 == exp.preload1 && env.f.preload2 == exp.preload2);
    CHECK(env.f.scale_1mhz == 1);

    /* Also verify 1 kHz fallback for a stage longer than 1 MHz max (~1.007 s). */
    CHECK(esb_compute_timing(2000000u, 2000000u, &exp) == 0);
    CHECK(wdt_core_set_timeout(&c, 2000000u, 2000000u, &out) == 0);
    CHECK(out.scale == WDT_SCALE_1KHZ);
    CHECK(out.stage1_ns >= 2000000ull * 1000ull);
    CHECK(out.stage2_ns >= 2000000ull * 1000ull);
    CHECK(env.f.scale_1mhz == 0);
    audit_no_lock_bit(&env.f);
}

/* (d) Enable without a timeout returns -EINVAL and does not touch hardware. */
static void test_enable_without_timeout(void)
{
    puts("enable_without_timeout");
    struct test_env env;
    struct wdt_core c;

    setup_power_on(&env);
    CHECK(wdt_core_init(&c, &env.io, fake_now_ns, &env) == 0);
    audit_no_lock_bit(&env.f);

    unsigned before = env.f.nlog;
    CHECK(wdt_core_enable(&c) == -EINVAL);
    CHECK(env.f.enabled == 0);
    CHECK(c.armed == 0);
    CHECK(env.f.nlog == before);
}

/* (e) Kicks hold off the bite; (f) stopping kicks bites at stage1 + stage2. */
static void test_kicks_and_bite(void)
{
    puts("kicks_and_bite");
    struct test_env env;
    struct wdt_core c;
    struct wdt_timeout out;

    setup_power_on(&env);
    CHECK(wdt_core_init(&c, &env.io, fake_now_ns, &env) == 0);
    CHECK(wdt_core_set_timeout(&c, 500000u, 500000u, &out) == 0);
    CHECK(wdt_core_enable(&c) == 0);
    audit_no_lock_bit(&env.f);

    /* (e) Kick every 100 ms for 5 s: 0 bites. */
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

    /* (f) Stop kicking: 0 bites before total - step, 1 bite by total + step. */
    uint64_t total = out.stage1_ns + out.stage2_ns;
    uint64_t step = MS(10);
    advance(&env, total - step);
    CHECK(env.f.bites == 0u);
    advance(&env, 2u * step);
    CHECK(env.f.bites == 1u);
    audit_no_lock_bit(&env.f);
}

/* (g) Disable stops the timer and prevents any bite. */
static void test_disable(void)
{
    puts("disable");
    struct test_env env;
    struct wdt_core c;

    setup_power_on(&env);
    CHECK(wdt_core_init(&c, &env.io, fake_now_ns, &env) == 0);
    CHECK(wdt_core_set_timeout(&c, 500000u, 500000u, NULL) == 0);
    CHECK(wdt_core_enable(&c) == 0);
    CHECK(env.f.enabled == 1 && c.armed == 1);

    CHECK(wdt_core_disable(&c) == 0);
    CHECK(env.f.enabled == 0 && c.armed == 0);
    advance(&env, SEC(10));
    CHECK(env.f.bites == 0u);
    audit_no_lock_bit(&env.f);
}

/* (h) Kick-log limiter: first kick logs, <= 3 more in 25 s, re-enable resets it. */
static void test_kick_log_limiter(void)
{
    puts("kick_log_limiter");
    struct test_env env;
    struct wdt_core c;

    setup_power_on(&env);
    CHECK(wdt_core_init(&c, &env.io, fake_now_ns, &env) == 0);
    CHECK(wdt_core_set_timeout(&c, 500000u, 500000u, NULL) == 0);
    CHECK(wdt_core_enable(&c) == 0);

    /* First kick right after enable (even at t == 0) must log. */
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

    /* Disable and re-enable (only 5 s since last log): next kick must log again. */
    CHECK(wdt_core_disable(&c) == 0);
    advance(&env, MS(100));
    CHECK(wdt_core_enable(&c) == 0);
    log_it = 0;
    CHECK(wdt_core_kick(&c, &log_it) == 0);
    CHECK(log_it == 1);

    /* Immediate follow-up 100 ms later is suppressed again. */
    advance(&env, MS(100));
    log_it = 1;
    CHECK(wdt_core_kick(&c, &log_it) == 0);
    CHECK(log_it == 0);
    audit_no_lock_bit(&env.f);
}

/* (i) Status reflects armed, kicks, timestamps, preloads and timeouts. */
static void test_status(void)
{
    puts("status");
    struct test_env env;
    struct wdt_core c;
    struct wdt_timeout to;
    struct wdt_status st;

    setup_power_on(&env);
    CHECK(wdt_core_init(&c, &env.io, fake_now_ns, &env) == 0);

    wdt_core_status(&c, &st);
    CHECK(st.version == WDT_STATUS_VERSION);
    CHECK(st.armed == 0u && st.timing_set == 0u && st.kicks == 0u);
    CHECK(st.last_kick_mono_ns == 0u && st.armed_at_mono_ns == 0u);
    CHECK(st.boot_cause == WDT_BOOT_NORMAL && st.boot_raw == 0u && st.reserved == 0u);

    advance(&env, MS(250));
    CHECK(wdt_core_set_timeout(&c, 400000u, 600000u, &to) == 0);
    CHECK(wdt_core_enable(&c) == 0);
    uint64_t armed_t = env.clk_ns;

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

    CHECK(wdt_core_disable(&c) == 0);
    wdt_core_status(&c, &st);
    CHECK(st.armed == 0u && st.kicks == 2u);
    audit_no_lock_bit(&env.f);
}

/* (k) Kick while disarmed still writes the hardware kick and returns 0. */
static void test_kick_while_disarmed(void)
{
    puts("kick_while_disarmed");
    struct test_env env;
    struct wdt_core c;

    setup_power_on(&env);
    CHECK(wdt_core_init(&c, &env.io, fake_now_ns, &env) == 0);
    audit_no_lock_bit(&env.f);

    CHECK(c.armed == 0);
    int log_it = 0;
    CHECK(wdt_core_kick(&c, &log_it) == 0);
    CHECK(c.armed == 0);
    CHECK(c.kicks == 1u);
    /* Verify the exact unlock + kick sequence hit hardware. */
    CHECK(env.f.nlog == 3u);
    CHECK(env.f.log[0].kind == 'w' && env.f.log[0].width == 2u &&
          env.f.log[0].off == ESB_MMIO_RELOAD && env.f.log[0].val == ESB_UNLOCK1);
    CHECK(env.f.log[1].kind == 'w' && env.f.log[1].width == 2u &&
          env.f.log[1].off == ESB_MMIO_RELOAD && env.f.log[1].val == ESB_UNLOCK2);
    CHECK(env.f.log[2].kind == 'w' && env.f.log[2].width == 2u &&
          env.f.log[2].off == ESB_MMIO_RELOAD && env.f.log[2].val == ESB_RELOAD_KICK);
    audit_no_lock_bit(&env.f);

    /* Restarted-driver scenario: hardware was armed, new driver starts with armed == 0. */
    CHECK(wdt_core_set_timeout(&c, 500000u, 500000u, NULL) == 0);
    CHECK(wdt_core_enable(&c) == 0);
    CHECK(wdt_core_init(&c, &env.io, fake_now_ns, &env) == 0);
    CHECK(c.armed == 0 && env.f.enabled == 1);
    for (int i = 0; i < 20; i++) {
        advance(&env, MS(100));
        CHECK(wdt_core_kick(&c, NULL) == 0);
    }
    CHECK(env.f.bites == 0u);
    audit_no_lock_bit(&env.f);
}

int main(void)
{
    test_boot_cause();
    test_bad_timeouts();
    test_good_timeouts();
    test_enable_without_timeout();
    test_kicks_and_bite();
    test_disable();
    test_kick_log_limiter();
    test_status();
    test_kick_while_disarmed();

    /* (j) Global check: LOCK bit 0 was never written in any scenario. */
    puts("lock_bit_never_set");
    CHECK(total_accesses_audited > 0u);
    CHECK(lock_bit_violations == 0u);

    printf("%d checks, %d failures\n", checks, failures);
    return failures == 0 ? 0 : 1;
}
