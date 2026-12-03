/*
 * Host unit tests for bridge_core.c against a fake shared-memory buffer and fake monotonic clock.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Build and run: make -C drivers/devp-ivshmem/test check
 */
#include <errno.h>
#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "bridge_core.h"
#include "tether_bridge.h"
#include "tether_devctl.h"

static int failures;
static int checks;

#define CHECK(cond) do { \
    checks++; \
    if (!(cond)) { failures++; printf("  FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); } \
} while (0)

#define US(x) ((uint64_t)(x) * 1000ull)
#define MS(x) ((uint64_t)(x) * 1000000ull)

struct test_env {
    uint8_t *shm;
    uint64_t clk_ns;
};

static uint64_t fake_now_ns(void *ctx)
{
    const struct test_env *env = (const struct test_env *)ctx;
    return env->clk_ns;
}

static void env_init(struct test_env *env)
{
    env->shm = (uint8_t *)calloc(1u, TETHER_SHM_MIN);
    if (env->shm == NULL) {
        fprintf(stderr, "out of memory allocating %zu bytes\n", (size_t)TETHER_SHM_MIN);
        exit(2);
    }
    env->clk_ns = 0u;
}

static void env_free(struct test_env *env)
{
    free(env->shm);
    env->shm = NULL;
}

/* Fake host helper: initialise header like host/bridge/abi.py Bridge.init_header(). */
static void host_init_header(void *shm)
{
    struct tether_hdr *hdr = tether_hdr_at(shm);
    memset(hdr, 0, sizeof *hdr);
    hdr->magic = TETHER_MAGIC;
    hdr->version = TETHER_ABI_VERSION;
}

/* Fake host helper: write a state frame with seqlock like host/bridge/abi.py. */
static void host_write_state(void *shm, const struct tether_state *st)
{
    struct tether_hdr *hdr = tether_hdr_at(shm);
    tether_seq_write(&hdr->host_seq, tether_state_at(shm), st, sizeof *st);
}

static struct tether_state make_state(uint64_t sim_ns, float z)
{
    struct tether_state st;
    memset(&st, 0, sizeof st);
    st.sim_time_ns = sim_ns;
    st.pos[0] = 0.25f;
    st.pos[1] = -0.50f;
    st.pos[2] = z;
    st.vel[0] = 0.1f;
    st.vel[1] = -0.2f;
    st.vel[2] = 0.3f;
    st.quat[0] = 1.0f;
    st.quat[1] = 0.01f;
    st.quat[2] = -0.02f;
    st.quat[3] = 0.03f;
    st.omega[0] = 0.4f;
    st.omega[1] = 0.5f;
    st.omega[2] = 0.6f;
    return st;
}

/*
 * Fake host event-ring consumer strictly following BRIDGE-04:
 *   - loads head with ACQUIRE;
 *   - reads one '\n'-delimited record starting at tail (wrapping modulo TETHER_EVRING_SIZE);
 *   - advances tail with RELEASE.
 * Returns the record length (including '\n') in bytes, or 0 if empty.
 */
static size_t host_evring_read_line(void *shm, char *out, size_t out_cap)
{
    struct tether_evring *ev = tether_evring_at(shm);
    uint32_t tail = __atomic_load_n(&ev->tail, __ATOMIC_RELAXED);
    uint32_t head = __atomic_load_n(&ev->head, __ATOMIC_ACQUIRE);
    uint32_t used = (uint32_t)(head - tail);
    if (used == 0u || used > TETHER_EVRING_SIZE) {
        return 0u;
    }

    size_t n = 0u;
    for (uint32_t i = 0u; i < used; i++) {
        uint8_t ch = ev->buf[(uint32_t)(tail + i) % TETHER_EVRING_SIZE];
        if (n + 1u < out_cap) {
            out[n] = (char)ch;
        }
        n++;
        if (ch == (uint8_t)'\n') {
            break;
        }
    }
    if (out_cap > 0u) {
        out[(n < out_cap) ? n : (out_cap - 1u)] = '\0';
    }
    __atomic_store_n(&ev->tail, (uint32_t)(tail + (uint32_t)n), __ATOMIC_RELEASE);
    return n;
}

/* (a) No magic / wrong version: poll returns 0, host_present == 0, no_host_ticks counts. */
static void test_no_magic_and_init(void)
{
    puts("a_no_magic_and_init");
    struct test_env env;
    struct bridge_core c;
    struct tether_stats st;

    env_init(&env);

    /* Reject undersized buffer. */
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN - 1u, fake_now_ns, &env) == -EINVAL);
    CHECK(bridge_core_init(&c, NULL, TETHER_SHM_MIN, fake_now_ns, &env) == -EINVAL);
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, NULL, &env) == -EINVAL);

    /* Init must not write magic or version (BRIDGE-02). */
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);
    struct tether_hdr *hdr = tether_hdr_at(env.shm);
    CHECK(hdr->magic == 0u && hdr->version == 0u && hdr->host_seq == 0u);

    env.clk_ns = MS(1);
    CHECK(bridge_core_poll(&c) == 0);
    env.clk_ns = MS(2);
    CHECK(bridge_core_poll(&c) == 0);

    bridge_core_stats(&c, &st);
    CHECK(st.version == TETHER_STATS_VERSION);
    CHECK(st.mode == TETHER_MODE_POLLING);
    CHECK(st.host_present == 0u);
    CHECK(st.no_host_ticks == 2u);
    CHECK(st.ticks == 2u);
    CHECK(st.frames == 0u);

    /* Valid magic but wrong ABI version is still rejected. */
    hdr->magic = TETHER_MAGIC;
    hdr->version = TETHER_ABI_VERSION + 1u;
    env.clk_ns = MS(3);
    CHECK(bridge_core_poll(&c) == 0);
    bridge_core_stats(&c, &st);
    CHECK(st.host_present == 0u);
    CHECK(st.no_host_ticks == 3u);

    env_free(&env);
}

