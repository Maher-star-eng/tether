/*
 * shm-pingpong: guest side of kill test (b). Every period it reads the host's state frame from
 * ivshmem BAR2 (seqlock) and answers with a command frame. Prints a JSON summary at the end.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Kill-test meaning of cmd.heartbeat: the host frame number this cycle saw (host_seq / 2),
 * so the host can measure the echo latency. flightctl will use the field as a plain heartbeat.
 *
 * Per-cycle frame delta (phase-slip check): d = (host frame number read this cycle) - (last frame
 * number seen), kept for every cycle in an array allocated and touched before the loop. A cycle
 * whose seqlock read gave up ("busy") and cycles before the first frame have no d; they are counted
 * apart and are neither a repeat (d = 0) nor a skip (d >= 2).
 *
 * No heap allocation and no printing inside the loop.
 *
 * Data-driven mode (-d POLL_US): the loop wakes every POLL_US, looks at host_seq and answers only
 * when a new frame is there (polled "data ready"; there is no interrupt with ivshmem-plain). -p is
 * then the expected period of the host's frames: when none arrives for two periods since the last
 * frame or the last miss, a deadline miss is counted, nothing is answered and the wait goes on.
 *
 * Usage: shm-pingpong [-s SECONDS] [-p PERIOD_US] [-d POLL_US] [-r FIFO_PRIORITY]
 */
#include <errno.h>
#include <inttypes.h>
#include <pthread.h>
#include <sched.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include "dsummary.h"
#include "pcimap.h"
#include "tether_bridge.h"

#define IVSHMEM_VID 0x1af4u
#define IVSHMEM_DID 0x1110u
#define IVSHMEM_SHM_BAR 2

#define HIST_BUCKET_NS 10000ull   /* 10 us */
#define HIST_BUCKETS   1000       /* 0 .. 10 ms, plus overflow */

static uint64_t hist[HIST_BUCKETS + 1];

static uint64_t ts_ns(const struct timespec *t)
{
    return (uint64_t)t->tv_sec * 1000000000ull + (uint64_t)t->tv_nsec;
}

static uint64_t mono_ns(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return ts_ns(&t);
}

static void ts_add_ns(struct timespec *t, uint64_t ns)
{
    uint64_t v = ts_ns(t) + ns;
    t->tv_sec = (time_t)(v / 1000000000ull);
    t->tv_nsec = (long)(v % 1000000000ull);
}

/* Upper edge of the bucket that holds the p-th percentile (0 < p <= 100). */
static uint64_t hist_percentile_ns(uint64_t total, double p)
{
    uint64_t want = (uint64_t)((double)total * p / 100.0 + 0.999999);
    uint64_t seen = 0;
    for (int i = 0; i <= HIST_BUCKETS; i++) {
        seen += hist[i];
        if (seen >= want && want > 0) {
            return (uint64_t)(i + 1) * HIST_BUCKET_NS;
        }
    }
    return (uint64_t)(HIST_BUCKETS + 1) * HIST_BUCKET_NS;
}

static int parse_u(const char *s, unsigned long lo, unsigned long hi, unsigned long *out)
{
    char *end = NULL;
    errno = 0;
    unsigned long v = strtoul(s, &end, 0);
    if (errno != 0 || end == s || *end != '\0' || v < lo || v > hi) {
        return -1;
    }
    *out = v;
    return 0;
}

