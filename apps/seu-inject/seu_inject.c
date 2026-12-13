/*
 * seu-inject: TETHER's QNX 8.0 fault sender and whole-system stall injector.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Modes:
 *   once  - sends a single struct tether_fault_msg via QNX MsgSend and prints
 *           one JSON Lines event on stdout reporting the result.
 *   stall - stalls the whole QNX guest from inside with pinned, max-priority
 *           SCHED_FIFO busy threads (STALL-01) so the hardware watchdog bites
 *           on the running virtual clock.
 *
 * Usage:
 *   seu-inject once -f crash|hang|overrun|seu -i FAULT_ID [-a ARG] [-b ARG2] [-n NAME]
 *   seu-inject stall -d MS [-i FAULT_ID] [-p PRIO] [-c NCPU] [-e PATH]
 *   seu-inject creep-stall -r RAMP_MS -d HOLD_MS [-i FAULT_ID] [-p PRIO_BELOW] [-c NCPU] [-e PATH]
 *   (once -f creep-overrun: -a RAMP_MS -b PEAK_US)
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

#include <sys/dispatch.h>
#include <sys/neutrino.h>
#include <sys/syspage.h>

#include "tether_devctl.h"
#include "tether_fault.h"
#include "tether_health.h"
#include "seu_ramp.h"

static uint64_t mono_ns(void)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        return 0u;
    }
    return (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;
}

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

static int parse_fault(const char *s, uint32_t *code_out, const char **name_out)
{
    if (strcmp(s, "crash") == 0) {
        *code_out = TETHER_FAULT_CRASH;
        *name_out = "crash";
        return 0;
    }
    if (strcmp(s, "hang") == 0) {
        *code_out = TETHER_FAULT_HANG;
        *name_out = "hang";
        return 0;
    }
    if (strcmp(s, "overrun") == 0) {
        *code_out = TETHER_FAULT_OVERRUN;
        *name_out = "overrun";
        return 0;
    }
    if (strcmp(s, "creep-overrun") == 0) {
        *code_out = TETHER_FAULT_CREEP;
        *name_out = "creep-overrun";
        return 0;
    }
    if (strcmp(s, "seu") == 0) {
        *code_out = TETHER_FAULT_SEU;
        *name_out = "seu";
        return 0;
    }
    return -1;
}

static void usage(const char *argv0)
{
    fprintf(stderr,
            "usage: %s once -f crash|hang|overrun|creep-overrun|seu -i FAULT_ID "
            "[-a ARG] [-b ARG2] [-n NAME]\n"
            "       %s stall -d MS [-i FAULT_ID] [-p PRIO] [-c NCPU] [-e PATH]\n"
            "       %s creep-stall -r RAMP_MS -d HOLD_MS [-i FAULT_ID] [-p PRIO_BELOW] [-c NCPU] [-e PATH]\n",
            argv0, argv0, argv0);
}

static void emit_result(uint64_t t_mono_ns, uint64_t fault_id,
                        const char *fault_name, uint32_t fault_code,
                        uint32_t arg, uint32_t arg2, int ok, int err)
{
    printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"seu-inject\",\"event\":\"FAULT_SENT\","
           "\"fault_id\":%" PRIu64 ",\"tier\":null,\"fault\":\"%s\","
           "\"fault_code\":%" PRIu32 ",\"arg\":%" PRIu32 ",\"arg2\":%" PRIu32 ","
           "\"ok\":%s,\"errno\":%d}\n",
           t_mono_ns, fault_id, fault_name, fault_code, arg, arg2,
           ok ? "true" : "false", err);
    fflush(stdout);
}

static int cmd_once(int argc, char **argv)
{
    int have_fault = 0;
    uint32_t fault_code = 0u;
    const char *fault_name = NULL;
    int have_id = 0;
    uint64_t fault_id = 0u;
    uint32_t arg = 0u;
    uint32_t arg2 = 0u;
    const char *name = TETHER_FLIGHTCTL_NAME;

    /*
     * Do not validate fault-specific arg/arg2 ranges here: flightctl owns
     * validation (fc_fault_validate), and tests send out-of-range values on
     * purpose to verify that EINVAL comes back.
     */
    int opt;
    while ((opt = getopt(argc - 1, argv + 1, "f:i:a:b:n:")) != -1) {
        uint64_t v = 0u;
        switch (opt) {
        case 'f':
            if (parse_fault(optarg, &fault_code, &fault_name) != 0) {
                usage(argv[0]);
                return 2;
            }
            have_fault = 1;
            break;
        case 'i':
            if (parse_u64(optarg, 1u, UINT64_MAX, &fault_id) != 0) {
                usage(argv[0]);
                return 2;
            }
            have_id = 1;
            break;
        case 'a':
            if (parse_u64(optarg, 0u, UINT32_MAX, &v) != 0) {
                usage(argv[0]);
                return 2;
            }
            arg = (uint32_t)v;
            break;
        case 'b':
            if (parse_u64(optarg, 0u, UINT32_MAX, &v) != 0) {
                usage(argv[0]);
                return 2;
            }
            arg2 = (uint32_t)v;
            break;
        case 'n':
            if (optarg[0] == '\0') {
                usage(argv[0]);
                return 2;
            }
            name = optarg;
            break;
        default:
            usage(argv[0]);
            return 2;
        }
    }
    if (!have_fault || !have_id || optind != argc - 1) {
        usage(argv[0]);
        return 2;
    }

    int coid = name_open(name, 0);
    if (coid == -1) {
        int err = errno;
        emit_result(mono_ns(), fault_id, fault_name, fault_code, arg, arg2, 0, err);
        return 1;
    }

    struct tether_fault_msg msg;
    memset(&msg, 0, sizeof msg);
    msg.type = TETHER_FAULT_MSG_TYPE;
    msg.version = TETHER_FAULT_MSG_VERSION;
    msg.fault = fault_code;
    msg.arg = arg;
    msg.arg2 = arg2;
    msg.fault_id = fault_id;

    uint64_t t_ns = mono_ns();

    /*
     * A CRASH request is answered with EOK by flightctl's fault thread before
     * the control thread raises SIGSEGV, so ok:true is expected for crash.
     */
    errno = 0;
    long rc = MsgSend(coid, &msg, sizeof msg, NULL, 0);
    int err = (rc == 0) ? 0 : errno;
    (void)name_close(coid);

    int ok = (rc == 0) ? 1 : 0;
    emit_result(t_ns, fault_id, fault_name, fault_code, arg, arg2, ok, err);
    return ok ? 0 : 1;
}