/* (b) New frame captured once; (c) frame_no == host_seq/2 and exact snapshot. */
static void test_capture_once_and_snapshot(void)
{
    puts("bc_capture_once_and_snapshot");
    struct test_env env;
    struct bridge_core c;
    struct tether_stats st;
    struct tether_wait_resp resp;

    env_init(&env);
    host_init_header(env.shm);
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);

    /* Header present, host_seq == 0 (no frame published yet). */
    env.clk_ns = MS(1);
    CHECK(bridge_core_poll(&c) == 0);
    CHECK(c.host_present == 1);
    CHECK(c.frames == 0u);
    CHECK(c.last_frame_no == 0u);

    /* Host publishes frame 1 (host_seq becomes 2). */
    struct tether_state sent = make_state(123456789ull, 1.25f);
    host_write_state(env.shm, &sent);
    CHECK(tether_hdr_at(env.shm)->host_seq == 2u);

    env.clk_ns = MS(2);
    CHECK(bridge_core_poll(&c) == 1);
    CHECK(c.frames == 1u);
    CHECK(c.last_frame_no == 1u);
    CHECK(c.last_capture_ns == MS(2));
    CHECK(memcmp(&c.last_state, &sent, sizeof sent) == 0);

    /* Second poll with no new host write must return 0 and not bump frames. */
    env.clk_ns = MS(3);
    CHECK(bridge_core_poll(&c) == 0);
    CHECK(c.frames == 1u);
    CHECK(c.last_frame_no == 1u);

    bridge_core_fill_wait_resp(&c, 0u, &resp);
    CHECK(resp.frame_no == 1u);
    CHECK(resp.skipped_since_last == 0u);
    CHECK(resp.captured_mono_ns == MS(2));
    CHECK(memcmp(&resp.state, &sent, sizeof sent) == 0);

    /* Host publishes frame 2 (host_seq becomes 4). */
    struct tether_state sent2 = make_state(125456789ull, 1.50f);
    host_write_state(env.shm, &sent2);
    env.clk_ns = MS(4);
    CHECK(bridge_core_poll(&c) == 1);
    CHECK(c.last_frame_no == 2u);
    CHECK(memcmp(&c.last_state, &sent2, sizeof sent2) == 0);

    bridge_core_stats(&c, &st);
    CHECK(st.frames == 2u && st.skipped == 0u && st.last_frame_no == 2u);

    env_free(&env);
}

/* (d) A 3-frame jump gives skipped += 2. */
static void test_frame_skip(void)
{
    puts("d_frame_skip");
    struct test_env env;
    struct bridge_core c;
    struct tether_wait_resp resp;

    env_init(&env);
    host_init_header(env.shm);
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);

    struct tether_state s1 = make_state(MS(2), 1.0f);
    host_write_state(env.shm, &s1);
    env.clk_ns = MS(2);
    CHECK(bridge_core_poll(&c) == 1);
    CHECK(c.last_frame_no == 1u && c.skipped == 0u);

    /* Host publishes 3 more frames (2, 3, 4) before the next guest poll. */
    for (uint64_t f = 2u; f <= 4u; f++) {
        struct tether_state sf = make_state(f * MS(2), (float)f);
        host_write_state(env.shm, &sf);
    }
    env.clk_ns = MS(8);
    CHECK(bridge_core_poll(&c) == 1);
    CHECK(c.last_frame_no == 4u);
    CHECK(c.frames == 2u);
    CHECK(c.skipped == 2u);

    bridge_core_fill_wait_resp(&c, 1u, &resp);
    CHECK(resp.frame_no == 4u);
    CHECK(resp.skipped_since_last == 2u);

    /* Another 1-frame step adds 0 skips. */
    struct tether_state s5 = make_state(MS(10), 5.0f);
    host_write_state(env.shm, &s5);
    env.clk_ns = MS(10);
    CHECK(bridge_core_poll(&c) == 1);
    CHECK(c.last_frame_no == 5u && c.skipped == 2u);

    env_free(&env);
}

/* (e) Odd host_seq (writer mid-write) counts busy and captures nothing. */
static void test_odd_seq_busy(void)
{
    puts("e_odd_seq_busy");
    struct test_env env;
    struct bridge_core c;

    env_init(&env);
    host_init_header(env.shm);
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);

    struct tether_state s1 = make_state(MS(2), 1.0f);
    host_write_state(env.shm, &s1);
    env.clk_ns = MS(2);
    CHECK(bridge_core_poll(&c) == 1);

    /* Simulate host mid-write: odd host_seq and mutated state buffer. */
    struct tether_hdr *hdr = tether_hdr_at(env.shm);
    hdr->host_seq = 3u;
    tether_state_at(env.shm)->pos[2] = 999.0f;

    env.clk_ns = MS(3);
    CHECK(bridge_core_poll(&c) == 0);
    CHECK(c.busy == 1u);
    CHECK(c.frames == 1u);
    CHECK(c.last_frame_no == 1u);
    CHECK(memcmp(&c.last_state, &s1, sizeof s1) == 0);

    /* Host finishes write (seq = 4). */
    struct tether_state s2 = make_state(MS(4), 2.0f);
    *tether_state_at(env.shm) = s2;
    hdr->host_seq = 4u;
    env.clk_ns = MS(4);
    CHECK(bridge_core_poll(&c) == 1);
    CHECK(c.busy == 1u && c.frames == 2u && c.last_frame_no == 2u);
    CHECK(memcmp(&c.last_state, &s2, sizeof s2) == 0);

    env_free(&env);
}

