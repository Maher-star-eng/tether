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

#include "ktrace_core.h"
#include "tether_bridge.h"
#include "tether_devctl.h"
#include "tether_ktrace.h"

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
            "echo -s SEC [-r FIFO_PRIO] [-t TIMEOUT_US] | "
            "autopsy | snap-pause | dump-kev OUT.kev [frozen|active]\n",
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

static void print_json_str(const char *s)
{
    putchar('"');
    if (s != NULL) {
        for (const unsigned char *p = (const unsigned char *)s; *p != '\0'; p++) {
            if (*p == '"' || *p == '\\') {
                putchar('\\');
                putchar((int)*p);
            } else if (*p >= 0x20u && *p < 0x7fu) {
                putchar((int)*p);
            }
        }
    }
    putchar('"');
}

static void print_autopsy_obj(const struct tether_autopsy_report *r)
{
    if (r == NULL || r->magic != TETHER_AUTOPSY_MAGIC || r->valid != 1u) {
        printf("null");
        return;
    }
    printf("{\"valid\":1,\"kind\":%" PRIu32 ",\"verdict\":\"%s\","
           "\"verdict_code\":%" PRIu32 ",\"bank\":%" PRIu32 ",\"num_cpus\":%" PRIu32 ","
           "\"buffers_sealed\":%" PRIu32 ",\"total_events\":%" PRIu64 ","
           "\"span_ns\":%" PRIu64 ",\"cycles_per_sec\":%" PRIu64 ","
           "\"boot_nonce\":\"0x%" PRIx64 "\",\"captured_guest_mono_ns\":%" PRIu64 ","
           "\"culprit_pid\":%" PRId32 ",\"culprit_tid\":%" PRId32 ","
           "\"culprit_prio\":%" PRIu32 ",\"culprit_policy\":%" PRIu32 ",\"culprit_name\":",
           r->kind, tether_autopsy_verdict_name(r->verdict),
           r->verdict, r->bank, r->num_cpus,
           r->buffers_sealed, r->total_events,
           r->span_ns, r->cycles_per_sec,
           r->boot_nonce, r->captured_guest_mono_ns,
           r->culprit_pid, r->culprit_tid,
           r->culprit_prio, r->culprit_policy);
    print_json_str(r->culprit_name);
    printf(",\"cpu_hog_permille\":[%" PRIu32 ",%" PRIu32 "],"
           "\"victim_pid\":%" PRId32 ",\"victim_tid\":%" PRId32 ","
           "\"victim_prio\":%" PRIu32 ",\"signal_num\":%" PRIu32 ",\"victim_name\":",
           r->cpu_hog_permille[0], r->cpu_hog_permille[1],
           r->victim_pid, r->victim_tid,
           r->victim_prio, r->signal_num);
    print_json_str(r->victim_name);
    printf(",\"victim_ready_starved_ns\":%" PRIu64 ",\"kill_to_bite_ns\":%" PRIu64 ","
           "\"flightctl_frames_after_kill\":%" PRIu32 ",\"respawn_count\":%" PRIu32 ","
           "\"respawn_pids\":[",
           r->victim_ready_starved_ns, r->kill_to_bite_ns,
           r->flightctl_frames_after_kill, r->respawn_count);
    for (uint32_t i = 0u; i < TETHER_AUTOPSY_RESPAWN_PIDS_MAX; i++) {
        if (r->respawn_pids[i] <= 0) {
            break;
        }
        printf("%s%" PRId32, (i == 0u) ? "" : ",", r->respawn_pids[i]);
    }
    printf("],\"trigger_tick_late_ns\":%" PRIu64 ",\"max_gap_ns\":%" PRIu64 ","
           "\"max_gap_cpu\":%" PRIu32 ",\"events_in_gap\":%" PRIu32 ","
           "\"irqs_in_window\":%" PRIu32 ",\"scan_duration_ns\":%" PRIu32 ",\"summary\":",
           r->trigger_tick_late_ns, r->max_gap_ns,
           r->max_gap_cpu, r->events_in_gap,
           r->irqs_in_window, r->scan_duration_ns);
    print_json_str(r->summary);
    putchar('}');
}

