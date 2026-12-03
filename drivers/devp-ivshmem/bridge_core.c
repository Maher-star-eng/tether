/*
 * bridge_core: portable core for devp-ivshmem (see bridge_core.h).
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 */
#include "bridge_core.h"

#include <errno.h>
#include <string.h>

int bridge_core_init(struct bridge_core *c, void *shm, size_t shm_len,
                     uint64_t (*now_ns)(void *ctx), void *clk_ctx)
{
    if (c == NULL || shm == NULL || now_ns == NULL || shm_len < TETHER_SHM_MIN) {
        return -EINVAL;
    }

    memset(c, 0, sizeof *c);
    c->shm = shm;
    c->shm_len = shm_len;
    c->now_ns = now_ns;
    c->clk_ctx = clk_ctx;

    /*
     * Do NOT touch magic, version, host_seq, or flags: the host owns magic/version/host_seq
     * and the guest must never reset counters (BRIDGE-02). Only repair an odd guest_seq left
     * behind if a previous guest crashed mid-write.
     */
    struct tether_hdr *hdr = tether_hdr_at(shm);
    uint64_t gseq = __atomic_load_n(&hdr->guest_seq, __ATOMIC_RELAXED);
    if ((gseq & 1u) != 0u) {
        __atomic_store_n(&hdr->guest_seq, gseq + 1u, __ATOMIC_RELEASE);
    }

    /* Continue from existing evring head; reset only if (head - tail) is out of range (BRIDGE-04). */
    struct tether_evring *ev = tether_evring_at(shm);
    uint32_t head = __atomic_load_n(&ev->head, __ATOMIC_RELAXED);
    uint32_t tail = __atomic_load_n(&ev->tail, __ATOMIC_ACQUIRE);
    if ((uint32_t)(head - tail) > TETHER_EVRING_SIZE) {
        __atomic_store_n(&ev->head, tail, __ATOMIC_RELEASE);
        c->evring_resets++;
    }

    return 0;
}

int bridge_core_poll(struct bridge_core *c)
{
    if (c == NULL || c->shm == NULL || c->now_ns == NULL) {
        return -EINVAL;
    }

    uint64_t now = c->now_ns(c->clk_ctx);

    /* Publish guest monotonic time on every tick (single aligned 64-bit atomic store). */
    struct tether_sync *sync = tether_sync_at(c->shm);
    __atomic_store_n(&sync->guest_mono_ns, now, __ATOMIC_RELEASE);
    c->ticks++;

    struct tether_hdr *hdr = tether_hdr_at(c->shm);
    uint32_t magic = __atomic_load_n(&hdr->magic, __ATOMIC_ACQUIRE);
    uint32_t version = __atomic_load_n(&hdr->version, __ATOMIC_ACQUIRE);
    if (magic != TETHER_MAGIC || version != TETHER_ABI_VERSION) {
        c->host_present = 0;
        c->no_host_ticks++;
        return 0;
    }
    c->host_present = 1;

    struct tether_state st;
    uint64_t seq = 0u;
    if (tether_seq_read(&hdr->host_seq, &st, tether_state_at(c->shm), sizeof st, &seq) != 0) {
        c->busy++;
        return 0;
    }

    if (seq == c->last_host_seq) {
        return 0;
    }

    /* Host restarted if host_seq went backwards: count restart and resync without inflating skipped. */
    if (seq < c->last_host_seq) {
        c->host_restarts++;
        if (seq == 0u) {
            c->last_host_seq = 0u;
            c->last_frame_no = 0u;
            c->have_frame = 0;
            return 0;
        }
        c->last_state = st;
        c->last_host_seq = seq;
        c->last_frame_no = seq / 2u;
        c->last_capture_ns = now;
        c->have_frame = 1;
        c->frames++;
        return 1;
    }

    /* New host frame (seq > last_host_seq, even, so frame_no >= 1). */
    uint64_t frame_no = seq / 2u;
    if (c->have_frame) {
        uint64_t jump = frame_no - c->last_frame_no;
        if (jump > 1u) {
            c->skipped += jump - 1u;
        }
        if (now >= c->last_capture_ns) {
            uint64_t dt = now - c->last_capture_ns;
            uint64_t bin = dt / TETHER_INTERARRIVAL_BIN_NS;
            if (bin >= TETHER_INTERARRIVAL_BINS) {
                bin = TETHER_INTERARRIVAL_BINS - 1u;
            }
            c->interarrival_hist[bin]++;
            if (dt > c->interarrival_max_ns) {
                c->interarrival_max_ns = dt;
            }
        }
    }

    c->last_state = st;
    c->last_host_seq = seq;
    c->last_frame_no = frame_no;
    c->last_capture_ns = now;
    c->have_frame = 1;
    c->frames++;
    return 1;
}