/* (f) Backwards seq counts host_restarts, resyncs, and does not inflate skipped. */
static void test_host_restart(void)
{
    puts("f_host_restart");
    struct test_env env;
    struct bridge_core c;

    env_init(&env);
    host_init_header(env.shm);
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);

    /* Run host up to frame 10 (host_seq = 20). */
    for (uint64_t f = 1u; f <= 10u; f++) {
        struct tether_state sf = make_state(f * MS(2), (float)f);
        host_write_state(env.shm, &sf);
        env.clk_ns += MS(2);
        CHECK(bridge_core_poll(&c) == 1);
    }
    CHECK(c.last_frame_no == 10u && c.skipped == 0u && c.host_restarts == 0u);

    /* Subcase 1: host restarts and resets header to seq 0, guest polls before frame 1. */
    host_init_header(env.shm);
    env.clk_ns += MS(2);
    CHECK(bridge_core_poll(&c) == 0);
    CHECK(c.host_restarts == 1u);
    CHECK(c.skipped == 0u);
    CHECK(c.last_frame_no == 0u);

    struct tether_state r1 = make_state(MS(100), 3.0f);
    host_write_state(env.shm, &r1);
    env.clk_ns += MS(2);
    CHECK(bridge_core_poll(&c) == 1);
    CHECK(c.last_frame_no == 1u);
    CHECK(c.skipped == 0u);
    CHECK(memcmp(&c.last_state, &r1, sizeof r1) == 0);

    /* Advance to frame 5, then subcase 2: host restarts and writes frame 1 (seq 2) directly. */
    for (uint64_t f = 2u; f <= 5u; f++) {
        struct tether_state sf = make_state(MS(100) + f * MS(2), (float)f);
        host_write_state(env.shm, &sf);
        env.clk_ns += MS(2);
        CHECK(bridge_core_poll(&c) == 1);
    }
    CHECK(c.last_frame_no == 5u && c.skipped == 0u);

    host_init_header(env.shm);
    struct tether_state r2 = make_state(MS(200), 7.0f);
    host_write_state(env.shm, &r2);
    env.clk_ns += MS(2);
    CHECK(bridge_core_poll(&c) == 1);
    CHECK(c.host_restarts == 2u);
    CHECK(c.last_frame_no == 1u);
    CHECK(c.skipped == 0u);
    CHECK(memcmp(&c.last_state, &r2, sizeof r2) == 0);

    env_free(&env);
}

/* (g) Interarrival histogram: 2 ms frames -> bin 8; 10 ms gap -> last bin (15) and max 10 ms. */
static void test_interarrival(void)
{
    puts("g_interarrival");
    struct test_env env;
    struct bridge_core c;
    struct tether_stats st;

    env_init(&env);
    host_init_header(env.shm);
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);

    /* Baseline frame 1 at t = 0. */
    struct tether_state s = make_state(0u, 1.0f);
    host_write_state(env.shm, &s);
    env.clk_ns = 0u;
    CHECK(bridge_core_poll(&c) == 1);

    /* 5 frames separated by exactly 2 ms (2,000,000 ns / 250,000 ns = bin 8). */
    for (int i = 0; i < 5; i++) {
        env.clk_ns += MS(2);
        s.sim_time_ns = env.clk_ns;
        host_write_state(env.shm, &s);
        CHECK(bridge_core_poll(&c) == 1);
    }

    bridge_core_stats(&c, &st);
    CHECK(st.interarrival_hist[8] == 5u);
    for (size_t b = 0u; b < TETHER_INTERARRIVAL_BINS; b++) {
        if (b != 8u) {
            CHECK(st.interarrival_hist[b] == 0u);
        }
    }
    CHECK(st.interarrival_max_ns == MS(2));

    /* Boundary check: 3749 us -> bin 14; 3750 us (3.75 ms) -> bin 15. */
    env.clk_ns += US(3749);
    s.sim_time_ns = env.clk_ns;
    host_write_state(env.shm, &s);
    CHECK(bridge_core_poll(&c) == 1);

    env.clk_ns += US(3750);
    s.sim_time_ns = env.clk_ns;
    host_write_state(env.shm, &s);
    CHECK(bridge_core_poll(&c) == 1);

    /* One 10 ms gap -> last bin (15) and max == 10 ms. */
    env.clk_ns += MS(10);
    s.sim_time_ns = env.clk_ns;
    host_write_state(env.shm, &s);
    CHECK(bridge_core_poll(&c) == 1);

    bridge_core_stats(&c, &st);
    CHECK(st.interarrival_hist[8] == 5u);
    CHECK(st.interarrival_hist[14] == 1u);
    CHECK(st.interarrival_hist[15] == 2u);
    CHECK(st.interarrival_max_ns == MS(10));

    env_free(&env);
}

/* (h) Waiter table: REPLY on frame, TIMEOUT at exact deadline, full -> -EAGAIN, remove, frame_ready. */
static void test_waiters(void)
{
    puts("h_waiters");
    struct test_env env;
    struct bridge_core c;
    struct bridge_wait_result out[BRIDGE_MAX_WAITERS];

    env_init(&env);
    host_init_header(env.shm);
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);

    /* Before any frame, frame_ready(0) is 0. */
    CHECK(bridge_core_frame_ready(&c, 0u) == 0);

    /* Add waiter 101 waiting for frame != 0 with deadline at 10 ms. */
    env.clk_ns = MS(1);
    CHECK(bridge_core_wait_add(&c, 101u, 0u, MS(10)) == 0);
    /* Duplicate id rejected. */
    CHECK(bridge_core_wait_add(&c, 101u, 0u, MS(10)) == -EEXIST);

    /* Host publishes frame 1 at t = 2 ms -> waiter 101 gets REPLY immediately. */
    struct tether_state s = make_state(MS(2), 1.0f);
    host_write_state(env.shm, &s);
    env.clk_ns = MS(2);
    CHECK(bridge_core_poll(&c) == 1);
    CHECK(bridge_core_frame_ready(&c, 0u) == 1);
    CHECK(bridge_core_frame_ready(&c, 1u) == 0);

    size_t n = bridge_core_wait_collect(&c, out, BRIDGE_MAX_WAITERS);
    CHECK(n == 1u);
    CHECK(out[0].id == 101u && out[0].last_frame == 0u && out[0].action == BRIDGE_WAIT_REPLY);
    /* Waiter was removed on collect. */
    CHECK(bridge_core_wait_collect(&c, out, BRIDGE_MAX_WAITERS) == 0u);

    /* Waiter 202 with no new frame: must NOT time out at deadline - 1 ns, MUST at deadline. */
    CHECK(bridge_core_wait_add(&c, 202u, 1u, MS(20)) == 0);
    env.clk_ns = MS(20) - 1u;
    CHECK(bridge_core_wait_collect(&c, out, BRIDGE_MAX_WAITERS) == 0u);
    CHECK(c.wait_timeouts == 0u);

    env.clk_ns = MS(20);
    n = bridge_core_wait_collect(&c, out, BRIDGE_MAX_WAITERS);
    CHECK(n == 1u);
    CHECK(out[0].id == 202u && out[0].last_frame == 1u && out[0].action == BRIDGE_WAIT_TIMEOUT);
    CHECK(c.wait_timeouts == 1u);
    CHECK(bridge_core_wait_collect(&c, out, BRIDGE_MAX_WAITERS) == 0u);

    /* Fill all BRIDGE_MAX_WAITERS slots; the next returns -EAGAIN. */
    for (uint64_t i = 0u; i < BRIDGE_MAX_WAITERS; i++) {
        CHECK(bridge_core_wait_add(&c, 1000u + i, 1u, MS(50)) == 0);
    }
    CHECK(bridge_core_wait_add(&c, 9999u, 1u, MS(50)) == -EAGAIN);

    /* Remove one waiter -> frees a slot; removing unknown id returns -ENOENT. */
    CHECK(bridge_core_wait_remove(&c, 1003u) == 0);
    CHECK(bridge_core_wait_remove(&c, 1003u) == -ENOENT);
    CHECK(bridge_core_wait_add(&c, 9999u, 1u, MS(50)) == 0);

    /* Clean up remaining waiters via a new frame. */
    host_write_state(env.shm, &s);
    env.clk_ns = MS(25);
    CHECK(bridge_core_poll(&c) == 1);
    n = bridge_core_wait_collect(&c, out, BRIDGE_MAX_WAITERS);
    CHECK(n == BRIDGE_MAX_WAITERS);
    for (size_t i = 0u; i < n; i++) {
        CHECK(out[i].action == BRIDGE_WAIT_REPLY);
    }

    env_free(&env);
}

