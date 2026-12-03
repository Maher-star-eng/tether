/*
 * devp-ivshmem: QNX 8.0 resource manager for QEMU ivshmem-plain (PCI 1af4:1110).
 * Exposes /dev/tether0 with devctls defined in include/tether_devctl.h.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Usage: devp-ivshmem [-u UID] [-g GID] [-m MODE] [-P PRIO] [-v]
 *   -u UID   owner user ID for /dev/tether0 (default 0)
 *   -g GID   owner group ID for /dev/tether0 (default 0)
 *   -m MODE  octal permissions for /dev/tether0 (default 0660)
 *   -P PRIO  priority of the 1 ms tick pulse (1..255, default 50)
 *   -v       also emit JSON Lines events on stdout (CLAUDE.md section 5, item 1)
 *
 * Design (docs/decisions.md GATE-01, QEMU-IVSHMEM-01..-09, BRIDGE-01..-04):
 *   - Polling transport only (ivshmem-plain has no interrupt; doorbell MSI-X is out of scope).
 *   - A 1 ms CLOCK_MONOTONIC timer pulse polls hdr.host_seq in BAR2; new 500 Hz host frames
 *     wake blocked TETHER_WAIT_FRAME clients ("data-ready by polling").
 *   - Clients never map BAR2 directly: least privilege so flightctl needs no PROCMGR_AID_MEM_PHYS.
 *   - Single-threaded dispatch loop; no heap allocation after start-up.
 *   - Unblock and close_ocb hooks clean up waiters if a client is signalled or killed (HAM restarts).
 */
#include <devctl.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

/* <sys/iofunc.h> must precede <sys/dispatch.h> so RESMGR_OCB_T/RESMGR_HANDLE_T bind to iofunc. */
#include <sys/iofunc.h>
#include <sys/dispatch.h>
#include <sys/mman.h>
#include <sys/neutrino.h>
#include <sys/siginfo.h>
#include <sys/slog2.h>
#include <sys/stat.h>
#include <sys/trace.h>
#include <sys/types.h>

#include "bridge_core.h"
#include "pcimap.h"
#include "tether_bridge.h"
#include "tether_devctl.h"

/* QEMU ivshmem PCI IDs and BAR layout (docs/decisions.md QEMU-IVSHMEM-01..-03). */
#define IVSHMEM_VID       0x1af4u
#define IVSHMEM_DID       0x1110u
#define IVSHMEM_REG_BAR   0
#define IVSHMEM_SHM_BAR   2
#define IVSHMEM_BAR0_LEN  256u
#define IVSHMEM_REG_IVPOS 0x08u

#define TICK_INTERVAL_NS      1000000ull           /* 1 ms polling tick (GATE-01) */
#define STATS_LOG_INTERVAL_NS (10ull * 1000000000ull)

/*
 * System Profiler trace_logf() user event codes (<sys/trace.h>).
 * wdt-i6300esb uses _NTO_TRACE_USERFIRST + 0..6; devp-ivshmem starts at +16.
 *   +16 TETHER_TRACE_START        driver start (PCI B:D.F, IVPOSITION, BAR2 phys/len)
 *   +17 TETHER_TRACE_HOST_STATE   host appeared (1) or disappeared (0)
 *   +18 TETHER_TRACE_HOST_RESTART host_seq went backwards (host restarted)
 *   +19 TETHER_TRACE_STATS        periodic 10 s stats summary
 *   +20 TETHER_TRACE_FRAME        every captured host frame
 *   +21 TETHER_TRACE_PUT_CMD      every TETHER_PUT_CMD write
 *   +22 TETHER_TRACE_ERROR        driver or request error
 */
#define TETHER_TRACE_START        (_NTO_TRACE_USERFIRST + 16u)
#define TETHER_TRACE_HOST_STATE   (_NTO_TRACE_USERFIRST + 17u)
#define TETHER_TRACE_HOST_RESTART (_NTO_TRACE_USERFIRST + 18u)
#define TETHER_TRACE_STATS        (_NTO_TRACE_USERFIRST + 19u)
#define TETHER_TRACE_FRAME        (_NTO_TRACE_USERFIRST + 20u)
#define TETHER_TRACE_PUT_CMD      (_NTO_TRACE_USERFIRST + 21u)
#define TETHER_TRACE_ERROR        (_NTO_TRACE_USERFIRST + 22u)