void bridge_core_record_tick_late(struct bridge_core *c, uint64_t late_ns)
{
    if (c == NULL) {
        return;
    }
    if (late_ns > c->tick_late_max_ns) {
        c->tick_late_max_ns = late_ns;
    }
}

int bridge_core_frame_ready(const struct bridge_core *c, uint64_t last_frame)
{
    if (c == NULL || !c->have_frame) {
        return 0;
    }
    return (c->last_frame_no != last_frame) ? 1 : 0;
}

void bridge_core_fill_wait_resp(const struct bridge_core *c, uint64_t last_frame,
                                struct tether_wait_resp *out)
{
    if (c == NULL || out == NULL) {
        return;
    }
    memset(out, 0, sizeof *out);
    out->frame_no = c->last_frame_no;
    if (last_frame != 0u && c->last_frame_no > last_frame &&
        (c->last_frame_no - last_frame) > 1u) {
        out->skipped_since_last = (c->last_frame_no - last_frame) - 1u;
    } else {
        out->skipped_since_last = 0u;
    }
    out->captured_mono_ns = c->last_capture_ns;
    out->state = c->last_state;
}

int bridge_core_wait_add(struct bridge_core *c, uint64_t id, uint64_t last_frame,
                         uint64_t deadline_ns)
{
    if (c == NULL) {
        return -EINVAL;
    }

    size_t free_idx = BRIDGE_MAX_WAITERS;
    for (size_t i = 0u; i < BRIDGE_MAX_WAITERS; i++) {
        if (c->waiters[i].active) {
            if (c->waiters[i].id == id) {
                return -EEXIST;
            }
        } else if (free_idx == BRIDGE_MAX_WAITERS) {
            free_idx = i;
        }
    }

    if (free_idx == BRIDGE_MAX_WAITERS) {
        return -EAGAIN;
    }

    c->waiters[free_idx].active = 1;
    c->waiters[free_idx].id = id;
    c->waiters[free_idx].last_frame = last_frame;
    c->waiters[free_idx].deadline_ns = deadline_ns;
    return 0;
}

int bridge_core_wait_remove(struct bridge_core *c, uint64_t id)
{
    if (c == NULL) {
        return -EINVAL;
    }
    for (size_t i = 0u; i < BRIDGE_MAX_WAITERS; i++) {
        if (c->waiters[i].active && c->waiters[i].id == id) {
            c->waiters[i].active = 0;
            return 0;
        }
    }
    return -ENOENT;
}

size_t bridge_core_wait_collect(struct bridge_core *c, struct bridge_wait_result *out, size_t max)
{
    if (c == NULL || c->now_ns == NULL || out == NULL || max == 0u) {
        return 0u;
    }

    uint64_t now = c->now_ns(c->clk_ctx);
    size_t count = 0u;

    for (size_t i = 0u; i < BRIDGE_MAX_WAITERS && count < max; i++) {
        if (!c->waiters[i].active) {
            continue;
        }
        if (c->have_frame && c->last_frame_no != c->waiters[i].last_frame) {
            out[count].id = c->waiters[i].id;
            out[count].last_frame = c->waiters[i].last_frame;
            out[count].action = BRIDGE_WAIT_REPLY;
            c->waiters[i].active = 0;
            count++;
        } else if (now >= c->waiters[i].deadline_ns) {
            out[count].id = c->waiters[i].id;
            out[count].last_frame = c->waiters[i].last_frame;
            out[count].action = BRIDGE_WAIT_TIMEOUT;
            c->waiters[i].active = 0;
            c->wait_timeouts++;
            count++;
        }
    }
    return count;
}