/* (i) put_cmd: guest_seq += 2, exact round-trip, timestamp stamping, odd guest_seq repair. */
static void test_put_cmd_and_odd_repair(void)
{
    puts("i_put_cmd_and_odd_repair");
    struct test_env env;
    struct bridge_core c;

    env_init(&env);
    host_init_header(env.shm);

    /* Simulate a guest crash mid-write: odd guest_seq = 7. Init must repair it to 8. */
    struct tether_hdr *hdr = tether_hdr_at(env.shm);
    hdr->guest_seq = 7u;
    hdr->host_seq = 42u;
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);
    CHECK(hdr->guest_seq == 8u);
    CHECK(hdr->host_seq == 42u); /* must not touch host_seq */

    /* Write cmd with guest_mono_ns == 0: driver stamps current monotonic time. */
    env.clk_ns = MS(123);
    struct tether_cmd cmd1;
    memset(&cmd1, 0, sizeof cmd1);
    cmd1.guest_mono_ns = 0u;
    cmd1.motor[0] = 0.1f;
    cmd1.motor[1] = 0.2f;
    cmd1.motor[2] = 0.3f;
    cmd1.motor[3] = 0.4f;
    cmd1.heartbeat = 77u;

    CHECK(bridge_core_put_cmd(&c, &cmd1) == 0);
    CHECK(hdr->guest_seq == 10u);
    CHECK((hdr->guest_seq & 1u) == 0u);
    CHECK(c.cmds == 1u);

    struct tether_cmd got;
    uint64_t gseq = 0u;
    CHECK(tether_seq_read(&hdr->guest_seq, &got, tether_cmd_at(env.shm), sizeof got, &gseq) == 0);
    CHECK(gseq == 10u);
    CHECK(got.guest_mono_ns == MS(123));
    CHECK(got.motor[0] == 0.1f && got.motor[1] == 0.2f &&
          got.motor[2] == 0.3f && got.motor[3] == 0.4f);
    CHECK(got.heartbeat == 77u);
    CHECK(got.reserved0 == 0u);

    /* Write cmd with non-zero guest_mono_ns: preserved unchanged. */
    env.clk_ns = MS(999);
    struct tether_cmd cmd2 = cmd1;
    cmd2.guest_mono_ns = MS(555);
    cmd2.heartbeat = 78u;
    CHECK(bridge_core_put_cmd(&c, &cmd2) == 0);
    CHECK(hdr->guest_seq == 12u);
    CHECK(c.cmds == 2u);

    CHECK(tether_seq_read(&hdr->guest_seq, &got, tether_cmd_at(env.shm), sizeof got, &gseq) == 0);
    CHECK(gseq == 12u);
    CHECK(got.guest_mono_ns == MS(555));
    CHECK(got.heartbeat == 78u);

    env_free(&env);
}

/* (j) set_flags: bit 0 accepted; other bits return -EINVAL and leave hdr.flags unchanged. */
static void test_set_flags(void)
{
    puts("j_set_flags");
    struct test_env env;
    struct bridge_core c;

    env_init(&env);
    host_init_header(env.shm);
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);

    struct tether_hdr *hdr = tether_hdr_at(env.shm);
    CHECK(hdr->flags == 0u);

    CHECK(bridge_core_set_flags(&c, TETHER_FLAG_SAFE_STATE_REQ) == 0);
    CHECK(hdr->flags == TETHER_FLAG_SAFE_STATE_REQ);

    /* Invalid bits must fail without altering hdr.flags. */
    CHECK(bridge_core_set_flags(&c, 2u) == -EINVAL);
    CHECK(hdr->flags == TETHER_FLAG_SAFE_STATE_REQ);
    CHECK(bridge_core_set_flags(&c, TETHER_FLAG_SAFE_STATE_REQ | (1u << 31)) == -EINVAL);
    CHECK(hdr->flags == TETHER_FLAG_SAFE_STATE_REQ);

    CHECK(bridge_core_set_flags(&c, 0u) == 0);
    CHECK(hdr->flags == 0u);

    env_free(&env);
}