/* Per-waiter QNX metadata kept in lockstep with bridge_core.waiters (for close_ocb cleanup). */
struct qnx_waiter_meta {
    int           active;
    uint64_t      id;   /* (uint64_t)rcvid */
    RESMGR_OCB_T *ocb;
};

static struct pcimap          g_map;
static struct bridge_core     g_core;
static struct qnx_waiter_meta g_wmeta[BRIDGE_MAX_WAITERS];
static slog2_buffer_t         g_slog_buf;
static int                    g_slog_ok;
static int                    g_verbose;
static uint64_t               g_expected_tick_ns;
static uint64_t               g_last_stats_log_ns;
static volatile sig_atomic_t  g_stop;

static uint64_t qnx_mono_ns(void *ctx)
{
    (void)ctx;
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        return 0u;
    }
    return (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;
}

/* ---- Waiter OCB tracking (static, fixed-size, single-threaded dispatch) ---- */

static int wmeta_add(uint64_t id, RESMGR_OCB_T *ocb)
{
    for (size_t i = 0u; i < BRIDGE_MAX_WAITERS; i++) {
        if (!g_wmeta[i].active) {
            g_wmeta[i].active = 1;
            g_wmeta[i].id = id;
            g_wmeta[i].ocb = ocb;
            return 0;
        }
    }
    return -1;
}

static void wmeta_remove(uint64_t id)
{
    for (size_t i = 0u; i < BRIDGE_MAX_WAITERS; i++) {
        if (g_wmeta[i].active && g_wmeta[i].id == id) {
            g_wmeta[i].active = 0;
            g_wmeta[i].id = 0u;
            g_wmeta[i].ocb = NULL;
            return;
        }
    }
}

/* ---- Logging helpers (slog2 + trace_logf + optional JSONL on stdout) ---- */

static void init_slog2(void)
{
    slog2_buffer_set_config_t cfg;
    memset(&cfg, 0, sizeof cfg);
    cfg.buffer_set_name = "devp-ivshmem";
    cfg.num_buffers = 1;
    cfg.verbosity_level = SLOG2_INFO;
    cfg.buffer_config[0].buffer_name = "main";
    cfg.buffer_config[0].num_pages = 4;

    if (slog2_register(&cfg, &g_slog_buf, 0) == 0) {
        g_slog_ok = 1;
    } else {
        fprintf(stderr, "devp-ivshmem: slog2_register failed: %s\n", strerror(errno));
    }
}

static void log_error(const char *op, int err)
{
    uint64_t t = qnx_mono_ns(NULL);
    if (g_slog_ok) {
        (void)slog2f(g_slog_buf, 0, SLOG2_ERROR, "error op=%s errno=%d (%s)",
                     op, err, strerror(err));
    }
    (void)trace_logf(TETHER_TRACE_ERROR, "tether error op=%s errno=%d", op, err);
    if (g_verbose) {
        printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"devp-ivshmem\",\"event\":\"error\","
               "\"op\":\"%s\",\"errno\":%d}\n", t, op, err);
        fflush(stdout);
    }
}

static void log_host_state(uint64_t t, int present)
{
    const char *ev = present ? "host_appeared" : "host_disappeared";
    if (g_slog_ok) {
        (void)slog2f(g_slog_buf, 0, present ? SLOG2_NOTICE : SLOG2_WARNING,
                     "%s frames=%" PRIu64, ev, g_core.frames);
    }
    (void)trace_logf(TETHER_TRACE_HOST_STATE, "tether %s present=%d", ev, present);
    if (g_verbose) {
        printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"devp-ivshmem\",\"event\":\"%s\","
               "\"host_present\":%d,\"frames\":%" PRIu64 "}\n",
               t, ev, present, g_core.frames);
        fflush(stdout);
    }
}

static void log_host_restart(uint64_t t, uint64_t restarts, uint64_t frame_no)
{
    if (g_slog_ok) {
        (void)slog2f(g_slog_buf, 0, SLOG2_NOTICE,
                     "host_restart count=%" PRIu64 " frame=%" PRIu64, restarts, frame_no);
    }
    (void)trace_logf(TETHER_TRACE_HOST_RESTART, "tether host_restart=%" PRIu64 " frame=%" PRIu64,
                     restarts, frame_no);
    if (g_verbose) {
        printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"devp-ivshmem\",\"event\":\"host_restart\","
               "\"host_restarts\":%" PRIu64 ",\"frame_no\":%" PRIu64 "}\n",
               t, restarts, frame_no);
        fflush(stdout);
    }
}

