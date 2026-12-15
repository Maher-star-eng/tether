/*
 * kicker: TETHER's QNX 8.0 health-gated watchdog kicker.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Owns /dev/wdt0 and kicks the hardware watchdog ONLY while flightctl is healthy.
 * When flightctl hangs or overruns its CPU budget, kicker raises safe_state_req on
 * /dev/tether0, SIGKILLs flightctl (so HAM restarts it), and keeps kicking through a
 * bounded grace window. If no new controller comes back healthy in time (or too many
 * recoveries happen within the window), kicker stops kicking permanently until reboot.
 *
 * Hard design rules (docs/decisions.md HANG-01, THRESH-02, WDT-01, CLOCK-01):
 *   - Never disables the watchdog and never sets the LOCK bit (not even on SIGTERM).
 *   - Clears safe_state_req exactly once at start-up (KH-01: it is the flag's only writer, and the shared
 *     memory outlives a VM reset); after that it only clears a flag it raised in this run.
 *   - Drops privileges to -u/-g (required unless -X) and locks abilities to SIGNAL only.
 */
#include <devctl.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include <sys/dispatch.h>
#include <sys/iomsg.h>
#include <sys/neutrino.h>
#include <sys/procmgr.h>
#include <sys/siginfo.h>
#include <sys/trace.h>
#include <sys/types.h>

#include "kicker_core.h"
#include "tether_bridge.h"
#include "tether_devctl.h"
#include "tether_health.h"
#include "tether_kicker.h"

#define TETHER_TRACE_CODE 0x54

#define KICKER_PULSE_CODE_TICK (TETHER_PULSE_CODE_BEAT + 1)
_Static_assert(KICKER_PULSE_CODE_TICK != TETHER_PULSE_CODE_BEAT,
               "KICKER_PULSE_CODE_TICK must differ from TETHER_PULSE_CODE_BEAT");
_Static_assert(KICKER_PULSE_CODE_TICK >= _PULSE_CODE_MINAVAIL &&
               KICKER_PULSE_CODE_TICK <= _PULSE_CODE_MAXAVAIL,
               "KICKER_PULSE_CODE_TICK must lie in [_PULSE_CODE_MINAVAIL, _PULSE_CODE_MAXAVAIL]");

static volatile sig_atomic_t g_stop;
static int                   g_verbose;
static int                   g_tether_fd = -1;
static uint64_t              g_events_dropped;
static const char           *g_tether_path = TETHER_DEV_PATH;
static int                   g_linkguard;

static int kicker_tether_devctl(int dcmd, void *data, size_t nbytes)
{
    if (!g_linkguard) {
        return (g_tether_fd >= 0) ? devctl(g_tether_fd, dcmd, data, nbytes, NULL) : EBADF;
    }
    int err = (g_tether_fd >= 0) ? devctl(g_tether_fd, dcmd, data, nbytes, NULL) : EBADF;
    if (g_tether_fd < 0 || err == EBADF || err == ESRCH || err == ENOSYS || err == ENXIO) {
        if (g_tether_fd >= 0) {
            (void)close(g_tether_fd);
            g_tether_fd = -1;
        }
        g_tether_fd = open(g_tether_path, O_RDWR);
        if (g_tether_fd >= 0) {
            err = devctl(g_tether_fd, dcmd, data, nbytes, NULL);
        } else {
            err = EBADF;
        }
    }
    return err;
}

static void on_term_signal(int sig)
{
    (void)sig;
    /* Intentionally never disables the watchdog: stopping kicker lets it bite. */
    g_stop = 1;
}

static uint64_t mono_ns(void)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        return 0u;
    }
    return (uint64_t)ts.tv_sec * KC_NS_PER_S + (uint64_t)ts.tv_nsec;
}

