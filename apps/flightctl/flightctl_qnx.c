/*
 * flightctl: TETHER's QNX 8.0 flight controller.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Drives the MuJoCo quadrotor through /dev/tether0 (devp-ivshmem) using the portable C11
 * hover controller (hover_ctl.c) and decision core (flightctl_core.c), under SCHED_SPORADIC
 * (or SCHED_FIFO), sending packed health beats to the kicker, heartbeats to HAM, structured
 * JSON Lines events to the bridge event ring + trace_logf(), and accepting fault-injection
 * messages on TETHER_FLIGHTCTL_NAME.
 */
#include <devctl.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <math.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include <ha/ham.h>
#include <sys/dispatch.h>
#include <sys/iomsg.h>
#include <sys/neutrino.h>
#include <sys/procmgr.h>
#include <sys/siginfo.h>
#include <sys/trace.h>

#include "flightctl_core.h"
#ifdef TETHER_PREDICTOR
#include "predictor.h"
#endif
#include "hover_ctl.h"
#include "tether_bridge.h"
#include "tether_devctl.h"
#include "tether_fault.h"
#include "tether_health.h"
#include "tether_kicker.h"

#define TETHER_TRACE_CODE        0x54
#define FC_PI                    3.14159265358979323846
#define FC_NS_PER_US             1000ull
#define FC_NS_PER_MS             1000000ull
#define FC_NS_PER_S              1000000000ull
#define FC_RETRY_INTERVAL_NS     (100ull * FC_NS_PER_MS)
#define FC_HAM_INTERVAL_NS       (100ull * FC_NS_PER_MS)
#define FC_FEATURES_WINDOW_NS    (10ull * FC_NS_PER_MS)
#define FC_DEVP_DOWN_SLEEP_NS    (10ull * FC_NS_PER_MS)
#define FC_FAULT_THREAD_PRIO     20
#define FC_DEFAULT_HAM_KILL_CMD  "/system/bin/slay -s KILL flightctl"

#define FC_DENY_LOCK \
    (PROCMGR_ADN_ROOT | PROCMGR_ADN_NONROOT | PROCMGR_AOP_DENY | PROCMGR_AOP_LOCK)

static volatile sig_atomic_t g_stop;
static int                   g_verbose;

static pthread_mutex_t       g_ev_mtx = PTHREAD_MUTEX_INITIALIZER;
static int                   g_tether_fd = -1;
static uint64_t              g_events_dropped;

static pthread_mutex_t       g_fault_mtx = PTHREAD_MUTEX_INITIALIZER;
static int                   g_fault_pending;
static struct tether_fault_msg g_fault_req;

static void on_term_signal(int sig)
{
    (void)sig;
    g_stop = 1;
}

static uint64_t clock_ns(clockid_t clk)
{
    struct timespec ts;
    if (clock_gettime(clk, &ts) != 0) {
        return 0u;
    }
    return (uint64_t)ts.tv_sec * FC_NS_PER_S + (uint64_t)ts.tv_nsec;
}

static uint64_t mono_ns(void)
{
    return clock_ns(CLOCK_MONOTONIC);
}

static uint64_t thread_cpu_ns(void)
{
    return clock_ns(CLOCK_THREAD_CPUTIME_ID);
}

static uint32_t permille_clamped(uint64_t dcpu_ns, uint64_t dt_ns)
{
    if (dt_ns == 0u) {
        return 0u;
    }
    if (dcpu_ns >= dt_ns) {
        return 1000u;
    }
    if (dcpu_ns <= UINT64_MAX / 1000ull) {
        return (uint32_t)((dcpu_ns * 1000ull) / dt_ns);
    }
    uint32_t p = (uint32_t)(dcpu_ns / (dt_ns / 1000ull));
    return (p > 1000u) ? 1000u : p;
}

static void emit_event(const char *event, uint64_t fault_id, int tier, const char *extra)
{
    char line[TETHER_EVENT_MAX_BYTES];
    uint64_t t = mono_ns();
    int len = fc_fmt_event(line, sizeof line, t, event, fault_id, tier, extra);
    if (len < 0) {
        pthread_mutex_lock(&g_ev_mtx);
        g_events_dropped++;
        pthread_mutex_unlock(&g_ev_mtx);
        if (g_verbose) {
            fprintf(stderr, "flightctl: failed to format event '%s'\n", event ? event : "(null)");
        }
        return;
    }

    (void)trace_logf(TETHER_TRACE_CODE, "%s", line);

    pthread_mutex_lock(&g_ev_mtx);
    if (g_tether_fd >= 0) {
        int err = devctl(g_tether_fd, TETHER_EVENT, line, (size_t)len + 1u, NULL);
        if (err != EOK) {
            g_events_dropped++;
        }
    } else {
        g_events_dropped++;
    }
    if (g_verbose) {
        fprintf(stderr, "%s\n", line);
        fflush(stderr);
    }
    pthread_mutex_unlock(&g_ev_mtx);
}

static uint64_t read_events_dropped(void)
{
    pthread_mutex_lock(&g_ev_mtx);
    uint64_t dropped = g_events_dropped;
    pthread_mutex_unlock(&g_ev_mtx);
    return dropped;
}

static void handle_devp_error(int err, int *devp_err_logged, uint64_t *last_reopen_ns)
{
    if (!(*devp_err_logged)) {
        *devp_err_logged = 1;
        char ex[64];
        snprintf(ex, sizeof ex, "\"errno\":%d", err);
        emit_event("DEVP_ERROR", 0u, -1, ex);
    }
    pthread_mutex_lock(&g_ev_mtx);
    if (g_tether_fd >= 0) {
        (void)close(g_tether_fd);
        g_tether_fd = -1;
    }
    pthread_mutex_unlock(&g_ev_mtx);
    *last_reopen_ns = mono_ns();
}

/*
 * Open the kicker IPC endpoint and complete the one-shot registration hello before any
 * beat pulse is sent on this connection.
 *
 * Note: the hello is a blocking MsgSend done at most once per (re)connect; the kicker
 * replies immediately so the control loop does not block long on it.
 */
static int kicker_connect(const char *kicker_name, int initial)
{
    int coid = name_open(kicker_name, 0);
    if (coid == -1) {
        if (initial) {
            emit_event("KICKER_WAIT", 0u, -1, NULL);
        }
        return -1;
    }

    struct tether_kicker_hello hello;
    memset(&hello, 0, sizeof hello);
    hello.type = TETHER_KICKER_HELLO_TYPE;
    hello.version = TETHER_KICKER_HELLO_VERSION;
    hello.reserved = 0u;

    errno = 0;
    long ms_rc = MsgSend(coid, &hello, sizeof hello, NULL, 0);
    if (ms_rc != 0) {
        int herr = (errno != 0) ? errno : EIO;
        char ex[64];
        snprintf(ex, sizeof ex, "\"errno\":%d", herr);
        emit_event("KICKER_HELLO_FAILED", 0u, -1, ex);
        (void)name_close(coid);
        return -1;
    }

    emit_event("KICKER_CONNECTED", 0u, -1, "\"hello\":true");
    return coid;
}

/*
 * Resolve the full absolute path of this executable for HAM restart.
 * On QNX, /proc/self/exefile is a virtual file containing the path (not a symlink);
 * fall back to readlink() in case it is a symlink, then argv0 if it starts with '/'.
 */