static void log_periodic_stats(uint64_t t)
{
    if (g_slog_ok) {
        (void)slog2f(g_slog_buf, 0, SLOG2_INFO,
                     "stats frames=%" PRIu64 " skipped=%" PRIu64 " busy=%" PRIu64
                     " timeouts=%" PRIu64 " cmds=%" PRIu64 " tick_late_max_ns=%" PRIu64,
                     g_core.frames, g_core.skipped, g_core.busy,
                     g_core.wait_timeouts, g_core.cmds, g_core.tick_late_max_ns);
    }
    (void)trace_logf(TETHER_TRACE_STATS,
                     "tether stats frames=%" PRIu64 " skip=%" PRIu64 " busy=%" PRIu64 " to=%" PRIu64,
                     g_core.frames, g_core.skipped, g_core.busy, g_core.wait_timeouts);
    if (g_verbose) {
        printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"devp-ivshmem\",\"event\":\"stats\","
               "\"frames\":%" PRIu64 ",\"skipped\":%" PRIu64 ",\"busy\":%" PRIu64 ","
               "\"wait_timeouts\":%" PRIu64 ",\"cmds\":%" PRIu64 ","
               "\"tick_late_max_ns\":%" PRIu64 "}\n",
               t, g_core.frames, g_core.skipped, g_core.busy,
               g_core.wait_timeouts, g_core.cmds, g_core.tick_late_max_ns);
        fflush(stdout);
    }
}

static void on_term_signal(int sig)
{
    (void)sig;
    g_stop = 1;
}

/*
 * Deferred reply to a client blocked in devctl(TETHER_WAIT_FRAME).
 * QNX libc's devctl() expects struct _io_devctl_reply immediately followed by the payload
 * (the exact wire format _RESMGR_PTR sends for an immediate devctl reply). Using MsgReplyv()
 * with two IOVs guarantees zero struct-padding gap between the header and tether_wait_resp.
 */
static void reply_wait_frame(rcvid_t rcvid, uint64_t last_frame)
{
    struct tether_wait_resp resp;
    bridge_core_fill_wait_resp(&g_core, last_frame, &resp);

    struct _io_devctl_reply hdr;
    memset(&hdr, 0, sizeof hdr);
    hdr.ret_val = 0;
    hdr.nbytes = (int32_t)sizeof(resp);

    iov_t iov[2];
    SETIOV(&iov[0], &hdr, sizeof hdr);
    SETIOV(&iov[1], &resp, sizeof resp);
    (void)MsgReplyv(rcvid, EOK, iov, 2);
}

/* ---- 1 ms timer pulse handler (polls BAR2 host_seq and wakes waiters) ---- */

static int tick_handler(message_context_t *ctp, int code, unsigned flags, void *handle)
{
    (void)ctp;
    (void)code;
    (void)flags;
    (void)handle;

    uint64_t now = qnx_mono_ns(NULL);
    if (g_expected_tick_ns != 0u) {
        uint64_t late = (now > g_expected_tick_ns) ? (now - g_expected_tick_ns) : 0u;
        bridge_core_record_tick_late(&g_core, late);
        if (now >= g_expected_tick_ns) {
            uint64_t missed = (now - g_expected_tick_ns) / TICK_INTERVAL_NS;
            g_expected_tick_ns += (missed + 1u) * TICK_INTERVAL_NS;
        } else {
            g_expected_tick_ns += TICK_INTERVAL_NS;
        }
    }

    int prev_present = g_core.host_present;
    uint64_t prev_restarts = g_core.host_restarts;

    int got_frame = bridge_core_poll(&g_core);
    if (got_frame < 0) {
        log_error("poll", -got_frame);
        return 0;
    }

    if (g_core.host_present != prev_present) {
        log_host_state(now, g_core.host_present);
    }
    if (g_core.host_restarts != prev_restarts) {
        log_host_restart(now, g_core.host_restarts, g_core.last_frame_no);
    }
    if (got_frame == 1) {
        (void)trace_logf(TETHER_TRACE_FRAME, "tether frame=%" PRIu64 " skipped=%" PRIu64,
                         g_core.last_frame_no, g_core.skipped);
    }

    struct bridge_wait_result res[BRIDGE_MAX_WAITERS];
    size_t n = bridge_core_wait_collect(&g_core, res, BRIDGE_MAX_WAITERS);
    for (size_t i = 0u; i < n; i++) {
        wmeta_remove(res[i].id);
        if (res[i].action == BRIDGE_WAIT_REPLY) {
            reply_wait_frame((rcvid_t)res[i].id, res[i].last_frame);
        } else {
            (void)MsgError((rcvid_t)res[i].id, ETIMEDOUT);
        }
    }

    if (now >= g_last_stats_log_ns && (now - g_last_stats_log_ns) >= STATS_LOG_INTERVAL_NS) {
        g_last_stats_log_ns = now;
        log_periodic_stats(now);
    }

    return 0;
}

