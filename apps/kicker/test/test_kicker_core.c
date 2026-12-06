/*
 * Host unit tests for kicker_core.c, tether_health.h, and tether_kicker.h.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Build and run: make -C apps/kicker/test check
 */
#include <errno.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "kicker_core.h"
#include "tether_health.h"
#include "tether_kicker.h"

static int failures;
static int checks;

#define CHECK(cond) do { \
    checks++; \
    if (!(cond)) { failures++; printf("  FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); } \
} while (0)

#define MS(x)  ((uint64_t)(x) * 1000000ull)
#define SEC(x) ((uint64_t)(x) * 1000000000ull)

static void init_default(struct kc_state *kc)
{
    struct kc_params p;
    kc_default_params(&p);
    CHECK(kc_init(kc, &p) == 0);
}

static void arm_controller(struct kc_state *kc, uint64_t t_ns, int32_t pid, int32_t scoid)
{
    struct kc_result res;
    uint32_t act = kc_on_hello(kc, t_ns, pid, scoid, &res);
    CHECK(act == KC_ACT_EVENT);
    CHECK(res.event_name != NULL && strcmp(res.event_name, "CTL_REGISTERED") == 0);
    CHECK(res.event_tier == -1);
    CHECK(res.ctl_pid == pid && res.ctl_scoid == scoid);

    uint32_t beat = tether_beat_pack(1u, 100u, 0, 0);
    act = kc_on_beat(kc, t_ns + MS(2), scoid, beat, &res);
    CHECK(act == (KC_ACT_ARM | KC_ACT_EVENT));
    CHECK(res.event_name != NULL && strcmp(res.event_name, "WDT_ARM_REQ") == 0);
    CHECK(res.event_tier == -1);
    CHECK(kc->state == KC_HEALTHY);
}

static void test_hello_abi(void)
{
    puts("hello_abi");
    CHECK(sizeof(struct tether_kicker_hello) == 8u);
    CHECK(offsetof(struct tether_kicker_hello, type) == 0u);
    CHECK(offsetof(struct tether_kicker_hello, version) == 2u);
    CHECK(offsetof(struct tether_kicker_hello, reserved) == 4u);
    CHECK(TETHER_KICKER_HELLO_TYPE == 0x0301u);
    CHECK(TETHER_KICKER_HELLO_VERSION == 1u);
}

static void test_init_and_params(void)
{
    puts("init_and_params");
    struct kc_params p;
    kc_default_params(NULL);
    kc_default_params(&p);
    CHECK(p.beat_timeout_ns == MS(300));
    CHECK(p.grace_ns == MS(286));
    CHECK(p.healthy_hold_ns == MS(100));
    CHECK(p.flag_after_death_ns == MS(300));
    CHECK(p.max_recoveries == 3u);
    CHECK(p.recovery_window_ns == SEC(10));

    struct kc_state kc;
    CHECK(kc_init(NULL, &p) == -EINVAL);
    CHECK(kc_init(&kc, NULL) == -EINVAL);

    struct kc_params bad = p;
    bad.beat_timeout_ns = 0ull;
    CHECK(kc_init(&kc, &bad) == -EINVAL);

    bad = p;
    bad.grace_ns = 0ull;
    CHECK(kc_init(&kc, &bad) == -EINVAL);

    bad = p;
    bad.recovery_window_ns = 0ull;
    CHECK(kc_init(&kc, &bad) == -EINVAL);

    bad = p;
    bad.max_recoveries = KC_MAX_RECOVERIES_MAX + 1u;
    CHECK(kc_init(&kc, &bad) == -EINVAL);

    /* Boundary valid parameters: 0 hold, 0 flag_after_death, 0 max_recoveries. */
    struct kc_params edge = p;
    edge.healthy_hold_ns = 0ull;
    edge.flag_after_death_ns = 0ull;
    edge.max_recoveries = 0u;
    CHECK(kc_init(&kc, &edge) == 0);
    CHECK(kc.state == KC_WAIT_CTL);

    /* NULL kc and NULL res safety. */
    struct kc_result res;
    CHECK(kc_on_hello(NULL, MS(1), 1, 1, &res) == 0u);
    CHECK(kc_on_beat(NULL, MS(1), 1, 0u, &res) == 0u);
    CHECK(kc_on_disconnect(NULL, MS(1), 1, &res) == 0u);
    CHECK(kc_on_tick(NULL, MS(1), &res) == 0u);
    CHECK(kc_on_tick(&kc, MS(1), NULL) == 0u);
}

static void test_wait_ctl_and_arm(void)
{
    puts("wait_ctl_and_arm");
    struct kc_state kc;
    struct kc_result res;
    init_default(&kc);

    CHECK(kc.state == KC_WAIT_CTL);

    /* Ticks before any controller or beat do nothing (no kicks, no arm). */
    CHECK(kc_on_tick(&kc, MS(50), &res) == 0u);
    CHECK(kc_on_tick(&kc, MS(500), &res) == 0u);
    CHECK(kc.kicks == 0u && kc.state == KC_WAIT_CTL);

    /* Beat before hello is ignored. */
    CHECK(kc_on_beat(&kc, MS(510), 7, tether_beat_pack(1u, 50u, 0, 0), &res) == 0u);
    CHECK(kc.beats == 0u && kc.beats_ignored == 1u && kc.state == KC_WAIT_CTL);

    /* Register controller pid=100, scoid=7. */
    uint32_t act = kc_on_hello(&kc, MS(600), 100, 7, &res);
    CHECK(act == KC_ACT_EVENT);
    CHECK(res.event_name != NULL && strcmp(res.event_name, "CTL_REGISTERED") == 0);
    CHECK(res.ctl_pid == 100 && res.ctl_scoid == 7);
    CHECK(kc.state == KC_WAIT_CTL);

    /* Ticks after hello but before first healthy beat still do nothing. */
    CHECK(kc_on_tick(&kc, MS(650), &res) == 0u);
    CHECK(kc.kicks == 0u && kc.state == KC_WAIT_CTL);

    /* Beat from unregistered scoid ignored. */
    CHECK(kc_on_beat(&kc, MS(660), 8, tether_beat_pack(1u, 50u, 0, 0), &res) == 0u);
    CHECK(kc.beats == 0u && kc.beats_ignored == 2u && kc.state == KC_WAIT_CTL);

    /* First beat with budget_blown=1 does NOT arm. */
    CHECK(kc_on_beat(&kc, MS(670), 7, tether_beat_pack(1u, 800u, 0, 1), &res) == 0u);
    CHECK(kc.beats == 1u && kc.state == KC_WAIT_CTL);
    CHECK(kc_on_tick(&kc, MS(700), &res) == 0u);
    CHECK(kc.kicks == 0u);

    /* Disconnect in WAIT_CTL clears current ctl and stays WAIT_CTL. */
    CHECK(kc_on_disconnect(&kc, MS(710), 7, &res) == 0u);
    CHECK(kc.state == KC_WAIT_CTL && kc.deaths == 0u);
    CHECK(kc_on_beat(&kc, MS(720), 7, tether_beat_pack(2u, 50u, 0, 0), &res) == 0u);
    CHECK(kc.beats_ignored == 3u && kc.state == KC_WAIT_CTL);

    /* Re-register pid=101, scoid=9; data_stale=1 with budget_blown=0 counts as healthy and arms. */
    CHECK(kc_on_hello(&kc, MS(800), 101, 9, &res) == KC_ACT_EVENT);
    act = kc_on_beat(&kc, MS(810), 9, tether_beat_pack(1u, 120u, 1, 0), &res);
    CHECK(act == (KC_ACT_ARM | KC_ACT_EVENT));
    CHECK(res.event_name != NULL && strcmp(res.event_name, "WDT_ARM_REQ") == 0);
    CHECK(res.event_tier == -1);
    CHECK(kc.state == KC_HEALTHY);
    CHECK(kc.beats == 2u && kc.kicks == 0u);

    /* First tick after arm kicks. */
    act = kc_on_tick(&kc, MS(850), &res);
    CHECK(act == KC_ACT_KICK);
    CHECK(kc.kicks == 1u);
}

static void test_healthy_kicks_and_hang_boundary(void)
{
    puts("healthy_kicks_and_hang_boundary");
    struct kc_state kc;
    struct kc_result res;
    init_default(&kc);
    arm_controller(&kc, MS(1000), 200, 3);

    /* Fresh beats (including data_stale=1) keep kicking every tick. */
    CHECK(kc_on_tick(&kc, MS(1050), &res) == KC_ACT_KICK);
    CHECK(kc_on_beat(&kc, MS(1100), 3, tether_beat_pack(2u, 200u, 1, 0), &res) == 0u);
    CHECK(kc_on_tick(&kc, MS(1150), &res) == KC_ACT_KICK);
    CHECK(kc_on_beat(&kc, MS(1200), 3, tether_beat_pack(3u, 180u, 0, 0), &res) == 0u);
    CHECK(kc.kicks == 2u);

    /* Beat age of exactly beat_timeout_ns (300 ms) is still healthy. */
    CHECK(kc_on_tick(&kc, MS(1500), &res) == KC_ACT_KICK);
    CHECK(kc.state == KC_HEALTHY && kc.kicks == 3u && kc.triggers_hang == 0u);

    /* Beat age of beat_timeout_ns + 1 ns triggers HANG! */
    uint32_t act = kc_on_tick(&kc, MS(1500) + 1ull, &res);
    CHECK(act == (KC_ACT_SET_FLAG | KC_ACT_KILL | KC_ACT_KICK | KC_ACT_EVENT));
    CHECK(res.kill_pid == 200);
    CHECK(res.event_name != NULL && strcmp(res.event_name, "HANG") == 0);
    CHECK(res.event_tier == 2);
    CHECK(res.beat_age_ms == 300u);
    CHECK(kc.state == KC_GRACE);
    CHECK(kc.triggers_hang == 1u);
    CHECK(kc.kicks == 4u);
}

static void test_hang_grace_expiry_and_stopped_terminal(void)
{
    puts("hang_grace_expiry_and_stopped_terminal");
    struct kc_state kc;
    struct kc_result res;
    init_default(&kc);
    kc.params.grace_ns = MS(1000); /* this test pins a 1000 ms grace; the default is 286 ms (THRESH-02a) */
    arm_controller(&kc, MS(1000), 300, 4); /* last_beat_ns = 1002 ms */

    /* Trigger HANG at t0 = 1500 ms (age 498 ms > 300 ms). */
    uint64_t t0 = MS(1500);
    uint32_t act = kc_on_tick(&kc, t0, &res);
    CHECK(act == (KC_ACT_SET_FLAG | KC_ACT_KILL | KC_ACT_KICK | KC_ACT_EVENT));
    CHECK(res.kill_pid == 300 && res.beat_age_ms == 498u);
    CHECK(kc.state == KC_GRACE && kc.kicks == 1u);

    /* Leftover beat and disconnect from old scoid=4 without a new hello are ignored. */
    CHECK(kc_on_beat(&kc, t0 + MS(10), 4, tether_beat_pack(9u, 50u, 0, 0), &res) == 0u);
    CHECK(kc.beats_ignored == 1u);
    CHECK(kc_on_disconnect(&kc, t0 + MS(20), 4, &res) == 0u);
    CHECK(kc.deaths == 0u && kc.state == KC_GRACE);

    /* Kicks continue through t0 + grace_ns inclusive (t0 + 1000 ms). */
    CHECK(kc_on_tick(&kc, t0 + MS(50), &res) == KC_ACT_KICK);
    CHECK(kc_on_tick(&kc, t0 + MS(500), &res) == KC_ACT_KICK);
    CHECK(kc_on_tick(&kc, t0 + MS(1000), &res) == KC_ACT_KICK);
    CHECK(kc.state == KC_GRACE && kc.kicks == 4u);

    /* 1 ns after grace_ns: STOPPED, KICKS_WITHHELD tier 3, reason "grace_expired", no KICK. */
    act = kc_on_tick(&kc, t0 + MS(1000) + 1ull, &res);
    CHECK(act == KC_ACT_EVENT);
    CHECK((act & KC_ACT_KICK) == 0u);
    CHECK(res.event_name != NULL && strcmp(res.event_name, "KICKS_WITHHELD") == 0);
    CHECK(res.event_tier == 3);
    CHECK(res.reason != NULL && strcmp(res.reason, "grace_expired") == 0);
    CHECK(kc.state == KC_STOPPED && kc.kicks == 4u);

    /* Terminal: never kicks or leaves STOPPED even if a new controller sends healthy beats. */
    act = kc_on_hello(&kc, t0 + MS(1100), 301, 5, &res);
    CHECK((act & (KC_ACT_KICK | KC_ACT_ARM | KC_ACT_CLEAR_FLAG)) == 0u);
    CHECK(kc.state == KC_STOPPED);

    for (uint64_t dt = 1110u; dt <= 1500u; dt += 20u) {
        act = kc_on_beat(&kc, t0 + MS(dt), 5, tether_beat_pack((uint32_t)dt, 50u, 0, 0), &res);
        CHECK((act & (KC_ACT_KICK | KC_ACT_ARM | KC_ACT_CLEAR_FLAG)) == 0u);
        act = kc_on_tick(&kc, t0 + MS(dt + 5u), &res);
        CHECK(act == 0u);
        CHECK(kc.state == KC_STOPPED);
    }
    CHECK(kc.kicks == 4u);
}

static void test_hang_recovery_and_hold_streak(void)
{
    puts("hang_recovery_and_hold_streak");
    struct kc_state kc;
    struct kc_result res;
    init_default(&kc);
    kc.params.grace_ns = MS(1000); /* this test pins a 1000 ms grace; the default is 286 ms (THRESH-02a) */
    arm_controller(&kc, MS(1000), 400, 6);

    /* Trigger HANG at t0 = 2000 ms. */
    uint64_t t0 = MS(2000);
    uint32_t act = kc_on_tick(&kc, t0, &res);
    CHECK((act & (KC_ACT_SET_FLAG | KC_ACT_KILL | KC_ACT_KICK | KC_ACT_EVENT)) ==
          (KC_ACT_SET_FLAG | KC_ACT_KILL | KC_ACT_KICK | KC_ACT_EVENT));
    CHECK(kc.state == KC_GRACE);

    /* New controller registers at t0 + 50 ms reusing the SAME scoid=6 (new pid=401). */
    act = kc_on_hello(&kc, t0 + MS(50), 401, 6, &res);
    CHECK(act == KC_ACT_EVENT);
    CHECK(res.event_name != NULL && strcmp(res.event_name, "CTL_REGISTERED") == 0);
    CHECK(res.ctl_pid == 401 && res.ctl_scoid == 6);

    /* Beat from wrong scoid ignored. */
    CHECK(kc_on_beat(&kc, t0 + MS(55), 99, tether_beat_pack(1u, 100u, 0, 0), &res) == 0u);
    CHECK(kc.beats_ignored == 1u);

    /* Healthy beat at t0 + 60 ms starts the 100 ms healthy hold. */
    CHECK(kc_on_beat(&kc, t0 + MS(60), 6, tether_beat_pack(1u, 100u, 0, 0), &res) == 0u);

    /* 1 ns before hold completes (t0 + 160 ms - 1 ns): still GRACE, KICK only. */
    act = kc_on_tick(&kc, t0 + MS(160) - 1ull, &res);
    CHECK(act == KC_ACT_KICK);
    CHECK(kc.state == KC_GRACE);

    /* Unhealthy beat (budget_blown=1) restarts the healthy streak! */
    CHECK(kc_on_beat(&kc, t0 + MS(160), 6, tether_beat_pack(2u, 700u, 0, 1), &res) == 0u);
    act = kc_on_tick(&kc, t0 + MS(170), &res);
    CHECK(act == KC_ACT_KICK);
    CHECK(kc.state == KC_GRACE);

    /* New healthy streak begins at t0 + 200 ms; data_stale=1 beat at t0 + 250 ms keeps it alive. */
    CHECK(kc_on_beat(&kc, t0 + MS(200), 6, tether_beat_pack(3u, 120u, 0, 0), &res) == 0u);
    CHECK(kc_on_beat(&kc, t0 + MS(250), 6, tether_beat_pack(4u, 110u, 1, 0), &res) == 0u);

    /* Still 1 ns short of new 100 ms hold. */
    act = kc_on_tick(&kc, t0 + MS(300) - 1ull, &res);
    CHECK(act == KC_ACT_KICK);
    CHECK(kc.state == KC_GRACE);

    /* Exactly 100 ms into new healthy streak (t0 + 300 ms): RECOVERED! */
    act = kc_on_tick(&kc, t0 + MS(300), &res);
    CHECK(act == (KC_ACT_CLEAR_FLAG | KC_ACT_KICK | KC_ACT_EVENT));
    CHECK(res.event_name != NULL && strcmp(res.event_name, "RECOVERED") == 0);
    CHECK(res.event_tier == 2);
    CHECK(res.recovery_ms == 300u);
    CHECK(res.ctl_pid == 401);
    CHECK(kc.state == KC_HEALTHY);
    CHECK(kc.recoveries_ok == 1u);

    /* Subsequent tick continues kicking in HEALTHY. */
    CHECK(kc_on_beat(&kc, t0 + MS(320), 6, tether_beat_pack(5u, 100u, 0, 0), &res) == 0u);
    CHECK(kc_on_tick(&kc, t0 + MS(350), &res) == KC_ACT_KICK);
}

static void test_grace_new_ctl_disconnect_and_stale_beat(void)
{
    puts("grace_new_ctl_disconnect_and_stale_beat");
    struct kc_state kc;
    struct kc_result res;
    struct kc_params p;
    kc_default_params(&p);
    p.healthy_hold_ns = MS(400);
    p.beat_timeout_ns = MS(300);
    p.grace_ns = MS(1000);
    CHECK(kc_init(&kc, &p) == 0);
    arm_controller(&kc, MS(1000), 500, 1);

    /* Trigger HANG at t0 = 1500 ms. */
    uint64_t t0 = MS(1500);
    CHECK((kc_on_tick(&kc, t0, &res) & KC_ACT_KILL) != 0u);
    CHECK(kc.state == KC_GRACE);

    /* New controller registers at t0 + 50 ms, sends ONE healthy beat, then stops beating. */
    CHECK(kc_on_hello(&kc, t0 + MS(50), 501, 2, &res) == KC_ACT_EVENT);
    CHECK(kc_on_beat(&kc, t0 + MS(60), 2, tether_beat_pack(1u, 100u, 0, 0), &res) == 0u);

    /* At t0 + 460 ms: streak is 400 ms >= hold, BUT last beat age is 400 ms > 300 ms -> no recovery! */
    CHECK(kc_on_tick(&kc, t0 + MS(460), &res) == KC_ACT_KICK);
    CHECK(kc.state == KC_GRACE);

    /* New controller disconnects during GRACE: stays in GRACE with same t0 (not reset!). */
    CHECK(kc_on_disconnect(&kc, t0 + MS(500), 2, &res) == 0u);
    CHECK(kc.state == KC_GRACE && kc.deaths == 0u);

    /* Grace still expires at original t0 + 1000 ms + 1 ns! */
    CHECK(kc_on_tick(&kc, t0 + MS(1000), &res) == KC_ACT_KICK);
    uint32_t act = kc_on_tick(&kc, t0 + MS(1000) + 1ull, &res);
    CHECK(act == KC_ACT_EVENT && kc.state == KC_STOPPED);
    CHECK(res.reason != NULL && strcmp(res.reason, "grace_expired") == 0);
}

static void test_overrun_trigger_and_recovery(void)
{
    puts("overrun_trigger_and_recovery");
    struct kc_state kc;
    struct kc_result res;
    init_default(&kc);
    arm_controller(&kc, MS(1000), 600, 10);

    /* A blown beat followed by a fresh healthy beat before the tick stays healthy. */
    CHECK(kc_on_beat(&kc, MS(1020), 10, tether_beat_pack(2u, 750u, 0, 1), &res) == 0u);
    CHECK(kc_on_beat(&kc, MS(1025), 10, tether_beat_pack(3u, 150u, 0, 0), &res) == 0u);
    CHECK(kc_on_tick(&kc, MS(1050), &res) == KC_ACT_KICK);
    CHECK(kc.state == KC_HEALTHY && kc.triggers_overrun == 0u);

    /* Latest beat has budget_blown=1 (cpu_permille=825): next tick triggers OVERRUN. */
    CHECK(kc_on_beat(&kc, MS(1080), 10, tether_beat_pack(4u, 825u, 0, 1), &res) == 0u);
    uint32_t act = kc_on_tick(&kc, MS(1100), &res);
    CHECK(act == (KC_ACT_SET_FLAG | KC_ACT_KILL | KC_ACT_KICK | KC_ACT_EVENT));
    CHECK(res.kill_pid == 600);
    CHECK(res.event_name != NULL && strcmp(res.event_name, "OVERRUN") == 0);
    CHECK(res.event_tier == 2);
    CHECK(res.cpu_permille == 825u);
    CHECK(kc.state == KC_GRACE && kc.triggers_overrun == 1u);

    /* Recover with a new controller pid=601. */
    CHECK(kc_on_hello(&kc, MS(1120), 601, 11, &res) == KC_ACT_EVENT);
    CHECK(kc_on_beat(&kc, MS(1130), 11, tether_beat_pack(1u, 100u, 0, 0), &res) == 0u);
    CHECK(kc_on_beat(&kc, MS(1220), 11, tether_beat_pack(2u, 100u, 0, 0), &res) == 0u);
    act = kc_on_tick(&kc, MS(1230), &res);
    CHECK(act == (KC_ACT_CLEAR_FLAG | KC_ACT_KICK | KC_ACT_EVENT));
    CHECK(res.event_name != NULL && strcmp(res.event_name, "RECOVERED") == 0);
    CHECK(res.event_tier == 2);
    CHECK(res.recovery_ms == 130u);
    CHECK(kc.state == KC_HEALTHY && kc.recoveries_ok == 1u);
}

static void test_death_fast_and_slow_recovery(void)
{
    puts("death_fast_and_slow_recovery");
    struct kc_state kc;
    struct kc_result res;
    init_default(&kc);
    kc.params.grace_ns = MS(1000); /* this test pins a 1000 ms grace; the default is 286 ms (THRESH-02a) */
    arm_controller(&kc, MS(1000), 700, 12);

    /* Disconnect from non-current scoid is ignored. */
    CHECK(kc_on_disconnect(&kc, MS(1050), 99, &res) == 0u);
    CHECK(kc.state == KC_HEALTHY && kc.deaths == 0u);

    /* Case 1: fast recovery (< flag_after_death_ns): flag is never raised and never cleared. */
    uint32_t act = kc_on_disconnect(&kc, MS(2000), 12, &res);
    CHECK(act == KC_ACT_EVENT);
    CHECK((act & (KC_ACT_SET_FLAG | KC_ACT_KILL | KC_ACT_KICK)) == 0u);
    CHECK(res.event_name != NULL && strcmp(res.event_name, "CTL_DIED") == 0);
    CHECK(res.event_tier == 1);
    CHECK(res.ctl_pid == 700 && res.ctl_scoid == 12);
    CHECK(kc.state == KC_GRACE && kc.deaths == 1u && kc.flag_raised == 0);

    CHECK(kc_on_tick(&kc, MS(2050), &res) == KC_ACT_KICK);
    CHECK(kc_on_hello(&kc, MS(2060), 701, 13, &res) == KC_ACT_EVENT);
    CHECK(kc_on_beat(&kc, MS(2070), 13, tether_beat_pack(1u, 90u, 0, 0), &res) == 0u);
    CHECK(kc_on_beat(&kc, MS(2160), 13, tether_beat_pack(2u, 90u, 0, 0), &res) == 0u);

    /* Recovery at t0 + 170 ms (< 300 ms): KICK + RECOVERED(tier 1), NO CLEAR_FLAG! */
    act = kc_on_tick(&kc, MS(2170), &res);
    CHECK(act == (KC_ACT_KICK | KC_ACT_EVENT));
    CHECK((act & KC_ACT_CLEAR_FLAG) == 0u);
    CHECK(res.event_name != NULL && strcmp(res.event_name, "RECOVERED") == 0);
    CHECK(res.event_tier == 1);
    CHECK(res.recovery_ms == 170u);
    CHECK(kc.state == KC_HEALTHY && kc.flag_raised == 0);

    /* Case 2: recovery right ON the flag_after_death_ns boundary (t0 + 300 ms): no flag! */
    act = kc_on_disconnect(&kc, MS(3000), 13, &res);
    CHECK(act == KC_ACT_EVENT && kc.state == KC_GRACE && kc.deaths == 2u);
    CHECK(kc_on_hello(&kc, MS(3190), 702, 14, &res) == KC_ACT_EVENT);
    CHECK(kc_on_beat(&kc, MS(3200), 14, tether_beat_pack(1u, 90u, 0, 0), &res) == 0u);
    CHECK(kc_on_beat(&kc, MS(3290), 14, tether_beat_pack(2u, 90u, 0, 0), &res) == 0u);
    act = kc_on_tick(&kc, MS(3300), &res);
    CHECK(act == (KC_ACT_KICK | KC_ACT_EVENT));
    CHECK((act & (KC_ACT_SET_FLAG | KC_ACT_CLEAR_FLAG)) == 0u);
    CHECK(res.event_name != NULL && strcmp(res.event_name, "RECOVERED") == 0);
    CHECK(res.event_tier == 1 && res.recovery_ms == 300u);
    CHECK(kc.state == KC_HEALTHY);

    /* Case 3: slow recovery (>= flag_after_death_ns): flag raised at 300 ms and cleared on recovery. */
    act = kc_on_disconnect(&kc, MS(4000), 14, &res);
    CHECK(act == KC_ACT_EVENT && kc.state == KC_GRACE && kc.deaths == 3u);

    /* 1 ns before flag_after_death_ns: KICK only, no SET_FLAG. */
    act = kc_on_tick(&kc, MS(4300) - 1ull, &res);
    CHECK(act == KC_ACT_KICK && kc.flag_raised == 0);

    /* At exactly flag_after_death_ns (4300 ms): SET_FLAG + KICK! */
    act = kc_on_tick(&kc, MS(4300), &res);
    CHECK(act == (KC_ACT_SET_FLAG | KC_ACT_KICK));
    CHECK(kc.flag_raised == 1 && kc.state == KC_GRACE);

    /* Next tick does NOT re-issue SET_FLAG. */
    act = kc_on_tick(&kc, MS(4350), &res);
    CHECK(act == KC_ACT_KICK);

    /* New controller recovers at 4520 ms: CLEAR_FLAG + KICK + RECOVERED(tier 1). */
    CHECK(kc_on_hello(&kc, MS(4400), 703, 15, &res) == KC_ACT_EVENT);
    CHECK(kc_on_beat(&kc, MS(4410), 15, tether_beat_pack(1u, 90u, 0, 0), &res) == 0u);
    CHECK(kc_on_beat(&kc, MS(4500), 15, tether_beat_pack(2u, 90u, 0, 0), &res) == 0u);
    act = kc_on_tick(&kc, MS(4520), &res);
    CHECK(act == (KC_ACT_CLEAR_FLAG | KC_ACT_KICK | KC_ACT_EVENT));
    CHECK(res.event_name != NULL && strcmp(res.event_name, "RECOVERED") == 0);
    CHECK(res.event_tier == 1 && res.recovery_ms == 520u);
    CHECK(kc.state == KC_HEALTHY && kc.flag_raised == 0 && kc.recoveries_ok == 3u);
}

static void recover_quickly(struct kc_state *kc, uint64_t t_start, int32_t new_pid,
                            int32_t new_scoid)
{
    struct kc_result res;
    CHECK(kc_on_hello(kc, t_start + MS(10), new_pid, new_scoid, &res) == KC_ACT_EVENT);
    CHECK(kc_on_beat(kc, t_start + MS(20), new_scoid, tether_beat_pack(1u, 80u, 0, 0), &res) == 0u);
    CHECK(kc_on_beat(kc, t_start + MS(110), new_scoid, tether_beat_pack(2u, 80u, 0, 0), &res) == 0u);
    uint32_t act = kc_on_tick(kc, t_start + MS(120), &res);
    CHECK((act & (KC_ACT_KICK | KC_ACT_EVENT)) == (KC_ACT_KICK | KC_ACT_EVENT));
    CHECK(res.event_name != NULL && strcmp(res.event_name, "RECOVERED") == 0);
    CHECK(kc->state == KC_HEALTHY);
}

static void test_recovery_limit(void)
{
    puts("recovery_limit");

    /* Part A: 4th trigger inside 10 s window -> STOPPED (too_many_recoveries), no KICK. */
    {
        struct kc_state kc;
        struct kc_result res;
        init_default(&kc); /* max_recoveries=3, window=10 s */
        arm_controller(&kc, MS(500), 800, 1);

        /* Trigger 1 (HANG) at t = 1 s. */
        uint32_t act = kc_on_tick(&kc, SEC(1), &res);
        CHECK((act & KC_ACT_KICK) != 0u && kc.state == KC_GRACE);
        recover_quickly(&kc, SEC(1), 801, 2);

        /* Trigger 2 (OVERRUN) at t = 3 s. */
        CHECK(kc_on_beat(&kc, SEC(3) - MS(10), 2, tether_beat_pack(5u, 900u, 0, 1), &res) == 0u);
        act = kc_on_tick(&kc, SEC(3), &res);
        CHECK((act & KC_ACT_KICK) != 0u && kc.state == KC_GRACE);
        recover_quickly(&kc, SEC(3), 802, 3);

        /* Trigger 3 (DEATH) at t = 5 s. */
        act = kc_on_disconnect(&kc, SEC(5), 3, &res);
        CHECK(act == KC_ACT_EVENT && kc.state == KC_GRACE);
        recover_quickly(&kc, SEC(5), 803, 4);

        /* Trigger 4 (HANG) at t = 11 s (age of trigger 1 is exactly 10 s -> still in window!). */
        act = kc_on_tick(&kc, SEC(11), &res);
        CHECK(act == (KC_ACT_SET_FLAG | KC_ACT_KILL | KC_ACT_EVENT));
        CHECK((act & KC_ACT_KICK) == 0u);
        CHECK(res.kill_pid == 803);
        CHECK(res.event_name != NULL && strcmp(res.event_name, "KICKS_WITHHELD") == 0);
        CHECK(res.event_tier == 3);
        CHECK(res.reason != NULL && strcmp(res.reason, "too_many_recoveries") == 0);
        CHECK(res.recoveries_in_window == 4u);
        CHECK(kc.state == KC_STOPPED);
    }

    /* Part B: 4th trigger as DEATH inside 10 s window -> STOPPED (too_many_recoveries). */
    {
        struct kc_state kc;
        struct kc_result res;
        init_default(&kc);
        arm_controller(&kc, MS(500), 810, 1);

        CHECK(kc_on_disconnect(&kc, SEC(1), 1, &res) == KC_ACT_EVENT);
        recover_quickly(&kc, SEC(1), 811, 2);
        CHECK(kc_on_disconnect(&kc, SEC(2), 2, &res) == KC_ACT_EVENT);
        recover_quickly(&kc, SEC(2), 812, 3);
        CHECK(kc_on_disconnect(&kc, SEC(3), 3, &res) == KC_ACT_EVENT);
        recover_quickly(&kc, SEC(3), 813, 4);

        uint32_t act = kc_on_disconnect(&kc, SEC(4), 4, &res);
        CHECK((act & KC_ACT_EVENT) != 0u);
        CHECK((act & KC_ACT_SET_FLAG) != 0u);
        CHECK((act & KC_ACT_KICK) == 0u);
        CHECK(res.event_name != NULL && strcmp(res.event_name, "KICKS_WITHHELD") == 0);
        CHECK(res.event_tier == 3);
        CHECK(res.reason != NULL && strcmp(res.reason, "too_many_recoveries") == 0);
        CHECK(kc.state == KC_STOPPED);
        CHECK(kc_on_tick(&kc, SEC(4) + MS(50), &res) == 0u);
    }

    /* Part C: triggers spread over more than 10 s do NOT count together. */
    {
        struct kc_state kc;
        struct kc_result res;
        init_default(&kc);
        arm_controller(&kc, MS(500), 820, 1);

        /* Trigger 1 at t = 1 s. */
        CHECK((kc_on_tick(&kc, SEC(1), &res) & KC_ACT_KICK) != 0u);
        recover_quickly(&kc, SEC(1), 821, 2);

        /* Trigger 2 at t = 4 s. */
        CHECK(kc_on_disconnect(&kc, SEC(4), 2, &res) == KC_ACT_EVENT);
        recover_quickly(&kc, SEC(4), 822, 3);

        /* Trigger 3 at t = 7 s. */
        CHECK(kc_on_disconnect(&kc, SEC(7), 3, &res) == KC_ACT_EVENT);
        recover_quickly(&kc, SEC(7), 823, 4);

        /* Trigger 4 at t = 11 s + 1 ns: Trigger 1 is 10 s + 1 ns old -> aged out (3 <= 3)! */
        uint32_t act = kc_on_disconnect(&kc, SEC(11) + 1ull, 4, &res);
        CHECK(act == KC_ACT_EVENT);
        CHECK(res.event_name != NULL && strcmp(res.event_name, "CTL_DIED") == 0);
        CHECK(kc.state == KC_GRACE);
        CHECK(kc_on_tick(&kc, SEC(11) + MS(50), &res) == KC_ACT_KICK);
        recover_quickly(&kc, SEC(11) + MS(50), 824, 5);
        CHECK(kc.state == KC_HEALTHY && kc.recoveries_ok == 4u);
    }
}

static void test_backwards_time(void)
{
    puts("backwards_time");
    struct kc_state kc;
    struct kc_result res;
    init_default(&kc);
    arm_controller(&kc, MS(5000), 900, 1); /* last_beat_ns = 5002 ms */

    /* Tick earlier than last_beat_ns: treated as 0 elapsed, stays HEALTHY and kicks. */
    uint32_t act = kc_on_tick(&kc, MS(4000), &res);
    CHECK(act == KC_ACT_KICK && kc.state == KC_HEALTHY && kc.triggers_hang == 0u);

    /* Disconnect at t0 = 6000 ms, then tick at now = 5000 ms (< t0): no flag, no expiry, kicks. */
    CHECK(kc_on_disconnect(&kc, MS(6000), 1, &res) == KC_ACT_EVENT);
    CHECK(kc.state == KC_GRACE);
    act = kc_on_tick(&kc, MS(5000), &res);
    CHECK(act == KC_ACT_KICK && kc.state == KC_GRACE && kc.flag_raised == 0);

    /* New controller starts healthy streak at 6100 ms; tick at 6050 ms (< healthy_since_ns) does not recover. */
    CHECK(kc_on_hello(&kc, MS(6080), 901, 2, &res) == KC_ACT_EVENT);
    CHECK(kc_on_beat(&kc, MS(6100), 2, tether_beat_pack(1u, 50u, 0, 0), &res) == 0u);
    act = kc_on_tick(&kc, MS(6050), &res);
    CHECK(act == KC_ACT_KICK && kc.state == KC_GRACE);
}

static void test_event_formatting(void)
{
    puts("event_formatting");
    char buf[512];

    /* Valid event without extras, tier null. */
    int n = kc_fmt_event(buf, sizeof buf, 123456789ull, "KICKER_START", -1, NULL);
    CHECK(n > 0);
    CHECK(strcmp(buf,
                 "{\"t_mono_ns\":123456789,\"src\":\"kicker\",\"event\":\"KICKER_START\","
                 "\"fault_id\":null,\"tier\":null}") == 0);

    /* Valid event with extras and integer tier. */
    n = kc_fmt_event(buf, sizeof buf, 999ull, "HANG", 2, "\"pid\":42,\"beat_age_ms\":310");
    CHECK(n > 0);
    CHECK(strcmp(buf,
                 "{\"t_mono_ns\":999,\"src\":\"kicker\",\"event\":\"HANG\","
                 "\"fault_id\":null,\"tier\":2,\"pid\":42,\"beat_age_ms\":310}") == 0);

    /* Reject invalid inputs. */
    CHECK(kc_fmt_event(NULL, sizeof buf, 1ull, "A", -1, NULL) == -1);
    CHECK(kc_fmt_event(buf, 0u, 1ull, "A", -1, NULL) == -1);
    CHECK(kc_fmt_event(buf, sizeof buf, 1ull, NULL, -1, NULL) == -1);
    CHECK(kc_fmt_event(buf, sizeof buf, 1ull, "", -1, NULL) == -1);
    CHECK(kc_fmt_event(buf, sizeof buf, 1ull, "BAD\"EV", -1, NULL) == -1);
    CHECK(kc_fmt_event(buf, sizeof buf, 1ull, "BAD\nEV", -1, NULL) == -1);
    CHECK(kc_fmt_event(buf, sizeof buf, 1ull, "OK", -1, "\"a\":1\n") == -1);
    CHECK(kc_fmt_event(buf, 16u, 1ull, "OK", -1, NULL) == -1);

    /* Result extra formatting for key events. */
    struct kc_result r;
    memset(&r, 0, sizeof r);
    char ex[128];
    r.event_name = "KICKS_WITHHELD";
    r.reason = "too_many_recoveries";
    r.trigger = KC_REASON_HANG;
    r.recoveries_in_window = 4u;
    CHECK(kc_fmt_result_extra(&r, ex, sizeof ex) > 0);
    CHECK(strcmp(ex, "\"reason\":\"too_many_recoveries\",\"trigger\":\"hang\",\"recoveries\":4") == 0);

    memset(&r, 0, sizeof r);
    r.event_name = "RECOVERED";
    r.ctl_pid = 77;
    r.trigger = KC_REASON_DEATH;
    r.recovery_ms = 145u;
    CHECK(kc_fmt_result_extra(&r, ex, sizeof ex) > 0);
    CHECK(strcmp(ex, "\"pid\":77,\"trigger\":\"death\",\"recovery_ms\":145") == 0);
}

int main(void)
{
    test_hello_abi();
    test_init_and_params();
    test_wait_ctl_and_arm();
    test_healthy_kicks_and_hang_boundary();
    test_hang_grace_expiry_and_stopped_terminal();
    test_hang_recovery_and_hold_streak();
    test_grace_new_ctl_disconnect_and_stale_beat();
    test_overrun_trigger_and_recovery();
    test_death_fast_and_slow_recovery();
    test_recovery_limit();
    test_backwards_time();
    test_event_formatting();

    if (failures == 0) {
        printf("%d checks passed\n", checks);
    } else {
        printf("%d checks, %d failures\n", checks, failures);
    }
    return failures == 0 ? 0 : 1;
}