struct stall_worker {
    uint32_t cpu;
    uint64_t duration_ms;
    uint64_t spun_ms;
    int      spun;
    int      err;
};

static void emit_stall_line(int tether_fd, char *line, int len)
{
    if (len <= 0 || (size_t)len >= TETHER_EVENT_MAX_BYTES) {
        return;
    }
    if (tether_fd >= 0) {
        (void)devctl(tether_fd, TETHER_EVENT, line, (size_t)len + 1u, NULL);
    }
    printf("%s\n", line);
    fflush(stdout);
}

static void *stall_worker(void *arg)
{
    struct stall_worker *w = (struct stall_worker *)arg;

    if (w->cpu >= 32u) {
        w->err = EINVAL;
        return NULL;
    }

    uint32_t mask = (uint32_t)1u << w->cpu;
    errno = 0;
    if (ThreadCtl(_NTO_TCTL_RUNMASK, (void *)(uintptr_t)mask) == -1) {
        w->err = (errno != 0) ? errno : EIO;
        return NULL;
    }

    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        w->err = (errno != 0) ? errno : EIO;
        return NULL;
    }

    uint64_t start_ns = (uint64_t)ts.tv_sec * UINT64_C(1000000000) + (uint64_t)ts.tv_nsec;
    uint64_t target_ns = w->duration_ms * UINT64_C(1000000);
    uint64_t elapsed_ns = 0u;

    for (;;) {
        if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
            w->err = (errno != 0) ? errno : EIO;
            return NULL;
        }
        uint64_t now_ns = (uint64_t)ts.tv_sec * UINT64_C(1000000000) + (uint64_t)ts.tv_nsec;
        if (now_ns >= start_ns) {
            elapsed_ns = now_ns - start_ns;
            if (elapsed_ns >= target_ns) {
                break;
            }
        }
    }

    w->spun_ms = elapsed_ns / UINT64_C(1000000);
    w->spun = 1;
    return NULL;
}