static int read_self_exe(char *buf, size_t size, const char *argv0)
{
    if (buf == NULL || size < 2u) {
        return -1;
    }
    buf[0] = '\0';

    int fd = open("/proc/self/exefile", O_RDONLY);
    if (fd >= 0) {
        ssize_t n = read(fd, buf, size - 1u);
        (void)close(fd);
        if (n > 0) {
            size_t len = (size_t)n;
            buf[len] = '\0';
            size_t slen = strlen(buf);
            while (slen > 0u && (buf[slen - 1u] == '\n' || buf[slen - 1u] == '\r')) {
                slen--;
            }
            buf[slen] = '\0';
            if (slen > 0u && buf[0] == '/' && len < size - 1u) {
                return 0;
            }
        }
        buf[0] = '\0';
    }

    ssize_t rl = readlink("/proc/self/exefile", buf, size - 1u);
    if (rl > 0 && (size_t)rl < size - 1u) {
        buf[(size_t)rl] = '\0';
        if (buf[0] == '/') {
            return 0;
        }
        buf[0] = '\0';
    }

    if (argv0 != NULL && argv0[0] == '/') {
        size_t alen = strlen(argv0);
        if (alen < size) {
            memcpy(buf, argv0, alen + 1u);
            return 0;
        }
    }

    return -1;
}

/* ---- Fault-injection receiver thread (SCHED_FIFO priority 20) ---- */

union fault_rx_buf {
    struct _pulse           pulse;
    uint16_t                type;
    struct tether_fault_msg fault;
    uint8_t                 raw[64];
};

static void *fault_thread_fn(void *arg)
{
    int chid = *(int *)arg;
    const uint32_t seu_bits = (uint32_t)(8u * sizeof(struct fc_seu_block));

    while (!g_stop) {
        union fault_rx_buf buf;
        struct _msg_info info;
        memset(&buf, 0, sizeof buf);
        memset(&info, 0, sizeof info);

        rcvid_t rcvid = MsgReceive(chid, &buf, sizeof buf, &info);
        if (rcvid == -1) {
            if (errno == EINTR) {
                continue;
            }
            break;
        }

        if (rcvid == 0) {
            if (buf.pulse.code == _PULSE_CODE_DISCONNECT) {
                (void)ConnectDetach(buf.pulse.scoid);
            }
            continue;
        }

        if (info.msglen >= (ssize_t)sizeof(uint16_t) && buf.type == _IO_CONNECT) {
            (void)MsgReply(rcvid, EOK, NULL, 0);
            continue;
        }

        if (info.msglen == (ssize_t)sizeof(struct tether_fault_msg) &&
            info.srcmsglen == (ssize_t)sizeof(struct tether_fault_msg) &&
            buf.type == TETHER_FAULT_MSG_TYPE) {
            if (fc_fault_validate(&buf.fault, seu_bits) != 0) {
                (void)MsgError(rcvid, EINVAL);
                continue;
            }

            pthread_mutex_lock(&g_fault_mtx);
            int busy = g_fault_pending;
            pthread_mutex_unlock(&g_fault_mtx);
            if (busy) {
                (void)MsgError(rcvid, EBUSY);
                continue;
            }

            /* Reply EOK before storing so a CRASH request cannot kill us before the reply. */
            (void)MsgReply(rcvid, EOK, NULL, 0);

            char ex[128];
            snprintf(ex, sizeof ex,
                     "\"fault\":%" PRIu32 ",\"arg\":%" PRIu32 ",\"arg2\":%" PRIu32,
                     buf.fault.fault, buf.fault.arg, buf.fault.arg2);
            emit_event("FAULT_RX", buf.fault.fault_id, -1, ex);

            pthread_mutex_lock(&g_fault_mtx);
            g_fault_req = buf.fault;
            g_fault_pending = 1;
            pthread_mutex_unlock(&g_fault_mtx);
            continue;
        }

        (void)MsgError(rcvid, ENOSYS);
    }

    return NULL;
}

/* ---- Option parsing helpers ---- */

static int parse_u64(const char *s, uint64_t lo, uint64_t hi, uint64_t *out)
{
    if (s == NULL || s[0] == '\0' || s[0] == '-') {
        return -1;
    }
    char *end = NULL;
    errno = 0;
    unsigned long long v = strtoull(s, &end, 10);
    if (errno != 0 || end == s || *end != '\0' || v < lo || v > hi) {
        return -1;
    }
    *out = (uint64_t)v;
    return 0;
}

static int parse_double(const char *s, double *out)
{
    if (s == NULL || s[0] == '\0') {
        return -1;
    }
    char *end = NULL;
    errno = 0;
    double v = strtod(s, &end);
    if (errno != 0 || end == s || *end != '\0' || !isfinite(v)) {
        return -1;
    }
    *out = v;
    return 0;
}

static int parse_ref_pos(const char *s, double out[3])
{
    if (s == NULL || s[0] == '\0') {
        return -1;
    }
    const char *p = s;
    for (int i = 0; i < 3; i++) {
        char *end = NULL;
        errno = 0;
        double v = strtod(p, &end);
        if (errno != 0 || end == p || !isfinite(v)) {
            return -1;
        }
        out[i] = v;
        if (i < 2) {
            if (*end != ',') {
                return -1;
            }
            p = end + 1;
        } else {
            if (*end != '\0') {
                return -1;
            }
        }
    }
    return 0;
}

static void usage(const char *argv0)
{
    fprintf(stderr,
            "usage: %s [-d PATH] [-r X,Y,Z] [-y DEG] [-s sporadic|fifo]\n"
            "          [-P PRIO] [-L LOWPRIO] [-B BUDGET_US] [-R REPL_US] [-M MAXREPL]\n"
            "          [-t MS] [-W MS] [-C PERMILLE]\n"
            "          [-H] [-h MS] [-l N] [-m N] [-K CMD] [-k NAME]\n"
            "          [-u UID] [-g GID] [-F] [-n SECONDS] [-v]\n"
            "defaults: -s sporadic -P 40 -L 10 -B 500 -R 2000 -M 32 -t 20 -W 1000 -C 500\n"
            "          -h 1000 -l 1 -m 2 -K \"%s\" -k %s\n",
            argv0, FC_DEFAULT_HAM_KILL_CMD, TETHER_KICKER_NAME);
}