/* (k) Event ring: BRIDGE-04 round-trip, wrap-around, full -> -EAGAIN, bad input, corrupt init. */
static void test_evring(void)
{
    puts("k_evring");
    struct test_env env;
    struct bridge_core c;
    char line[600];

    env_init(&env);
    host_init_header(env.shm);
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);
    CHECK(c.evring_resets == 0u);

    struct tether_evring *ev = tether_evring_at(env.shm);

    /* Basic round-trip. */
    const char *m1 = "{\"event\":\"boot\",\"ok\":1}";
    CHECK(bridge_core_event(&c, m1, strlen(m1)) == 0);
    size_t got_len = host_evring_read_line(env.shm, line, sizeof line);
    CHECK(got_len == strlen(m1) + 1u);
    CHECK(strncmp(line, m1, strlen(m1)) == 0 && line[strlen(m1)] == '\n');
    CHECK(ev->head == ev->tail);

    /* Wrap-around past end of 64 KiB buf. */
    ev->head = TETHER_EVRING_SIZE - 10u;
    ev->tail = TETHER_EVRING_SIZE - 10u;
    const char *wrap_msg = "{\"event\":\"wrap_across_end_of_64k_buffer\"}";
    CHECK(bridge_core_event(&c, wrap_msg, strlen(wrap_msg)) == 0);
    CHECK(ev->head == (uint32_t)(TETHER_EVRING_SIZE - 10u + strlen(wrap_msg) + 1u));
    got_len = host_evring_read_line(env.shm, line, sizeof line);
    CHECK(got_len == strlen(wrap_msg) + 1u);
    CHECK(strncmp(line, wrap_msg, strlen(wrap_msg)) == 0 && line[strlen(wrap_msg)] == '\n');

    /* Wrap-around across uint32_t 2^32 boundary. */
    ev->head = UINT32_MAX - 5u;
    ev->tail = UINT32_MAX - 5u;
    const char *u32_msg = "{\"event\":\"u32_counter_wrap\"}";
    CHECK(bridge_core_event(&c, u32_msg, strlen(u32_msg)) == 0);
    got_len = host_evring_read_line(env.shm, line, sizeof line);
    CHECK(got_len == strlen(u32_msg) + 1u);
    CHECK(strncmp(line, u32_msg, strlen(u32_msg)) == 0 && line[strlen(u32_msg)] == '\n');

    /* Full ring: fill to leave 10 bytes free, attempt 12-byte record -> -EAGAIN, head unchanged. */
    ev->tail = 0u;
    ev->head = TETHER_EVRING_SIZE - 10u;
    uint32_t head_before = ev->head;
    const char *too_big = "0123456789ab"; /* 12 + 1 = 13 > 10 */
    CHECK(bridge_core_event(&c, too_big, strlen(too_big)) == -EAGAIN);
    CHECK(ev->head == head_before);
    CHECK(c.evring_drops == 1u);

    /* Exact fit (9 text bytes + 1 '\n' = 10 bytes) succeeds. */
    CHECK(bridge_core_event(&c, "123456789", 9u) == 0);
    CHECK((uint32_t)(ev->head - ev->tail) == TETHER_EVRING_SIZE);
    /* Completely full ring rejects even a 1-byte record. */
    CHECK(bridge_core_event(&c, "x", 1u) == -EAGAIN);
    CHECK(c.evring_drops == 2u);

    /* Input validation: empty, > 511, or containing '\n' -> -EINVAL (no drop counted). */
    ev->head = 0u;
    ev->tail = 0u;
    char max_text[BRIDGE_EVENT_MAX_LEN + 2u];
    memset(max_text, 'a', sizeof max_text);
    CHECK(bridge_core_event(&c, "", 0u) == -EINVAL);
    CHECK(bridge_core_event(&c, max_text, BRIDGE_EVENT_MAX_LEN + 1u) == -EINVAL);
    CHECK(bridge_core_event(&c, "bad\nline", 8u) == -EINVAL);
    CHECK(bridge_core_event(&c, "\nstart", 6u) == -EINVAL);
    CHECK(bridge_core_event(&c, "end\n", 4u) == -EINVAL);
    CHECK(ev->head == 0u);
    CHECK(c.evring_drops == 2u);

    /* Maximum allowed length (511 bytes) succeeds and round-trips. */
    CHECK(bridge_core_event(&c, max_text, BRIDGE_EVENT_MAX_LEN) == 0);
    got_len = host_evring_read_line(env.shm, line, sizeof line);
    CHECK(got_len == BRIDGE_EVENT_MAX_LEN + 1u);
    CHECK(memcmp(line, max_text, BRIDGE_EVENT_MAX_LEN) == 0 && line[BRIDGE_EVENT_MAX_LEN] == '\n');

    /* Init preserves valid non-empty ring across uint32_t wrap. */
    ev->tail = UINT32_MAX - 10u;
    ev->head = 20u; /* used = 31 <= TETHER_EVRING_SIZE */
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);
    CHECK(c.evring_resets == 0u);
    CHECK(ev->head == 20u && ev->tail == UINT32_MAX - 10u);

    /* Init resets corrupt ring (head - tail > TETHER_EVRING_SIZE) and counts evring_resets. */
    ev->tail = 100u;
    ev->head = 100u + TETHER_EVRING_SIZE + 1u;
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);
    CHECK(c.evring_resets == 1u);
    CHECK(ev->head == 100u);

    /* Also catches underflowed head < tail. */
    ev->tail = 500u;
    ev->head = 400u;
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);
    CHECK(c.evring_resets == 1u);
    CHECK(ev->head == 500u);

    env_free(&env);
}

/* (l) sync.guest_mono_ns is updated on every poll, plus tick_late_max_ns reporting. */
static void test_sync_and_stats(void)
{
    puts("l_sync_and_stats");
    struct test_env env;
    struct bridge_core c;
    struct tether_stats st;

    env_init(&env);
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);

    struct tether_sync *sync = tether_sync_at(env.shm);

    /* Poll with no host present still updates sync.guest_mono_ns. */
    env.clk_ns = MS(11);
    CHECK(bridge_core_poll(&c) == 0);
    CHECK(sync->guest_mono_ns == MS(11));

    /* Poll with host present and no new frame updates sync.guest_mono_ns. */
    host_init_header(env.shm);
    env.clk_ns = MS(22);
    CHECK(bridge_core_poll(&c) == 0);
    CHECK(sync->guest_mono_ns == MS(22));

    /* Poll on busy seqlock updates sync.guest_mono_ns. */
    tether_hdr_at(env.shm)->host_seq = 1u;
    env.clk_ns = MS(33);
    CHECK(bridge_core_poll(&c) == 0);
    CHECK(sync->guest_mono_ns == MS(33));

    /* Poll on new frame updates sync.guest_mono_ns. */
    tether_hdr_at(env.shm)->host_seq = 0u;
    struct tether_state s = make_state(MS(44), 1.0f);
    host_write_state(env.shm, &s);
    env.clk_ns = MS(44);
    CHECK(bridge_core_poll(&c) == 1);
    CHECK(sync->guest_mono_ns == MS(44));

    /* Record tick lateness max. */
    bridge_core_record_tick_late(&c, US(200));
    bridge_core_record_tick_late(&c, US(750));
    bridge_core_record_tick_late(&c, US(300));
    bridge_core_stats(&c, &st);
    CHECK(st.tick_late_max_ns == US(750));
    CHECK(st.ticks == 4u);

    env_free(&env);
}