int bridge_core_put_cmd(struct bridge_core *c, const struct tether_cmd *cmd)
{
    if (c == NULL || c->shm == NULL || c->now_ns == NULL || cmd == NULL) {
        return -EINVAL;
    }

    /* No actuator range validation here: the host ESC validates every command (BRIDGE-03). */
    struct tether_cmd copy = *cmd;
    copy.reserved0 = 0u;
    if (copy.guest_mono_ns == 0u) {
        copy.guest_mono_ns = c->now_ns(c->clk_ctx);
    }

    struct tether_hdr *hdr = tether_hdr_at(c->shm);
    tether_seq_write(&hdr->guest_seq, tether_cmd_at(c->shm), &copy, sizeof copy);
    c->cmds++;
    return 0;
}

int bridge_core_set_flags(struct bridge_core *c, uint32_t flags)
{
    if (c == NULL || c->shm == NULL) {
        return -EINVAL;
    }
    if ((flags & ~TETHER_FLAG_SAFE_STATE_REQ) != 0u) {
        return -EINVAL;
    }

    /* Guest is the sole writer of hdr.flags (BRIDGE-02). */
    struct tether_hdr *hdr = tether_hdr_at(c->shm);
    __atomic_store_n(&hdr->flags, flags, __ATOMIC_RELEASE);
    return 0;
}

int bridge_core_event(struct bridge_core *c, const char *text, size_t len)
{
    if (c == NULL || c->shm == NULL || text == NULL) {
        return -EINVAL;
    }
    if (len == 0u || len > BRIDGE_EVENT_MAX_LEN) {
        return -EINVAL;
    }
    if (memchr(text, '\n', len) != NULL) {
        return -EINVAL;
    }

    struct tether_evring *ev = tether_evring_at(c->shm);
    uint32_t head = __atomic_load_n(&ev->head, __ATOMIC_RELAXED);
    uint32_t tail = __atomic_load_n(&ev->tail, __ATOMIC_ACQUIRE);
    uint32_t used = (uint32_t)(head - tail);
    if (used > TETHER_EVRING_SIZE) {
        head = tail;
        __atomic_store_n(&ev->head, head, __ATOMIC_RELEASE);
        c->evring_resets++;
        used = 0u;
    }

    uint32_t rec_len = (uint32_t)(len + 1u);
    uint32_t free_bytes = TETHER_EVRING_SIZE - used;
    if (free_bytes < rec_len) {
        c->evring_drops++;
        return -EAGAIN;
    }

    /* Copy whole record (with wrap-around) before publishing head with RELEASE (BRIDGE-04). */
    uint32_t pos = head % TETHER_EVRING_SIZE;
    uint32_t first = TETHER_EVRING_SIZE - pos;
    if (first >= (uint32_t)len) {
        memcpy(&ev->buf[pos], text, len);
    } else {
        memcpy(&ev->buf[pos], text, first);
        memcpy(&ev->buf[0], text + first, len - first);
    }
    uint32_t nl_pos = (uint32_t)(head + (uint32_t)len) % TETHER_EVRING_SIZE;
    ev->buf[nl_pos] = (uint8_t)'\n';

    __atomic_store_n(&ev->head, (uint32_t)(head + rec_len), __ATOMIC_RELEASE);
    return 0;
}

void bridge_core_stats(const struct bridge_core *c, struct tether_stats *out)
{
    if (c == NULL || out == NULL) {
        return;
    }

    memset(out, 0, sizeof *out);
    out->version = TETHER_STATS_VERSION;
    out->mode = TETHER_MODE_POLLING;
    out->host_present = c->host_present ? 1u : 0u;
    out->reserved = 0u;
    out->ticks = c->ticks;
    out->frames = c->frames;
    out->skipped = c->skipped;
    out->busy = c->busy;
    out->host_restarts = c->host_restarts;
    out->no_host_ticks = c->no_host_ticks;
    out->wait_timeouts = c->wait_timeouts;
    out->cmds = c->cmds;
    out->evring_drops = c->evring_drops;
    out->evring_resets = c->evring_resets;
    out->last_frame_no = c->last_frame_no;
    out->interarrival_max_ns = c->interarrival_max_ns;
    out->tick_late_max_ns = c->tick_late_max_ns;
    memcpy(out->interarrival_hist, c->interarrival_hist, sizeof out->interarrival_hist);
}