/* ---- Resource manager I/O handlers (devctl, unblock, close_ocb) ---- */

static int io_devctl(resmgr_context_t *ctp, io_devctl_t *msg, RESMGR_OCB_T *ocb)
{
    int sts = iofunc_devctl_default(ctp, msg, ocb);
    if (sts != _RESMGR_DEFAULT) {
        return sts;
    }

    int64_t in_nbytes = (int64_t)msg->i.nbytes;
    size_t out_nbytes = 0u;

    switch ((uint32_t)msg->i.dcmd) {
    case (uint32_t)TETHER_WAIT_FRAME: {
        if ((ocb->ioflag & _IO_FLAG_RD) == 0) {
            log_error("wait_frame", EBADF);
            return EBADF;
        }
        /*
         * Buffer holds tether_wait_req on input and tether_wait_resp on output, so nbytes must
         * hold the larger of the two (tether_wait_resp).
         */
        if (in_nbytes < (int64_t)sizeof(struct tether_wait_resp) ||
            (int64_t)ctp->size < (int64_t)(sizeof(msg->i) + sizeof(struct tether_wait_req))) {
            log_error("wait_frame", EINVAL);
            return EINVAL;
        }

        struct tether_wait_req req;
        memcpy(&req, _DEVCTL_DATA(msg->i), sizeof req);

        if (bridge_core_frame_ready(&g_core, req.last_frame)) {
            struct tether_wait_resp resp;
            bridge_core_fill_wait_resp(&g_core, req.last_frame, &resp);
            memset(&msg->o, 0, sizeof msg->o);
            memcpy(_DEVCTL_DATA(msg->o), &resp, sizeof resp);
            out_nbytes = sizeof resp;
            break;
        }

        if (req.timeout_us == 0u) {
            return EAGAIN;
        }

        uint64_t deadline = qnx_mono_ns(NULL) + (uint64_t)req.timeout_us * 1000ull;
        uint64_t id = (uint64_t)ctp->rcvid;
        int rc = bridge_core_wait_add(&g_core, id, req.last_frame, deadline);
        if (rc == -EAGAIN) {
            log_error("wait_frame", EBUSY);
            return EBUSY;
        }
        if (rc != 0) {
            log_error("wait_frame", -rc);
            return -rc;
        }
        if (wmeta_add(id, ocb) != 0) {
            (void)bridge_core_wait_remove(&g_core, id);
            log_error("wait_frame", EBUSY);
            return EBUSY;
        }
        return _RESMGR_NOREPLY;
    }

    case (uint32_t)TETHER_PUT_CMD: {
        if ((ocb->ioflag & _IO_FLAG_WR) == 0) {
            log_error("put_cmd", EBADF);
            return EBADF;
        }
        if (in_nbytes < (int64_t)sizeof(struct tether_cmd) ||
            (int64_t)ctp->size < (int64_t)(sizeof(msg->i) + sizeof(struct tether_cmd))) {
            log_error("put_cmd", EINVAL);
            return EINVAL;
        }
        struct tether_cmd cmd;
        memcpy(&cmd, _DEVCTL_DATA(msg->i), sizeof cmd);
        int rc = bridge_core_put_cmd(&g_core, &cmd);
        if (rc != 0) {
            log_error("put_cmd", -rc);
            return -rc;
        }
        (void)trace_logf(TETHER_TRACE_PUT_CMD, "tether put_cmd #%" PRIu64 " hb=%" PRIu32,
                         g_core.cmds, cmd.heartbeat);
        memset(&msg->o, 0, sizeof msg->o);
        out_nbytes = 0u;
        break;
    }

    case (uint32_t)TETHER_SET_FLAGS: {
        if ((ocb->ioflag & _IO_FLAG_WR) == 0) {
            log_error("set_flags", EBADF);
            return EBADF;
        }
        if (in_nbytes < (int64_t)sizeof(uint32_t) ||
            (int64_t)ctp->size < (int64_t)(sizeof(msg->i) + sizeof(uint32_t))) {
            log_error("set_flags", EINVAL);
            return EINVAL;
        }
        uint32_t flags = 0u;
        memcpy(&flags, _DEVCTL_DATA(msg->i), sizeof flags);
        int rc = bridge_core_set_flags(&g_core, flags);
        if (rc != 0) {
            log_error("set_flags", -rc);
            return -rc;
        }
        if (g_slog_ok) {
            (void)slog2f(g_slog_buf, 0, SLOG2_NOTICE, "set_flags flags=0x%" PRIx32, flags);
        }
        memset(&msg->o, 0, sizeof msg->o);
        out_nbytes = 0u;
        break;
    }

    case (uint32_t)TETHER_EVENT: {
        if ((ocb->ioflag & _IO_FLAG_WR) == 0) {
            log_error("event", EBADF);
            return EBADF;
        }
        if (in_nbytes <= 0 || in_nbytes > (int64_t)TETHER_EVENT_MAX_BYTES ||
            (int64_t)ctp->size < (int64_t)sizeof(msg->i) + in_nbytes) {
            log_error("event", EINVAL);
            return EINVAL;
        }
        const char *data = (const char *)_DEVCTL_DATA(msg->i);
        size_t len = strnlen(data, (size_t)in_nbytes);

        int rc = bridge_core_event(&g_core, data, len);
        if (rc != 0) {
            log_error("event", -rc);
            return -rc;
        }
        memset(&msg->o, 0, sizeof msg->o);
        out_nbytes = 0u;
        break;
    }

    case (uint32_t)TETHER_GET_STATS: {
        if ((ocb->ioflag & _IO_FLAG_RD) == 0) {
            log_error("get_stats", EBADF);
            return EBADF;
        }
        if (in_nbytes < (int64_t)sizeof(struct tether_stats)) {
            log_error("get_stats", EINVAL);
            return EINVAL;
        }
        struct tether_stats st;
        bridge_core_stats(&g_core, &st);
        memset(&msg->o, 0, sizeof msg->o);
        memcpy(_DEVCTL_DATA(msg->o), &st, sizeof st);
        out_nbytes = sizeof st;
        break;
    }

    default:
        return ENOSYS;
    }

    msg->o.ret_val = 0;
    msg->o.nbytes = (int32_t)out_nbytes;
    return _RESMGR_PTR(ctp, &msg->o, sizeof msg->o + out_nbytes);
}