/* (T1) init preserves an exactly-full event ring (head - tail == TETHER_EVRING_SIZE). */
static void test_evring_init_exact_full(void)
{
    puts("t1_evring_init_exact_full");
    struct test_env env;
    struct bridge_core c;

    env_init(&env);
    struct tether_evring *ev = tether_evring_at(env.shm);
    ev->tail = 100u;
    ev->head = 100u + TETHER_EVRING_SIZE;

    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);
    CHECK(ev->head == 100u + TETHER_EVRING_SIZE);
    CHECK(ev->tail == 100u);
    CHECK(c.evring_resets == 0u);

    env_free(&env);
}

/* (T2) poll rejects header with correct version but wrong magic. */
static void test_poll_wrong_magic(void)
{
    puts("t2_poll_wrong_magic");
    struct test_env env;
    struct bridge_core c;
    struct tether_stats st;

    env_init(&env);
    struct tether_hdr *hdr = tether_hdr_at(env.shm);
    hdr->magic = 0x54455449u; /* wrong magic ("TETI"), valid version */
    hdr->version = TETHER_ABI_VERSION;
    struct tether_state s = make_state(MS(2), 1.0f);
    host_write_state(env.shm, &s);

    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);
    env.clk_ns = MS(2);
    CHECK(bridge_core_poll(&c) == 0);

    bridge_core_stats(&c, &st);
    CHECK(st.host_present == 0u);
    CHECK(st.no_host_ticks == 1u);
    CHECK(st.frames == 0u);
    CHECK(bridge_core_frame_ready(&c, 0u) == 0);

    env_free(&env);
}

/* (T3) host_seq returning to 0 clears have_frame; next frame 1 wakes waiter holding last_frame 10. */
static void test_host_restart_zero_clears_have_frame(void)
{
    puts("t3_host_restart_zero_clears_have_frame");
    struct test_env env;
    struct bridge_core c;
    struct bridge_wait_result out[BRIDGE_MAX_WAITERS];
    struct tether_wait_resp resp;

    env_init(&env);
    host_init_header(env.shm);
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);

    for (uint64_t f = 1u; f <= 10u; f++) {
        struct tether_state sf = make_state(f * MS(2), (float)f);
        host_write_state(env.shm, &sf);
        env.clk_ns += MS(2);
        CHECK(bridge_core_poll(&c) == 1);
    }
    CHECK(c.last_frame_no == 10u);

    /* Host restarts and calls init_header() -> host_seq = 0. */
    host_init_header(env.shm);
    env.clk_ns += MS(2);
    CHECK(bridge_core_poll(&c) == 0);
    CHECK(c.host_restarts == 1u);
    CHECK(bridge_core_frame_ready(&c, 10u) == 0);
    CHECK(bridge_core_frame_ready(&c, 0u) == 0);

    /* Waiter holding last_frame == 10 with a far deadline must NOT wake while have_frame == 0. */
    CHECK(bridge_core_wait_add(&c, 301u, 10u, env.clk_ns + MS(1000)) == 0);
    CHECK(bridge_core_wait_collect(&c, out, BRIDGE_MAX_WAITERS) == 0u);

    /* Host publishes frame 1 (host_seq = 2). */
    struct tether_state r1 = make_state(MS(50), 9.0f);
    host_write_state(env.shm, &r1);
    CHECK(tether_hdr_at(env.shm)->host_seq == 2u);
    env.clk_ns += MS(2);
    CHECK(bridge_core_poll(&c) == 1);
    CHECK(c.last_frame_no == 1u);
    CHECK(bridge_core_frame_ready(&c, 10u) == 1);

    size_t n = bridge_core_wait_collect(&c, out, BRIDGE_MAX_WAITERS);
    CHECK(n == 1u);
    CHECK(out[0].id == 301u && out[0].last_frame == 10u && out[0].action == BRIDGE_WAIT_REPLY);

    bridge_core_fill_wait_resp(&c, 10u, &resp);
    CHECK(resp.frame_no == 1u);
    CHECK(resp.skipped_since_last == 0u);
    CHECK(memcmp(&resp.state, &r1, sizeof r1) == 0);

    env_free(&env);
}

/* (T4) host restart to a lower non-zero frame wakes waiters holding a higher last_frame. */
static void test_host_restart_wakes_higher_last_frame(void)
{
    puts("t4_host_restart_wakes_higher_last_frame");
    struct test_env env;
    struct bridge_core c;
    struct bridge_wait_result out[BRIDGE_MAX_WAITERS];
    struct tether_wait_resp resp;

    env_init(&env);
    host_init_header(env.shm);
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);

    /* Capture frame 50 (host_seq = 100). */
    struct tether_hdr *hdr = tether_hdr_at(env.shm);
    struct tether_state s50 = make_state(MS(100), 50.0f);
    *tether_state_at(env.shm) = s50;
    hdr->host_seq = 100u;
    env.clk_ns = MS(100);
    CHECK(bridge_core_poll(&c) == 1);
    CHECK(c.last_frame_no == 50u);
    CHECK(c.skipped == 0u);

    /* Queue a waiter holding last_frame = 50 before the restart. */
    CHECK(bridge_core_wait_add(&c, 401u, 50u, env.clk_ns + MS(1000)) == 0);
    CHECK(bridge_core_frame_ready(&c, 50u) == 0);

    /* Host restarts directly to host_seq = 6 (frame 3). */
    struct tether_state s3 = make_state(MS(6), 3.0f);
    *tether_state_at(env.shm) = s3;
    hdr->host_seq = 6u;
    env.clk_ns = MS(102);
    CHECK(bridge_core_poll(&c) == 1);
    CHECK(c.host_restarts == 1u);
    CHECK(c.skipped == 0u);
    CHECK(c.last_frame_no == 3u);

    CHECK(bridge_core_frame_ready(&c, 50u) == 1);

    size_t n = bridge_core_wait_collect(&c, out, BRIDGE_MAX_WAITERS);
    CHECK(n == 1u);
    CHECK(out[0].id == 401u && out[0].last_frame == 50u && out[0].action == BRIDGE_WAIT_REPLY);

    bridge_core_fill_wait_resp(&c, 50u, &resp);
    CHECK(resp.frame_no == 3u);
    CHECK(resp.skipped_since_last == 0u);
    CHECK(memcmp(&resp.state, &s3, sizeof s3) == 0);

    env_free(&env);
}

