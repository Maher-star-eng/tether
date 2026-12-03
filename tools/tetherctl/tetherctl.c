/*
 * tetherctl: QNX 8.0 guest CLI for /dev/tether0 (devp-ivshmem). Prints JSON Lines.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Usage:
 *   tetherctl stats
 *   tetherctl wait [-t US]
 *   tetherctl flags safe|clear
 *   tetherctl event 'TEXT'
 *   tetherctl echo -s SEC [-r FIFO_PRIO] [-t TIMEOUT_US]
 *
 * `tetherctl echo` runs the data-driven echo loop through /dev/tether0 and works unchanged
 * against the host `tools/killtest/shm_pingpong.py --period-us 2000` (docs/decisions.md GATE-01).
 */
#include <devctl.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <pthread.h>
#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include "tether_bridge.h"
#include "tether_devctl.h"

#define GAP_BUCKET_NS 10000ull  /* 10 us */
#define GAP_BUCKETS   5000u     /* 0 .. 50 ms, plus overflow bucket */

static uint64_t g_gap_hist[GAP_BUCKETS + 1u];

static uint64_t mono_ns(void)
{
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t) != 0) {
        return 0u;
    }
    return (uint64_t)t.tv_sec * 1000000000ull + (uint64_t)t.tv_nsec;
}

static uint64_t hist_percentile_ns(uint64_t total, double p)
{
    if (total == 0u) {
        return 0u;
    }
    uint64_t want = (uint64_t)((double)total * p / 100.0 + 0.999999);
    if (want == 0u) {
        want = 1u;
    }
    uint64_t seen = 0u;
    for (size_t i = 0u; i <= GAP_BUCKETS; i++) {
        seen += g_gap_hist[i];
        if (seen >= want) {
            return (uint64_t)(i + 1u) * GAP_BUCKET_NS;
        }
    }
    return (uint64_t)(GAP_BUCKETS + 1u) * GAP_BUCKET_NS;
}

static const char *errno_name(int err)
{
    switch (err) {
    case EACCES:    return "EACCES";
    case EPERM:     return "EPERM";
    case EBADF:     return "EBADF";
    case EINVAL:    return "EINVAL";
    case ENOENT:    return "ENOENT";
    case ENODEV:    return "ENODEV";
    case ENOSYS:    return "ENOSYS";
    case EIO:       return "EIO";
    case EBUSY:     return "EBUSY";
    case EINTR:     return "EINTR";
    case ENOTTY:    return "ENOTTY";
    case ENOMEM:    return "ENOMEM";
    case EFAULT:    return "EFAULT";
    case EAGAIN:    return "EAGAIN";
    case ETIMEDOUT: return "ETIMEDOUT";
    case EROFS:     return "EROFS";
    case ENXIO:     return "ENXIO";
    default:        return "UNKNOWN";
    }
}

static void emit_error(const char *op, int err)
{
    printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"tetherctl\",\"event\":\"error\","
           "\"op\":\"%s\",\"errno\":%d,\"errno_name\":\"%s\",\"msg\":\"%s\"}\n",
           mono_ns(), op, err, errno_name(err), strerror(err));
    fflush(stdout);
}

static int open_tether(int flags, const char *op)
{
    int fd = open(TETHER_DEV_PATH, flags);
    if (fd < 0) {
        emit_error(op, errno);
        return -1;
    }
    return fd;
}

static int parse_u64(const char *s, uint64_t lo, uint64_t hi, uint64_t *out)
{
    if (s == NULL || s[0] == '\0' || s[0] == '-') {
        return -1;
    }
    char *end = NULL;
    errno = 0;
    unsigned long long v = strtoull(s, &end, 0);
    if (errno != 0 || end == s || *end != '\0' || v < lo || v > hi) {
        return -1;
    }
    *out = (uint64_t)v;
    return 0;
}

static void usage(const char *argv0)
{
    fprintf(stderr,
            "usage: %s stats | wait [-t US] | flags safe|clear | event TEXT | "
            "echo -s SEC [-r FIFO_PRIO] [-t TIMEOUT_US]\n",
            argv0);
}

