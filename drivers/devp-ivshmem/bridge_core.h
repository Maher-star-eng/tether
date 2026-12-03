/*
 * bridge_core: portable core for devp-ivshmem (no QNX headers; host-testable).
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Design (docs/decisions.md GATE-01):
 *   - The host publishes a state frame every 2 ms (500 Hz) under hdr.host_seq; frame number =
 *     host_seq / 2. The host never waits for the guest.
 *   - The guest polls host_seq every 1 ms (the QNX tick) and captures a snapshot only when a
 *     new frame arrives ("data-ready by polling", since ivshmem-plain has no interrupt).
 *   - The guest never writes magic/version or resets counters (BRIDGE-02); only the guest writes
 *     hdr.guest_seq, hdr.flags, sync.guest_mono_ns, and evring.head.
 *   - The driver does not validate actuator commands; the host ESC validates (BRIDGE-03).
 *
 * Event ring protocol (BRIDGE-04, struct tether_evring in include/tether_bridge.h):
 *   - head (guest-written) and tail (host-written) are free-running uint32_t BYTE counters.
 *   - used bytes = (uint32_t)(head - tail) (modulo 2^32), always <= TETHER_EVRING_SIZE (64 KiB).
 *   - Byte at logical offset k resides at buf[k % TETHER_EVRING_SIZE].
 *   - Producer (guest): loads tail with __ATOMIC_ACQUIRE, checks free = TETHER_EVRING_SIZE - used
 *     >= len + 1, copies the complete record (text + '\n', wrapping at TETHER_EVRING_SIZE), then
 *     publishes head + len + 1 with __ATOMIC_RELEASE. A record is written whole or not at all.
 *   - Consumer (host): loads head with acquire semantics, reads up to head, then stores new tail.
 */
#ifndef BRIDGE_CORE_H
#define BRIDGE_CORE_H

#include <stddef.h>
#include <stdint.h>

#include "tether_bridge.h"
#include "tether_devctl.h"

#define BRIDGE_MAX_WAITERS   8u
#define BRIDGE_EVENT_MAX_LEN 511u  /* + 1 byte '\n' <= TETHER_EVENT_MAX_BYTES (512) */

enum bridge_wait_action {
    BRIDGE_WAIT_REPLY   = 1,
    BRIDGE_WAIT_TIMEOUT = 2,
};

struct bridge_waiter {
    int      active;
    uint64_t id;
    uint64_t last_frame;
    uint64_t deadline_ns;
};

struct bridge_wait_result {
    uint64_t                id;
    uint64_t                last_frame;
    enum bridge_wait_action action;
};

struct bridge_core {
    void     *shm;
    size_t    shm_len;
    uint64_t (*now_ns)(void *ctx);
    void     *clk_ctx;

    int                 host_present;
    int                 have_frame;
    uint64_t            last_host_seq;
    uint64_t            last_frame_no;
    uint64_t            last_capture_ns;
    struct tether_state last_state;

    uint64_t ticks;
    uint64_t frames;
    uint64_t skipped;
    uint64_t busy;
    uint64_t host_restarts;
    uint64_t no_host_ticks;
    uint64_t wait_timeouts;
    uint64_t cmds;
    uint64_t evring_drops;
    uint64_t evring_resets;
    uint64_t interarrival_max_ns;
    uint64_t tick_late_max_ns;
    uint64_t interarrival_hist[TETHER_INTERARRIVAL_BINS];

    struct bridge_waiter waiters[BRIDGE_MAX_WAITERS];
};

/*
 * Initialises bridge state on an already-mapped shared-memory buffer.
 * Returns -EINVAL if shm_len < TETHER_SHM_MIN or any required pointer is NULL.
 * Does NOT write magic, version, or host_seq (BRIDGE-02).
 * Repairs an odd guest_seq left by a prior crash by adding 1 (making it even).
 * Validates evring head/tail; if (head - tail) > TETHER_EVRING_SIZE, sets head = tail and
 * increments evring_resets.
 */
int bridge_core_init(struct bridge_core *c, void *shm, size_t shm_len,
                     uint64_t (*now_ns)(void *ctx), void *clk_ctx);

/*
 * Called on every 1 ms guest tick. Updates sync.guest_mono_ns and ticks unconditionally.
 * Returns 1 if a new host frame was captured, 0 if not (no host, unchanged seq, busy, or host
 * reset back to seq 0), or a negative errno value.
 */
int bridge_core_poll(struct bridge_core *c);

/* Records tick wake-up lateness into tick_late_max_ns. */
void bridge_core_record_tick_late(struct bridge_core *c, uint64_t late_ns);

/*
 * Returns 1 if a cached frame whose number differs from last_frame is available, else 0.
 * Frame numbers restart from 1 after a host restart, so != ensures a caller holding an older,
 * higher frame number gets the new frame immediately.
 */
int bridge_core_frame_ready(const struct bridge_core *c, uint64_t last_frame);

/* Fills *out from the latest cached frame for a caller whose previous frame was last_frame. */
void bridge_core_fill_wait_resp(const struct bridge_core *c, uint64_t last_frame,
                                struct tether_wait_resp *out);

/*
 * Waiter table management for blocking TETHER_WAIT_FRAME.
 * wait_add returns 0, -EAGAIN if the table is full, -EEXIST if id is already queued, or -EINVAL.
 * wait_remove returns 0 if removed, -ENOENT if not found, or -EINVAL.
 * wait_collect pops ready waiters (have_frame && last_frame_no != last_frame -> REPLY) and
 * expired waiters (now >= deadline_ns -> TIMEOUT, counted in wait_timeouts) up to max entries.
 */
int    bridge_core_wait_add(struct bridge_core *c, uint64_t id, uint64_t last_frame,
                            uint64_t deadline_ns);
int    bridge_core_wait_remove(struct bridge_core *c, uint64_t id);
size_t bridge_core_wait_collect(struct bridge_core *c, struct bridge_wait_result *out, size_t max);

/*
 * Writes a seqlocked actuator command to BAR2 under hdr.guest_seq and counts cmds.
 * Stamps guest_mono_ns with now_ns() if cmd->guest_mono_ns == 0. No command validation
 * (the host ESC validates; BRIDGE-03).
 */
int bridge_core_put_cmd(struct bridge_core *c, const struct tether_cmd *cmd);

/*
 * Stores hdr.flags atomically. Only TETHER_FLAG_SAFE_STATE_REQ (bit 0) is permitted; any other
 * bit returns -EINVAL without modifying hdr.flags (BRIDGE-02).
 */
int bridge_core_set_flags(struct bridge_core *c, uint32_t flags);

/*
 * Appends one record (text + '\n') to the event ring following BRIDGE-04.
 * Returns -EINVAL if len == 0, len > BRIDGE_EVENT_MAX_LEN (511), or text contains '\n'.
 * Returns -EAGAIN (counting evring_drops, writing nothing) if free space < len + 1.
 */
int bridge_core_event(struct bridge_core *c, const char *text, size_t len);

/* Fills *out with a snapshot of driver statistics. */
void bridge_core_stats(const struct bridge_core *c, struct tether_stats *out);

#endif /* BRIDGE_CORE_H */