static void emit_event(const char *event, int tier, const char *extra)
{
    char line[TETHER_EVENT_MAX_BYTES];
    uint64_t t = mono_ns();
    int len = kc_fmt_event(line, sizeof line, t, event, tier, extra);
    if (len < 0) {
        g_events_dropped++;
        if (g_verbose) {
            fprintf(stderr, "kicker: failed to format event '%s'\n",
                    event != NULL ? event : "(null)");
        }
        return;
    }

    (void)trace_logf(TETHER_TRACE_CODE, "%s", line);

    int err = kicker_tether_devctl(TETHER_EVENT, line, (size_t)len + 1u);
    if (err != EOK) {
        g_events_dropped++;
        if (g_verbose) {
            fprintf(stderr, "kicker: TETHER_EVENT(%s) failed: %s\n",
                    event, strerror(err));
        }
    }

    printf("%s\n", line);
    fflush(stdout);

    if (g_verbose) {
        fprintf(stderr, "kicker: %s\n", line);
        fflush(stderr);
    }
}

static void execute_actions(int wdt_fd, uint64_t wdt_ms, const struct kc_result *res,
                            int *last_kick_errno)
{
    uint32_t act = res->actions;
    if (act == 0u) {
        return;
    }

    /* 1. SET_FLAG */
    if ((act & KC_ACT_SET_FLAG) != 0u) {
        uint32_t flags = TETHER_FLAG_SAFE_STATE_REQ;
        int err = kicker_tether_devctl(TETHER_SET_FLAGS, &flags, sizeof flags);
        char ex[64];
        snprintf(ex, sizeof ex, "\"ok\":%s,\"errno\":%d",
                 (err == EOK) ? "true" : "false", err);
        emit_event("SAFE_REQ_SET", -1, ex);
    }

    /* 2. KILL */
    if ((act & KC_ACT_KILL) != 0u) {
        int kerr = 0;
        if (res->kill_pid > 0) {
            errno = 0;
            if (kill((pid_t)res->kill_pid, SIGKILL) != 0) {
                kerr = errno;
            }
        } else {
            kerr = EINVAL;
        }
        int ok = (kerr == 0 || kerr == ESRCH) ? 1 : 0;
        char ex[96];
        snprintf(ex, sizeof ex, "\"pid\":%" PRId32 ",\"ok\":%s,\"errno\":%d",
                 res->kill_pid, ok ? "true" : "false", kerr);
        emit_event("CTL_KILL_REQ", -1, ex);
    }

    /* 3. ARM (WDT_SET_TIMEOUT half/half, WDT_ENABLE, then WDT_GET_STATUS) */
    if ((act & KC_ACT_ARM) != 0u) {
        struct wdt_timeout to;
        memset(&to, 0, sizeof to);
        uint64_t total_us = wdt_ms * 1000ull;
        to.stage1_us = total_us / 2ull;
        to.stage2_us = total_us - to.stage1_us;

        int err_to = devctl(wdt_fd, WDT_SET_TIMEOUT, &to, sizeof to, NULL);
        int err_en = (err_to == EOK) ? devctl(wdt_fd, WDT_ENABLE, NULL, 0, NULL) : err_to;

        struct wdt_status st;
        memset(&st, 0, sizeof st);
        int err_st = devctl(wdt_fd, WDT_GET_STATUS, &st, sizeof st, NULL);

        int ok = (err_to == EOK && err_en == EOK && err_st == EOK && st.armed != 0u) ? 1 : 0;
        char ex[224];
        snprintf(ex, sizeof ex,
                 "\"ok\":%s,\"armed\":%" PRIu32 ",\"stage1_ns\":%" PRIu64
                 ",\"stage2_ns\":%" PRIu64 ",\"set_errno\":%d,\"en_errno\":%d,\"status_errno\":%d",
                 ok ? "true" : "false", st.armed, st.stage1_ns, st.stage2_ns,
                 err_to, err_en, err_st);
        emit_event("WDT_ARMED", -1, ex);
    }

    /* 4. KICK */
    if ((act & KC_ACT_KICK) != 0u) {
        int err = devctl(wdt_fd, WDT_KICK, NULL, 0, NULL);
        if (err != EOK) {
            if (err != *last_kick_errno) {
                *last_kick_errno = err;
                char ex[64];
                snprintf(ex, sizeof ex, "\"errno\":%d", err);
                emit_event("KICK_ERROR", -1, ex);
            }
        } else {
            *last_kick_errno = 0;
        }
    }

    /* 5. CLEAR_FLAG */
    if ((act & KC_ACT_CLEAR_FLAG) != 0u) {
        uint32_t flags = 0u;
        int err = kicker_tether_devctl(TETHER_SET_FLAGS, &flags, sizeof flags);
        char ex[64];
        snprintf(ex, sizeof ex, "\"ok\":%s,\"errno\":%d",
                 (err == EOK) ? "true" : "false", err);
        emit_event("SAFE_REQ_CLEARED", -1, ex);
    }

    /* 6. Event */
    if ((act & KC_ACT_EVENT) != 0u && res->event_name != NULL) {
        char ex[256];
        int ex_len = kc_fmt_result_extra(res, ex, sizeof ex);
        emit_event(res->event_name, res->event_tier, (ex_len > 0) ? ex : NULL);
    }
}