int main(int argc, char **argv)
{
    unsigned long seconds = 60, period_us = 1000, poll_us = 0, prio = 0;
    int opt;
    while ((opt = getopt(argc, argv, "s:p:d:r:")) != -1) {
        int bad = 0;
        switch (opt) {
        case 's': bad = parse_u(optarg, 1, 86400, &seconds); break;
        case 'p': bad = parse_u(optarg, 100, 1000000, &period_us); break;
        case 'd': bad = parse_u(optarg, 100, 1000000, &poll_us); break;
        case 'r': bad = parse_u(optarg, 1, 255, &prio); break;
        default:  bad = -1; break;
        }
        if (bad) {
            fprintf(stderr, "usage: %s [-s SECONDS] [-p PERIOD_US] [-d POLL_US] [-r FIFO_PRIORITY]\n",
                    argv[0]);
            return 2;
        }
    }

    if (prio != 0) {
        struct sched_param sp;
        memset(&sp, 0, sizeof sp);
        sp.sched_priority = (int)prio;
        int rc = pthread_setschedparam(pthread_self(), SCHED_FIFO, &sp);
        if (rc != 0) {
            fprintf(stderr, "shm-pingpong: SCHED_FIFO %lu: %s\n", prio, strerror(rc));
            return 1;
        }
    }

    struct pcimap m;
    if (pcimap_open(&m, IVSHMEM_VID, IVSHMEM_DID, IVSHMEM_SHM_BAR, TETHER_SHM_MIN, 0) != 0) {
        return 1;
    }
    void *base = m.ptr;
    struct tether_hdr *h = tether_hdr_at(base);
    if (h->magic != TETHER_MAGIC || h->version != TETHER_ABI_VERSION) {
        fprintf(stderr, "shm-pingpong: no bridge header (magic 0x%08x, version %u); "
                "start the host side first\n", h->magic, h->version);
        pcimap_close(&m);
        return 1;
    }

    /* The loop wakes every period; in data-driven mode every poll interval. */
    const unsigned long wake_us = poll_us != 0 ? poll_us : period_us;
    const uint64_t wake_ns = (uint64_t)wake_us * 1000ull;
    const uint64_t cycles = (uint64_t)seconds * 1000000ull / wake_us;
    const uint64_t timeout_ns = poll_us != 0 ? 2ull * period_us * 1000ull : 0;
    uint64_t frames = 0, missed = 0, busy = 0, last_seq = 0, max_late = 0;
    uint64_t deadline_misses = 0, wait_since = 0;
    struct tether_cmd cmd;
    memset(&cmd, 0, sizeof cmd);

    uint8_t *delta = malloc((size_t)cycles);
    if (delta == NULL) {
        fprintf(stderr, "shm-pingpong: cannot allocate %" PRIu64 " bytes\n", cycles);
        pcimap_close(&m);
        return 1;
    }
    memset(delta, (int)D_NONE, (size_t)cycles); /* also touches every page before the loop */
    uint64_t done = 0;

    struct timespec next;
    clock_gettime(CLOCK_MONOTONIC, &next);
    const uint64_t t_start = ts_ns(&next);

    for (uint64_t c = 0; c < cycles; c++) {
        ts_add_ns(&next, wake_ns);
        int rc;
        while ((rc = clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &next, NULL)) == EINTR) {
        }
        if (rc != 0) {
            fprintf(stderr, "shm-pingpong: clock_nanosleep: %s\n", strerror(rc));
            break;
        }
        uint64_t now = mono_ns();
        uint64_t late = now > ts_ns(&next) ? now - ts_ns(&next) : 0;
        uint64_t b = late / HIST_BUCKET_NS;
        hist[b > HIST_BUCKETS ? HIST_BUCKETS : b]++;
        if (late > max_late) {
            max_late = late;
        }

        struct tether_state st;
        uint64_t seq = 0;
        int fresh = 0;
        if (tether_seq_read(&h->host_seq, &st, tether_state_at(base), sizeof st, &seq) != 0) {
            busy++;
            delta[c] = D_BUSY;
        } else {
            if (last_seq != 0 && seq >= last_seq) {
                uint64_t d = (seq - last_seq) / 2u;
                delta[c] = (uint8_t)(d > D_MAX ? D_MAX : d);
            }
            if (seq != last_seq) {
                if (last_seq != 0 && seq > last_seq + 2u) {
                    missed += (seq - last_seq) / 2u - 1u;
                }
                frames++;
                last_seq = seq;
                fresh = 1;
            }
        }
        done = c + 1;

        if (poll_us != 0) {
            if (fresh) {
                wait_since = now;
            } else {
                if (frames != 0 && now - wait_since >= timeout_ns) {
                    deadline_misses++;
                    wait_since = now;
                }
                continue; /* nothing new: nothing to compute or answer */
            }
        }

        cmd.guest_mono_ns = now;
        cmd.heartbeat = (uint32_t)(last_seq / 2u);
        tether_seq_write(&h->guest_seq, tether_cmd_at(base), &cmd, sizeof cmd);
    }

    const uint64_t elapsed = mono_ns() - t_start;
    struct d_summary ds;
    summarise_d(delta, done, &ds);
    printf("{\"tool\":\"shm-pingpong\",\"label\":\"QEMU/KVM guest\",\"period_us\":%lu,"
           "\"cycles\":%" PRIu64 ",\"elapsed_ns\":%" PRIu64 ",\"host_frames_seen\":%" PRIu64 ","
           "\"host_frames_missed\":%" PRIu64 ",\"seq_read_busy\":%" PRIu64 ","
           "\"wake_late_p50_ns_le\":%" PRIu64 ",\"wake_late_p99_ns_le\":%" PRIu64 ","
           "\"wake_late_p999_ns_le\":%" PRIu64 ",\"wake_late_max_ns\":%" PRIu64 ","
           "\"d_hist\":{\"0\":%" PRIu64 ",\"1\":%" PRIu64 ",\"2\":%" PRIu64 ",\"3\":%" PRIu64
           ",\"ge4\":%" PRIu64 "},\"d_busy\":%" PRIu64 ",\"d_none\":%" PRIu64 ","
           "\"skip_cycles\":%" PRIu64 ",\"skip_cycles_next_to_repeat\":%" PRIu64 ","
           "\"poll_us\":%lu,\"timeout_us\":%" PRIu64 ",\"deadline_misses\":%" PRIu64 "}\n",
           period_us, cycles, elapsed, frames, missed, busy,
           hist_percentile_ns(cycles, 50.0), hist_percentile_ns(cycles, 99.0),
           hist_percentile_ns(cycles, 99.9), max_late,
           ds.hist[0], ds.hist[1], ds.hist[2], ds.hist[3], ds.hist[4], ds.busy, ds.none,
           ds.skips, ds.skips_next_to_repeat, poll_us, timeout_ns / 1000u, deadline_misses);

    free(delta);
    pcimap_close(&m);
    return 0;
}