/*
 * Unblock handler for clients blocked in TETHER_WAIT_FRAME that receive a signal, hit a
 * kernel timeout, or are killed (for example when HAM restarts flightctl).
 * Verifies _NTO_MI_UNBLOCK_REQ via MsgInfo() to avoid racing with a reply just sent by tick_handler,
 * removes the waiter from the table, and replies with EINTR.
 */
static int io_unblock(resmgr_context_t *ctp, io_pulse_t *msg, RESMGR_OCB_T *ocb)
{
    int sts = iofunc_unblock_default(ctp, msg, ocb);
    if (sts != _RESMGR_DEFAULT) {
        return sts;
    }

    struct _msg_info info;
    if (MsgInfo(ctp->rcvid, &info) == -1 || !(info.flags & _NTO_MI_UNBLOCK_REQ)) {
        return _RESMGR_NOREPLY;
    }

    uint64_t id = (uint64_t)ctp->rcvid;
    if (bridge_core_wait_remove(&g_core, id) == 0) {
        wmeta_remove(id);
        (void)MsgError(ctp->rcvid, EINTR);
        return _RESMGR_NOREPLY;
    }

    return _RESMGR_DEFAULT;
}

/*
 * OCB close handler: drops any pending WAIT_FRAME entries belonging to the closing OCB
 * (replied with EBADF if still blocked; harmless ESRCH if the client thread already died),
 * then delegates to iofunc_close_ocb_default().
 */
static int io_close_ocb(resmgr_context_t *ctp, void *reserved, RESMGR_OCB_T *ocb)
{
    for (size_t i = 0u; i < BRIDGE_MAX_WAITERS; i++) {
        if (g_wmeta[i].active && g_wmeta[i].ocb == ocb) {
            uint64_t id = g_wmeta[i].id;
            g_wmeta[i].active = 0;
            g_wmeta[i].id = 0u;
            g_wmeta[i].ocb = NULL;
            if (bridge_core_wait_remove(&g_core, id) == 0) {
                (void)MsgError((rcvid_t)id, EBADF);
            }
        }
    }
    return iofunc_close_ocb_default(ctp, reserved, ocb);
}