static int cmd_stats(void)
{
    int fd = open_tether(O_RDONLY, "open");
    if (fd < 0) {
        return 1;
    }
    struct tether_stats st;
    memset(&st, 0, sizeof st);
    int err = devctl(fd, TETHER_GET_STATS, &st, sizeof st, NULL);
    (void)close(fd);
    if (err != EOK) {
        emit_error("stats", err);
        return 1;
    }

    printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"tetherctl\",\"event\":\"stats\","
           "\"version\":%" PRIu32 ",\"mode\":%" PRIu32 ",\"host_present\":%" PRIu32 ","
           "\"ticks\":%" PRIu64 ",\"frames\":%" PRIu64 ",\"skipped\":%" PRIu64 ","
           "\"busy\":%" PRIu64 ",\"host_restarts\":%" PRIu64 ",\"no_host_ticks\":%" PRIu64 ","
           "\"wait_timeouts\":%" PRIu64 ",\"cmds\":%" PRIu64 ",\"evring_drops\":%" PRIu64 ","
           "\"evring_resets\":%" PRIu64 ",\"last_frame_no\":%" PRIu64 ","
           "\"interarrival_max_ns\":%" PRIu64 ",\"tick_late_max_ns\":%" PRIu64 ","
           "\"interarrival_hist\":[",
           mono_ns(), st.version, st.mode, st.host_present,
           st.ticks, st.frames, st.skipped, st.busy, st.host_restarts, st.no_host_ticks,
           st.wait_timeouts, st.cmds, st.evring_drops, st.evring_resets, st.last_frame_no,
           st.interarrival_max_ns, st.tick_late_max_ns);
    for (size_t i = 0u; i < TETHER_INTERARRIVAL_BINS; i++) {
        printf("%s%" PRIu64, i == 0u ? "" : ",", st.interarrival_hist[i]);
    }
    printf("]}\n");
    fflush(stdout);
    return 0;
}

static int cmd_wait(int argc, char **argv)
{
    uint64_t timeout_us = 1000000u; /* default 1 s */
    int opt;
    while ((opt = getopt(argc - 1, argv + 1, "t:")) != -1) {
        if (opt == 't') {
            if (parse_u64(optarg, 0u, UINT32_MAX, &timeout_us) != 0) {
                usage(argv[0]);
                return 2;
            }
        } else {
            usage(argv[0]);
            return 2;
        }
    }
    if (optind != argc - 1) {
        usage(argv[0]);
        return 2;
    }

    int fd = open_tether(O_RDONLY, "open");
    if (fd < 0) {
        return 1;
    }

    union tether_wait_io io;
    memset(&io, 0, sizeof io);
    io.req.last_frame = 0u;
    io.req.timeout_us = (uint32_t)timeout_us;

    int err = devctl(fd, TETHER_WAIT_FRAME, &io, sizeof io, NULL);
    (void)close(fd);
    if (err != EOK) {
        emit_error("wait", err);
        return 1;
    }

    const struct tether_wait_resp *r = &io.resp;
    printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"tetherctl\",\"event\":\"frame\","
           "\"frame_no\":%" PRIu64 ",\"skipped_since_last\":%" PRIu64 ","
           "\"captured_mono_ns\":%" PRIu64 ",\"sim_time_ns\":%" PRIu64 ","
           "\"pos\":[%.6f,%.6f,%.6f],\"vel\":[%.6f,%.6f,%.6f],"
           "\"quat\":[%.6f,%.6f,%.6f,%.6f],\"omega\":[%.6f,%.6f,%.6f]}\n",
           mono_ns(), r->frame_no, r->skipped_since_last, r->captured_mono_ns,
           r->state.sim_time_ns,
           (double)r->state.pos[0], (double)r->state.pos[1], (double)r->state.pos[2],
           (double)r->state.vel[0], (double)r->state.vel[1], (double)r->state.vel[2],
           (double)r->state.quat[0], (double)r->state.quat[1],
           (double)r->state.quat[2], (double)r->state.quat[3],
           (double)r->state.omega[0], (double)r->state.omega[1], (double)r->state.omega[2]);
    fflush(stdout);
    return 0;
}