/* (T5) before any frame is captured, frame_ready is 0 even for non-zero last_frame, and waiters time out. */
static void test_frame_ready_requires_have_frame(void)
{
    puts("t5_frame_ready_requires_have_frame");
    struct test_env env;
    struct bridge_core c;
    struct bridge_wait_result out[BRIDGE_MAX_WAITERS];

    env_init(&env);
    host_init_header(env.shm);
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);

    CHECK(bridge_core_frame_ready(&c, 7u) == 0);
    CHECK(bridge_core_frame_ready(&c, 0u) == 0);

    env.clk_ns = MS(1);
    CHECK(bridge_core_wait_add(&c, 501u, 7u, MS(10)) == 0);

    env.clk_ns = MS(10) - 1u;
    CHECK(bridge_core_wait_collect(&c, out, BRIDGE_MAX_WAITERS) == 0u);
    CHECK(c.wait_timeouts == 0u);

    env.clk_ns = MS(10);
    size_t n = bridge_core_wait_collect(&c, out, BRIDGE_MAX_WAITERS);
    CHECK(n == 1u);
    CHECK(out[0].id == 501u && out[0].last_frame == 7u && out[0].action == BRIDGE_WAIT_TIMEOUT);
    CHECK(c.wait_timeouts == 1u);

    env_free(&env);
}

/* (T6) fill_wait_resp with last_frame == 0 reports skipped_since_last == 0 even when frame_no > 1. */
static void test_fill_wait_resp_zero_last_frame(void)
{
    puts("t6_fill_wait_resp_zero_last_frame");
    struct test_env env;
    struct bridge_core c;
    struct tether_wait_resp resp;

    env_init(&env);
    host_init_header(env.shm);
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);

    struct tether_hdr *hdr = tether_hdr_at(env.shm);
    struct tether_state s5 = make_state(MS(10), 5.0f);
    *tether_state_at(env.shm) = s5;
    hdr->host_seq = 10u; /* frame 5 */
    env.clk_ns = MS(10);
    CHECK(bridge_core_poll(&c) == 1);
    CHECK(c.last_frame_no == 5u);

    bridge_core_fill_wait_resp(&c, 0u, &resp);
    CHECK(resp.frame_no == 5u);
    CHECK(resp.skipped_since_last == 0u);
    CHECK(resp.captured_mono_ns == MS(10));
    CHECK(memcmp(&resp.state, &s5, sizeof s5) == 0);

    env_free(&env);
}

/* (T7) wait_collect respects its max output bound and leaves remaining ready waiters queued. */
static void test_wait_collect_respects_max(void)
{
    puts("t7_wait_collect_respects_max");
    struct test_env env;
    struct bridge_core c;
    struct bridge_wait_result out[4];

    env_init(&env);
    host_init_header(env.shm);
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);

    env.clk_ns = MS(1);
    CHECK(bridge_core_wait_add(&c, 701u, 0u, MS(100)) == 0);
    CHECK(bridge_core_wait_add(&c, 702u, 0u, MS(100)) == 0);
    CHECK(bridge_core_wait_add(&c, 703u, 0u, MS(100)) == 0);

    struct tether_state s1 = make_state(MS(2), 1.0f);
    host_write_state(env.shm, &s1);
    env.clk_ns = MS(2);
    CHECK(bridge_core_poll(&c) == 1);

    memset(out, 0, sizeof out);
    out[2].id = 0xCAFEu;
    size_t n1 = bridge_core_wait_collect(&c, out, 2u);
    CHECK(n1 == 2u);
    CHECK(out[2].id == 0xCAFEu);
    CHECK(out[0].action == BRIDGE_WAIT_REPLY && out[1].action == BRIDGE_WAIT_REPLY);
    CHECK(out[0].id != out[1].id);

    struct bridge_wait_result out2[4];
    memset(out2, 0, sizeof out2);
    size_t n2 = bridge_core_wait_collect(&c, out2, 4u);
    CHECK(n2 == 1u);
    CHECK(out2[0].action == BRIDGE_WAIT_REPLY);
    CHECK(out2[0].id != out[0].id && out2[0].id != out[1].id);

    /* All three IDs {701, 702, 703} returned once each. */
    uint64_t sum = out[0].id + out[1].id + out2[0].id;
    CHECK(sum == 701u + 702u + 703u);
    CHECK((out[0].id == 701u || out[0].id == 702u || out[0].id == 703u) &&
          (out[1].id == 701u || out[1].id == 702u || out[1].id == 703u) &&
          (out2[0].id == 701u || out2[0].id == 702u || out2[0].id == 703u));

    /* Nothing left queued. */
    CHECK(bridge_core_wait_collect(&c, out2, 4u) == 0u);

    env_free(&env);
}

/* (T8) put_cmd clears caller-supplied reserved0 before writing to shared memory. */
static void test_put_cmd_zeros_reserved0(void)
{
    puts("t8_put_cmd_zeros_reserved0");
    struct test_env env;
    struct bridge_core c;

    env_init(&env);
    host_init_header(env.shm);
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);

    env.clk_ns = MS(5);
    struct tether_cmd cmd;
    memset(&cmd, 0, sizeof cmd);
    cmd.guest_mono_ns = MS(5);
    cmd.motor[0] = 0.25f;
    cmd.heartbeat = 42u;
    cmd.reserved0 = 0xDEADBEEFu;

    CHECK(bridge_core_put_cmd(&c, &cmd) == 0);

    struct tether_hdr *hdr = tether_hdr_at(env.shm);
    struct tether_cmd got;
    uint64_t gseq = 0u;
    CHECK(tether_seq_read(&hdr->guest_seq, &got, tether_cmd_at(env.shm), sizeof got, &gseq) == 0);
    CHECK(got.reserved0 == 0u);
    CHECK(got.heartbeat == 42u);

    env_free(&env);
}