/* ---- Option parsing ---- */

static int parse_u64(const char *s, uint64_t lo, uint64_t hi, uint64_t *out)
{
    if (s == NULL || s[0] < '0' || s[0] > '9') {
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

static void usage(const char *argv0)
{
    fprintf(stderr,
            "usage: %s (-u UID -g GID | -X) [-w WDT_PATH] [-d TETHER_PATH] [-n NAME]\n"
            "          [-p KICK_MS] [-T WDT_MS] [-b BEAT_MS] [-G GRACE_MS]\n"
            "          [-o HOLD_MS] [-f FLAG_DEATH_MS] [-m MAX_REC] [-M REC_WIN_S]\n"
            "          [-P PRIO] [-c CLIENT_UID] [-v]\n",
            argv0);
}

union kicker_rx_buf {
    struct _pulse              pulse;
    uint16_t                   type;
    struct tether_kicker_hello hello;
    uint8_t                    raw[64];
};

int main(int argc, char **argv)
{
    const char *opt_wdt_path = WDT_DEV_PATH;
    const char *opt_tether_path = TETHER_DEV_PATH;
    const char *opt_name = TETHER_KICKER_NAME;
    uint64_t opt_kick_ms = 50u;
    uint64_t opt_wdt_ms = 1000u;
    uint64_t opt_beat_ms = 300u;
    uint64_t opt_grace_ms = 286u; /* THRESH-02a */
    uint64_t opt_hold_ms = 100u;
    uint64_t opt_flag_death_ms = 300u;
    uint64_t opt_max_rec = KC_DEFAULT_MAX_RECOVERIES;
    uint64_t opt_rec_win_s = 10u;
    uint64_t opt_prio = 45u;
    int opt_have_uid = 0;
    uid_t opt_uid = 0;
    int opt_have_gid = 0;
    gid_t opt_gid = 0;
    int opt_stay_root = 0;
    int opt_linkguard = 0;
    int opt_have_client_uid = 0;
    uid_t opt_client_uid = 0;

    int opt;
    while ((opt = getopt(argc, argv, "w:d:n:p:T:b:G:o:f:m:M:P:u:g:Xc:vL")) != -1) {
        uint64_t v = 0u;
        switch (opt) {
        case 'w':
            if (optarg[0] == '\0') {
                usage(argv[0]);
                return 2;
            }
            opt_wdt_path = optarg;
            break;
        case 'd':
            if (optarg[0] == '\0') {
                usage(argv[0]);
                return 2;
            }
            opt_tether_path = optarg;
            break;
        case 'n':
            if (optarg[0] == '\0' || strpbrk(optarg, "\"\\\n\r") != NULL) {
                usage(argv[0]);
                return 2;
            }
            opt_name = optarg;
            break;
        case 'p':
            if (parse_u64(optarg, 10u, 250u, &opt_kick_ms) != 0) {
                usage(argv[0]);
                return 2;
            }
            break;
        case 'T':
            if (parse_u64(optarg, 200u, 10000u, &opt_wdt_ms) != 0) {
                usage(argv[0]);
                return 2;
            }
            break;
        case 'b':
            if (parse_u64(optarg, 1u, 60000u, &opt_beat_ms) != 0) {
                usage(argv[0]);
                return 2;
            }
            break;
        case 'G':
            if (parse_u64(optarg, 1u, 60000u, &opt_grace_ms) != 0) {
                usage(argv[0]);
                return 2;
            }
            break;
        case 'o':
            if (parse_u64(optarg, 0u, 60000u, &opt_hold_ms) != 0) {
                usage(argv[0]);
                return 2;
            }
            break;
        case 'f':
            if (parse_u64(optarg, 0u, 60000u, &opt_flag_death_ms) != 0) {
                usage(argv[0]);
                return 2;
            }
            break;
        case 'm':
            if (parse_u64(optarg, 0u, KC_MAX_RECOVERIES_MAX, &opt_max_rec) != 0) {
                usage(argv[0]);
                return 2;
            }
            break;
        case 'M':
            if (parse_u64(optarg, 1u, 86400u, &opt_rec_win_s) != 0) {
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
        case 'u':
            if (parse_u64(optarg, 1u, UINT32_MAX, &v) != 0) {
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
        case 'X':
            opt_stay_root = 1;
            break;
        case 'c':
            if (parse_u64(optarg, 0u, UINT32_MAX, &v) != 0) {
                usage(argv[0]);
                return 2;
            }
            opt_client_uid = (uid_t)v;
            opt_have_client_uid = 1;
            break;
        case 'v':
            g_verbose = 1;
            break;
        case 'L':
            opt_linkguard = 1;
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

    if (opt_linkguard) {
        g_linkguard = 1;
    }
    if (opt_tether_path != NULL) {
        g_tether_path = opt_tether_path;
    }

    if (opt_stay_root) {
        if (opt_have_uid || opt_have_gid) {
            fprintf(stderr, "kicker: -X cannot be combined with -u/-g\n");
            usage(argv[0]);
            return 2;
        }
    } else if (!opt_have_uid || !opt_have_gid) {
        fprintf(stderr, "kicker: -u UID and -g GID are required unless -X is given\n");
        usage(argv[0]);
        return 2;
    }

    struct kc_params params;
    kc_default_params(&params);
    params.beat_timeout_ns = opt_beat_ms * KC_NS_PER_MS;
    params.grace_ns = opt_grace_ms * KC_NS_PER_MS;
    params.healthy_hold_ns = opt_hold_ms * KC_NS_PER_MS;
    params.flag_after_death_ns = opt_flag_death_ms * KC_NS_PER_MS;
    params.max_recoveries = (uint32_t)opt_max_rec;
    params.recovery_window_ns = opt_rec_win_s * KC_NS_PER_S;

    struct kc_state kc;
    if (kc_init(&kc, &params) != 0) {
        fprintf(stderr, "kicker: kc_init failed\n");
        return 2;
    }

    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_term_signal;
    sigemptyset(&sa.sa_mask);
    sa.sa_flags = 0;
    (void)sigaction(SIGTERM, &sa, NULL);
    (void)sigaction(SIGINT, &sa, NULL);

    /* Step 1: open /dev/wdt0 and read WDT_GET_BOOT_CAUSE. */
    int wdt_fd = open(opt_wdt_path, O_RDWR);
    if (wdt_fd < 0) {
        fprintf(stderr, "kicker: open(%s): %s\n", opt_wdt_path, strerror(errno));
        return 1;
    }

    struct wdt_boot_cause bc;
    memset(&bc, 0, sizeof bc);
    int bc_err = devctl(wdt_fd, WDT_GET_BOOT_CAUSE, &bc, sizeof bc, NULL);
    if (bc_err != EOK) {
        fprintf(stderr, "kicker: WDT_GET_BOOT_CAUSE: %s\n", strerror(bc_err));
        (void)close(wdt_fd);
        return 1;
    }

    /*
     * Step 2: open /dev/tether0 (for TETHER_EVENT and TETHER_SET_FLAGS).
     * Emit BOOT_CAUSE immediately once /dev/tether0 is open so it reaches the host ring, then clear
     * safe_state_req once (SAFE_REQ_INIT, below).
     */
    int tether_fd = open(opt_tether_path, O_RDWR);
    if (tether_fd < 0) {
        fprintf(stderr, "kicker: open(%s): %s\n", opt_tether_path, strerror(errno));
        (void)close(wdt_fd);
        return 1;
    }
    g_tether_fd = tether_fd;

    {
        const char *cause_str = (bc.cause == WDT_BOOT_WATCHDOG) ? "WATCHDOG" : "NORMAL";
        char ex[96];
        snprintf(ex, sizeof ex, "\"cause\":\"%s\",\"raw\":%u",
                 cause_str, (unsigned)bc.raw);
        emit_event("BOOT_CAUSE", -1, ex);
    }

    /*
     * KH-01: the kicker is the flag's only writer, so it re-initialises its own field when it starts. The shared
     * memory is host-owned and survives a VM reset; a flag left by an earlier boot (tier 3 sets it and nothing
     * clears it) says nothing about this boot, and it would keep the ESC from re-arming. The ESC stays safe
     * regardless: after a tier-3 reason it lands first and re-arms only on the ground (ESC-04), so this never hands
     * control back in the air. One TETHER_SET_FLAGS write; a failure is logged and is not fatal. No devctl reads
     * the flags word, so the old value is reported as null (the host's read-only peek shows it).
     */
    {
        uint32_t flags = 0u;
        int err = devctl(g_tether_fd, TETHER_SET_FLAGS, &flags, sizeof flags, NULL);
        if (err != EOK) {
            fprintf(stderr, "kicker: TETHER_SET_FLAGS (start-up clear): %s\n", strerror(err));
        }
        char ex[64];
        snprintf(ex, sizeof ex, "\"was\":null,\"ok\":%s,\"errno\":%d",
                 (err == EOK) ? "true" : "false", err);
        emit_event("SAFE_REQ_INIT", -1, ex);
    }

    /*
     * Step 3: attach IPC endpoint.
     * name_attach(NULL, name, 0) creates a channel with _NTO_CHF_DISCONNECT so client
     * process death delivers _PULSE_CODE_DISCONNECT pulses to this channel.
     */
    name_attach_t *attach = name_attach(NULL, opt_name, 0u);
    if (attach == NULL) {
        fprintf(stderr, "kicker: name_attach(%s): %s\n", opt_name, strerror(errno));
        (void)close(g_tether_fd);
        g_tether_fd = -1;
        (void)close(wdt_fd);
        return 1;
    }

    /* Step 4: periodic CLOCK_MONOTONIC timer delivering KICKER_PULSE_CODE_TICK at -P. */
    int self_coid = ConnectAttach(0u, 0, attach->chid, _NTO_SIDE_CHANNEL, 0);
    if (self_coid == -1) {
        fprintf(stderr, "kicker: ConnectAttach: %s\n", strerror(errno));
        (void)name_detach(attach, 0u);
        (void)close(g_tether_fd);
        g_tether_fd = -1;
        (void)close(wdt_fd);
        return 1;
    }

    struct sigevent sev;
    memset(&sev, 0, sizeof sev);
    SIGEV_PULSE_INIT(&sev, self_coid, (short)opt_prio, KICKER_PULSE_CODE_TICK, 0);

    timer_t tick_tid;
    if (timer_create(CLOCK_MONOTONIC, &sev, &tick_tid) == -1) {
        fprintf(stderr, "kicker: timer_create: %s\n", strerror(errno));
        (void)ConnectDetach(self_coid);
        (void)name_detach(attach, 0u);
        (void)close(g_tether_fd);
        g_tether_fd = -1;
        (void)close(wdt_fd);
        return 1;
    }

    uint64_t period_ns = opt_kick_ms * KC_NS_PER_MS;
    struct itimerspec its;
    memset(&its, 0, sizeof its);
    its.it_value.tv_sec = (time_t)(period_ns / KC_NS_PER_S);
    its.it_value.tv_nsec = (long)(period_ns % KC_NS_PER_S);
    its.it_interval = its.it_value;
    if (timer_settime(tick_tid, 0, &its, NULL) == -1) {
        fprintf(stderr, "kicker: timer_settime: %s\n", strerror(errno));
        (void)timer_delete(tick_tid);
        (void)ConnectDetach(self_coid);
        (void)name_detach(attach, 0u);
        (void)close(g_tether_fd);
        g_tether_fd = -1;
        (void)close(wdt_fd);
        return 1;
    }

    /* Step 5: main thread scheduling (SCHED_FIFO at -P). */
    struct sched_param sp;
    memset(&sp, 0, sizeof sp);
    sp.sched_priority = (int)opt_prio;
    int sched_rc = pthread_setschedparam(pthread_self(), SCHED_FIFO, &sp);
    if (sched_rc != 0) {
        fprintf(stderr, "kicker: pthread_setschedparam(SCHED_FIFO, %" PRIu64 "): %s\n",
                opt_prio, strerror(sched_rc));
        (void)timer_delete(tick_tid);
        (void)ConnectDetach(self_coid);
        (void)name_detach(attach, 0u);
        (void)close(g_tether_fd);
        g_tether_fd = -1;
        (void)close(wdt_fd);
        return 1;
    }

    /*
     * Step 6: privilege drop.
     * Granting PROCMGR_AID_SIGNAL for non-root must happen while still root (before setuid),
     * while keeping SETGID/SETUID temporarily allowed in ROOT so setgid/setuid succeed; every
     * other ability is denied and locked in both domains via PROCMGR_AID_EOL.
     */
    int pa_rc;
    if (opt_stay_root) {
        pa_rc = procmgr_ability(
            0,
            PROCMGR_ADN_ROOT | PROCMGR_ADN_NONROOT |
                PROCMGR_AOP_ALLOW | PROCMGR_AOP_LOCK | PROCMGR_AID_SIGNAL,
            PROCMGR_ADN_ROOT | PROCMGR_ADN_NONROOT |
                PROCMGR_AOP_DENY | PROCMGR_AOP_LOCK | PROCMGR_AID_EOL);
    } else {
        pa_rc = procmgr_ability(
            0,
            PROCMGR_ADN_NONROOT | PROCMGR_AOP_ALLOW | PROCMGR_AOP_LOCK |
                PROCMGR_AID_SIGNAL,
            opt_linkguard
                ? (PROCMGR_ADN_NONROOT | PROCMGR_AOP_ALLOW | PROCMGR_AOP_LOCK | PROCMGR_AID_CONNECTION)
                : (PROCMGR_ADN_NONROOT | PROCMGR_AOP_DENY | PROCMGR_AOP_LOCK | PROCMGR_AID_CONNECTION),
            PROCMGR_ADN_ROOT | PROCMGR_AOP_DENY | PROCMGR_AOP_LOCK |
                PROCMGR_AID_SIGNAL,
            PROCMGR_ADN_ROOT | PROCMGR_AOP_ALLOW | PROCMGR_AID_SETGID,
            PROCMGR_ADN_NONROOT | PROCMGR_AOP_DENY | PROCMGR_AOP_LOCK |
                PROCMGR_AID_SETGID,
            PROCMGR_ADN_ROOT | PROCMGR_AOP_ALLOW | PROCMGR_AID_SETUID,
            PROCMGR_ADN_NONROOT | PROCMGR_AOP_DENY | PROCMGR_AOP_LOCK |
                PROCMGR_AID_SETUID,
            PROCMGR_ADN_ROOT | PROCMGR_ADN_NONROOT |
                PROCMGR_AOP_DENY | PROCMGR_AOP_LOCK | PROCMGR_AID_EOL);
    }
    if (pa_rc != 0) {
        int err = (pa_rc == -1) ? errno : pa_rc;
        fprintf(stderr, "kicker: procmgr_ability: %s\n", strerror(err));
        (void)timer_delete(tick_tid);
        (void)ConnectDetach(self_coid);
        (void)name_detach(attach, 0u);
        (void)close(g_tether_fd);
        g_tether_fd = -1;
        (void)close(wdt_fd);
        return 1;
    }

    if (!opt_stay_root) {
        if (setgid(opt_gid) != 0) {
            fprintf(stderr, "kicker: setgid(%u): %s\n", (unsigned)opt_gid, strerror(errno));
            (void)timer_delete(tick_tid);
            (void)ConnectDetach(self_coid);
            (void)name_detach(attach, 0u);
            (void)close(g_tether_fd);
            g_tether_fd = -1;
            (void)close(wdt_fd);
            return 1;
        }
        if (setuid(opt_uid) != 0) {
            fprintf(stderr, "kicker: setuid(%u): %s\n", (unsigned)opt_uid, strerror(errno));
            (void)timer_delete(tick_tid);
            (void)ConnectDetach(self_coid);
            (void)name_detach(attach, 0u);
            (void)close(g_tether_fd);
            g_tether_fd = -1;
            (void)close(wdt_fd);
            return 1;
        }
    }

    /* Least-privilege self-check: ThreadCtl(_NTO_TCTL_IO, 0) must fail with EPERM. */
    {
        int io_errno = 0;
        errno = 0;
        if (ThreadCtl(_NTO_TCTL_IO, 0) == -1) {
            io_errno = errno;
        }
        int lp_ok = (io_errno == EPERM) ? 1 : 0;
        if (!lp_ok) {
            fprintf(stderr,
                    "kicker: WARNING: least-privilege self-check FAILED (io_errno=%d)\n",
                    io_errno);
        }
        char ex[96];
        snprintf(ex, sizeof ex, "\"ok\":%s,\"io_errno\":%d",
                 lp_ok ? "true" : "false", io_errno);
        emit_event("LEAST_PRIV", -1, ex);
    }

    /* Step 7: KICKER_START event with all parameters. */
    {
        char cuid_buf[32];
        if (opt_have_client_uid) {
            snprintf(cuid_buf, sizeof cuid_buf, "%u", (unsigned)opt_client_uid);
        } else {
            snprintf(cuid_buf, sizeof cuid_buf, "null");
        }
        char ex[384];
        snprintf(ex, sizeof ex,
                 "\"pid\":%ld,\"uid\":%u,\"gid\":%u,\"stay_root\":%d,"
                 "\"prio\":%" PRIu64 ",\"kick_ms\":%" PRIu64 ",\"wdt_ms\":%" PRIu64
                 ",\"beat_ms\":%" PRIu64 ",\"grace_ms\":%" PRIu64 ",\"hold_ms\":%" PRIu64
                 ",\"flag_death_ms\":%" PRIu64 ",\"max_rec\":%" PRIu64
                 ",\"rec_win_s\":%" PRIu64 ",\"client_uid\":%s,\"name\":\"%.48s\"",
                 (long)getpid(), (unsigned)getuid(), (unsigned)getgid(), opt_stay_root,
                 opt_prio, opt_kick_ms, opt_wdt_ms,
                 opt_beat_ms, opt_grace_ms, opt_hold_ms,
                 opt_flag_death_ms, opt_max_rec, opt_rec_win_s,
                 cuid_buf, opt_name);
        emit_event("KICKER_START", -1, ex);
    }

    /* ---- Main receive loop (no heap allocation) ---- */
    int last_kick_errno = 0;

    while (!g_stop) {
        union kicker_rx_buf buf;
        struct _msg_info info;
        memset(&buf, 0, sizeof buf);
        memset(&info, 0, sizeof info);

        rcvid_t rcvid = MsgReceive(attach->chid, &buf, sizeof buf, &info);
        if (rcvid == -1) {
            if (errno == EINTR) {
                continue;
            }
            if (g_verbose) {
                fprintf(stderr, "kicker: MsgReceive: %s\n", strerror(errno));
            }
            break;
        }

        uint64_t now = mono_ns();
        struct kc_result res;
        memset(&res, 0, sizeof res);
        res.event_tier = -1;

        if (rcvid == 0) {
            /* Pulse */
            if (buf.pulse.code == TETHER_PULSE_CODE_BEAT) {
                uint32_t beat_val = (uint32_t)buf.pulse.value.sival_int;
                (void)kc_on_beat(&kc, now, (int32_t)buf.pulse.scoid, beat_val, &res);
                execute_actions(wdt_fd, opt_wdt_ms, &res, &last_kick_errno);
            } else if (buf.pulse.code == KICKER_PULSE_CODE_TICK) {
                (void)kc_on_tick(&kc, now, &res);
                execute_actions(wdt_fd, opt_wdt_ms, &res, &last_kick_errno);
            } else if (buf.pulse.code == _PULSE_CODE_DISCONNECT) {
                (void)kc_on_disconnect(&kc, now, (int32_t)buf.pulse.scoid, &res);
                execute_actions(wdt_fd, opt_wdt_ms, &res, &last_kick_errno);
                (void)ConnectDetach(buf.pulse.scoid);
            }
            continue;
        }

        /* Message: handle _IO_CONNECT from name_open(). */
        if (info.msglen >= (ssize_t)sizeof(uint16_t) && buf.type == _IO_CONNECT) {
            (void)MsgReply(rcvid, EOK, NULL, 0);
            continue;
        }

        /* Message: controller hello handshake. */
        if (info.msglen >= (ssize_t)sizeof(uint16_t) &&
            buf.type == TETHER_KICKER_HELLO_TYPE) {
            if (info.msglen != (ssize_t)sizeof(struct tether_kicker_hello) ||
                info.srcmsglen != (ssize_t)sizeof(struct tether_kicker_hello) ||
                buf.hello.version != TETHER_KICKER_HELLO_VERSION) {
                (void)MsgError(rcvid, EINVAL);
                continue;
            }

            struct _client_info cinfo;
            memset(&cinfo, 0, sizeof cinfo);
            if (ConnectClientInfo(info.scoid, &cinfo, 0) == -1) {
                int cerr = (errno != 0) ? errno : EIO;
                (void)MsgError(rcvid, cerr);
                continue;
            }

            if (opt_have_client_uid && cinfo.cred.euid != opt_client_uid) {
                (void)MsgError(rcvid, EPERM);
                char ex[128];
                snprintf(ex, sizeof ex,
                         "\"pid\":%ld,\"scoid\":%d,\"euid\":%u,\"expected_uid\":%u",
                         (long)cinfo.pid, (int)info.scoid,
                         (unsigned)cinfo.cred.euid, (unsigned)opt_client_uid);
                emit_event("CTL_REJECTED", -1, ex);
                continue;
            }

            (void)MsgReply(rcvid, EOK, NULL, 0);
            (void)kc_on_hello(&kc, now, (int32_t)cinfo.pid, (int32_t)info.scoid, &res);
            execute_actions(wdt_fd, opt_wdt_ms, &res, &last_kick_errno);
            continue;
        }

        /* Any other message type is unsupported. */
        (void)MsgError(rcvid, ENOSYS);
    }

    /* Clean exit: emit EXIT with counters; NEVER disable the watchdog. */
    {
        char ex[320];
        snprintf(ex, sizeof ex,
                 "\"state\":%d,\"kicks\":%" PRIu64 ",\"triggers_hang\":%" PRIu64
                 ",\"triggers_overrun\":%" PRIu64 ",\"deaths\":%" PRIu64
                 ",\"recoveries_ok\":%" PRIu64 ",\"beats\":%" PRIu64
                 ",\"beats_ignored\":%" PRIu64 ",\"events_dropped\":%" PRIu64,
                 (int)kc.state, kc.kicks, kc.triggers_hang, kc.triggers_overrun,
                 kc.deaths, kc.recoveries_ok, kc.beats, kc.beats_ignored,
                 g_events_dropped);
        emit_event("EXIT", -1, ex);
    }

    struct itimerspec disarm;
    memset(&disarm, 0, sizeof disarm);
    (void)timer_settime(tick_tid, 0, &disarm, NULL);
    (void)timer_delete(tick_tid);
    (void)ConnectDetach(self_coid);
    (void)name_detach(attach, 0u);
    (void)close(g_tether_fd);
    g_tether_fd = -1;
    (void)close(wdt_fd);
    return 0;
}