static int cmd_flags(int argc, char **argv)
{
    if (argc != 3) {
        usage(argv[0]);
        return 2;
    }

    uint32_t flags = 0u;
    if (strcmp(argv[2], "safe") == 0) {
        flags = TETHER_FLAG_SAFE_STATE_REQ;
    } else if (strcmp(argv[2], "clear") == 0) {
        flags = 0u;
    } else {
        usage(argv[0]);
        return 2;
    }

    int fd = open_tether(O_RDWR, "open");
    if (fd < 0) {
        return 1;
    }
    int err = devctl(fd, TETHER_SET_FLAGS, &flags, sizeof flags, NULL);
    (void)close(fd);
    if (err != EOK) {
        emit_error("flags", err);
        return 1;
    }

    printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"tetherctl\",\"event\":\"flags\","
           "\"flags\":%" PRIu32 ",\"safe_state_req\":%u}\n",
           mono_ns(), flags, (flags & TETHER_FLAG_SAFE_STATE_REQ) ? 1u : 0u);
    fflush(stdout);
    return 0;
}

static int cmd_event(int argc, char **argv)
{
    if (argc != 3) {
        usage(argv[0]);
        return 2;
    }

    size_t len = strlen(argv[2]);
    if (len == 0u || len >= TETHER_EVENT_MAX_BYTES) {
        emit_error("event", EINVAL);
        return 1;
    }

    char buf[TETHER_EVENT_MAX_BYTES];
    memset(buf, 0, sizeof buf);
    memcpy(buf, argv[2], len);

    int fd = open_tether(O_RDWR, "open");
    if (fd < 0) {
        return 1;
    }
    int err = devctl(fd, TETHER_EVENT, buf, sizeof buf, NULL);
    (void)close(fd);
    if (err != EOK) {
        emit_error("event", err);
        return 1;
    }

    printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"tetherctl\",\"event\":\"event\","
           "\"ok\":1,\"len\":%zu}\n",
           mono_ns(), len);
    fflush(stdout);
    return 0;
}