static int parse_ul(const char *s, int base, unsigned long lo, unsigned long hi, unsigned long *out)
{
    if (s == NULL || s[0] == '\0' || s[0] == '-') {
        return -1;
    }
    char *end = NULL;
    errno = 0;
    unsigned long v = strtoul(s, &end, base);
    if (errno != 0 || end == s || *end != '\0' || v < lo || v > hi) {
        return -1;
    }
    *out = v;
    return 0;
}

static void usage(const char *argv0)
{
    fprintf(stderr, "usage: %s [-u UID] [-g GID] [-m MODE] [-P PRIO] [-v]\n", argv0);
}

int main(int argc, char **argv)
{
    uid_t uid = 0;
    gid_t gid = 0;
    mode_t mode = 0660;
    unsigned long prio = 50;
    int opt;

    while ((opt = getopt(argc, argv, "u:g:m:P:v")) != -1) {
        unsigned long v = 0;
        switch (opt) {
        case 'u':
            if (parse_ul(optarg, 10, 0ul, UINT32_MAX, &v) != 0) {
                usage(argv[0]);
                return 2;
            }
            uid = (uid_t)v;
            break;
        case 'g':
            if (parse_ul(optarg, 10, 0ul, UINT32_MAX, &v) != 0) {
                usage(argv[0]);
                return 2;
            }
            gid = (gid_t)v;
            break;
        case 'm':
            if (parse_ul(optarg, 8, 0ul, 0777ul, &v) != 0) {
                usage(argv[0]);
                return 2;
            }
            mode = (mode_t)v;
            break;
        case 'P':
            if (parse_ul(optarg, 10, 1ul, 255ul, &v) != 0) {
                usage(argv[0]);
                return 2;
            }
            prio = v;
            break;
        case 'v':
            g_verbose = 1;
            break;
        default:
            usage(argv[0]);
            return 2;
        }
    }
    if (optind != argc) {
        usage(argv[0]);
        return 2;
    }

    init_slog2();

    /* Step 1: request I/O privilege for BAR2 and BAR0 mappings. */
    if (ThreadCtl(_NTO_TCTL_IO, 0) == -1) {
        int err = errno;
        fprintf(stderr, "devp-ivshmem: ThreadCtl(_NTO_TCTL_IO): %s\n", strerror(err));
        log_error("threadctl_io", err);
        return 1;
    }

    /* Step 2: discover 1af4:1110 via PCI server and map BAR2 (RAM-backed -> cached, ENV-05). */
    if (pcimap_open(&g_map, IVSHMEM_VID, IVSHMEM_DID, IVSHMEM_SHM_BAR, TETHER_SHM_MIN, 0) != 0) {
        log_error("pcimap_open_bar2", ENODEV);
        return 1;
    }

    /* Step 3: map BAR0 (uncached MMIO, reusing g_map.hdl) solely to read IVPOSITION for logging. */
    volatile void *bar0 = NULL;
    size_t bar0_len = 0u;
    uint64_t bar0_phys = 0u;
    uint32_t ivpos = 0u;
    if (pcimap_map_bar(&g_map, IVSHMEM_REG_BAR, IVSHMEM_BAR0_LEN, 1,
                       &bar0, &bar0_len, &bar0_phys) != 0) {
        log_error("pcimap_map_bar0", ENODEV);
        pcimap_close(&g_map);
        return 1;
    }
    if (bar0_len >= IVSHMEM_REG_IVPOS + sizeof(uint32_t)) {
        ivpos = *(volatile uint32_t *)((volatile uint8_t *)bar0 + IVSHMEM_REG_IVPOS);
    }
    (void)munmap_device_memory((void *)(uintptr_t)bar0, bar0_len);

    /* Step 4: initialise portable bridge core (never writes header/host_seq; BRIDGE-02). */
    int rc = bridge_core_init(&g_core, g_map.ptr, g_map.len, qnx_mono_ns, NULL);
    if (rc != 0) {
        log_error("bridge_core_init", -rc);
        pcimap_close(&g_map);
        return 1;
    }

    /* Step 5: create dispatch handle, attach 1 ms tick pulse, and attach /dev/tether0. */
    dispatch_t *dpp = dispatch_create();
    if (dpp == NULL) {
        int err = errno;
        fprintf(stderr, "devp-ivshmem: dispatch_create: %s\n", strerror(err));
        log_error("dispatch_create", err);
        pcimap_close(&g_map);
        return 1;
    }

    int pulse_code = pulse_attach(dpp, MSG_FLAG_ALLOC_PULSE, 0, tick_handler, NULL);
    if (pulse_code == -1) {
        int err = errno;
        fprintf(stderr, "devp-ivshmem: pulse_attach: %s\n", strerror(err));
        log_error("pulse_attach", err);
        (void)dispatch_destroy(dpp);
        pcimap_close(&g_map);
        return 1;
    }

    int coid = message_connect(dpp, MSG_FLAG_SIDE_CHANNEL);
    if (coid == -1) {
        int err = errno;
        fprintf(stderr, "devp-ivshmem: message_connect: %s\n", strerror(err));
        log_error("message_connect", err);
        (void)pulse_detach(dpp, pulse_code, 0);
        (void)dispatch_destroy(dpp);
        pcimap_close(&g_map);
        return 1;
    }

    resmgr_attr_t rattr;
    memset(&rattr, 0, sizeof rattr);
    rattr.nparts_max = 1;
    rattr.msg_max_size = 2048;

    resmgr_connect_funcs_t connect_funcs;
    resmgr_io_funcs_t io_funcs;
    iofunc_func_init(_RESMGR_CONNECT_NFUNCS, &connect_funcs,
                     _RESMGR_IO_NFUNCS, &io_funcs);
    io_funcs.devctl = io_devctl;
    io_funcs.unblock = io_unblock;
    io_funcs.close_ocb = io_close_ocb;

    iofunc_attr_t attr;
    iofunc_attr_init(&attr, (mode_t)(S_IFCHR | mode), NULL, NULL);
    attr.uid = uid;
    attr.gid = gid;

    int resmgr_id = resmgr_attach(dpp, &rattr, TETHER_DEV_PATH, _FTYPE_ANY, 0,
                                  &connect_funcs, &io_funcs, &attr);
    if (resmgr_id == -1) {
        int err = errno;
        fprintf(stderr, "devp-ivshmem: resmgr_attach(%s): %s\n", TETHER_DEV_PATH, strerror(err));
        log_error("resmgr_attach", err);
        (void)ConnectDetach(coid);
        (void)pulse_detach(dpp, pulse_code, 0);
        (void)dispatch_destroy(dpp);
        pcimap_close(&g_map);
        return 1;
    }

    dispatch_context_t *ctp = dispatch_context_alloc(dpp);
    if (ctp == NULL) {
        int err = errno;
        fprintf(stderr, "devp-ivshmem: dispatch_context_alloc: %s\n", strerror(err));
        log_error("dispatch_context_alloc", err);
        (void)resmgr_detach(dpp, resmgr_id, _RESMGR_DETACH_ALL);
        (void)ConnectDetach(coid);
        (void)pulse_detach(dpp, pulse_code, 0);
        (void)dispatch_destroy(dpp);
        pcimap_close(&g_map);
        return 1;
    }

    /* Step 6: create and arm the 1 ms CLOCK_MONOTONIC timer delivering our tick pulse. */
    struct sigevent ev;
    memset(&ev, 0, sizeof ev);
    SIGEV_PULSE_INIT(&ev, coid, (short)prio, pulse_code, 0);

    timer_t tid;
    if (timer_create(CLOCK_MONOTONIC, &ev, &tid) == -1) {
        int err = errno;
        fprintf(stderr, "devp-ivshmem: timer_create: %s\n", strerror(err));
        log_error("timer_create", err);
        dispatch_context_free(ctp);
        (void)resmgr_detach(dpp, resmgr_id, _RESMGR_DETACH_ALL);
        (void)ConnectDetach(coid);
        (void)pulse_detach(dpp, pulse_code, 0);
        (void)dispatch_destroy(dpp);
        pcimap_close(&g_map);
        return 1;
    }

    uint64_t t_start = qnx_mono_ns(NULL);
    g_last_stats_log_ns = t_start;
    g_expected_tick_ns = t_start + TICK_INTERVAL_NS;

    struct itimerspec its;
    memset(&its, 0, sizeof its);
    its.it_value.tv_sec = (time_t)(g_expected_tick_ns / 1000000000ull);
    its.it_value.tv_nsec = (long)(g_expected_tick_ns % 1000000000ull);
    its.it_interval.tv_sec = 0;
    its.it_interval.tv_nsec = (long)TICK_INTERVAL_NS;

    if (timer_settime(tid, TIMER_ABSTIME, &its, NULL) == -1) {
        int err = errno;
        fprintf(stderr, "devp-ivshmem: timer_settime: %s\n", strerror(err));
        log_error("timer_settime", err);
        (void)timer_delete(tid);
        dispatch_context_free(ctp);
        (void)resmgr_detach(dpp, resmgr_id, _RESMGR_DETACH_ALL);
        (void)ConnectDetach(coid);
        (void)pulse_detach(dpp, pulse_code, 0);
        (void)dispatch_destroy(dpp);
        pcimap_close(&g_map);
        return 1;
    }

    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_term_signal;
    sigemptyset(&sa.sa_mask);
    sa.sa_flags = 0;
    (void)sigaction(SIGTERM, &sa, NULL);
    (void)sigaction(SIGINT, &sa, NULL);

    /* Log start line (IVPOSITION, BAR2 phys/size, PCI B:D.F). */
    unsigned bus = (unsigned)PCI_BUS(g_map.bdf);
    unsigned dev = (unsigned)PCI_DEV(g_map.bdf);
    unsigned fn  = (unsigned)PCI_FUNC(g_map.bdf);
    if (g_slog_ok) {
        (void)slog2f(g_slog_buf, 0, SLOG2_INFO,
                     "start path=%s pci=%u:%u.%u ivpos=%" PRIu32 " bar0=0x%" PRIx64
                     " bar2=0x%" PRIx64 " bar2_len=%zu prio=%lu uid=%u gid=%u mode=%04o",
                     TETHER_DEV_PATH, bus, dev, fn, ivpos, bar0_phys,
                     g_map.phys, g_map.len, prio, (unsigned)uid, (unsigned)gid, (unsigned)mode);
    }
    (void)trace_logf(TETHER_TRACE_START,
                     "tether start pci=%u:%u.%u ivpos=%" PRIu32 " bar2=0x%" PRIx64 " len=%zu",
                     bus, dev, fn, ivpos, g_map.phys, g_map.len);
    if (g_verbose) {
        printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"devp-ivshmem\",\"event\":\"start\","
               "\"path\":\"%s\",\"pci\":\"%u:%u.%u\",\"ivpos\":%" PRIu32 ","
               "\"bar0_phys\":\"0x%" PRIx64 "\",\"bar2_phys\":\"0x%" PRIx64 "\","
               "\"bar2_len\":%zu,\"prio\":%lu,\"uid\":%u,\"gid\":%u,\"mode\":\"%04o\"}\n",
               t_start, TETHER_DEV_PATH, bus, dev, fn, ivpos, bar0_phys,
               g_map.phys, g_map.len, prio, (unsigned)uid, (unsigned)gid, (unsigned)mode);
        fflush(stdout);
    }

    while (!g_stop) {
        dispatch_context_t *rc_ctp = dispatch_block(ctp);
        if (rc_ctp == NULL) {
            if (errno == EINTR) {
                continue;
            }
            log_error("dispatch_block", errno);
            break;
        }
        (void)dispatch_handler(rc_ctp);
    }

    /* Clean shutdown: stop the timer and release waiters; leave shared memory untouched. */
    struct itimerspec disarm;
    memset(&disarm, 0, sizeof disarm);
    (void)timer_settime(tid, 0, &disarm, NULL);
    (void)timer_delete(tid);

    for (size_t i = 0u; i < BRIDGE_MAX_WAITERS; i++) {
        if (g_wmeta[i].active) {
            uint64_t id = g_wmeta[i].id;
            g_wmeta[i].active = 0;
            g_wmeta[i].ocb = NULL;
            if (bridge_core_wait_remove(&g_core, id) == 0) {
                (void)MsgError((rcvid_t)id, EINTR);
            }
        }
    }

    (void)resmgr_detach(dpp, resmgr_id, _RESMGR_DETACH_ALL);
    dispatch_context_free(ctp);
    (void)ConnectDetach(coid);
    (void)pulse_detach(dpp, pulse_code, 0);
    (void)dispatch_destroy(dpp);
    pcimap_close(&g_map);
    return 0;
}