static int cmd_autopsy(void)
{
    int fd = open_tether(O_RDONLY, "open");
    if (fd < 0) {
        return 1;
    }
    struct tether_autopsy_pair pair;
    memset(&pair, 0, sizeof pair);
    int err = devctl(fd, TETHER_GET_AUTOPSY, &pair, sizeof pair, NULL);
    (void)close(fd);
    if (err != EOK) {
        emit_error("autopsy", err);
        return 1;
    }

    printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"tetherctl\",\"event\":\"autopsy\","
           "\"label\":\"QEMU/KVM nested in WSL2\",\"watchdog\":",
           mono_ns());
    print_autopsy_obj(&pair.reports[TETHER_AUTOPSY_SLOT_WATCHDOG]);
    printf(",\"pause\":");
    print_autopsy_obj(&pair.reports[TETHER_AUTOPSY_SLOT_PAUSE]);
    printf("}\n");
    fflush(stdout);
    return 0;
}

static int cmd_snap_pause(void)
{
    int fd = open_tether(O_RDONLY, "open");
    if (fd < 0) {
        return 1;
    }
    struct tether_autopsy_report rep;
    memset(&rep, 0, sizeof rep);
    int err = devctl(fd, TETHER_SNAP_PAUSE, &rep, sizeof rep, NULL);
    (void)close(fd);
    if (err != EOK) {
        emit_error("snap_pause", err);
        return 1;
    }

    printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"tetherctl\",\"event\":\"snap_pause\","
           "\"label\":\"QEMU/KVM nested in WSL2\",\"pause\":",
           mono_ns());
    print_autopsy_obj(&rep);
    printf("}\n");
    fflush(stdout);
    return 0;
}

static int read_ktrace_region(int fd, uint32_t bar2_off, void *dst, size_t nbytes)
{
    if (bar2_off < TETHER_KTRACE_OFF_HDR) {
        return EINVAL;
    }
    uint32_t rel_base = bar2_off - TETHER_KTRACE_OFF_HDR;
    uint8_t *out = (uint8_t *)dst;
    size_t done = 0u;
    while (done < nbytes) {
        struct tether_ktrace_chunk ch;
        memset(&ch, 0, sizeof ch);
        ch.rel_offset = rel_base + (uint32_t)done;
        size_t rem = nbytes - done;
        ch.req_bytes = (rem > TETHER_KTRACE_CHUNK_MAX) ? TETHER_KTRACE_CHUNK_MAX : (uint32_t)rem;
        int err = devctl(fd, TETHER_READ_KTRACE_CHUNK, &ch, sizeof ch, NULL);
        if (err != EOK) {
            return err;
        }
        if (ch.got_bytes == 0u || ch.got_bytes > ch.req_bytes) {
            return EIO;
        }
        memcpy(out + done, ch.data, ch.got_bytes);
        done += ch.got_bytes;
    }
    return 0;
}

struct file_kev_sink {
    FILE  *fp;
    size_t bytes;
};

static int file_kev_write(void *ctx, const void *data, size_t len)
{
    struct file_kev_sink *s = (struct file_kev_sink *)ctx;
    if (len == 0u) {
        return 0;
    }
    if (fwrite(data, 1u, len, s->fp) != len) {
        return -EIO;
    }
    s->bytes += len;
    return 0;
}