/*
 * STALL-01: whole-system guest stall to trigger a tier-3 hardware watchdog bite.
 *
 * QEMU's i6300esb timer runs on QEMU_CLOCK_VIRTUAL (hw/watchdog/wdt_i6300esb.c
 * lines 137 and 445): a QMP `stop` freezes that clock so the watchdog never
 * bites, and SIGSTOP on the QEMU process lets the bite fire only on resume,
 * not on time. A real stall must therefore run inside QNX: one pinned
 * SCHED_FIFO busy thread per CPU at the top priority starves kicker and
 * flightctl while the virtual clock keeps advancing.
 *
 * When -d exceeds the watchdog timeout (default 1 s), the watchdog normally
 * bites and resets the VM before the threads finish, so STALL_END is only
 * observed for short stalls (or when the watchdog is unarmed / setup fails).
 */
static int cmd_stall(int argc, char **argv)
{
    if (geteuid() != 0) {
        fprintf(stderr,
                "usage: %s stall -d MS [-i FAULT_ID] [-p PRIO] [-c NCPU] [-e PATH] "
                "(must run as root)\n",
                argv[0]);
        return 2;
    }

    int prio_max = sched_get_priority_max(SCHED_FIFO);
    if (prio_max < 1) {
        fprintf(stderr, "%s: sched_get_priority_max(SCHED_FIFO) failed: %s\n",
                argv[0], strerror(errno));
        return 1;
    }

    uint32_t max_cpu = (_syspage_ptr != NULL && _syspage_ptr->num_cpu > 0u)
                           ? (uint32_t)_syspage_ptr->num_cpu
                           : 1u;

    int have_duration = 0;
    uint64_t duration_ms = 0u;
    uint64_t fault_id = 0u;
    int prio = prio_max;
    uint32_t ncpu = max_cpu;
    const char *event_path = TETHER_DEV_PATH;

    int opt;
    while ((opt = getopt(argc - 1, argv + 1, "d:i:p:c:e:")) != -1) {
        uint64_t v = 0u;
        switch (opt) {
        case 'd':
            if (parse_u64(optarg, 1u, 10000u, &duration_ms) != 0) {
                usage(argv[0]);
                return 2;
            }
            have_duration = 1;
            break;
        case 'i':
            if (parse_u64(optarg, 0u, UINT64_MAX, &fault_id) != 0) {
                usage(argv[0]);
                return 2;
            }
            break;
        case 'p':
            if (parse_u64(optarg, 1u, (uint64_t)prio_max, &v) != 0) {
                usage(argv[0]);
                return 2;
            }
            prio = (int)v;
            break;
        case 'c':
            if (parse_u64(optarg, 1u, (uint64_t)max_cpu, &v) != 0) {
                usage(argv[0]);
                return 2;
            }
            ncpu = (uint32_t)v;
            break;
        case 'e':
            if (optarg[0] == '\0') {
                usage(argv[0]);
                return 2;
            }
            event_path = optarg;
            break;
        default:
            usage(argv[0]);
            return 2;
        }
    }
    if (!have_duration || optind != argc - 1) {
        usage(argv[0]);
        return 2;
    }

    int tether_fd = open(event_path, O_RDWR);

    char fid_buf[32];
    if (fault_id == 0u) {
        snprintf(fid_buf, sizeof fid_buf, "null");
    } else {
        snprintf(fid_buf, sizeof fid_buf, "%" PRIu64, fault_id);
    }

    {
        char line[TETHER_EVENT_MAX_BYTES];
        uint64_t t_begin = mono_ns();
        int len = snprintf(line, sizeof line,
                           "{\"t_mono_ns\":%" PRIu64 ",\"src\":\"seu-inject\","
                           "\"event\":\"STALL_BEGIN\",\"fault_id\":%s,\"tier\":3,"
                           "\"duration_ms\":%" PRIu64 ",\"prio\":%d,\"ncpu\":%" PRIu32 "}",
                           t_begin, fid_buf, duration_ms, prio, ncpu);
        emit_stall_line(tether_fd, line, len);
    }

    int first_err = 0;
    uint32_t created = 0u;
    struct stall_worker *workers = calloc((size_t)ncpu, sizeof *workers);
    pthread_t *tids = calloc((size_t)ncpu, sizeof *tids);
    if (workers == NULL || tids == NULL) {
        first_err = ENOMEM;
    } else {
        pthread_attr_t attr;
        int arc = pthread_attr_init(&attr);
        if (arc != 0) {
            first_err = arc;
        } else {
            arc = pthread_attr_setinheritsched(&attr, PTHREAD_EXPLICIT_SCHED);
            if (arc == 0) {
                arc = pthread_attr_setschedpolicy(&attr, SCHED_FIFO);
            }
            struct sched_param sp;
            memset(&sp, 0, sizeof sp);
            sp.sched_priority = prio;
            if (arc == 0) {
                arc = pthread_attr_setschedparam(&attr, &sp);
            }
            if (arc != 0) {
                first_err = arc;
            } else {
                for (uint32_t i = 0u; i < ncpu; i++) {
                    workers[i].cpu = i;
                    workers[i].duration_ms = duration_ms;
                    int crc = pthread_create(&tids[i], &attr, stall_worker, &workers[i]);
                    if (crc != 0) {
                        workers[i].err = crc;
                        if (first_err == 0) {
                            first_err = crc;
                        }
                        break;
                    }
                    created++;
                }
            }
            (void)pthread_attr_destroy(&attr);
        }
    }

    for (uint32_t i = 0u; i < created; i++) {
        int jrc = pthread_join(tids[i], NULL);
        if (jrc != 0 && first_err == 0) {
            first_err = jrc;
        }
    }

    uint64_t max_spun_ms = 0u;
    int all_spun = (created == ncpu && first_err == 0) ? 1 : 0;
    if (workers != NULL) {
        for (uint32_t i = 0u; i < ncpu; i++) {
            if (workers[i].spun_ms > max_spun_ms) {
                max_spun_ms = workers[i].spun_ms;
            }
            if (!workers[i].spun) {
                all_spun = 0;
            }
            if (workers[i].err != 0) {
                all_spun = 0;
                if (first_err == 0) {
                    first_err = workers[i].err;
                }
            }
        }
    }

    {
        char line[TETHER_EVENT_MAX_BYTES];
        uint64_t t_end = mono_ns();
        int len = snprintf(line, sizeof line,
                           "{\"t_mono_ns\":%" PRIu64 ",\"src\":\"seu-inject\","
                           "\"event\":\"STALL_END\",\"fault_id\":%s,\"tier\":3,"
                           "\"spun_ms\":%" PRIu64 ",\"ok\":%s,\"errno\":%d}",
                           t_end, fid_buf, max_spun_ms,
                           all_spun ? "true" : "false", first_err);
        emit_stall_line(tether_fd, line, len);
    }

    free(tids);
    free(workers);
    if (tether_fd >= 0) {
        (void)close(tether_fd);
    }
    return all_spun ? 0 : 1;
}