static int cmd_echo(int argc, char **argv)
{
    uint64_t seconds = 0u;
    uint64_t prio = 0u;
    uint64_t timeout_us = 4000u; /* default 4 ms (2x the 500 Hz host period, GATE-01) */
    int opt;

    while ((opt = getopt(argc - 1, argv + 1, "s:r:t:")) != -1) {
        int bad = 0;
        switch (opt) {
        case 's': bad = parse_u64(optarg, 1u, 86400u, &seconds); break;
        case 'r': bad = parse_u64(optarg, 1u, 255u, &prio); break;
        case 't': bad = parse_u64(optarg, 1u, 10000000u, &timeout_us); break;
        default:  bad = -1; break;
        }
        if (bad != 0) {
            usage(argv[0]);
            return 2;
        }
    }
    if (seconds == 0u || optind != argc - 1) {
        usage(argv[0]);
        return 2;
    }

    if (prio != 0u) {
        struct sched_param sp;
        memset(&sp, 0, sizeof sp);
        sp.sched_priority = (int)prio;
        int rc = pthread_setschedparam(pthread_self(), SCHED_FIFO, &sp);
        if (rc != 0) {
            emit_error("sched_fifo", rc);
            return 1;
        }
    }

    int fd = open_tether(O_RDWR, "open");
    if (fd < 0) {
        return 1;
    }

    memset(g_gap_hist, 0, sizeof g_gap_hist);

    uint64_t start_ns = mono_ns();
    uint64_t end_ns = start_ns + seconds * 1000000000ull;
    uint64_t last_frame = 0u;
    uint64_t frames = 0u;
    uint64_t skipped = 0u;
    uint64_t timeouts = 0u;
    uint64_t errors = 0u;
    uint64_t last_answer_ns = 0u;
    uint64_t gap_samples = 0u;
    uint64_t gap_max_ns = 0u;
    int last_err = 0;

    /* No heap allocation and no printing inside the echo loop. */
    while (mono_ns() < end_ns) {
        union tether_wait_io io;
        memset(&io, 0, sizeof io);
        io.req.last_frame = last_frame;
        io.req.timeout_us = (uint32_t)timeout_us;

        int err = devctl(fd, TETHER_WAIT_FRAME, &io, sizeof io, NULL);
        if (err == ETIMEDOUT || err == EAGAIN) {
            timeouts++;
            continue;
        }
        if (err == EINTR) {
            break;
        }
        if (err != EOK) {
            errors++;
            last_err = err;
            break;
        }

        uint64_t frame_no = io.resp.frame_no;
        frames++;
        skipped += io.resp.skipped_since_last;
        last_frame = frame_no;

        struct tether_cmd cmd;
        memset(&cmd, 0, sizeof cmd);
        cmd.guest_mono_ns = 0u; /* driver stamps monotonic clock */
        cmd.heartbeat = (uint32_t)frame_no;

        err = devctl(fd, TETHER_PUT_CMD, &cmd, sizeof cmd, NULL);
        if (err != EOK) {
            errors++;
            last_err = err;
            break;
        }

        /* Track time since previous answer so stalls are visible even without timeouts (GATE-01). */
        uint64_t ans_ns = mono_ns();
        if (last_answer_ns != 0u && ans_ns >= last_answer_ns) {
            uint64_t gap = ans_ns - last_answer_ns;
            if (gap > gap_max_ns) {
                gap_max_ns = gap;
            }
            uint64_t b = gap / GAP_BUCKET_NS;
            g_gap_hist[b > GAP_BUCKETS ? GAP_BUCKETS : b]++;
            gap_samples++;
        }
        last_answer_ns = ans_ns;
    }

    uint64_t elapsed_ns = mono_ns() - start_ns;
    (void)close(fd);

    printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"tetherctl\",\"event\":\"echo\","
           "\"label\":\"QEMU/KVM nested in WSL2\",\"seconds\":%" PRIu64 ","
           "\"elapsed_ns\":%" PRIu64 ",\"timeout_us\":%" PRIu64 ",\"fifo_prio\":%" PRIu64 ","
           "\"frames\":%" PRIu64 ",\"skipped\":%" PRIu64 ",\"timeouts\":%" PRIu64 ","
           "\"errors\":%" PRIu64 ",\"last_errno\":%d,"
           "\"answer_gap_samples\":%" PRIu64 ","
           "\"answer_gap_p50_ns_le\":%" PRIu64 ","
           "\"answer_gap_p99_ns_le\":%" PRIu64 ","
           "\"answer_gap_max_ns\":%" PRIu64 "}\n",
           mono_ns(), seconds, elapsed_ns, timeout_us, prio,
           frames, skipped, timeouts, errors, last_err,
           gap_samples,
           hist_percentile_ns(gap_samples, 50.0),
           hist_percentile_ns(gap_samples, 99.0),
           gap_max_ns);
    fflush(stdout);
    return errors == 0u ? 0 : 1;
}

int main(int argc, char **argv)
{
    if (argc < 2) {
        usage(argv[0]);
        return 2;
    }

    const char *cmd = argv[1];
    if (strcmp(cmd, "stats") == 0 && argc == 2) {
        return cmd_stats();
    }
    if (strcmp(cmd, "wait") == 0) {
        return cmd_wait(argc, argv);
    }
    if (strcmp(cmd, "flags") == 0) {
        return cmd_flags(argc, argv);
    }
    if (strcmp(cmd, "event") == 0) {
        return cmd_event(argc, argv);
    }
    if (strcmp(cmd, "echo") == 0) {
        return cmd_echo(argc, argv);
    }

    usage(argv[0]);
    return 2;
}