static int cmd_dump_kev(int argc, char **argv)
{
    if (argc < 3 || argc > 4) {
        usage(argv[0]);
        return 2;
    }
    const char *out_path = argv[2];
    const char *mode_arg = (argc == 4) ? argv[3] : "auto";
    if (strcmp(mode_arg, "auto") != 0 &&
        strcmp(mode_arg, "frozen") != 0 &&
        strcmp(mode_arg, "active") != 0) {
        usage(argv[0]);
        return 2;
    }

    int fd = open_tether(O_RDONLY, "open");
    if (fd < 0) {
        return 1;
    }

    struct tether_ktrace_hdr hdr;
    int err = read_ktrace_region(fd, TETHER_KTRACE_OFF_HDR, &hdr, sizeof hdr);
    if (err != 0) {
        (void)close(fd);
        emit_error("dump_kev_hdr", err);
        return 1;
    }
    if (!ktrace_hdr_validate(&hdr)) {
        (void)close(fd);
        emit_error("dump_kev_validate", EINVAL);
        return 1;
    }

    uint32_t bank = 0u;
    const char *source = "frozen";
    if (strcmp(mode_arg, "frozen") == 0) {
        if (!hdr.has_frozen_autopsy) {
            (void)close(fd);
            emit_error("dump_kev_no_frozen", ENOENT);
            return 1;
        }
        bank = hdr.frozen_bank;
        source = "frozen";
    } else if (strcmp(mode_arg, "active") == 0) {
        bank = hdr.active_bank;
        source = "active";
    } else {
        if (hdr.has_frozen_autopsy) {
            bank = hdr.frozen_bank;
            source = "frozen";
        } else {
            bank = hdr.active_bank;
            source = "active";
        }
    }

    struct tether_ktrace_kevmeta *km = (struct tether_ktrace_kevmeta *)calloc(1u, sizeof(*km));
    struct tether_ktrace_preamble *pre = (struct tether_ktrace_preamble *)calloc(1u, sizeof(*pre));
    struct tether_qnx_tracebuf *bufs = (struct tether_qnx_tracebuf *)calloc(
        TETHER_QNX_BUFS_PER_BANK, sizeof(*bufs));
    if (km == NULL || pre == NULL || bufs == NULL) {
        free(bufs);
        free(pre);
        free(km);
        (void)close(fd);
        emit_error("dump_kev_alloc", ENOMEM);
        return 1;
    }

    err = read_ktrace_region(fd, TETHER_KTRACE_OFF_KEVMETA + bank * TETHER_KTRACE_KEVMETA_STRIDE,
                             km, sizeof(*km));
    if (err == 0) {
        err = read_ktrace_region(fd,
                                 TETHER_KTRACE_OFF_PREAMBLE + bank * TETHER_KTRACE_PREAMBLE_STRIDE,
                                 pre, sizeof(*pre));
    }
    if (err == 0) {
        err = read_ktrace_region(fd, tether_ktrace_bank_offset(bank),
                                 bufs, TETHER_KTRACE_BANK_BYTES);
    }
    (void)close(fd);
    if (err != 0) {
        free(bufs);
        free(pre);
        free(km);
        emit_error("dump_kev_read", err);
        return 1;
    }

    FILE *fp = fopen(out_path, "wb");
    if (fp == NULL) {
        int ferr = errno;
        free(bufs);
        free(pre);
        free(km);
        emit_error("dump_kev_fopen", ferr);
        return 1;
    }

    struct file_kev_sink sink = { .fp = fp, .bytes = 0u };
    uint32_t bufs_sealed = 0u;
    uint64_t evs_sealed = 0u;
    int krc = ktrace_export_kev(km, pre, bufs, TETHER_QNX_BUFS_PER_BANK,
                                file_kev_write, &sink, &bufs_sealed, &evs_sealed);
    int close_rc = fclose(fp);
    free(bufs);
    free(pre);
    free(km);

    if (krc != 0) {
        emit_error("dump_kev_export", -krc);
        return 1;
    }
    if (close_rc != 0) {
        emit_error("dump_kev_fclose", errno);
        return 1;
    }

    printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"tetherctl\",\"event\":\"dump_kev\","
           "\"path\":",
           mono_ns());
    print_json_str(out_path);
    printf(",\"bank\":%" PRIu32 ",\"source\":\"%s\",\"bytes\":%zu,"
           "\"buffers\":%" PRIu32 ",\"events\":%" PRIu64 "}\n",
           bank, source, sink.bytes, bufs_sealed, evs_sealed);
    fflush(stdout);
    return 0;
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
    if (strcmp(cmd, "autopsy") == 0 && argc == 2) {
        return cmd_autopsy();
    }
    if (strcmp(cmd, "snap-pause") == 0 && argc == 2) {
        return cmd_snap_pause();
    }
    if (strcmp(cmd, "dump-kev") == 0) {
        return cmd_dump_kev(argc, argv);
    }

    usage(argv[0]);
    return 2;
}