#define CREEP_PERIOD_NS UINT64_C(10000000)
/* flightctl runs at 40 by default, so 39 is the highest priority that leaves it alone. */
#define CREEP_PRIO_BELOW 39u

struct creep_worker {
    uint32_t cpu;
    uint64_t start_ns;
    uint64_t ramp_ns;
    uint64_t end_ns;
    int      prio_max;
    uint64_t spun_ms;
    int      spun;
    int      err;
};

static void *creep_worker(void *arg)
{
    struct creep_worker *w = (struct creep_worker *)arg;

    if (w->cpu >= 32u) {
        w->err = EINVAL;
        return NULL;
    }
    uint32_t mask = (uint32_t)1u << w->cpu;
    errno = 0;
    if (ThreadCtl(_NTO_TCTL_RUNMASK, (void *)(uintptr_t)mask) == -1) {
        w->err = (errno != 0) ? errno : EIO;
        return NULL;
    }

    int raised = 0;
    for (;;) {
        uint64_t now = mono_ns();
        if (now >= w->end_ns) {
            break;
        }
        uint64_t t = now - w->start_ns;
        if (!raised && seu_ramp_at_max(t, w->ramp_ns)) {
            int rc = pthread_setschedprio(pthread_self(), w->prio_max);
            if (rc != 0) {
                w->err = rc;
                return NULL;
            }
            raised = 1;
        }
        uint64_t period_start = w->start_ns + (t / CREEP_PERIOD_NS) * CREEP_PERIOD_NS;
        uint64_t busy = seu_ramp_busy_ns(t, w->ramp_ns, CREEP_PERIOD_NS);
        uint64_t busy_until = period_start + busy;
        if (busy_until > w->end_ns) {
            busy_until = w->end_ns;
        }
        while (mono_ns() < busy_until) {
            /* intentional CPU burn */
        }
        if (busy < CREEP_PERIOD_NS) {
            uint64_t next = period_start + CREEP_PERIOD_NS;
            struct timespec ts;
            ts.tv_sec = (time_t)(next / UINT64_C(1000000000));
            ts.tv_nsec = (long)(next % UINT64_C(1000000000));
            (void)clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &ts, NULL);
        }
    }

    w->spun_ms = (mono_ns() - w->start_ns) / UINT64_C(1000000);
    w->spun = 1;
    return NULL;
}

