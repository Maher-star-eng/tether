/*
 * Host unit tests for flightctl_core.c, tether_health.h, and tether_fault.h.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Build and run: make -C apps/flightctl/test check
 */
#include <errno.h>
#include <math.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "flightctl_core.h"
#include "hover_ctl.h"
#include "tether_bridge.h"
#include "tether_devctl.h"
#include "tether_fault.h"
#include "tether_health.h"

static int failures;
static int checks;

#define CHECK(cond) do { \
    checks++; \
    if (!(cond)) { failures++; printf("  FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); } \
} while (0)

#define MS(x) ((uint64_t)(x) * 1000000ull)
#define US(x) ((uint64_t)(x) * 1000ull)

static struct tether_state make_valid_state(void)
{
    struct tether_state s;
    memset(&s, 0, sizeof s);
    s.sim_time_ns = MS(100);
    s.pos[0] = 0.25f;
    s.pos[1] = -0.50f;
    s.pos[2] = 1.25f;
    s.vel[0] = 0.125f;
    s.vel[1] = -0.25f;
    s.vel[2] = 0.5f;
    s.quat[0] = 1.0f;
    s.quat[1] = 0.0f;
    s.quat[2] = 0.0f;
    s.quat[3] = 0.0f;
    s.omega[0] = 0.05f;
    s.omega[1] = -0.10f;
    s.omega[2] = 0.15f;
    return s;
}

static void make_seu_fixture(struct fc_seu_block *b, struct hover_params *gp,
                             struct hover_ref *gr)
{
    struct hover_params p;
    memset(&p, 0, sizeof p);
    hover_default_params(&p,
                         FC_PLANT_MASS, FC_PLANT_JXX, FC_PLANT_JYY, FC_PLANT_JZZ,
                         FC_PLANT_ARM, FC_PLANT_K_YAW, FC_PLANT_F_MAX);

    memset(b, 0, sizeof *b);
    CHECK(hover_init(&b->ctl, &p) == 0);
    b->ref.pos[0] = 0.0;
    b->ref.pos[1] = 0.0;
    b->ref.pos[2] = 1.0;
    b->ref.yaw = 0.0;

    *gp = b->ctl.p;
    *gr = b->ref;
}

static void test_state_from_tether(void)
{
    puts("state_from_tether");
    struct tether_state in = make_valid_state();
    struct hover_state out;
    memset(&out, 0, sizeof out);

    CHECK(fc_state_from_tether(NULL, &out) == -EINVAL);
    CHECK(fc_state_from_tether(&in, NULL) == -EINVAL);
    CHECK(fc_state_from_tether(&in, &out) == 0);

    CHECK(out.pos[0] == (double)in.pos[0]);
    CHECK(out.pos[1] == (double)in.pos[1]);
    CHECK(out.pos[2] == (double)in.pos[2]);
    CHECK(out.vel[0] == (double)in.vel[0]);
    CHECK(out.vel[1] == (double)in.vel[1]);
    CHECK(out.vel[2] == (double)in.vel[2]);
    CHECK(out.quat[0] == (double)in.quat[0]);
    CHECK(out.quat[1] == (double)in.quat[1]);
    CHECK(out.quat[2] == (double)in.quat[2]);
    CHECK(out.quat[3] == (double)in.quat[3]);
    CHECK(out.omega[0] == (double)in.omega[0]);
    CHECK(out.omega[1] == (double)in.omega[1]);
    CHECK(out.omega[2] == (double)in.omega[2]);

    /* NaN and +/-Inf rejected in every field. */
    for (int i = 0; i < 3; i++) {
        struct tether_state bad = in;
        bad.pos[i] = NAN;
        CHECK(fc_state_from_tether(&bad, &out) == -EINVAL);

        bad = in;
        bad.vel[i] = INFINITY;
        CHECK(fc_state_from_tether(&bad, &out) == -EINVAL);

        bad = in;
        bad.omega[i] = -INFINITY;
        CHECK(fc_state_from_tether(&bad, &out) == -EINVAL);
    }
    for (int i = 0; i < 4; i++) {
        struct tether_state bad = in;
        bad.quat[i] = NAN;
        CHECK(fc_state_from_tether(&bad, &out) == -EINVAL);

        bad = in;
        bad.quat[i] = INFINITY;
        CHECK(fc_state_from_tether(&bad, &out) == -EINVAL);
    }
}

static void test_dt(void)
{
    puts("dt");
    int reset = -1;

    /* No previous timestamp: default dt, no reset. */
    double dt = fc_dt(MS(100), MS(102), 0, &reset);
    CHECK(dt == FC_DT_DEFAULT_S);
    CHECK(reset == 0);

    /* Normal 2 ms step. */
    dt = fc_dt(MS(100), MS(102), 1, &reset);
    CHECK(fabs(dt - 0.002) < 1e-12);
    CHECK(reset == 0);

    /* Small positive delta (1 ns). */
    dt = fc_dt(MS(100), MS(100) + 1ull, 1, &reset);
    CHECK(fabs(dt - 1e-9) < 1e-18);
    CHECK(reset == 0);

    /* Exactly 50 ms: accepted. */
    dt = fc_dt(MS(100), MS(100) + FC_DT_MAX_NS, 1, &reset);
    CHECK(fabs(dt - 0.05) < 1e-12);
    CHECK(reset == 0);

    /* 50 ms + 1 ns: rejected, reset needed. */
    dt = fc_dt(MS(100), MS(100) + FC_DT_MAX_NS + 1ull, 1, &reset);
    CHECK(dt == FC_DT_DEFAULT_S);
    CHECK(reset == 1);

    /* Zero delta (time did not move): reset needed. */
    dt = fc_dt(MS(100), MS(100), 1, &reset);
    CHECK(dt == FC_DT_DEFAULT_S);
    CHECK(reset == 1);

    /* Backwards timestamp: reset needed. */
    dt = fc_dt(MS(100), MS(99), 1, &reset);
    CHECK(dt == FC_DT_DEFAULT_S);
    CHECK(reset == 1);

    /* NULL reset_needed pointer is safe. */
    dt = fc_dt(MS(100), MS(105), 1, NULL);
    CHECK(fabs(dt - 0.005) < 1e-12);
}

static void test_cpu_window(void)
{
    puts("cpu_window");
    struct fc_cpu_window w;

    /* Init validation. */
    CHECK(fc_cpu_init(NULL, MS(100), 500u) == -EINVAL);
    CHECK(fc_cpu_init(&w, 0u, 500u) == -EINVAL);
    CHECK(fc_cpu_init(&w, MS(1) - 1ull, 500u) == -EINVAL);
    CHECK(fc_cpu_init(&w, MS(100), 0u) == -EINVAL);
    CHECK(fc_cpu_init(&w, MS(100), 1001u) == -EINVAL);

    /* Boundary valid inits. */
    CHECK(fc_cpu_init(&w, MS(1), 1u) == 0);
    CHECK(fc_cpu_init(&w, MS(1), 1000u) == 0);

    /* 100 ms window, threshold 500 permille. */
    CHECK(fc_cpu_init(&w, MS(100), 500u) == 0);
    CHECK(w.started == 0 && w.windows == 0u && w.blown_windows == 0u);

    /* First call only records t0/cpu0. */
    CHECK(fc_cpu_update(&w, MS(1000), MS(10)) == 0);
    CHECK(w.started == 1 && w.t0_ns == MS(1000) && w.cpu0_ns == MS(10));
    CHECK(w.windows == 0u && w.last_permille == 0u && w.blown == 0);

    /* One ns short of closing does not close. */
    CHECK(fc_cpu_update(&w, MS(1100) - 1ull, MS(60)) == 0);
    CHECK(w.windows == 0u);

    /* Exact window length with permille == threshold (500): NOT blown. */
    CHECK(fc_cpu_update(&w, MS(1100), MS(60)) == 1);
    CHECK(w.windows == 1u);
    CHECK(w.last_permille == 500u);
    CHECK(w.blown == 0);
    CHECK(w.blown_windows == 0u);

    /* Next window: permille == threshold + 1 (501): BLOWN. */
    CHECK(fc_cpu_update(&w, MS(1200), MS(60) + US(50100)) == 1);
    CHECK(w.windows == 2u);
    CHECK(w.last_permille == 501u);
    CHECK(w.blown == 1);
    CHECK(w.blown_windows == 1u);

    /* Between closes, last_permille and blown keep the previous closed window's values. */
    CHECK(fc_cpu_update(&w, MS(1250), MS(60) + US(50100)) == 0);
    CHECK(w.last_permille == 501u && w.blown == 1 && w.windows == 2u);

    /* CPU > wall time (VM pause billed as CPU): clamped to 1000 permille. */
    CHECK(fc_cpu_update(&w, MS(1300), MS(60) + US(50100) + MS(250)) == 1);
    CHECK(w.windows == 3u);
    CHECK(w.last_permille == 1000u);
    CHECK(w.blown == 1);
    CHECK(w.blown_windows == 2u);

    /* Quiet window clears blown. */
    uint64_t cpu_now = MS(60) + US(50100) + MS(250);
    CHECK(fc_cpu_update(&w, MS(1400), cpu_now + MS(5)) == 1);
    CHECK(w.windows == 4u);
    CHECK(w.last_permille == 50u);
    CHECK(w.blown == 0);
    CHECK(w.blown_windows == 2u);

    /* Wall clock going backwards restarts without closing. */
    cpu_now += MS(5);
    CHECK(fc_cpu_update(&w, MS(1350), cpu_now + MS(10)) == 0);
    CHECK(w.windows == 4u && w.t0_ns == MS(1350) && w.cpu0_ns == cpu_now + MS(10));

    /* CPU clock going backwards restarts without closing. */
    CHECK(fc_cpu_update(&w, MS(1500), cpu_now) == 0);
    CHECK(w.windows == 4u && w.t0_ns == MS(1500) && w.cpu0_ns == cpu_now);

    /* Full window after restart closes cleanly. */
    CHECK(fc_cpu_update(&w, MS(1600), cpu_now + MS(25)) == 1);
    CHECK(w.windows == 5u && w.last_permille == 250u && w.blown == 0);
}

static void test_stale(void)
{
    puts("stale");
    struct fc_stale s;
    memset(&s, 0, sizeof s);
    uint64_t dur = 999u;

    /* Normal frame when not stale -> NONE. */
    CHECK(fc_stale_update(&s, 1, MS(10), &dur) == FC_STALE_NONE);
    CHECK(s.stale == 0 && s.episodes == 0u && s.max_ns == 0u);

    /* Timeout begins episode 1. */
    CHECK(fc_stale_update(&s, 0, MS(20), &dur) == FC_STALE_BEGIN);
    CHECK(s.stale == 1 && s.episodes == 1u && s.since_ns == MS(20));

    /* Repeated timeouts while stale -> NONE, since_ns preserved. */
    CHECK(fc_stale_update(&s, 0, MS(40), &dur) == FC_STALE_NONE);
    CHECK(s.stale == 1 && s.episodes == 1u && s.since_ns == MS(20));

    /* Frame ends episode 1 (duration 50 ms). */
    CHECK(fc_stale_update(&s, 1, MS(70), &dur) == FC_STALE_END);
    CHECK(dur == MS(50));
    CHECK(s.stale == 0 && s.episodes == 1u && s.max_ns == MS(50));

    /* Second frame while not stale -> NONE. */
    CHECK(fc_stale_update(&s, 1, MS(72), &dur) == FC_STALE_NONE);

    /* Shorter episode 2 (20 ms): max_ns stays 50 ms. */
    CHECK(fc_stale_update(&s, 0, MS(100), NULL) == FC_STALE_BEGIN);
    CHECK(fc_stale_update(&s, 1, MS(120), &dur) == FC_STALE_END);
    CHECK(dur == MS(20));
    CHECK(s.episodes == 2u && s.max_ns == MS(50));

    /* Longer episode 3 (120 ms): max_ns updates to 120 ms; NULL dur_ns safe. */
    CHECK(fc_stale_update(&s, 0, MS(200), NULL) == FC_STALE_BEGIN);
    CHECK(fc_stale_update(&s, 1, MS(320), NULL) == FC_STALE_END);
    CHECK(s.episodes == 3u && s.max_ns == MS(120));
}

static void test_fmt_event(void)
{
    puts("fmt_event");
    char buf[TETHER_EVENT_MAX_BYTES + 16u];

    /* fault_id 0 -> null, tier -1 -> null, no extra. */
    int n = fc_fmt_event(buf, sizeof buf, 42000ull, "START", 0u, -1, NULL);
    const char *exp1 =
        "{\"t_mono_ns\":42000,\"src\":\"flightctl\",\"event\":\"START\","
        "\"fault_id\":null,\"tier\":null}";
    CHECK(n == (int)strlen(exp1));
    CHECK(strcmp(buf, exp1) == 0);

    /* Non-zero fault_id, non-negative tier, and extra fields. */
    n = fc_fmt_event(buf, sizeof buf, 99ull, "SEU_DETECTED", 777ull, 1, "\"check\":2");
    const char *exp2 =
        "{\"t_mono_ns\":99,\"src\":\"flightctl\",\"event\":\"SEU_DETECTED\","
        "\"fault_id\":777,\"tier\":1,\"check\":2}";
    CHECK(n == (int)strlen(exp2));
    CHECK(strcmp(buf, exp2) == 0);

    /* Tier 0 is written as 0, not null. */
    n = fc_fmt_event(buf, sizeof buf, 1ull, "TEST", 1ull, 0, NULL);
    CHECK(n > 0);
    CHECK(strstr(buf, "\"tier\":0") != NULL);

    /* Exact 511-byte event accepted; 512-byte event refused. */
    int base_len = fc_fmt_event(buf, sizeof buf, 12345ull, "EV", 0u, -1, NULL);
    CHECK(base_len > 0);
    /* Adding ,"k":"<pad>" adds 7 + pad_len bytes. */
    size_t pad_511 = FC_EVENT_MAX_LEN - (size_t)base_len - 7u;
    char extra[520];
    extra[0] = '"';
    extra[1] = 'k';
    extra[2] = '"';
    extra[3] = ':';
    extra[4] = '"';
    memset(extra + 5, 'a', pad_511);
    extra[5 + pad_511] = '"';
    extra[6 + pad_511] = '\0';

    n = fc_fmt_event(buf, TETHER_EVENT_MAX_BYTES, 12345ull, "EV", 0u, -1, extra);
    CHECK(n == 511);
    CHECK(strlen(buf) == 511u);
    CHECK(buf[510] == '}');

    /* Exact buffer size too small by 1 (511 bytes cannot fit 511 chars + NUL). */
    n = fc_fmt_event(buf, 511u, 12345ull, "EV", 0u, -1, extra);
    CHECK(n == -1);
    CHECK(buf[0] == '\0');

    /* 512-byte formatted output refused even with a larger caller buffer. */
    extra[5 + pad_511] = 'a';
    extra[6 + pad_511] = '"';
    extra[7 + pad_511] = '\0';
    n = fc_fmt_event(buf, sizeof buf, 12345ull, "EV", 0u, -1, extra);
    CHECK(n == -1);
    CHECK(buf[0] == '\0');

    /* Quote or newline in event name, or newline in extra -> refused. */
    CHECK(fc_fmt_event(buf, sizeof buf, 1ull, "BAD\"EV", 0u, -1, NULL) == -1);
    CHECK(fc_fmt_event(buf, sizeof buf, 1ull, "BAD\nEV", 0u, -1, NULL) == -1);
    CHECK(fc_fmt_event(buf, sizeof buf, 1ull, "OK", 0u, -1, "\"a\":1\n") == -1);
    CHECK(fc_fmt_event(buf, sizeof buf, 1ull, "", 0u, -1, NULL) == -1);
    CHECK(fc_fmt_event(buf, sizeof buf, 1ull, NULL, 0u, -1, NULL) == -1);
    CHECK(fc_fmt_event(NULL, sizeof buf, 1ull, "OK", 0u, -1, NULL) == -1);
    CHECK(fc_fmt_event(buf, 0u, 1ull, "OK", 0u, -1, NULL) == -1);
}

static void test_seu(void)
{
    puts("seu");
    struct fc_seu_block b;
    struct hover_params gp;
    struct hover_ref gr;
    make_seu_fixture(&b, &gp, &gr);

    const uint32_t total_bits = (uint32_t)(8u * sizeof(b));
    CHECK(fc_seu_check(&b, &gp, &gr) == FC_SEU_OK);

    /* Flip first bit (bit 0) and restore. */
    uint8_t orig_first = ((const uint8_t *)&b)[0];
    CHECK(fc_seu_flip(&b, 0u) == 0);
    CHECK(((const uint8_t *)&b)[0] == (uint8_t)(orig_first ^ 1u));
    CHECK(fc_seu_check(&b, &gp, &gr) == FC_SEU_PARAMS);
    CHECK(fc_seu_flip(&b, 0u) == 0);
    CHECK(((const uint8_t *)&b)[0] == orig_first);
    CHECK(fc_seu_check(&b, &gp, &gr) == FC_SEU_OK);

    /* Flip last bit (total_bits - 1) and restore. */
    uint8_t orig_last = ((const uint8_t *)&b)[sizeof(b) - 1u];
    CHECK(fc_seu_flip(&b, total_bits - 1u) == 0);
    CHECK(((const uint8_t *)&b)[sizeof(b) - 1u] == (uint8_t)(orig_last ^ 0x80u));
    CHECK(fc_seu_check(&b, &gp, &gr) == FC_SEU_REF);
    CHECK(fc_seu_flip(&b, total_bits - 1u) == 0);
    CHECK(((const uint8_t *)&b)[sizeof(b) - 1u] == orig_last);
    CHECK(fc_seu_check(&b, &gp, &gr) == FC_SEU_OK);

    /* Every single bit of ctl.p is reported as FC_SEU_PARAMS and every bit of ref as FC_SEU_REF
       (not just the first and last bit), and each flip restores cleanly. */
    {
        const uint32_t p_first = (uint32_t)(8u * offsetof(struct fc_seu_block, ctl.p));
        const uint32_t p_end = p_first + (uint32_t)(8u * sizeof(b.ctl.p));
        const uint32_t r_first = (uint32_t)(8u * offsetof(struct fc_seu_block, ref));
        const uint32_t r_end = r_first + (uint32_t)(8u * sizeof(b.ref));
        int params_all = 1;
        int ref_all = 1;
        for (uint32_t bit = p_first; bit < p_end; bit++) {
            (void)fc_seu_flip(&b, bit);
            if (fc_seu_check(&b, &gp, &gr) != FC_SEU_PARAMS) {
                params_all = 0;
            }
            (void)fc_seu_flip(&b, bit);
        }
        for (uint32_t bit = r_first; bit < r_end; bit++) {
            (void)fc_seu_flip(&b, bit);
            if (fc_seu_check(&b, &gp, &gr) != FC_SEU_REF) {
                ref_all = 0;
            }
            (void)fc_seu_flip(&b, bit);
        }
        CHECK(params_all);
        CHECK(ref_all);
        CHECK(fc_seu_check(&b, &gp, &gr) == FC_SEU_OK);
    }

    /* Out-of-range bit refused, block unchanged. */
    struct fc_seu_block copy = b;
    CHECK(fc_seu_flip(&b, total_bits) == -EINVAL);
    CHECK(fc_seu_flip(&b, total_bits + 100u) == -EINVAL);
    CHECK(fc_seu_flip(NULL, 0u) == -EINVAL);
    CHECK(memcmp(&b, &copy, sizeof b) == 0);

    /* Check order: PARAMS before REF before INTEG. */
    b.ctl.integ[0] = (double)NAN;
    CHECK(fc_seu_check(&b, &gp, &gr) == FC_SEU_INTEG);
    b.ref.yaw = 0.5;
    CHECK(fc_seu_check(&b, &gp, &gr) == FC_SEU_REF);
    b.ctl.p.mass = 2.0;
    CHECK(fc_seu_check(&b, &gp, &gr) == FC_SEU_PARAMS);

    /* Integrator exact bound passes; next double above/below fails. */
    make_seu_fixture(&b, &gp, &gr);
    for (int i = 0; i < 3; i++) {
        double lim = gp.i_limit / gp.ki_pos[i];
        b.ctl.integ[i] = lim;
        CHECK(fc_seu_check(&b, &gp, &gr) == FC_SEU_OK);
        b.ctl.integ[i] = -lim;
        CHECK(fc_seu_check(&b, &gp, &gr) == FC_SEU_OK);

        b.ctl.integ[i] = nextafter(lim, (double)INFINITY);
        CHECK(fc_seu_check(&b, &gp, &gr) == FC_SEU_INTEG);
        b.ctl.integ[i] = nextafter(-lim, -(double)INFINITY);
        CHECK(fc_seu_check(&b, &gp, &gr) == FC_SEU_INTEG);

        b.ctl.integ[i] = (double)NAN;
        CHECK(fc_seu_check(&b, &gp, &gr) == FC_SEU_INTEG);
        b.ctl.integ[i] = (double)INFINITY;
        CHECK(fc_seu_check(&b, &gp, &gr) == FC_SEU_INTEG);
        b.ctl.integ[i] = -(double)INFINITY;
        CHECK(fc_seu_check(&b, &gp, &gr) == FC_SEU_INTEG);

        b.ctl.integ[i] = 0.0;
    }

    /* Saturated integrator produced by hover_step passes fc_seu_check. */
    struct hover_state hst;
    memset(&hst, 0, sizeof hst);
    hst.pos[0] = -100.0;
    hst.pos[1] = 100.0;
    hst.pos[2] = -100.0;
    hst.quat[0] = 1.0;
    float motor[4];
    for (int k = 0; k < 20; k++) {
        CHECK(hover_step(&b.ctl, &hst, &b.ref, 0.05, motor) == 0);
    }
    CHECK(fc_seu_check(&b, &gp, &gr) == FC_SEU_OK);

    /* Axis with ki_pos == 0: integ == 0 passes, non-zero fails. */
    make_seu_fixture(&b, &gp, &gr);
    b.ctl.p.ki_pos[1] = 0.0;
    gp = b.ctl.p;
    b.ctl.integ[1] = 0.0;
    CHECK(fc_seu_check(&b, &gp, &gr) == FC_SEU_OK);
    b.ctl.integ[1] = 1e-12;
    CHECK(fc_seu_check(&b, &gp, &gr) == FC_SEU_INTEG);
    b.ctl.integ[1] = -1e-12;
    CHECK(fc_seu_check(&b, &gp, &gr) == FC_SEU_INTEG);
}

static void test_creep(void)
{
    puts("creep");
    const uint64_t ms = 1000000u, ramp = 4000u * ms;
    CHECK(fc_creep_extra_us(0u, ramp, 1500u) == 0u);
    uint32_t q = fc_creep_extra_us(1000u * ms, ramp, 1500u);
    CHECK(q >= 374u && q <= 375u);
    uint32_t h = fc_creep_extra_us(2000u * ms, ramp, 1500u);
    CHECK(h >= 749u && h <= 750u);
    CHECK(fc_creep_extra_us(ramp - 1u, ramp, 1500u) <= 1500u);
    CHECK(fc_creep_extra_us(ramp - 1u, ramp, 1500u) >= 1499u);
    CHECK(fc_creep_extra_us(ramp, ramp, 1500u) == 1500u);
    CHECK(fc_creep_extra_us(ramp + 3000u * ms, ramp, 1500u) == 1500u);
    CHECK(fc_creep_extra_us(5u, 0u, 1500u) == 1500u);
    CHECK(fc_creep_extra_us(10000u * ms - 1u, 10000u * ms, 10000u) <= 10000u);

    const uint32_t seu_bits = (uint32_t)(8u * sizeof(struct fc_seu_block));
    struct tether_fault_msg m;
    memset(&m, 0, sizeof m);
    m.type = TETHER_FAULT_MSG_TYPE;
    m.version = TETHER_FAULT_MSG_VERSION;
    m.fault = TETHER_FAULT_CREEP;
    m.fault_id = 1u;
    m.arg = 2000u;
    m.arg2 = 1500u;
    CHECK(fc_fault_validate(&m, seu_bits) == 0);
    m.arg = FC_CREEP_RAMP_MS_MIN;
    CHECK(fc_fault_validate(&m, seu_bits) == 0);
    m.arg = FC_CREEP_RAMP_MS_MIN - 1u;
    CHECK(fc_fault_validate(&m, seu_bits) == -EINVAL);
    m.arg = FC_OVERRUN_MS_MAX + 1u;
    CHECK(fc_fault_validate(&m, seu_bits) == -EINVAL);
    m.arg = 2000u;
    m.arg2 = 0u;
    CHECK(fc_fault_validate(&m, seu_bits) == -EINVAL);
    m.arg2 = FC_OVERRUN_US_MAX + 1u;
    CHECK(fc_fault_validate(&m, seu_bits) == -EINVAL);
}

static void test_fault_validate(void)
{
    puts("fault_validate");
    const uint32_t seu_bits = (uint32_t)(8u * sizeof(struct fc_seu_block));
    struct tether_fault_msg m;

    /* Layout checks matching tether_fault.h. */
    CHECK(sizeof(struct tether_fault_msg) == 24u);
    CHECK(offsetof(struct tether_fault_msg, type) == 0u);
    CHECK(offsetof(struct tether_fault_msg, version) == 2u);
    CHECK(offsetof(struct tether_fault_msg, fault) == 4u);
    CHECK(offsetof(struct tether_fault_msg, arg) == 8u);
    CHECK(offsetof(struct tether_fault_msg, arg2) == 12u);
    CHECK(offsetof(struct tether_fault_msg, fault_id) == 16u);
    CHECK(TETHER_FAULT_MSG_TYPE == 0x0300u);
    CHECK(TETHER_FAULT_MSG_VERSION == 1u);

    CHECK(fc_fault_validate(NULL, seu_bits) == -EINVAL);

    /* Valid CRASH and HANG. */
    memset(&m, 0, sizeof m);
    m.type = TETHER_FAULT_MSG_TYPE;
    m.version = TETHER_FAULT_MSG_VERSION;
    m.fault = TETHER_FAULT_CRASH;
    m.fault_id = 1u;
    CHECK(fc_fault_validate(&m, seu_bits) == 0);
    m.arg = 1u;
    CHECK(fc_fault_validate(&m, seu_bits) == -EINVAL);
    m.arg = 0u;
    m.arg2 = 1u;
    CHECK(fc_fault_validate(&m, seu_bits) == -EINVAL);

    m.arg2 = 0u;
    m.fault = TETHER_FAULT_HANG;
    CHECK(fc_fault_validate(&m, seu_bits) == 0);
    m.arg = 1u;
    CHECK(fc_fault_validate(&m, seu_bits) == -EINVAL);
    m.arg = 0u;
    m.arg2 = 1u;
    CHECK(fc_fault_validate(&m, seu_bits) == -EINVAL);

    /* Bad header fields and fault_id == 0. */
    m.arg2 = 0u;
    m.type = (uint16_t)(TETHER_FAULT_MSG_TYPE + 1u);
    CHECK(fc_fault_validate(&m, seu_bits) == -EINVAL);
    m.type = TETHER_FAULT_MSG_TYPE;
    m.version = 2u;
    CHECK(fc_fault_validate(&m, seu_bits) == -EINVAL);
    m.version = TETHER_FAULT_MSG_VERSION;
    m.fault_id = 0u;
    CHECK(fc_fault_validate(&m, seu_bits) == -EINVAL);
    m.fault_id = 42u;
    m.fault = 0u;
    CHECK(fc_fault_validate(&m, seu_bits) == -EINVAL);
    m.fault = 5u;
    CHECK(fc_fault_validate(&m, seu_bits) == -EINVAL);

    /* OVERRUN range edges: arg 1..10000, arg2 1..10000. */
    m.fault = TETHER_FAULT_OVERRUN;
    m.arg = 1u;
    m.arg2 = 1u;
    CHECK(fc_fault_validate(&m, seu_bits) == 0);
    m.arg = 10000u;
    m.arg2 = 10000u;
    CHECK(fc_fault_validate(&m, seu_bits) == 0);

    m.arg = 0u;
    m.arg2 = 100u;
    CHECK(fc_fault_validate(&m, seu_bits) == -EINVAL);
    m.arg = 10001u;
    CHECK(fc_fault_validate(&m, seu_bits) == -EINVAL);
    m.arg = 100u;
    m.arg2 = 0u;
    CHECK(fc_fault_validate(&m, seu_bits) == -EINVAL);
    m.arg2 = 10001u;
    CHECK(fc_fault_validate(&m, seu_bits) == -EINVAL);

    /* SEU range edges: arg < seu_bits, arg2 == 0. */
    m.fault = TETHER_FAULT_SEU;
    m.arg = 0u;
    m.arg2 = 0u;
    CHECK(fc_fault_validate(&m, seu_bits) == 0);
    m.arg = seu_bits - 1u;
    CHECK(fc_fault_validate(&m, seu_bits) == 0);
    m.arg = seu_bits;
    CHECK(fc_fault_validate(&m, seu_bits) == -EINVAL);
    m.arg = 0u;
    m.arg2 = 1u;
    CHECK(fc_fault_validate(&m, seu_bits) == -EINVAL);
    m.arg2 = 0u;
    CHECK(fc_fault_validate(&m, 0u) == -EINVAL);
}

static void test_beat_pack_unpack(void)
{
    puts("beat_pack_unpack");
    uint32_t beat = 0u;
    uint32_t cpu = 0u;
    int stale = 0;
    int blown = 0;

    /* Zero round-trip. */
    uint32_t v = tether_beat_pack(0u, 0u, 0, 0);
    CHECK(v == 0u);
    tether_beat_unpack(v, &beat, &cpu, &stale, &blown);
    CHECK(beat == 0u && cpu == 0u && stale == 0 && blown == 0);

    /* Normal round-trip and bits 26..29 are zero. */
    v = tether_beat_pack(12345u, 789u, 1, 0);
    CHECK((v & (0xFu << 26)) == 0u);
    CHECK((v & (1u << 30)) != 0u);
    CHECK((v & (1u << 31)) == 0u);
    tether_beat_unpack(v, &beat, &cpu, &stale, &blown);
    CHECK(beat == 12345u && cpu == 789u && stale == 1 && blown == 0);

    /* 16-bit beat counter wrap. */
    v = tether_beat_pack(0xFFFFu, 500u, 0, 1);
    tether_beat_unpack(v, &beat, &cpu, &stale, &blown);
    CHECK(beat == 0xFFFFu && cpu == 500u && stale == 0 && blown == 1);

    v = tether_beat_pack(0x10000u, 500u, 0, 0);
    tether_beat_unpack(v, &beat, &cpu, &stale, &blown);
    CHECK(beat == 0u && cpu == 500u && stale == 0 && blown == 0);

    v = tether_beat_pack(0x12345u, 1023u, 1, 1);
    CHECK((v & (0xFu << 26)) == 0u);
    tether_beat_unpack(v, &beat, &cpu, &stale, &blown);
    CHECK(beat == 0x2345u && cpu == 1023u && stale == 1 && blown == 1);

    /* CPU permille clamped at 1023 (does not leak into bits 26..31). */
    v = tether_beat_pack(7u, 1024u, 0, 0);
    CHECK((v & (0xFu << 26)) == 0u);
    tether_beat_unpack(v, &beat, &cpu, &stale, &blown);
    CHECK(beat == 7u && cpu == 1023u && stale == 0 && blown == 0);

    v = tether_beat_pack(7u, UINT32_MAX, 0, 0);
    CHECK((v & (0xFu << 26)) == 0u);
    tether_beat_unpack(v, &beat, &cpu, &stale, &blown);
    CHECK(beat == 7u && cpu == 1023u && stale == 0 && blown == 0);

    /* Non-1 truthy flags normalize to 1; NULL outputs are safe. */
    v = tether_beat_pack(99u, 42u, 7, -3);
    tether_beat_unpack(v, NULL, NULL, NULL, NULL);
    tether_beat_unpack(v, &beat, NULL, NULL, NULL);
    CHECK(beat == 99u);
    tether_beat_unpack(v, NULL, &cpu, NULL, NULL);
    CHECK(cpu == 42u);
    tether_beat_unpack(v, NULL, NULL, &stale, NULL);
    CHECK(stale == 1);
    tether_beat_unpack(v, NULL, NULL, NULL, &blown);
    CHECK(blown == 1);
}

static void test_build_restart_cmd(void)
{
    puts("build_restart_cmd");
    char buf[FC_RESTART_CMD_MAX + 64u];

    /* Normal absolute path and simple flags (argv[0] is ignored in favour of exe_path). */
    char a0[] = "./flightctl";
    char a1[] = "-H";
    char a2[] = "-u";
    char a3[] = "1000";
    char a4[] = "-g";
    char a5[] = "1000";
    char *argv1[] = { a0, a1, a2, a3, a4, a5 };
    int n = fc_build_restart_cmd(buf, sizeof buf, "/system/bin/flightctl", 6, argv1);
    const char *exp1 = "/system/bin/flightctl -H -u 1000 -g 1000";
    CHECK(n == (int)strlen(exp1));
    CHECK(strcmp(buf, exp1) == 0);

    /* Executable path alone (argc == 1). */
    n = fc_build_restart_cmd(buf, sizeof buf, "/system/bin/flightctl", 1, argv1);
    CHECK(n == (int)strlen("/system/bin/flightctl"));
    CHECK(strcmp(buf, "/system/bin/flightctl") == 0);

    /* Argument with spaces (e.g. -K command) is wrapped in double quotes. */
    char kflag[] = "-K";
    char kcmd[] = "/proc/boot/slay -s KILL flightctl";
    char vflag[] = "-v";
    char *argv2[] = { a0, a1, kflag, kcmd, vflag };
    n = fc_build_restart_cmd(buf, sizeof buf, "/system/bin/flightctl", 5, argv2);
    const char *exp2 =
        "/system/bin/flightctl -H -K \"/proc/boot/slay -s KILL flightctl\" -v";
    CHECK(n == (int)strlen(exp2));
    CHECK(strcmp(buf, exp2) == 0);

    /* Executable path with space, tab arg, and empty arg are quoted. */
    char tabarg[] = "a\tb";
    char emptyarg[] = "";
    char *argv3[] = { a0, tabarg, emptyarg };
    n = fc_build_restart_cmd(buf, sizeof buf, "/opt/my dir/flightctl", 3, argv3);
    const char *exp3 = "\"/opt/my dir/flightctl\" \"a\tb\" \"\"";
    CHECK(n == (int)strlen(exp3));
    CHECK(strcmp(buf, exp3) == 0);

    /* Reject missing/relative exe_path and bad arguments. */
    CHECK(fc_build_restart_cmd(NULL, sizeof buf, "/bin/fc", 1, argv1) == -EINVAL);
    CHECK(fc_build_restart_cmd(buf, 0u, "/bin/fc", 1, argv1) == -EINVAL);
    CHECK(fc_build_restart_cmd(buf, sizeof buf, NULL, 1, argv1) == -EINVAL);
    CHECK(buf[0] == '\0');
    CHECK(fc_build_restart_cmd(buf, sizeof buf, "", 1, argv1) == -EINVAL);
    CHECK(fc_build_restart_cmd(buf, sizeof buf, "./flightctl", 1, argv1) == -EINVAL);
    CHECK(fc_build_restart_cmd(buf, sizeof buf, "flightctl", 1, argv1) == -EINVAL);
    CHECK(fc_build_restart_cmd(buf, sizeof buf, "/bin/fc", 0, argv1) == -EINVAL);
    CHECK(fc_build_restart_cmd(buf, sizeof buf, "/bin/fc", 2, NULL) == -EINVAL);

    char *argv_null[] = { a0, NULL };
    CHECK(fc_build_restart_cmd(buf, sizeof buf, "/bin/fc", 2, argv_null) == -EINVAL);

    char bad_quote[] = "bad\"arg";
    char bad_nl[] = "bad\narg";
    char bad_cr[] = "bad\rarg";
    char *argv_bq[] = { a0, bad_quote };
    char *argv_bn[] = { a0, bad_nl };
    char *argv_bc[] = { a0, bad_cr };
    CHECK(fc_build_restart_cmd(buf, sizeof buf, "/bin/fc", 2, argv_bq) == -EINVAL);
    CHECK(fc_build_restart_cmd(buf, sizeof buf, "/bin/fc", 2, argv_bn) == -EINVAL);
    CHECK(fc_build_restart_cmd(buf, sizeof buf, "/bin/fc", 2, argv_bc) == -EINVAL);
    CHECK(fc_build_restart_cmd(buf, sizeof buf, "/bin/\"fc", 1, argv1) == -EINVAL);

    /* Exact 1024-byte limit accepted in 1025-byte buffer, refused in 1024-byte buffer. */
    char long_arg[FC_RESTART_CMD_MAX + 4u];
    const char *base = "/bin/fc";
    /* "/bin/fc" (7) + " " (1) + 1016 'x' = 1024 bytes. */
    size_t fill_1024 = FC_RESTART_CMD_MAX - strlen(base) - 1u;
    memset(long_arg, 'x', fill_1024);
    long_arg[fill_1024] = '\0';
    char *argv_long[] = { a0, long_arg };

    n = fc_build_restart_cmd(buf, FC_RESTART_CMD_MAX + 1u, base, 2, argv_long);
    CHECK(n == (int)FC_RESTART_CMD_MAX);
    CHECK(strlen(buf) == FC_RESTART_CMD_MAX);

    n = fc_build_restart_cmd(buf, FC_RESTART_CMD_MAX, base, 2, argv_long);
    CHECK(n == -ERANGE);
    CHECK(buf[0] == '\0');

    /* 1025-byte line refused even with a larger caller buffer. */
    long_arg[fill_1024] = 'x';
    long_arg[fill_1024 + 1u] = '\0';
    n = fc_build_restart_cmd(buf, sizeof buf, base, 2, argv_long);
    CHECK(n == -ERANGE);
    CHECK(buf[0] == '\0');
}

int main(void)
{
    test_state_from_tether();
    test_dt();
    test_cpu_window();
    test_stale();
    test_fmt_event();
    test_seu();
    test_creep();
    test_fault_validate();
    test_beat_pack_unpack();
    test_build_restart_cmd();

    if (failures == 0) {
        printf("%d checks passed\n", checks);
    } else {
        printf("%d checks, %d failures\n", checks, failures);
    }
    return failures == 0 ? 0 : 1;
}