int main(int argc, char **argv)
{
    /* Pre-scan argv for boolean LinkGuard flag: -L without digit argument or -G alias */
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "-L") == 0 && (i + 1 >= argc || argv[i + 1][0] < '0' || argv[i + 1][0] > '9')) {
            argv[i] = (char *)"-G";
        }
    }

    const char *opt_dev_path = TETHER_DEV_PATH;
    double opt_ref_pos[3] = {0.0, 0.0, 1.0};
    double opt_yaw_deg = 0.0;
    int opt_sporadic = 1;
    uint64_t opt_prio = 40u;
    uint64_t opt_low_prio = 10u;
    int opt_linkguard = 0;
    uint64_t opt_budget_us = 500u;
    uint64_t opt_repl_us = 2000u;
    uint64_t opt_max_repl = 32u;
    uint64_t opt_wait_ms = 20u;
    uint64_t opt_cpu_win_ms = 1000u;
    uint64_t opt_cpu_thr = 500u;
    int opt_use_ham = 0;
    uint64_t opt_ham_ms = 1000u;
    uint64_t opt_hpdl = 1u;
    uint64_t opt_hpdh = 2u;
    const char *opt_ham_kill_cmd = FC_DEFAULT_HAM_KILL_CMD;
    const char *opt_kicker = TETHER_KICKER_NAME;
    int opt_have_uid = 0;
    uid_t opt_uid = 0;
    int opt_have_gid = 0;
    gid_t opt_gid = 0;
    int opt_features = 0;
    double opt_seconds = 0.0;

    const uint64_t ham_min_ms = (uint64_t)HAMHBEATMIN / FC_NS_PER_MS;

    int opt;
    while ((opt = getopt(argc, argv, "d:r:y:s:P:L:GB:R:M:t:W:C:Hh:l:m:K:k:u:g:Fn:v")) != -1) {
        uint64_t v = 0u;
        switch (opt) {
        case 'G':
            opt_linkguard = 1;
            break;
        case 'd':
            if (optarg[0] == '\0') {
                usage(argv[0]);
                return 2;
            }
            opt_dev_path = optarg;
            break;
        case 'r':
            if (parse_ref_pos(optarg, opt_ref_pos) != 0) {
                usage(argv[0]);
                return 2;
            }
            break;
        case 'y':
            if (parse_double(optarg, &opt_yaw_deg) != 0) {
                usage(argv[0]);
                return 2;
            }
            break;
        case 's':
            if (strcmp(optarg, "sporadic") == 0) {
                opt_sporadic = 1;
            } else if (strcmp(optarg, "fifo") == 0) {
                opt_sporadic = 0;
            } else {
                usage(argv[0]);
                return 2;
            }
            break;
        case 'P':
            if (parse_u64(optarg, 1u, 255u, &opt_prio) != 0) {
                usage(argv[0]);
                return 2;
            }
            break;
        case 'L':
            if (parse_u64(optarg, 1u, 255u, &opt_low_prio) != 0) {
                usage(argv[0]);
                return 2;
            }
            break;
        case 'B':
            if (parse_u64(optarg, 1u, 1000000000u, &opt_budget_us) != 0) {
                usage(argv[0]);
                return 2;
            }
            break;
        case 'R':
            if (parse_u64(optarg, 1u, 1000000000u, &opt_repl_us) != 0) {
                usage(argv[0]);
                return 2;
            }
            break;
        case 'M':
            if (parse_u64(optarg, 1u, 1000u, &opt_max_repl) != 0) {
                usage(argv[0]);
                return 2;
            }
            break;
        case 't':
            if (parse_u64(optarg, 1u, 60000u, &opt_wait_ms) != 0) {
                usage(argv[0]);
                return 2;
            }
            break;
        case 'W':
            if (parse_u64(optarg, 1u, 600000u, &opt_cpu_win_ms) != 0) {
                usage(argv[0]);
                return 2;
            }
            break;
        case 'C':
            if (parse_u64(optarg, 1u, 1000u, &opt_cpu_thr) != 0) {
                usage(argv[0]);
                return 2;
            }
            break;
        case 'H':
            opt_use_ham = 1;
            break;
        case 'h':
            if (parse_u64(optarg, 1u, 3600000u, &opt_ham_ms) != 0) {
                usage(argv[0]);
                return 2;
            }
            break;
        case 'l':
            if (parse_u64(optarg, 1u, 1000u, &opt_hpdl) != 0) {
                usage(argv[0]);
                return 2;
            }
            break;
        case 'm':
            if (parse_u64(optarg, 1u, 1000u, &opt_hpdh) != 0) {
                usage(argv[0]);
                return 2;
            }
            break;
        case 'K':
            if (optarg[0] == '\0') {
                usage(argv[0]);
                return 2;
            }
            opt_ham_kill_cmd = optarg;
            break;
        case 'k':
            if (optarg[0] == '\0') {
                usage(argv[0]);
                return 2;
            }
            opt_kicker = optarg;
            break;
        case 'u':
            if (parse_u64(optarg, 0u, UINT32_MAX, &v) != 0) {
                usage(argv[0]);
                return 2;
            }
            opt_uid = (uid_t)v;
            opt_have_uid = 1;
            break;
        case 'g':
            if (parse_u64(optarg, 0u, UINT32_MAX, &v) != 0) {
                usage(argv[0]);
                return 2;
            }
            opt_gid = (gid_t)v;
            opt_have_gid = 1;
            break;
        case 'F':
            opt_features = 1;
            break;
        case 'n':
            if (parse_double(optarg, &opt_seconds) != 0 ||
                opt_seconds < 0.0 || opt_seconds > 1e9) {
                usage(argv[0]);
                return 2;
            }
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

    if (opt_ham_ms < ham_min_ms) {
        fprintf(stderr,
                "flightctl: -h %" PRIu64 " ms is below HAMHBEATMIN (%" PRIu64 " ms)\n",
                opt_ham_ms, ham_min_ms);
        usage(argv[0]);
        return 2;
    }
    if (opt_hpdl > opt_hpdh) {
        fprintf(stderr,
                "flightctl: -l hpdl (%" PRIu64 ") must not exceed -m hpdh (%" PRIu64 ")\n",
                opt_hpdl, opt_hpdh);
        usage(argv[0]);
        return 2;
    }
    if (opt_sporadic) {
        if (opt_low_prio >= opt_prio) {
            fprintf(stderr,
                    "flightctl: sporadic -L low_prio (%" PRIu64 ") must be below -P prio (%" PRIu64 ")\n",
                    opt_low_prio, opt_prio);
            usage(argv[0]);
            return 2;
        }
        if (opt_budget_us > opt_repl_us) {
            fprintf(stderr,
                    "flightctl: sporadic -B budget (%" PRIu64 " us) must not exceed -R repl (%" PRIu64 " us)\n",
                    opt_budget_us, opt_repl_us);
            usage(argv[0]);
            return 2;
        }
    }

    /* Step 1: hover params, controller, designated SEU block, golden copies, and CPU window. */
    struct hover_params init_params;
    memset(&init_params, 0, sizeof init_params);
    hover_default_params(&init_params,
                         FC_PLANT_MASS, FC_PLANT_JXX, FC_PLANT_JYY, FC_PLANT_JZZ,
                         FC_PLANT_ARM, FC_PLANT_K_YAW, FC_PLANT_F_MAX);

    struct fc_seu_block seu;
    memset(&seu, 0, sizeof seu);
    if (hover_init(&seu.ctl, &init_params) != 0) {
        fprintf(stderr, "flightctl: hover_init failed\n");
        return 1;
    }
    seu.ref.pos[0] = opt_ref_pos[0];
    seu.ref.pos[1] = opt_ref_pos[1];
    seu.ref.pos[2] = opt_ref_pos[2];
    seu.ref.yaw = opt_yaw_deg * (FC_PI / 180.0);

    const struct hover_params golden_p = seu.ctl.p;
    const struct hover_ref golden_ref = seu.ref;

    struct fc_cpu_window cpu_win;
    if (fc_cpu_init(&cpu_win, opt_cpu_win_ms * FC_NS_PER_MS, (uint32_t)opt_cpu_thr) != 0) {
        fprintf(stderr, "flightctl: fc_cpu_init failed\n");
        return 1;
    }

    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_term_signal;
    sigemptyset(&sa.sa_mask);
    sa.sa_flags = 0;
    (void)sigaction(SIGTERM, &sa, NULL);
    (void)sigaction(SIGINT, &sa, NULL);

    /* Step 2: open /dev/tether0 (or -d PATH). */
    int fd = open(opt_dev_path, O_RDWR);
    if (fd < 0) {
        fprintf(stderr, "flightctl: open(%s): %s\n", opt_dev_path, strerror(errno));
        return 1;
    }
    g_tether_fd = fd;

    /* Step 3: attach fault endpoint and start fault thread (SCHED_FIFO priority 20). */
    name_attach_t *attach = name_attach(NULL, TETHER_FLIGHTCTL_NAME, 0u);
    if (attach == NULL) {
        fprintf(stderr, "flightctl: name_attach(%s): %s\n",
                TETHER_FLIGHTCTL_NAME, strerror(errno));
        (void)close(g_tether_fd);
        return 1;
    }
    int fault_chid = attach->chid;

    pthread_attr_t fattr;
    int rc = pthread_attr_init(&fattr);
    if (rc != 0) {
        fprintf(stderr, "flightctl: pthread_attr_init: %s\n", strerror(rc));
        (void)name_detach(attach, 0u);
        (void)close(g_tether_fd);
        return 1;
    }
    rc = pthread_attr_setinheritsched(&fattr, PTHREAD_EXPLICIT_SCHED);
    if (rc == 0) {
        rc = pthread_attr_setschedpolicy(&fattr, SCHED_FIFO);
    }
    struct sched_param fsp;
    memset(&fsp, 0, sizeof fsp);
    fsp.sched_priority = FC_FAULT_THREAD_PRIO;
    if (rc == 0) {
        rc = pthread_attr_setschedparam(&fattr, &fsp);
    }
    pthread_t fault_tid;
    if (rc == 0) {
        rc = pthread_create(&fault_tid, &fattr, fault_thread_fn, &fault_chid);
    }
    (void)pthread_attr_destroy(&fattr);
    if (rc != 0) {
        fprintf(stderr, "flightctl: start fault thread: %s\n", strerror(rc));
        (void)name_detach(attach, 0u);
        (void)close(g_tether_fd);
        return 1;
    }

    /*
     * Step 4: attach to HAM and register death-restart + heartbeat-backstop actions if -H
     * (while still root, before privilege drop). Any failure logs HAM_SETUP and keeps flying
     * so the kicker remains the primary hang path.
     */
    static char ham_restart_line[FC_RESTART_CMD_MAX + 1u];
    ham_entity_t *ham_ehdl = NULL;
    int ham_connected = 0;
    if (opt_use_ham) {
        uint64_t hp_ns = opt_ham_ms * FC_NS_PER_MS;
        int attach_errno = 0;
        int reattached = 0;
        int ham_errno = 0;
        const char *why = NULL;
        const char *death_cond_st = "skipped";
        const char *restart_act_st = "skipped";
        const char *hb_cond_st = "skipped";
        const char *kill_act_st = "skipped";
        int line_len = 0;
        int ham_ok = 0;

        if (ham_connect(0u) == 0) {
            ham_connected = 1;
        }

        errno = 0;
        ham_ehdl = ham_attach_self("flightctl", hp_ns, (int)opt_hpdl, (int)opt_hpdh, 0u);
        if (ham_ehdl == NULL && errno == EEXIST) {
            /* Entity survived a HAM restart: detach stale name once and re-attach. */
            (void)ham_detach_name(0, "flightctl", 0u);
            errno = 0;
            ham_ehdl = ham_attach_self("flightctl", hp_ns, (int)opt_hpdl, (int)opt_hpdh, 0u);
            if (ham_ehdl != NULL) {
                reattached = 1;
            }
        }

        if (ham_ehdl == NULL) {
            attach_errno = (errno != 0) ? errno : EIO;
            ham_errno = attach_errno;
            if (ham_connected) {
                (void)ham_disconnect(0u);
                ham_connected = 0;
            }
            fprintf(stderr, "flightctl: ham_attach_self: %s (continuing without HAM)\n",
                    strerror(attach_errno));
        } else {
            char exe_path[FC_RESTART_CMD_MAX + 16u];
            if (read_self_exe(exe_path, sizeof exe_path, argv[0]) != 0) {
                why = "no_full_path";
            } else {
                int blen = fc_build_restart_cmd(ham_restart_line, sizeof ham_restart_line,
                                                exe_path, argc, argv);
                if (blen < 0) {
                    why = (blen == -ERANGE) ? "line_too_long" : "bad_args";
                } else {
                    line_len = blen;
                }
            }

            if (why == NULL) {
                int death_ok = 0;
                int restart_ok = 0;
                int hb_ok = 0;
                int kill_ok = 0;

                errno = 0;
                ham_condition_t *death_chdl = ham_condition(ham_ehdl, CONDDEATH, "death",
                                                            HREARMAFTERRESTART);
                if (death_chdl != NULL) {
                    death_cond_st = "added";
                    death_ok = 1;

                    errno = 0;
                    ham_action_t *restart_ahdl = ham_action_restart(death_chdl, "restart",
                                                                    ham_restart_line,
                                                                    HREARMAFTERRESTART);
                    if (restart_ahdl != NULL) {
                        restart_act_st = "added";
                        restart_ok = 1;
                    } else if (errno == EEXIST) {
                        restart_act_st = "exists";
                        restart_ok = 1;
                    } else {
                        restart_act_st = "failed";
                        if (ham_errno == 0) {
                            ham_errno = (errno != 0) ? errno : EIO;
                        }
                    }
                } else if (errno == EEXIST) {
                    /* Condition survived via HREARMAFTERRESTART; assume its action survived too. */
                    death_cond_st = "exists";
                    restart_act_st = "exists";
                    death_ok = 1;
                    restart_ok = 1;
                } else {
                    death_cond_st = "failed";
                    restart_act_st = "skipped";
                    if (ham_errno == 0) {
                        ham_errno = (errno != 0) ? errno : EIO;
                    }
                }

                errno = 0;
                ham_condition_t *hb_chdl = ham_condition(ham_ehdl, CONDHBEATMISSEDHIGH,
                                                         "hb_missed", HREARMAFTERRESTART);
                if (hb_chdl != NULL) {
                    hb_cond_st = "added";
                    hb_ok = 1;

                    errno = 0;
                    ham_action_t *kill_ahdl = ham_action_execute(hb_chdl, "kill",
                                                                 opt_ham_kill_cmd,
                                                                 HREARMAFTERRESTART);
                    if (kill_ahdl != NULL) {
                        kill_act_st = "added";
                        kill_ok = 1;
                    } else if (errno == EEXIST) {
                        kill_act_st = "exists";
                        kill_ok = 1;
                    } else {
                        kill_act_st = "failed";
                        if (ham_errno == 0) {
                            ham_errno = (errno != 0) ? errno : EIO;
                        }
                    }
                } else if (errno == EEXIST) {
                    /* Condition survived via HREARMAFTERRESTART; assume its action survived too. */
                    hb_cond_st = "exists";
                    kill_act_st = "exists";
                    hb_ok = 1;
                    kill_ok = 1;
                } else {
                    hb_cond_st = "failed";
                    kill_act_st = "skipped";
                    if (ham_errno == 0) {
                        ham_errno = (errno != 0) ? errno : EIO;
                    }
                }

                ham_ok = (death_ok && restart_ok && hb_ok && kill_ok) ? 1 : 0;
            }
        }

        {
            char ex[320];
            if (why != NULL) {
                snprintf(ex, sizeof ex,
                         "\"ok\":%s,\"why\":\"%s\",\"attach_errno\":%d,\"reattached\":%s,"
                         "\"death_cond\":\"%s\",\"restart_action\":\"%s\","
                         "\"hb_cond\":\"%s\",\"kill_action\":\"%s\","
                         "\"errno\":%d,\"line_len\":%d",
                         ham_ok ? "true" : "false", why, attach_errno,
                         reattached ? "true" : "false",
                         death_cond_st, restart_act_st, hb_cond_st, kill_act_st,
                         ham_errno, line_len);
            } else {
                snprintf(ex, sizeof ex,
                         "\"ok\":%s,\"attach_errno\":%d,\"reattached\":%s,"
                         "\"death_cond\":\"%s\",\"restart_action\":\"%s\","
                         "\"hb_cond\":\"%s\",\"kill_action\":\"%s\","
                         "\"errno\":%d,\"line_len\":%d",
                         ham_ok ? "true" : "false", attach_errno,
                         reattached ? "true" : "false",
                         death_cond_st, restart_act_st, hb_cond_st, kill_act_st,
                         ham_errno, line_len);
            }
            emit_event("HAM_SETUP", 0u, -1, ex);
        }
    }

    /* Step 5: set control thread (main thread) scheduling. */
    struct sched_param sp;
    memset(&sp, 0, sizeof sp);
    sp.sched_priority = (int)opt_prio;
    int policy = opt_sporadic ? SCHED_SPORADIC : SCHED_FIFO;
    if (opt_sporadic) {
        sp.sched_ss_low_priority = (int)opt_low_prio;
        sp.sched_ss_max_repl = (int)opt_max_repl;
        sp.sched_ss_init_budget.tv_sec = (time_t)(opt_budget_us / 1000000ull);
        sp.sched_ss_init_budget.tv_nsec = (long)((opt_budget_us % 1000000ull) * FC_NS_PER_US);
        sp.sched_ss_repl_period.tv_sec = (time_t)(opt_repl_us / 1000000ull);
        sp.sched_ss_repl_period.tv_nsec = (long)((opt_repl_us % 1000000ull) * FC_NS_PER_US);
    }
    rc = pthread_setschedparam(pthread_self(), policy, &sp);
    if (rc != 0) {
        fprintf(stderr, "flightctl: pthread_setschedparam(%s): %s\n",
                opt_sporadic ? "SCHED_SPORADIC" : "SCHED_FIFO", strerror(rc));
        if (ham_ehdl != NULL) {
            (void)ham_detach_self(ham_ehdl, 0u);
        }
        if (ham_connected) {
            (void)ham_disconnect(0u);
        }
        g_stop = 1;
        (void)name_detach(attach, 0u);
        (void)pthread_join(fault_tid, NULL);
        (void)close(g_tether_fd);
        return 1;
    }

    /* Setup LinkGuard PROCMGR_EVENT_PATHSPACE notification before privilege drop/lock */
    int path_chid = -1;
    int path_coid = -1;
    int path_ev_id = -1;
    struct sigevent path_ev;
    memset(&path_ev, 0, sizeof path_ev);
    if (opt_linkguard) {
        struct nto_channel_config pcfg;
        memset(&pcfg, 0, sizeof pcfg);
        SIGEV_NONE_INIT(&pcfg.event);
        pcfg.num_pulses = 16u;
        pcfg.rearm_threshold = 8u;
        pcfg.options = _NTO_CHO_CUSTOM_EVENT;
        path_chid = ChannelCreatePulsePool(_NTO_CHF_PRIVATE | _NTO_CHF_FIXED_PRIORITY, &pcfg);
        if (path_chid >= 0) {
            path_coid = ConnectAttach(0u, 0, path_chid, _NTO_SIDE_CHANNEL, 0);
            if (path_coid >= 0) {
                SIGEV_PULSE_INIT(&path_ev, path_coid, (short)opt_prio, _PULSE_CODE_MINAVAIL + 5, 0);
                SIGEV_MAKE_UPDATEABLE(&path_ev);
                if (MsgRegisterEvent(&path_ev, SYSMGR_COID) == 0) {
                    path_ev_id = procmgr_event_notify_add(PROCMGR_EVENT_PATHSPACE, &path_ev);
                    if (path_ev_id == -1) {
                        (void)MsgUnregisterEvent(&path_ev);
                        (void)ConnectDetach(path_coid);
                        path_coid = -1;
                        (void)ChannelDestroy(path_chid);
                        path_chid = -1;
                    }
                } else {
                    (void)ConnectDetach(path_coid);
                    path_coid = -1;
                    (void)ChannelDestroy(path_chid);
                    path_chid = -1;
                }
            } else {
                (void)ChannelDestroy(path_chid);
                path_chid = -1;
            }
        }
    }

    /* Step 6: drop privileges (setgid, setuid, then procmgr_ability deny+lock). */
    if (opt_have_uid) {
        /*
         * The kicker runs as another user (KH-01). MsgSendPulse() to a channel of a different uid needs
         * PROCMGR_AID_CONNECTION, which a non-root process does not have, so every beat failed with EPERM.
         * Grant it to the non-root domain while still root, and lock it. Nothing else is granted.
         */
        int cn_rc = procmgr_ability(0,
                                    PROCMGR_ADN_NONROOT | PROCMGR_AOP_ALLOW | PROCMGR_AOP_LOCK |
                                        PROCMGR_AID_CONNECTION,
                                    PROCMGR_AID_EOL);
        if (cn_rc != 0) {
            fprintf(stderr, "flightctl: procmgr_ability(CONNECTION): %s\n",
                    strerror((cn_rc == -1) ? errno : cn_rc));
        }
    }
    if (opt_have_gid) {
        if (setgid(opt_gid) != 0) {
            fprintf(stderr, "flightctl: setgid(%u): %s\n", (unsigned)opt_gid, strerror(errno));
            if (ham_ehdl != NULL) {
                (void)ham_detach_self(ham_ehdl, 0u);
            }
            if (ham_connected) {
                (void)ham_disconnect(0u);
            }
            g_stop = 1;
            (void)name_detach(attach, 0u);
            (void)pthread_join(fault_tid, NULL);
            (void)close(g_tether_fd);
            return 1;
        }
    }
    if (opt_have_uid) {
        if (setuid(opt_uid) != 0) {
            fprintf(stderr, "flightctl: setuid(%u): %s\n", (unsigned)opt_uid, strerror(errno));
            if (ham_ehdl != NULL) {
                (void)ham_detach_self(ham_ehdl, 0u);
            }
            if (ham_connected) {
                (void)ham_disconnect(0u);
            }
            g_stop = 1;
            (void)name_detach(attach, 0u);
            (void)pthread_join(fault_tid, NULL);
            (void)close(g_tether_fd);
            return 1;
        }
    }
    int pa_rc = procmgr_ability(0,
                                FC_DENY_LOCK | PROCMGR_AID_IO,
                                FC_DENY_LOCK | PROCMGR_AID_MEM_PHYS,
                                FC_DENY_LOCK | PROCMGR_AID_INTERRUPT,
                                FC_DENY_LOCK | PROCMGR_AID_SPAWN,
                                FC_DENY_LOCK | PROCMGR_AID_SETUID,
                                FC_DENY_LOCK | PROCMGR_AID_SETGID,
                                FC_DENY_LOCK | PROCMGR_AID_PRIORITY,
                                FC_DENY_LOCK | PROCMGR_AID_PATHSPACE,
                                PROCMGR_AID_EOL);
    if (pa_rc != 0) {
        int err = (pa_rc == -1) ? errno : pa_rc;
        fprintf(stderr, "flightctl: procmgr_ability: %s\n", strerror(err));
        if (ham_ehdl != NULL) {
            (void)ham_detach_self(ham_ehdl, 0u);
        }
        if (ham_connected) {
            (void)ham_disconnect(0u);
        }
        g_stop = 1;
        (void)name_detach(attach, 0u);
        (void)pthread_join(fault_tid, NULL);
        (void)close(g_tether_fd);
        return 1;
    }

    /* Step 7: least-privilege self-check and LEAST_PRIV event. */
    int io_errno = 0;
    errno = 0;
    if (ThreadCtl(_NTO_TCTL_IO, 0) == -1) {
        io_errno = errno;
    }
    int wdt_errno = 0;
    errno = 0;
    int wdt_fd = open(WDT_DEV_PATH, O_RDWR);
    if (wdt_fd >= 0) {
        (void)close(wdt_fd);
        wdt_errno = 0;
    } else {
        wdt_errno = errno;
    }
    int lp_ok = (io_errno == EPERM && wdt_errno != 0) ? 1 : 0;
    if (!lp_ok) {
        fprintf(stderr,
                "flightctl: WARNING: least-privilege self-check FAILED "
                "(io_errno=%d, wdt_errno=%d)\n",
                io_errno, wdt_errno);
    }
    {
        char ex[128];
        snprintf(ex, sizeof ex,
                 "\"io_errno\":%d,\"wdt_errno\":%d,\"ok\":%s",
                 io_errno, wdt_errno, lp_ok ? "true" : "false");
        emit_event("LEAST_PRIV", 0u, -1, ex);
    }

    /*
     * Step 8: connect to kicker and send hello AFTER privilege drop so kicker -c UID sees
     * flightctl's dropped effective UID. Non-fatal if absent or hello fails; retry every 100 ms.
     */
    int kicker_coid = kicker_connect(opt_kicker, 1);
    uint64_t last_kicker_try_ns = mono_ns();

    /* Step 9: START event. */
    {
        char ex[512];
        snprintf(ex, sizeof ex,
                 "\"pid\":%ld,\"uid\":%u,\"sched\":\"%s\",\"prio\":%" PRIu64
                 ",\"low_prio\":%" PRIu64 ",\"budget_us\":%" PRIu64
                 ",\"repl_us\":%" PRIu64 ",\"max_repl\":%" PRIu64
                 ",\"cpu_win_ms\":%" PRIu64 ",\"cpu_thr\":%" PRIu64
                 ",\"ham\":%d,\"ham_ms\":%" PRIu64 ",\"hpdl\":%" PRIu64
                 ",\"hpdh\":%" PRIu64 ",\"ref\":[%.6g,%.6g,%.6g],\"yaw_deg\":%.6g",
                 (long)getpid(), (unsigned)getuid(),
                 opt_sporadic ? "sporadic" : "fifo",
                 opt_prio, opt_low_prio, opt_budget_us, opt_repl_us, opt_max_repl,
                 opt_cpu_win_ms, opt_cpu_thr,
                 opt_use_ham, opt_ham_ms, opt_hpdl, opt_hpdh,
                 opt_ref_pos[0], opt_ref_pos[1], opt_ref_pos[2], opt_yaw_deg);
        emit_event("START", 0u, -1, ex);
    }

    /* ---- Main control loop (no heap allocation from here until exit) ---- */
    struct fc_stale stale_st;
    memset(&stale_st, 0, sizeof stale_st);

    uint64_t start_ns = mono_ns();
    uint64_t stop_at_ns = (opt_seconds > 0.0)
                              ? (start_ns + (uint64_t)(opt_seconds * 1e9))
                              : 0u;
    uint64_t last_frame = 0u;
    uint64_t prev_sim_ns = 0u;
    int      have_prev_sim = 0;
    int      bad_state_logged = 0;
    int      devp_err_logged = 0;
    uint64_t last_reopen_ns = start_ns;

    uint64_t total_frames = 0u;
    uint64_t total_timeouts = 0u;
    uint32_t beat_counter = 0u;

    int      have_ham_hb = 0;
    uint64_t last_ham_hb_ns = 0u;

    uint64_t last_seu_fault_id = 0u;
    int      overrun_active = 0;
    uint64_t overrun_fault_id = 0u;
    uint64_t overrun_end_ns = 0u;
    uint32_t overrun_extra_us = 0u;
    uint64_t overrun_start_ns = 0u;
    uint64_t overrun_ramp_ns = 0u; /* 0: the full extra load at once */

#ifdef TETHER_PREDICTOR
    {
        /* the Session is built here, once, before the loop */
        char ex[96];
        snprintf(ex, sizeof ex, "\"infer_cpu_ns_mean\":%" PRIu64 ",\"inferences\":10000", predictor_init());
        emit_event("PREDICTOR", 0u, -1, ex);
    }
#endif
    /* -F 10 ms feature window state. */
    uint64_t feat_t0_ns = start_ns;
    uint64_t feat_cpu0_ns = thread_cpu_ns();
    uint64_t feat_passes = 0u;
    uint64_t feat_low_prio = 0u;
    uint64_t feat_frames = 0u;
    uint64_t feat_timeouts = 0u;
    uint64_t feat_max_ia_us = 0u;
    uint64_t last_cap_ns = 0u;
    int      have_last_cap = 0;

    while (!g_stop) {
        if (stop_at_ns != 0u && mono_ns() >= stop_at_ns) {
            break;
        }

        /* Apply any pending fault request at the top of the pass. */
        int have_fault = 0;
        struct tether_fault_msg freq;
        memset(&freq, 0, sizeof freq);
        pthread_mutex_lock(&g_fault_mtx);
        if (g_fault_pending) {
            freq = g_fault_req;
            g_fault_pending = 0;
            have_fault = 1;
        }
        pthread_mutex_unlock(&g_fault_mtx);

        if (have_fault) {
            switch (freq.fault) {
            case TETHER_FAULT_CRASH:
                emit_event("FAULT_CRASH", freq.fault_id, 1, NULL);
                (void)raise(SIGSEGV);
                break;

            case TETHER_FAULT_HANG:
                emit_event("FAULT_HANG", freq.fault_id, 2, NULL);
                for (;;) {
                    (void)sleep(1000u);
                }
                break;

            case TETHER_FAULT_OVERRUN: {
                overrun_active = 1;
                overrun_fault_id = freq.fault_id;
                overrun_extra_us = freq.arg2;
                overrun_ramp_ns = 0u;
                overrun_end_ns = mono_ns() + (uint64_t)freq.arg * FC_NS_PER_MS;
                char ex[96];
                snprintf(ex, sizeof ex,
                         "\"dur_ms\":%" PRIu32 ",\"cpu_us\":%" PRIu32,
                         freq.arg, freq.arg2);
                emit_event("FAULT_OVERRUN_BEGIN", freq.fault_id, 2, ex);
                break;
            }

            case TETHER_FAULT_CREEP: {
                overrun_active = 1;
                overrun_fault_id = freq.fault_id;
                overrun_extra_us = freq.arg2;
                overrun_start_ns = mono_ns();
                overrun_ramp_ns = (uint64_t)freq.arg * FC_NS_PER_MS;
                overrun_end_ns = overrun_start_ns + overrun_ramp_ns + (uint64_t)TETHER_CREEP_HOLD_MS * FC_NS_PER_MS;
                char ex[128];
                snprintf(ex, sizeof ex, "\"ramp_ms\":%" PRIu32 ",\"cpu_us\":%" PRIu32, freq.arg, freq.arg2);
                emit_event("FAULT_OVERRUN_BEGIN", freq.fault_id, 2, ex);
                break;
            }

            case TETHER_FAULT_SEU: {
                last_seu_fault_id = freq.fault_id;
                (void)fc_seu_flip(&seu, freq.arg);
                char ex[64];
                snprintf(ex, sizeof ex, "\"bit\":%" PRIu32, freq.arg);
                emit_event("SEU_FLIP", freq.fault_id, -1, ex);
                break;
            }

            default:
                break;
            }
        }

        /* Sanity-check the SEU block before computing; fail-stop on corruption. */
        int seu_rc = fc_seu_check(&seu, &golden_p, &golden_ref);
        if (seu_rc != FC_SEU_OK) {
            char ex[64];
            snprintf(ex, sizeof ex, "\"check\":%d", seu_rc);
            emit_event("SEU_DETECTED", last_seu_fault_id, 1, ex);
            abort();
        }

        /* Apply active OVERRUN busy-spin on this thread's CPU clock. */
        if (overrun_active) {
            uint64_t now_ov = mono_ns();
            if (now_ov >= overrun_end_ns) {
                overrun_active = 0;
                emit_event("FAULT_OVERRUN_END", overrun_fault_id, 2, NULL);
            } else {
                uint32_t extra_us = overrun_ramp_ns == 0u
                    ? overrun_extra_us
                    : fc_creep_extra_us(now_ov - overrun_start_ns, overrun_ramp_ns, overrun_extra_us);
                uint64_t target_cpu = thread_cpu_ns() + (uint64_t)extra_us * FC_NS_PER_US;
                while (!g_stop && thread_cpu_ns() < target_cpu) {
                    /* intentional CPU burn */
                }
            }
        }

        /* Wait for next host frame or recover from a downed driver. */
        int got_frame = 0;
        int skip_stale = 0;
        if (g_tether_fd < 0) {
            if (!opt_linkguard || path_chid < 0) {
                struct timespec ts;
                ts.tv_sec = 0;
                ts.tv_nsec = (long)FC_DEVP_DOWN_SLEEP_NS;
                (void)nanosleep(&ts, NULL);

                total_timeouts++;
                feat_timeouts++;
                got_frame = 0;

                uint64_t now_r = mono_ns();
                if (now_r >= last_reopen_ns && (now_r - last_reopen_ns) >= FC_RETRY_INTERVAL_NS) {
                    last_reopen_ns = now_r;
                    int nfd = open(opt_dev_path, O_RDWR);
                    if (nfd >= 0) {
                        pthread_mutex_lock(&g_ev_mtx);
                        g_tether_fd = nfd;
                        pthread_mutex_unlock(&g_ev_mtx);
                        devp_err_logged = 0;
                        last_frame = 0u;
                        have_prev_sim = 0;
                    }
                }
            } else {
                /* LinkGuard active: drain pending pulses non-blockingly */
                uint64_t z = 0u;
                (void)TimerTimeout(CLOCK_MONOTONIC, _NTO_TIMEOUT_RECEIVE, NULL, &z, NULL);
                struct _pulse pbuf;
                while (MsgReceivePulse(path_chid, &pbuf, sizeof pbuf, NULL) == 0) {
                    /* drained */
                }

                /* Immediately attempt open */
                int nfd = open(opt_dev_path, O_RDWR);
                if (nfd < 0) {
                    uint64_t w = FC_DEVP_DOWN_SLEEP_NS;
                    (void)TimerTimeout(CLOCK_MONOTONIC, _NTO_TIMEOUT_RECEIVE, NULL, &w, NULL);
                    if (MsgReceivePulse(path_chid, &pbuf, sizeof pbuf, NULL) == 0) {
                        nfd = open(opt_dev_path, O_RDWR);
                    }
                }

                if (nfd >= 0) {
                    pthread_mutex_lock(&g_ev_mtx);
                    g_tether_fd = nfd;
                    pthread_mutex_unlock(&g_ev_mtx);
                    devp_err_logged = 0;
                    last_frame = 0u;
                    have_prev_sim = 0;
                    last_reopen_ns = mono_ns();
                    /* Fall straight into TETHER_WAIT_FRAME branch on this iteration */
                    goto wait_frame_label;
                } else {
                    total_timeouts++;
                    feat_timeouts++;
                    got_frame = 0;
                }
            }
        } else {
wait_frame_label: ;
            union tether_wait_io io;
            memset(&io, 0, sizeof io);
            io.req.last_frame = last_frame;
            io.req.timeout_us = (uint32_t)(opt_wait_ms * 1000u);

            int err = devctl(g_tether_fd, TETHER_WAIT_FRAME, &io, sizeof io, NULL);
            if (err == EOK) {
                devp_err_logged = 0;
                total_frames++;
                feat_frames++;
                got_frame = 1;

                if (have_last_cap && io.resp.captured_mono_ns >= last_cap_ns) {
                    uint64_t gap_us = (io.resp.captured_mono_ns - last_cap_ns) / FC_NS_PER_US;
                    if (gap_us > feat_max_ia_us) {
                        feat_max_ia_us = gap_us;
                    }
                }
                last_cap_ns = io.resp.captured_mono_ns;
                have_last_cap = 1;

                if (io.resp.frame_no < last_frame) {
                    char ex[96];
                    snprintf(ex, sizeof ex,
                             "\"prev_frame\":%" PRIu64 ",\"frame_no\":%" PRIu64,
                             last_frame, io.resp.frame_no);
                    emit_event("HOST_RESTART", 0u, -1, ex);
                    hover_reset(&seu.ctl);
                    have_prev_sim = 0;
                }
                last_frame = io.resp.frame_no;

                int reset_needed = 0;
                double dt = fc_dt(prev_sim_ns, io.resp.state.sim_time_ns,
                                  have_prev_sim, &reset_needed);
                if (reset_needed) {
                    hover_reset(&seu.ctl);
                }
                prev_sim_ns = io.resp.state.sim_time_ns;
                have_prev_sim = 1;

                struct hover_state hst;
                if (fc_state_from_tether(&io.resp.state, &hst) != 0) {
                    if (!bad_state_logged) {
                        bad_state_logged = 1;
                        emit_event("BAD_STATE", 0u, -1, NULL);
                    }
                } else {
                    float motor[4];
                    if (hover_step(&seu.ctl, &hst, &seu.ref, dt, motor) != 0) {
                        if (!bad_state_logged) {
                            bad_state_logged = 1;
                            emit_event("BAD_STATE", 0u, -1, NULL);
                        }
                    } else {
                        bad_state_logged = 0;
                        struct tether_cmd cmd;
                        memset(&cmd, 0, sizeof cmd);
                        cmd.guest_mono_ns = mono_ns();
                        cmd.motor[0] = motor[0];
                        cmd.motor[1] = motor[1];
                        cmd.motor[2] = motor[2];
                        cmd.motor[3] = motor[3];
                        cmd.heartbeat = (uint32_t)io.resp.frame_no;
                        cmd.reserved0 = 0u;

                        int put_err = devctl(g_tether_fd, TETHER_PUT_CMD, &cmd, sizeof cmd, NULL);
                        if (put_err != EOK && put_err != EINTR) {
                            handle_devp_error(put_err, &devp_err_logged, &last_reopen_ns);
                        }
                    }
                }
            } else if (err == ETIMEDOUT) {
                total_timeouts++;
                feat_timeouts++;
                got_frame = 0;
            } else if (err == EINTR) {
                skip_stale = 1;
                if (g_stop) {
                    break;
                }
            } else {
                total_timeouts++;
                feat_timeouts++;
                got_frame = 0;
                handle_devp_error(err, &devp_err_logged, &last_reopen_ns);
            }
        }

        uint64_t now_ns = mono_ns();
        uint64_t cpu_ns = thread_cpu_ns();

        if (!skip_stale) {
            uint64_t stale_dur_ns = 0u;
            int st_ev = fc_stale_update(&stale_st, got_frame, now_ns, &stale_dur_ns);
            if (st_ev == FC_STALE_BEGIN) {
                emit_event("DATA_STALE", 0u, -1, NULL);
            } else if (st_ev == FC_STALE_END) {
                uint64_t stale_ms = stale_dur_ns / FC_NS_PER_MS;
                char ex[64];
                snprintf(ex, sizeof ex, "\"stale_ms\":%" PRIu64, stale_ms);
                emit_event("DATA_RESUMED", 0u, -1, ex);
            }
        }

        /* Update tumbling CPU budget window. */
        int prev_blown = cpu_win.blown;
        if (fc_cpu_update(&cpu_win, now_ns, cpu_ns)) {
            if (cpu_win.blown != prev_blown) {
                char ex[64];
                snprintf(ex, sizeof ex, "\"cpu_permille\":%" PRIu32, cpu_win.last_permille);
                uint64_t bf_id = overrun_fault_id;
                int bf_tier = (bf_id != 0u) ? 2 : -1;
                if (cpu_win.blown) {
                    emit_event("BUDGET_BLOWN", bf_id, bf_tier, ex);
                } else {
                    emit_event("BUDGET_OK", bf_id, bf_tier, ex);
                }
            }
            if (!overrun_active && !cpu_win.blown) {
                overrun_fault_id = 0u;
            }
        }

        /* Send liveness beat pulse to kicker (or reconnect at most every 100 ms). */
        beat_counter++;
        uint32_t beat_val = tether_beat_pack(beat_counter, cpu_win.last_permille,
                                             stale_st.stale, cpu_win.blown);
        if (kicker_coid >= 0) {
            if (MsgSendPulse(kicker_coid, -1, TETHER_PULSE_CODE_BEAT, (long)beat_val) == -1) {
                int kerr = errno;
                (void)name_close(kicker_coid);
                kicker_coid = -1;
                last_kicker_try_ns = now_ns;
                char ex[64];
                snprintf(ex, sizeof ex, "\"errno\":%d", kerr);
                emit_event("KICKER_LOST", 0u, -1, ex);
            }
        } else if (now_ns >= last_kicker_try_ns &&
                   (now_ns - last_kicker_try_ns) >= FC_RETRY_INTERVAL_NS) {
            last_kicker_try_ns = now_ns;
            /* Blocking hello MsgSend inside kicker_connect(), at most once per reconnect. */
            kicker_coid = kicker_connect(opt_kicker, 0);
        }

        /* HAM heartbeat at most every 100 ms, withheld while CPU budget is blown. */
        if (ham_ehdl != NULL && !cpu_win.blown) {
            if (!have_ham_hb ||
                (now_ns >= last_ham_hb_ns && (now_ns - last_ham_hb_ns) >= FC_HAM_INTERVAL_NS)) {
                (void)ham_heartbeat();
                last_ham_hb_ns = now_ns;
                have_ham_hb = 1;
            }
        }

        /* Optional 10 ms predictor feature vector (-F). */
        if (opt_features) {
            feat_passes++;
            if (opt_sporadic) {
                int cur_pol = 0;
                struct sched_param cur_sp;
                memset(&cur_sp, 0, sizeof cur_sp);
                if (pthread_getschedparam(pthread_self(), &cur_pol, &cur_sp) == 0 &&
                    cur_sp.sched_curpriority == (int)opt_low_prio) {
                    feat_low_prio++;
                }
            }
            if (now_ns >= feat_t0_ns && (now_ns - feat_t0_ns) >= FC_FEATURES_WINDOW_NS) {
                uint64_t fdt_ns = now_ns - feat_t0_ns;
                uint64_t fdcpu_ns = (cpu_ns >= feat_cpu0_ns) ? (cpu_ns - feat_cpu0_ns) : 0u;
                uint32_t fperm = permille_clamped(fdcpu_ns, fdt_ns);
                char ex[384];
                snprintf(ex, sizeof ex,
                         "\"cpu_permille\":%" PRIu32 ",\"passes\":%" PRIu64
                         ",\"passes_at_low_prio\":%" PRIu64 ",\"frames\":%" PRIu64
                         ",\"timeouts\":%" PRIu64 ",\"max_interarrival_us\":%" PRIu64
                         ",\"seu_detected\":0",
                         fperm, feat_passes, feat_low_prio,
                         feat_frames, feat_timeouts, feat_max_ia_us);
#ifdef TETHER_PREDICTOR
                /* advisory only: nothing in the control loop, heartbeat or kicker reads this */
                {
                    const uint64_t base[PREDICTOR_BASE] = {fperm, feat_passes, feat_low_prio,
                                                           feat_frames, feat_timeouts, feat_max_ia_us};
                    int warn = 0;
                    uint32_t p_permille = predictor_push(base, &warn);
                    size_t used = strlen(ex);
                    snprintf(ex + used, sizeof ex - used,
                             ",\"warn_p_permille\":%" PRIu32 ",\"warn\":%d", p_permille, warn);
                }
#endif
                emit_event("FEATURES", 0u, -1, ex);

                feat_t0_ns = now_ns;
                feat_cpu0_ns = cpu_ns;
                feat_passes = 0u;
                feat_low_prio = 0u;
                feat_frames = 0u;
                feat_timeouts = 0u;
                feat_max_ia_us = 0u;
            } else if (now_ns < feat_t0_ns) {
                feat_t0_ns = now_ns;
                feat_cpu0_ns = cpu_ns;
            }
        }
    }

    /* Clean exit: emit EXIT, detach HAM (so intentional stop does not restart), detach name, close. */
    {
        uint64_t dropped = read_events_dropped();
        char ex[256];
        snprintf(ex, sizeof ex,
                 "\"frames\":%" PRIu64 ",\"timeouts\":%" PRIu64
                 ",\"stale_episodes\":%" PRIu64 ",\"budget_blown_windows\":%" PRIu64
                 ",\"events_dropped\":%" PRIu64,
                 total_frames, total_timeouts, stale_st.episodes,
                 cpu_win.blown_windows, dropped);
        emit_event("EXIT", 0u, -1, ex);
    }

    if (ham_ehdl != NULL) {
        (void)ham_detach_self(ham_ehdl, 0u);
    }
    if (ham_connected) {
        (void)ham_disconnect(0u);
    }
    if (kicker_coid >= 0) {
        (void)name_close(kicker_coid);
    }

    g_stop = 1;
    if (name_detach(attach, 0u) != 0) {
        (void)ChannelDestroy(fault_chid);
    }
    (void)pthread_join(fault_tid, NULL);

    pthread_mutex_lock(&g_ev_mtx);
    if (g_tether_fd >= 0) {
        (void)close(g_tether_fd);
        g_tether_fd = -1;
    }
    pthread_mutex_unlock(&g_ev_mtx);

    if (path_coid >= 0) {
        if (path_ev_id != -1) {
            (void)procmgr_event_notify_delete(path_ev_id);
        }
        (void)MsgUnregisterEvent(&path_ev);
        (void)ConnectDetach(path_coid);
    }
    if (path_chid >= 0) {
        (void)ChannelDestroy(path_chid);
    }

    return 0;
}