/*
 * SOFIE-04: a whole-guest stall that builds up. One pinned SCHED_FIFO thread per CPU is busy for a share of
 * every 10 ms that rises from 0 to all of it over RAMP_MS, below the controller up to one half and at the
 * maximum priority from then on; then it spins for HOLD_MS, as `stall` does, and the watchdog bites.
 */
static int cmd_creep_stall(int argc, char **argv)
{
    int prio_max = sched_get_priority_max(SCHED_FIFO);
    if (geteuid() != 0 || prio_max < 1) {
        fprintf(stderr, "%s creep-stall: must run as root\n", argv[0]);
        return 2;
    }
    uint32_t max_cpu = (_syspage_ptr != NULL && _syspage_ptr->num_cpu > 0u)
                           ? (uint32_t)_syspage_ptr->num_cpu
                           : 1u;
    uint64_t ramp_ms = 0u, hold_ms = 0u, fault_id = 0u;
    uint64_t prio = CREEP_PRIO_BELOW;
    uint32_t ncpu = max_cpu;
    const char *event_path = TETHER_DEV_PATH;

    int opt;
    while ((opt = getopt(argc - 1, argv + 1, "r:d:i:p:c:e:")) != -1) {
        uint64_t v = 0u;
        int ok = 1;
        switch (opt) {
        case 'r': ok = parse_u64(optarg, 100u, 10000u, &ramp_ms) == 0; break;
        case 'd': ok = parse_u64(optarg, 1u, 10000u, &hold_ms) == 0; break;
        case 'i': ok = parse_u64(optarg, 0u, UINT64_MAX, &fault_id) == 0; break;
        case 'p': ok = parse_u64(optarg, 1u, (uint64_t)prio_max, &prio) == 0; break;
        case 'c':
            ok = parse_u64(optarg, 1u, (uint64_t)max_cpu, &v) == 0;
            ncpu = (uint32_t)v;
            break;
        case 'e': event_path = optarg; ok = optarg[0] != '\0'; break;
        default:  ok = 0; break;
        }
        if (!ok) {
            usage(argv[0]);
            return 2;
        }
    }
    if (ramp_ms == 0u || hold_ms == 0u || optind != argc - 1) {
        usage(argv[0]);
        return 2;
    }

    int tether_fd = open(event_path, O_RDWR);
    char fid_buf[32];
    if (fault_id == 0u) {
        snprintf(fid_buf, sizeof fid_buf, "null");
    } else {
        snprintf(fid_buf, sizeof fid_buf, "%" PRIu64, fault_id);
    }

    uint64_t start_ns = mono_ns();
    {
        char line[TETHER_EVENT_MAX_BYTES];
        int len = snprintf(line, sizeof line,
                           "{\"t_mono_ns\":%" PRIu64 ",\"src\":\"seu-inject\","
                           "\"event\":\"STALL_BEGIN\",\"fault_id\":%s,\"tier\":3,"
                           "\"ramp_ms\":%" PRIu64 ",\"duration_ms\":%" PRIu64
                           ",\"prio\":%" PRIu64 ",\"ncpu\":%" PRIu32 "}",
                           start_ns, fid_buf, ramp_ms, hold_ms, prio, ncpu);
        emit_stall_line(tether_fd, line, len);
    }

    struct creep_worker *workers = calloc((size_t)ncpu, sizeof *workers);
    pthread_t *tids = calloc((size_t)ncpu, sizeof *tids);
    int first_err = 0;
    uint32_t created = 0u;
    pthread_attr_t attr;
    if (workers == NULL || tids == NULL) {
        first_err = ENOMEM;
    } else if ((first_err = pthread_attr_init(&attr)) == 0) {
        struct sched_param sp;
        memset(&sp, 0, sizeof sp);
        sp.sched_priority = (int)prio;
        first_err = pthread_attr_setinheritsched(&attr, PTHREAD_EXPLICIT_SCHED);
        if (first_err == 0) {
            first_err = pthread_attr_setschedpolicy(&attr, SCHED_FIFO);
        }
        if (first_err == 0) {
            first_err = pthread_attr_setschedparam(&attr, &sp);
        }
        for (uint32_t i = 0u; first_err == 0 && i < ncpu; i++) {
            workers[i].cpu = i;
            workers[i].start_ns = start_ns;
            workers[i].ramp_ns = ramp_ms * UINT64_C(1000000);
            workers[i].end_ns = start_ns + (ramp_ms + hold_ms) * UINT64_C(1000000);
            workers[i].prio_max = prio_max;
            first_err = pthread_create(&tids[i], &attr, creep_worker, &workers[i]);
            if (first_err == 0) {
                created++;
            }
        }
        (void)pthread_attr_destroy(&attr);
    }

    uint64_t max_spun_ms = 0u;
    int all_spun = (created == ncpu) ? 1 : 0;
    for (uint32_t i = 0u; i < created; i++) {
        int jrc = pthread_join(tids[i], NULL);
        if (jrc != 0 && first_err == 0) {
            first_err = jrc;
        }
        if (workers[i].spun_ms > max_spun_ms) {
            max_spun_ms = workers[i].spun_ms;
        }
        if (!workers[i].spun) {
            all_spun = 0;
        }
        if (workers[i].err != 0 && first_err == 0) {
            first_err = workers[i].err;
        }
    }

    {
        char line[TETHER_EVENT_MAX_BYTES];
        int len = snprintf(line, sizeof line,
                           "{\"t_mono_ns\":%" PRIu64 ",\"src\":\"seu-inject\","
                           "\"event\":\"STALL_END\",\"fault_id\":%s,\"tier\":3,"
                           "\"spun_ms\":%" PRIu64 ",\"ok\":%s,\"errno\":%d}",
                           mono_ns(), fid_buf, max_spun_ms,
                           (all_spun && first_err == 0) ? "true" : "false", first_err);
        emit_stall_line(tether_fd, line, len);
    }

    free(tids);
    free(workers);
    if (tether_fd >= 0) {
        (void)close(tether_fd);
    }
    return (all_spun && first_err == 0) ? 0 : 1;
}

int main(int argc, char **argv)
{
    if (argc < 2) {
        usage(argv[0]);
        return 2;
    }
    if (strcmp(argv[1], "once") == 0) {
        return cmd_once(argc, argv);
    }
    if (strcmp(argv[1], "stall") == 0) {
        return cmd_stall(argc, argv);
    }
    if (strcmp(argv[1], "creep-stall") == 0) {
        return cmd_creep_stall(argc, argv);
    }
    usage(argv[0]);
    return 2;
}