/* (T9) free-space check accounts for the trailing '\n' byte (free == len must fail with -EAGAIN). */
static void test_evring_free_space_newline_byte(void)
{
    puts("t9_evring_free_space_newline_byte");
    struct test_env env;
    struct bridge_core c;

    env_init(&env);
    host_init_header(env.shm);
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);

    struct tether_evring *ev = tether_evring_at(env.shm);
    const char *msg = "0123456789"; /* len = 10, needs 11 bytes including '\n' */
    size_t len = strlen(msg);
    ev->tail = 0u;
    ev->head = TETHER_EVRING_SIZE - (uint32_t)len; /* free == len (1 byte short) */
    uint32_t head_before = ev->head;

    CHECK(bridge_core_event(&c, msg, len) == -EAGAIN);
    CHECK(ev->head == head_before);
    CHECK(c.evring_drops == 1u);

    env_free(&env);
}

/* (T10) bridge_core_event resets a ring corrupted at run time (head - tail > TETHER_EVRING_SIZE). */
static void test_evring_runtime_corrupt_reset(void)
{
    puts("t10_evring_runtime_corrupt_reset");
    struct test_env env;
    struct bridge_core c;
    char line[128];

    env_init(&env);
    host_init_header(env.shm);
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);
    CHECK(c.evring_resets == 0u);

    struct tether_evring *ev = tether_evring_at(env.shm);
    /* Corrupt tail at run time so (uint32_t)(head - tail) > TETHER_EVRING_SIZE. */
    uint32_t bad_tail = 1234u;
    ev->tail = bad_tail;

    const char *msg = "{\"event\":\"recovered\"}";
    size_t len = strlen(msg);
    CHECK(bridge_core_event(&c, msg, len) == 0);
    CHECK(c.evring_resets == 1u);
    CHECK(ev->head == (uint32_t)(bad_tail + (uint32_t)len + 1u));
    CHECK(ev->tail == bad_tail);

    /* Record sits directly at bad_tail in ev->buf and reads back cleanly. */
    CHECK(memcmp(&ev->buf[bad_tail % TETHER_EVRING_SIZE], msg, len) == 0);
    CHECK(ev->buf[(bad_tail + (uint32_t)len) % TETHER_EVRING_SIZE] == (uint8_t)'\n');
    size_t got_len = host_evring_read_line(env.shm, line, sizeof line);
    CHECK(got_len == len + 1u);
    CHECK(strncmp(line, msg, len) == 0 && line[len] == '\n');

    env_free(&env);
}

/* (T11) bridge_core_stats maps every counter and histogram bin to its exact tether_stats field. */
static void test_stats_all_fields_distinct(void)
{
    puts("t11_stats_all_fields_distinct");
    struct test_env env;
    struct bridge_core c;
    struct tether_stats st;

    env_init(&env);
    CHECK(bridge_core_init(&c, env.shm, TETHER_SHM_MIN, fake_now_ns, &env) == 0);

    c.host_present = 1;
    c.ticks = 101u;
    c.frames = 102u;
    c.skipped = 103u;
    c.busy = 104u;
    c.host_restarts = 105u;
    c.no_host_ticks = 106u;
    c.wait_timeouts = 107u;
    c.cmds = 108u;
    c.evring_drops = 109u;
    c.evring_resets = 110u;
    c.last_frame_no = 111u;
    c.interarrival_max_ns = 112u;
    c.tick_late_max_ns = 113u;
    for (size_t i = 0u; i < TETHER_INTERARRIVAL_BINS; i++) {
        c.interarrival_hist[i] = 200u + (uint64_t)i;
    }

    memset(&st, 0xAA, sizeof st);
    bridge_core_stats(&c, &st);

    CHECK(st.version == TETHER_STATS_VERSION);
    CHECK(st.mode == TETHER_MODE_POLLING);
    CHECK(st.host_present == 1u);
    CHECK(st.reserved == 0u);
    CHECK(st.ticks == 101u);
    CHECK(st.frames == 102u);
    CHECK(st.skipped == 103u);
    CHECK(st.busy == 104u);
    CHECK(st.host_restarts == 105u);
    CHECK(st.no_host_ticks == 106u);
    CHECK(st.wait_timeouts == 107u);
    CHECK(st.cmds == 108u);
    CHECK(st.evring_drops == 109u);
    CHECK(st.evring_resets == 110u);
    CHECK(st.last_frame_no == 111u);
    CHECK(st.interarrival_max_ns == 112u);
    CHECK(st.tick_late_max_ns == 113u);
    for (size_t i = 0u; i < TETHER_INTERARRIVAL_BINS; i++) {
        CHECK(st.interarrival_hist[i] == 200u + (uint64_t)i);
    }

    env_free(&env);
}

int main(void)
{
    test_no_magic_and_init();
    test_capture_once_and_snapshot();
    test_frame_skip();
    test_odd_seq_busy();
    test_host_restart();
    test_interarrival();
    test_waiters();
    test_put_cmd_and_odd_repair();
    test_set_flags();
    test_evring();
    test_sync_and_stats();
    test_evring_init_exact_full();
    test_poll_wrong_magic();
    test_host_restart_zero_clears_have_frame();
    test_host_restart_wakes_higher_last_frame();
    test_frame_ready_requires_have_frame();
    test_fill_wait_resp_zero_last_frame();
    test_wait_collect_respects_max();
    test_put_cmd_zeros_reserved0();
    test_evring_free_space_newline_byte();
    test_evring_runtime_corrupt_reset();
    test_stats_all_fields_distinct();

    printf("%d checks, %d failures\n", checks, failures);
    return failures == 0 ? 0 : 1;
}
