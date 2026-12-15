/*
 * devp-ivshmem: QNX 8.0 resource manager for QEMU ivshmem-plain (PCI 1af4:1110).
 * Exposes /dev/tether0 with devctls defined in include/tether_devctl.h.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Usage: devp-ivshmem [-u UID] [-g GID] [-m MODE] [-P PRIO] [-v] [-T]
 *   -u UID   owner user ID for /dev/tether0 (default 0)
 *   -g GID   owner group ID for /dev/tether0 (default 0)
 *   -m MODE  octal permissions for /dev/tether0 (default 0660)
 *   -P PRIO  priority of the 1 ms tick pulse (1..255, default 50)
 *   -v       also emit JSON Lines events on stdout (CLAUDE.md section 5, item 1)
 *   -T       opt-in TETHER BlackBox: zero-thread Ring-0 BAR2 flight recorder + PAUSE-01 autopsy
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
#include <dirent.h>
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
#include <ha/ham.h>

/* <sys/iofunc.h> must precede <sys/dispatch.h> so RESMGR_OCB_T/RESMGR_HANDLE_T bind to iofunc. */
#include <sys/iofunc.h>
#include <sys/dispatch.h>
#include <sys/kercalls.h>
#include <sys/mman.h>
#include <sys/neutrino.h>
#include <sys/procmgr.h>
#include <sys/siginfo.h>
#include <sys/slog2.h>
#include <sys/stat.h>
#include <sys/syspage.h>
#include <sys/trace.h>
#include <sys/types.h>
#include <sys/utsname.h>

#include "bridge_core.h"
#include "ktrace_core.h"
#include "pcimap.h"
#include "tether_bridge.h"
#include "tether_devctl.h"
#include "tether_ktrace.h"

_Static_assert(sizeof(struct tether_qnx_traceevent) == sizeof(traceevent_t),
               "tether_qnx_traceevent must match QNX traceevent_t");
_Static_assert(sizeof(struct tether_qnx_tracebuf) == sizeof(tracebuf_t),
               "tether_qnx_tracebuf must match QNX tracebuf_t");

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
static int                    g_ktrace_enable;
static int                    g_ham_enable;
static int                    g_subtick_enable;
static uint64_t               g_tick_interval_ns = TICK_INTERVAL_NS;
static uint64_t               g_ticks_per_ms = 1u;
static ham_entity_t          *g_ham_ehdl;
static int                    g_ham_connected;
static int                    g_ktrace_armed;
static uint32_t               g_active_bank;
static int                    g_preamble_snapped;
static uint64_t               g_ktrace_ticks;
static uint64_t               g_last_pause_snap_ns;
static int                    g_proc_pulse_code = -1;
static int                    g_proc_notify_id = -1;
static int                    g_proc_ev_registered;
static struct sigevent        g_proc_ev;
static uint64_t               g_expected_tick_ns;
static uint64_t               g_last_stats_log_ns;
static volatile sig_atomic_t  g_stop;

#define KTRACE_PAUSE_THRESH_NS   5000000ull    /* 5 ms tick/frame gap triggers PAUSE-01 scan */
#define KTRACE_PAUSE_WINDOW_NS   30000000ull   /* trailing 30 ms Ring-0 scan window */
#define KTRACE_PAUSE_COOLDOWN_NS 1000000000ull /* rate-limit <= 1 scan/s */
#define KTRACE_PENDING_PIDS_MAX  16u

struct pending_pid_refresh {
    int32_t  pid;
    uint64_t due_tick;
};

static struct pending_pid_refresh g_pending_pids[KTRACE_PENDING_PIDS_MAX];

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

/* ---- TETHER BlackBox (-T): zero-thread Ring-0 BAR2 flight recorder & PAUSE-01 autopsy ---- */

static void strip_newline_buf(char *s)
{
    if (s == NULL) {
        return;
    }
    for (char *p = s; *p != '\0'; p++) {
        if (*p == '\n' || *p == '\r') {
            *p = '\0';
            break;
        }
    }
}

static int read_proc_exefile(int32_t pid, char *out, size_t out_cap)
{
    if (pid <= 0 || out == NULL || out_cap < 2u) {
        return -1;
    }
    char path[64];
    (void)snprintf(path, sizeof path, "/proc/%d/exefile", (int)pid);
    int fd = open(path, O_RDONLY);
    if (fd >= 0) {
        ssize_t n = read(fd, out, out_cap - 1u);
        (void)close(fd);
        if (n > 0) {
            out[n] = '\0';
            strip_newline_buf(out);
            if (out[0] != '\0') {
                return 0;
            }
        }
    }
    (void)snprintf(path, sizeof path, "/proc/%d/cmdline", (int)pid);
    fd = open(path, O_RDONLY);
    if (fd >= 0) {
        ssize_t n = read(fd, out, out_cap - 1u);
        (void)close(fd);
        if (n > 0) {
            out[n] = '\0';
            strip_newline_buf(out);
            if (out[0] != '\0') {
                return 0;
            }
        }
    }
    return -1;
}

static void ktrace_refresh_pid_locked(int32_t pid)
{
    if (!g_ktrace_enable || g_map.ptr == NULL || pid <= 0) {
        return;
    }
    struct tether_ktrace_hdr *khdr = tether_ktrace_hdr_at((void *)(uintptr_t)g_map.ptr);
    struct tether_ktrace_preamble *pre = tether_ktrace_preamble_at((void *)(uintptr_t)g_map.ptr,
                                                                   g_active_bank);
    if (pid == 1) {
        ktrace_pid_upsert(khdr->pids, &khdr->pid_count, 1, 0, "procnto-smp-instr");
        ktrace_pid_upsert(pre->pids, &pre->pid_count, 1, 0, "procnto-smp-instr");
        return;
    }
    char exepath[128];
    if (read_proc_exefile(pid, exepath, sizeof exepath) == 0) {
        ktrace_pid_upsert(khdr->pids, &khdr->pid_count, pid, 0, exepath);
        ktrace_pid_upsert(pre->pids, &pre->pid_count, pid, 0, exepath);
    }
}

static void ktrace_seed_all_pids(void)
{
    if (!g_ktrace_enable || g_map.ptr == NULL) {
        return;
    }
    ktrace_refresh_pid_locked(1);
    DIR *dp = opendir("/proc");
    if (dp != NULL) {
        struct dirent *de;
        while ((de = readdir(dp)) != NULL) {
            if (de->d_name[0] < '0' || de->d_name[0] > '9') {
                continue;
            }
            char *endp = NULL;
            long v = strtol(de->d_name, &endp, 10);
            if (endp != NULL && *endp == '\0' && v > 0 && v <= INT32_MAX) {
                ktrace_refresh_pid_locked((int32_t)v);
            }
        }
        (void)closedir(dp);
    }
    struct tether_ktrace_hdr *khdr = tether_ktrace_hdr_at((void *)(uintptr_t)g_map.ptr);
    ktrace_hdr_commit(khdr);
}

static void ktrace_enqueue_pending_pid(int32_t pid, uint64_t delay_ticks)
{
    if (pid <= 0) {
        return;
    }
    uint64_t due = g_ktrace_ticks + delay_ticks;
    for (size_t i = 0u; i < KTRACE_PENDING_PIDS_MAX; i++) {
        if (g_pending_pids[i].pid <= 0) {
            g_pending_pids[i].pid = pid;
            g_pending_pids[i].due_tick = due;
            return;
        }
    }
    g_pending_pids[0].pid = pid;
    g_pending_pids[0].due_tick = due;
}

static int proc_create_handler(message_context_t *ctp, int code, unsigned flags, void *handle)
{
    (void)code;
    (void)flags;
    (void)handle;
    if (!g_ktrace_armed || ctp == NULL || ctp->msg == NULL) {
        return 0;
    }
    int32_t new_pid = (int32_t)ctp->msg->pulse.value.sival_int;
    if (new_pid > 0) {
        ktrace_refresh_pid_locked(new_pid);
        struct tether_ktrace_hdr *khdr = tether_ktrace_hdr_at((void *)(uintptr_t)g_map.ptr);
        ktrace_hdr_commit(khdr);
        /* Re-sample after fork+execve settles so HAM-respawned flightctl resolves to post-exec name. */
        ktrace_enqueue_pending_pid(new_pid, 6u * g_ticks_per_ms);
        ktrace_enqueue_pending_pid(new_pid, 25u * g_ticks_per_ms);
    } else {
        ktrace_seed_all_pids();
    }
    return 0;
}

static int ktrace_read_shmem_nonce(uint64_t *nonce_out)
{
    int fd = open(TETHER_KTRACE_NONCE_SHM_PATH, O_RDONLY);
    if (fd < 0) {
        return 0;
    }
    uint64_t val = 0u;
    ssize_t n = read(fd, &val, sizeof val);
    (void)close(fd);
    if (n == (ssize_t)sizeof(val) && val != 0u) {
        *nonce_out = val;
        return 1;
    }
    return 0;
}

static void ktrace_write_shmem_nonce(uint64_t nonce)
{
    int fd = open(TETHER_KTRACE_NONCE_SHM_PATH, O_WRONLY | O_CREAT | O_TRUNC, 0600);
    if (fd < 0) {
        log_error("ktrace_nonce_open", errno);
        return;
    }
    ssize_t n = write(fd, &nonce, sizeof nonce);
    if (n != (ssize_t)sizeof(nonce)) {
        log_error("ktrace_nonce_write", errno);
    }
    (void)close(fd);
}

static void ktrace_emit_watchdog_autopsy_event(const struct tether_autopsy_report *rep)
{
    uint64_t t = qnx_mono_ns(NULL);
    const char *vname = tether_autopsy_verdict_name(rep->verdict);
    char ev[TETHER_EVENT_MAX_BYTES];
    int n = snprintf(ev, sizeof ev,
                     "{\"t_mono_ns\":%" PRIu64 ",\"src\":\"devp-ivshmem\","
                     "\"event\":\"WATCHDOG_AUTOPSY\",\"bank\":%u,\"verdict\":\"%s\","
                     "\"culprit\":\"%s\",\"culprit_pid\":%d,\"culprit_prio\":%u,"
                     "\"hog_pm\":[%u,%u],\"victim\":\"%s\",\"starved_ms\":%.2f,"
                     "\"kill_to_bite_ms\":%.2f,\"respawns\":%u,"
                     "\"buffers\":%u,\"events\":%" PRIu64 "}",
                     t, (unsigned)rep->bank, vname,
                     rep->culprit_name[0] ? rep->culprit_name : "none",
                     (int)rep->culprit_pid, (unsigned)rep->culprit_prio,
                     (unsigned)rep->cpu_hog_permille[0], (unsigned)rep->cpu_hog_permille[1],
                     rep->victim_name[0] ? rep->victim_name : "none",
                     (double)rep->victim_ready_starved_ns / 1e6,
                     (double)rep->kill_to_bite_ns / 1e6,
                     (unsigned)rep->respawn_count,
                     (unsigned)rep->buffers_sealed, rep->total_events);
    if (n > 0 && (size_t)n < sizeof(ev)) {
        (void)bridge_core_event(&g_core, ev, (size_t)n);
        if (g_verbose) {
            printf("%s\n", ev);
            fflush(stdout);
        }
    }
    if (g_slog_ok) {
        (void)slog2f(g_slog_buf, 0, SLOG2_NOTICE,
                     "watchdog_autopsy bank=%u verdict=%s culprit=%s(%d,prio=%u) events=%" PRIu64,
                     (unsigned)rep->bank, vname,
                     rep->culprit_name[0] ? rep->culprit_name : "none",
                     (int)rep->culprit_pid, (unsigned)rep->culprit_prio, rep->total_events);
    }
}

static int ktrace_run_pause_snap(uint64_t trigger_late_ns, int emit_event,
                                 struct tether_autopsy_report *out_rep)
{
    if (!g_ktrace_armed || g_map.ptr == NULL) {
        return -ENXIO;
    }
    void *base = (void *)(uintptr_t)g_map.ptr;
    struct tether_ktrace_hdr *khdr = tether_ktrace_hdr_at(base);
    const struct tether_ktrace_preamble *pre = tether_ktrace_preamble_const_at(base, g_active_bank);
    const struct tether_qnx_tracebuf *bank = tether_ktrace_bank_const_at(base, g_active_bank);

    uint64_t t0 = qnx_mono_ns(NULL);
    struct tether_autopsy_report rep;
    int rc = ktrace_analyze_pause(khdr, pre, bank, TETHER_QNX_BUFS_PER_BANK, g_active_bank,
                                  trigger_late_ns, KTRACE_PAUSE_WINDOW_NS, 1u, t0, &rep);
    if (rc != 0) {
        return rc;
    }
    uint64_t dt_ns = qnx_mono_ns(NULL) - t0;
    rep.scan_duration_ns = (dt_ns > UINT32_MAX) ? UINT32_MAX : (uint32_t)dt_ns;
    ktrace_publish_autopsy(tether_autopsy_at(base, TETHER_AUTOPSY_SLOT_PAUSE), &rep);
    khdr->pause_snap_count++;
    ktrace_hdr_commit(khdr);

    if (out_rep != NULL) {
        *out_rep = rep;
    }
    if (emit_event) {
        const char *vname = tether_autopsy_verdict_name(rep.verdict);
        char ev[TETHER_EVENT_MAX_BYTES];
        int n = snprintf(ev, sizeof ev,
                         "{\"t_mono_ns\":%" PRIu64 ",\"src\":\"devp-ivshmem\","
                         "\"event\":\"PAUSE_AUTOPSY\",\"bank\":%u,\"verdict\":\"%s\","
                         "\"trigger_late_ms\":%.3f,\"max_gap_ms\":%.3f,\"max_gap_cpu\":%u,"
                         "\"events_in_gap\":%u,\"irqs\":%u,\"culprit\":\"%s\","
                         "\"culprit_prio\":%u,\"scan_us\":%.1f}",
                         t0, (unsigned)rep.bank, vname,
                         (double)rep.trigger_tick_late_ns / 1e6,
                         (double)rep.max_gap_ns / 1e6,
                         (unsigned)rep.max_gap_cpu,
                         (unsigned)rep.events_in_gap,
                         (unsigned)rep.irqs_in_window,
                         rep.culprit_name[0] ? rep.culprit_name : "none",
                         (unsigned)rep.culprit_prio,
                         (double)rep.scan_duration_ns / 1e3);
        if (n > 0 && (size_t)n < sizeof(ev)) {
            (void)bridge_core_event(&g_core, ev, (size_t)n);
            if (g_verbose) {
                printf("%s\n", ev);
                fflush(stdout);
            }
        }
    }
    return 0;
}

static void ktrace_snapshot_boot_preamble(void)
{
    if (!g_ktrace_armed || g_preamble_snapped || g_map.ptr == NULL) {
        return;
    }
    void *base = (void *)(uintptr_t)g_map.ptr;
    struct tether_ktrace_preamble *pre = tether_ktrace_preamble_at(base, g_active_bank);
    const struct tether_qnx_tracebuf *bank = tether_ktrace_bank_const_at(base, g_active_bank);

    uint8_t seen_cpu[TETHER_KTRACE_MAX_CPUS];
    memset(seen_cpu, 0, sizeof seen_cpu);
    uint32_t copied = 0u;
    struct tether_qnx_traceevent scratch[TETHER_QNX_TRACELEMENTS];

    for (uint32_t i = 0u; i < TETHER_QNX_BUFS_PER_BANK && copied < TETHER_KTRACE_PREAMBLE_BUFS; i++) {
        struct ktrace_buf_info info;
        if (ktrace_seal_tracebuf(&bank[i], scratch, &info) > 0u &&
            info.cpu < TETHER_KTRACE_MAX_CPUS && !seen_cpu[info.cpu]) {
            seen_cpu[info.cpu] = 1u;
            memcpy(&pre->boot_bufs[copied], &bank[i], sizeof(struct tether_qnx_tracebuf));
            copied++;
        }
    }
    if (copied > 0u) {
        pre->num_boot_bufs = copied;
        pre->valid = 1u;
        g_preamble_snapped = 1;
    }
}

static int ktrace_init_and_arm(dispatch_t *dpp, int coid, unsigned long prio)
{
    void *base = (void *)(uintptr_t)g_map.ptr;
    struct tether_ktrace_hdr *khdr = tether_ktrace_hdr_at(base);

    /* Defensively stop/detach any orphaned trace state from an earlier SIGKILL'd instance. */
    (void)TraceEvent(_NTO_TRACE_STOP);
    (void)TraceEvent(_NTO_TRACE_DEALLOCBUFFER);
    (void)TraceEvent(_NTO_TRACE_LOGGER_DETACH);

    uint64_t shmem_nonce = 0u;
    int have_shmem = ktrace_read_shmem_nonce(&shmem_nonce);
    uint64_t new_nonce = ((uint64_t)ClockCycles()) ^ (((uint64_t)getpid()) << 32) ^
                         qnx_mono_ns(NULL) ^ 0x9e3779b97f4a7c15ull;
    if (new_nonce == 0u) {
        new_nonce = 1u;
    }

    uint64_t boot_time_sec = (uint64_t)SYSPAGE_ENTRY(qtime)->boot_time;
    uint64_t cycles_per_sec = (uint64_t)SYSPAGE_ENTRY(qtime)->cycles_per_sec;
    uint32_t num_cpus = (uint32_t)_syspage_ptr->num_cpu;
    if (num_cpus == 0u || num_cpus > TETHER_KTRACE_MAX_CPUS) {
        num_cpus = 2u;
    }

    struct ktrace_boot_decision bdec;
    (void)ktrace_boot_decide(khdr, have_shmem, shmem_nonce, new_nonce,
                             boot_time_sec, cycles_per_sec, num_cpus, &bdec);
    g_active_bank = bdec.new_active_bank;
    ktrace_write_shmem_nonce(khdr->boot_nonce);

    /* Cross-reset resurrection: 0-byte A/B flip froze bdec.frozen_bank; decode & publish autopsy! */
    if (bdec.run_watchdog_autopsy == 1u) {
        /* Refresh BAR2 sync.guest_mono_ns for this new boot before emitting onto evring (CLOCK-01). */
        (void)bridge_core_poll(&g_core);
        struct tether_autopsy_report wd_rep;
        int arc = ktrace_analyze_watchdog(
            khdr,
            tether_ktrace_preamble_const_at(base, bdec.frozen_bank),
            tether_ktrace_bank_const_at(base, bdec.frozen_bank),
            TETHER_QNX_BUFS_PER_BANK,
            bdec.frozen_bank,
            qnx_mono_ns(NULL),
            &wd_rep);
        if (arc == 0) {
            ktrace_publish_autopsy(tether_autopsy_at(base, TETHER_AUTOPSY_SLOT_WATCHDOG), &wd_rep);
            ktrace_emit_watchdog_autopsy_event(&wd_rep);
        } else {
            log_error("ktrace_watchdog_autopsy", -arc);
        }
    }

    /* Populate zero-newline .kev metadata + raw _syspage_ptr image for g_active_bank. */
    uint16_t sp_total = _syspage_ptr->total_size;
    if (sp_total == 0u || (uint32_t)sp_total > TETHER_KTRACE_MAX_SYSPAGE_BYTES) {
        log_error("ktrace_syspage_bounds", EOVERFLOW);
        return -1;
    }
    struct tether_ktrace_kevmeta *km = tether_ktrace_kevmeta_at(base, g_active_bank);
    memset(km, 0, sizeof(*km));
    km->capture_epoch_sec = (uint64_t)time(NULL);
    km->boot_time_sec = boot_time_sec;
    km->cycles_per_sec = cycles_per_sec;
    km->num_cpus = num_cpus;
    km->syspage_len = (uint32_t)sp_total;

    time_t t_now = (time_t)km->capture_epoch_sec;
    time_t t_boot = (time_t)boot_time_sec;
    if (ctime_r(&t_now, km->date_str) == NULL) {
        (void)snprintf(km->date_str, sizeof km->date_str, "Thu Jan  1 00:00:00 1970");
    }
    if (ctime_r(&t_boot, km->boot_date_str) == NULL) {
        (void)snprintf(km->boot_date_str, sizeof km->boot_date_str, "Thu Jan  1 00:00:00 1970");
    }
    strip_newline_buf(km->date_str);
    strip_newline_buf(km->boot_date_str);

    struct utsname uts;
    if (uname(&uts) == 0) {
        (void)snprintf(km->sysname, sizeof km->sysname, "%.*s",
                       (int)(sizeof km->sysname - 1u), uts.sysname);
        (void)snprintf(km->nodename, sizeof km->nodename, "%.*s",
                       (int)(sizeof km->nodename - 1u), uts.nodename);
        (void)snprintf(km->sys_release, sizeof km->sys_release, "%.*s",
                       (int)(sizeof km->sys_release - 1u), uts.release);
        (void)snprintf(km->sys_version, sizeof km->sys_version, "%.*s",
                       (int)(sizeof km->sys_version - 1u), uts.version);
        (void)snprintf(km->machine, sizeof km->machine, "%.*s",
                       (int)(sizeof km->machine - 1u), uts.machine);
    } else {
        (void)snprintf(km->sysname, sizeof km->sysname, "QNX");
        (void)snprintf(km->nodename, sizeof km->nodename, "qnx-tether");
        (void)snprintf(km->sys_release, sizeof km->sys_release, "8.0.0");
        (void)snprintf(km->sys_version, sizeof km->sys_version, "SDP8");
        (void)snprintf(km->machine, sizeof km->machine, "x86_64");
    }
    strip_newline_buf(km->sysname);
    strip_newline_buf(km->nodename);
    strip_newline_buf(km->sys_release);
    strip_newline_buf(km->sys_version);
    strip_newline_buf(km->machine);
    memcpy(km->syspage_raw, _syspage_ptr, (size_t)sp_total);
    km->magic = TETHER_KTRACE_KEVMETA_MAGIC;
    km->valid = 1u;

    /* Prepare active bank preamble + zero active 1.0 MiB bank (frozen bank is untouched!). */
    struct tether_ktrace_preamble *pre = tether_ktrace_preamble_at(base, g_active_bank);
    void *active_bank_ptr = (uint8_t *)base + tether_ktrace_bank_offset(g_active_bank);

    if (g_ham_enable && bdec.action == KTRACE_BOOT_SAME_BOOT) {
        if (!(pre->valid == 1u && pre->magic == TETHER_KTRACE_PREAMBLE_MAGIC)) {
            memset(pre, 0, sizeof(*pre));
            pre->magic = TETHER_KTRACE_PREAMBLE_MAGIC;
            pre->boot_nonce = khdr->boot_nonce;
            pre->valid = 1u;
        }
        ktrace_refresh_pid_locked((int32_t)getpid());
        ktrace_hdr_commit(khdr);
        g_preamble_snapped = (pre->num_boot_bufs > 0u) ? 1 : 0;
    } else {
        memset(pre, 0, sizeof(*pre));
        pre->magic = TETHER_KTRACE_PREAMBLE_MAGIC;
        pre->boot_nonce = khdr->boot_nonce;
        pre->valid = 1u;
        memset(active_bank_ptr, 0, TETHER_KTRACE_BANK_BYTES);
        ktrace_seed_all_pids();
    }

    /* Mandatory 5-step Ring-0 TraceEvent ordering (SETRINGMODE before SETBUFFER => ENOTSUP=48!). */
    if (TraceEvent(_NTO_TRACE_LOGGER_ATTACH,
                   (struct sigevent *)NULL, (struct sigevent *)NULL) == -1) {
        log_error("trace_logger_attach", errno);
        return -1;
    }
    paddr64_t bank_phys = (paddr64_t)(g_map.phys + tether_ktrace_bank_offset(g_active_bank));
    if (TraceEvent(_NTO_TRACE_SETBUFFER, &bank_phys, (size_t)TETHER_KTRACE_BANK_BYTES) == -1) {
        log_error("trace_setbuffer", errno);
        (void)TraceEvent(_NTO_TRACE_LOGGER_DETACH);
        return -1;
    }
    if (TraceEvent(_NTO_TRACE_SETRINGMODE) == -1) {
        log_error("trace_setringmode", errno);
        (void)TraceEvent(_NTO_TRACE_DEALLOCBUFFER);
        (void)TraceEvent(_NTO_TRACE_LOGGER_DETACH);
        return -1;
    }

    (void)TraceEvent(_NTO_TRACE_DELALLCLASSES);
    (void)TraceEvent(_NTO_TRACE_SETALLCLASSESFAST);
    (void)TraceEvent(_NTO_TRACE_ADDCLASS, _NTO_TRACE_PROCESS);
    (void)TraceEvent(_NTO_TRACE_SETCLASSWIDE, _NTO_TRACE_PROCESS);
    (void)TraceEvent(_NTO_TRACE_ADDCLASS, _NTO_TRACE_THREAD);
    (void)TraceEvent(_NTO_TRACE_SETCLASSWIDE, _NTO_TRACE_THREAD);
    (void)TraceEvent(_NTO_TRACE_ADDCLASS, _NTO_TRACE_COMM);
    (void)TraceEvent(_NTO_TRACE_SETCLASSWIDE, _NTO_TRACE_COMM);
    (void)TraceEvent(_NTO_TRACE_ADDCLASS, _NTO_TRACE_INT);
    (void)TraceEvent(_NTO_TRACE_ADDCLASS, _NTO_TRACE_SYSTEM);
    (void)TraceEvent(_NTO_TRACE_ADDCLASS, _NTO_TRACE_USER);
    (void)TraceEvent(_NTO_TRACE_ADDEVENT, _NTO_TRACE_KERCALLENTER, __KER_SIGNAL_KILL);
    (void)TraceEvent(_NTO_TRACE_SETEVENTWIDE, _NTO_TRACE_KERCALLENTER, __KER_SIGNAL_KILL);
    (void)TraceEvent(_NTO_TRACE_ADDEVENT, _NTO_TRACE_KERCALLENTER, __KER_SIGNAL_KILL_SIGVAL);
    (void)TraceEvent(_NTO_TRACE_SETEVENTWIDE, _NTO_TRACE_KERCALLENTER, __KER_SIGNAL_KILL_SIGVAL);
    (void)TraceEvent(_NTO_TRACE_ADDEVENT, _NTO_TRACE_KERCALLENTER, __KER_THREAD_CTL);
    (void)TraceEvent(_NTO_TRACE_ADDEVENT, _NTO_TRACE_KERCALLENTER, __KER_SCHED_SET);

    if (TraceEvent(_NTO_TRACE_START) == -1) {
        log_error("trace_start", errno);
        (void)TraceEvent(_NTO_TRACE_DEALLOCBUFFER);
        (void)TraceEvent(_NTO_TRACE_LOGGER_DETACH);
        return -1;
    }

    khdr->armed = 1u;
    khdr->clean_shutdown = 0u;
    khdr->anchor_cycles = (uint64_t)ClockCycles();
    khdr->anchor_guest_mono_ns = qnx_mono_ns(NULL);
    ktrace_hdr_commit(khdr);
    g_ktrace_armed = 1;
    g_preamble_snapped = 0;
    g_ktrace_ticks = 0u;

    /* Subscribe to live PROCMGR_EVENT_PROCESS_CREATE pulses on our existing dispatch loop. */
    g_proc_pulse_code = pulse_attach(dpp, MSG_FLAG_ALLOC_PULSE, 0, proc_create_handler, NULL);
    if (g_proc_pulse_code != -1) {
        memset(&g_proc_ev, 0, sizeof g_proc_ev);
        SIGEV_PULSE_INIT(&g_proc_ev, coid, (short)prio, g_proc_pulse_code, 0);
        SIGEV_MAKE_UPDATEABLE(&g_proc_ev);
        if (MsgRegisterEvent(&g_proc_ev, SYSMGR_COID) == 0) {
            g_proc_ev_registered = 1;
            g_proc_notify_id = procmgr_event_notify_add(PROCMGR_EVENT_PROCESS_CREATE, &g_proc_ev);
            if (g_proc_notify_id == -1) {
                log_error("procmgr_event_notify_add", errno);
            }
        } else {
            log_error("msg_register_event", errno);
        }
    }
    return 0;
}

static void ktrace_shutdown(dispatch_t *dpp)
{
    if (!g_ktrace_enable) {
        return;
    }
    if (g_proc_notify_id != -1) {
        (void)procmgr_event_notify_delete(g_proc_notify_id);
        g_proc_notify_id = -1;
    }
    if (g_proc_ev_registered) {
        (void)MsgUnregisterEvent(&g_proc_ev);
        g_proc_ev_registered = 0;
    }
    if (g_proc_pulse_code != -1 && dpp != NULL) {
        (void)pulse_detach(dpp, g_proc_pulse_code, 0);
        g_proc_pulse_code = -1;
    }
    if (g_ktrace_armed) {
        (void)TraceEvent(_NTO_TRACE_STOP);
        (void)TraceEvent(_NTO_TRACE_DEALLOCBUFFER);
        (void)TraceEvent(_NTO_TRACE_LOGGER_DETACH);
        g_ktrace_armed = 0;
        if (g_map.ptr != NULL) {
            struct tether_ktrace_hdr *khdr = tether_ktrace_hdr_at((void *)(uintptr_t)g_map.ptr);
            khdr->clean_shutdown = 1u;
            khdr->armed = 0u;
            ktrace_hdr_commit(khdr);
        }
    }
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
    uint64_t late = 0u;
    if (g_expected_tick_ns != 0u) {
        late = (now > g_expected_tick_ns) ? (now - g_expected_tick_ns) : 0u;
        bridge_core_record_tick_late(&g_core, late);
        if (now >= g_expected_tick_ns) {
            uint64_t missed = (now - g_expected_tick_ns) / g_tick_interval_ns;
            g_expected_tick_ns += (missed + 1u) * g_tick_interval_ns;
        } else {
            g_expected_tick_ns += g_tick_interval_ns;
        }
    }

    int prev_present = g_core.host_present;
    uint64_t prev_restarts = g_core.host_restarts;
    uint64_t prev_cap_ns = g_core.have_frame ? g_core.last_capture_ns : 0u;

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
    uint64_t frame_gap_ns = 0u;
    if (got_frame == 1) {
        if (prev_cap_ns != 0u && g_core.last_capture_ns > prev_cap_ns &&
            g_core.host_restarts == prev_restarts) {
            frame_gap_ns = g_core.last_capture_ns - prev_cap_ns;
        }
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

    if (g_ktrace_armed) {
        g_ktrace_ticks++;
        if (!g_preamble_snapped && g_ktrace_ticks >= (8u * g_ticks_per_ms)) {
            ktrace_snapshot_boot_preamble();
        }
        int pid_updated = 0;
        for (size_t i = 0u; i < KTRACE_PENDING_PIDS_MAX; i++) {
            if (g_pending_pids[i].pid > 0 && g_ktrace_ticks >= g_pending_pids[i].due_tick) {
                ktrace_refresh_pid_locked(g_pending_pids[i].pid);
                g_pending_pids[i].pid = 0;
                g_pending_pids[i].due_tick = 0u;
                pid_updated = 1;
            }
        }
        if (pid_updated && g_map.ptr != NULL) {
            ktrace_hdr_commit(tether_ktrace_hdr_at((void *)(uintptr_t)g_map.ptr));
        }

        uint64_t trig_ns = (late >= KTRACE_PAUSE_THRESH_NS)
                           ? late
                           : ((frame_gap_ns >= KTRACE_PAUSE_THRESH_NS) ? frame_gap_ns : 0u);
        if (trig_ns != 0u && g_ktrace_ticks > (50u * g_ticks_per_ms) &&
            (g_last_pause_snap_ns == 0u ||
             (now > g_last_pause_snap_ns && (now - g_last_pause_snap_ns) >= KTRACE_PAUSE_COOLDOWN_NS))) {
            g_last_pause_snap_ns = now;
            (void)ktrace_run_pause_snap(trig_ns, 1, NULL);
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

    case (uint32_t)TETHER_GET_AUTOPSY: {
        if ((ocb->ioflag & _IO_FLAG_RD) == 0) {
            return EBADF;
        }
        if (!g_ktrace_enable || g_map.ptr == NULL) {
            return ENXIO;
        }
        if (in_nbytes < (int64_t)sizeof(struct tether_autopsy_pair)) {
            return EINVAL;
        }
        const void *base = (const void *)(uintptr_t)g_map.ptr;
        struct tether_autopsy_pair pair;
        memset(&pair, 0, sizeof pair);
        (void)ktrace_read_autopsy(tether_autopsy_const_at(base, TETHER_AUTOPSY_SLOT_WATCHDOG),
                                  &pair.reports[TETHER_AUTOPSY_SLOT_WATCHDOG]);
        (void)ktrace_read_autopsy(tether_autopsy_const_at(base, TETHER_AUTOPSY_SLOT_PAUSE),
                                  &pair.reports[TETHER_AUTOPSY_SLOT_PAUSE]);
        memset(&msg->o, 0, sizeof msg->o);
        memcpy(_DEVCTL_DATA(msg->o), &pair, sizeof pair);
        out_nbytes = sizeof pair;
        break;
    }

    case (uint32_t)TETHER_SNAP_PAUSE: {
        if ((ocb->ioflag & _IO_FLAG_RD) == 0) {
            return EBADF;
        }
        if (!g_ktrace_armed || g_map.ptr == NULL) {
            return ENXIO;
        }
        if (in_nbytes < (int64_t)sizeof(struct tether_autopsy_report)) {
            return EINVAL;
        }
        struct tether_autopsy_report rep;
        int rc = ktrace_run_pause_snap(g_core.tick_late_max_ns, 0, &rep);
        if (rc != 0) {
            return -rc;
        }
        memset(&msg->o, 0, sizeof msg->o);
        memcpy(_DEVCTL_DATA(msg->o), &rep, sizeof rep);
        out_nbytes = sizeof rep;
        break;
    }

    case (uint32_t)TETHER_READ_KTRACE_CHUNK: {
        if ((ocb->ioflag & _IO_FLAG_RD) == 0) {
            return EBADF;
        }
        if (!g_ktrace_enable || g_map.ptr == NULL) {
            return ENXIO;
        }
        if (in_nbytes < (int64_t)sizeof(struct tether_ktrace_chunk) ||
            (int64_t)ctp->size < (int64_t)(sizeof(msg->i) + 16)) {
            return EINVAL;
        }
        struct tether_ktrace_chunk ch;
        memset(&ch, 0, sizeof ch);
        memcpy(&ch, _DEVCTL_DATA(msg->i), 16u);
        if (ch.rel_offset >= TETHER_KTRACE_REGION_TOTAL_BYTES || ch.req_bytes == 0u) {
            return EINVAL;
        }
        uint32_t avail = TETHER_KTRACE_REGION_TOTAL_BYTES - ch.rel_offset;
        uint32_t ncopy = ch.req_bytes;
        if (ncopy > TETHER_KTRACE_CHUNK_MAX) {
            ncopy = TETHER_KTRACE_CHUNK_MAX;
        }
        if (ncopy > avail) {
            ncopy = avail;
        }
        const uint8_t *src = (const uint8_t *)(uintptr_t)g_map.ptr +
                             TETHER_KTRACE_OFF_HDR + ch.rel_offset;
        memcpy(ch.data, src, ncopy);
        ch.got_bytes = ncopy;
        memset(&msg->o, 0, sizeof msg->o);
        memcpy(_DEVCTL_DATA(msg->o), &ch, sizeof ch);
        out_nbytes = sizeof ch;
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
    fprintf(stderr, "usage: %s [-u UID] [-g GID] [-m MODE] [-P PRIO] [-v] [-T] [-H] [-S]\n", argv0);
}

int main(int argc, char **argv)
{
    uid_t uid = 0;
    gid_t gid = 0;
    mode_t mode = 0660;
    unsigned long prio = 50;
    int opt;

    while ((opt = getopt(argc, argv, "u:g:m:P:vTHS")) != -1) {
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
        case 'T':
            g_ktrace_enable = 1;
            break;
        case 'H':
            g_ham_enable = 1;
            break;
        case 'S':
            g_subtick_enable = 1;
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

    if (g_subtick_enable) {
        g_tick_interval_ns = 500000ull; /* 500 us */
        g_ticks_per_ms = 2u;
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
    size_t map_min = g_ktrace_enable ? TETHER_KTRACE_SHM_MIN : TETHER_SHM_MIN;
    if (pcimap_open(&g_map, IVSHMEM_VID, IVSHMEM_DID, IVSHMEM_SHM_BAR, map_min, 0) != 0) {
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

    /* Step 5: create dispatch handle, attach tick pulse, and attach /dev/tether0. */
    dispatch_t *dpp = NULL;
    int pool_chid = -1;
    if (g_ham_enable || g_subtick_enable) {
        struct nto_channel_config ch_cfg;
        memset(&ch_cfg, 0, sizeof ch_cfg);
        SIGEV_NONE_INIT(&ch_cfg.event);
        ch_cfg.num_pulses = 64u;
        ch_cfg.rearm_threshold = 32u;
        ch_cfg.options = _NTO_CHO_CUSTOM_EVENT;
        pool_chid = ChannelCreatePulsePool(
            _NTO_CHF_UNBLOCK | _NTO_CHF_DISCONNECT | _NTO_CHF_COID_DISCONNECT, &ch_cfg);
        if (pool_chid != -1) {
            dpp = dispatch_create_channel(pool_chid, 0u);
            if (dpp == NULL) {
                (void)ChannelDestroy(pool_chid);
            }
        }
    } else {
        dpp = dispatch_create();
    }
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

    if (g_ktrace_enable) {
        if (ktrace_init_and_arm(dpp, coid, prio) != 0) {
            ktrace_shutdown(dpp);
            (void)ConnectDetach(coid);
            (void)pulse_detach(dpp, pulse_code, 0);
            (void)dispatch_destroy(dpp);
            pcimap_close(&g_map);
            return 1;
        }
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

    if (g_ham_enable) {
        (void)bridge_core_poll(&g_core);
    }
    int resmgr_flags = g_ham_enable ? _RESMGR_FLAG_BEFORE : 0u;
    int resmgr_id = resmgr_attach(dpp, &rattr, TETHER_DEV_PATH, _FTYPE_ANY, resmgr_flags,
                                  &connect_funcs, &io_funcs, &attr);
    if (resmgr_id == -1) {
        int err = errno;
        fprintf(stderr, "devp-ivshmem: resmgr_attach(%s): %s\n", TETHER_DEV_PATH, strerror(err));
        log_error("resmgr_attach", err);
        ktrace_shutdown(dpp);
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
        ktrace_shutdown(dpp);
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
        ktrace_shutdown(dpp);
        (void)ConnectDetach(coid);
        (void)pulse_detach(dpp, pulse_code, 0);
        (void)dispatch_destroy(dpp);
        pcimap_close(&g_map);
        return 1;
    }

    uint64_t t_start = qnx_mono_ns(NULL);
    g_last_stats_log_ns = t_start;
    g_expected_tick_ns = t_start + g_tick_interval_ns;

    struct itimerspec its;
    memset(&its, 0, sizeof its);
    its.it_value.tv_sec = (time_t)(g_expected_tick_ns / 1000000000ull);
    its.it_value.tv_nsec = (long)(g_expected_tick_ns % 1000000000ull);
    its.it_interval.tv_sec = (time_t)(g_tick_interval_ns / 1000000000ull);
    its.it_interval.tv_nsec = (long)(g_tick_interval_ns % 1000000000ull);

    if (g_subtick_enable) {
        struct itimerspec tol_its;
        memset(&tol_its, 0, sizeof tol_its);
        tol_its.it_value.tv_nsec = 10000L; /* 10 us: 0 < tol < 1 ms */
        (void)timer_settime(tid, (int)TIMER_TOLERANCE, &tol_its, NULL);
    }

    int t_rc = -1;
    if (g_subtick_enable) {
        t_rc = timer_settime(tid, (int)(TIMER_ABSTIME | TIMER_PRECISE), &its, NULL);
        if (t_rc == -1) {
            t_rc = timer_settime(tid, TIMER_ABSTIME, &its, NULL);
        }
    } else {
        t_rc = timer_settime(tid, TIMER_ABSTIME, &its, NULL);
    }

    if (t_rc == -1) {
        int err = errno;
        fprintf(stderr, "devp-ivshmem: timer_settime: %s\n", strerror(err));
        log_error("timer_settime", err);
        (void)timer_delete(tid);
        dispatch_context_free(ctp);
        (void)resmgr_detach(dpp, resmgr_id, _RESMGR_DETACH_ALL);
        ktrace_shutdown(dpp);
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

    if (g_ham_enable) {
        char exe_buf[1024];
        const char *exe_path = NULL;
        exe_buf[0] = '\0';
        int efd = open("/proc/self/exefile", O_RDONLY);
        if (efd >= 0) {
            ssize_t n = read(efd, exe_buf, sizeof(exe_buf) - 1u);
            (void)close(efd);
            if (n > 0) {
                exe_buf[(size_t)n] = '\0';
                size_t slen = strlen(exe_buf);
                while (slen > 0u && (exe_buf[slen - 1u] == '\n' || exe_buf[slen - 1u] == '\r')) {
                    slen--;
                }
                exe_buf[slen] = '\0';
                if (slen > 0u && exe_buf[0] == '/') {
                    exe_path = exe_buf;
                }
            }
        }
        if (exe_path == NULL) {
            ssize_t len = readlink("/proc/self/exefile", exe_buf, sizeof(exe_buf) - 1u);
            if (len > 0) {
                exe_buf[(size_t)len] = '\0';
                if (exe_buf[0] == '/') {
                    exe_path = exe_buf;
                }
            }
        }
        if (exe_path == NULL) {
            exe_path = argv[0];
        }

        /* Build restart command preserving argv[1..argc-1], rejecting embedded quotes/newlines. */
        char restart_cmd[2048];
        size_t rpos = 0;
        restart_cmd[0] = '\0';

        int cmd_ok = 1;
        if (exe_path == NULL || strpbrk(exe_path, "'\"\n\r") != NULL ||
            strlen(exe_path) + 4u >= sizeof(restart_cmd)) {
            cmd_ok = 0;
        } else if (strpbrk(exe_path, " \t") != NULL) {
            rpos += (size_t)snprintf(restart_cmd + rpos, sizeof(restart_cmd) - rpos, "'%s'", exe_path);
        } else {
            rpos += (size_t)snprintf(restart_cmd + rpos, sizeof(restart_cmd) - rpos, "%s", exe_path);
        }

        for (int i = 1; i < argc && cmd_ok; i++) {
            if (strpbrk(argv[i], "'\"\n\r") != NULL) {
                cmd_ok = 0;
                break;
            }
            size_t alen = strlen(argv[i]);
            int need_q = (alen == 0u || strpbrk(argv[i], " \t") != NULL) ? 1 : 0;
            if (rpos + alen + 4u >= sizeof(restart_cmd)) {
                cmd_ok = 0;
                break;
            }
            if (need_q) {
                rpos += (size_t)snprintf(restart_cmd + rpos, sizeof(restart_cmd) - rpos, " '%s'", argv[i]);
            } else {
                rpos += (size_t)snprintf(restart_cmd + rpos, sizeof(restart_cmd) - rpos, " %s", argv[i]);
            }
        }

        if (cmd_ok) {
            if (ham_connect(0u) == 0) {
                g_ham_connected = 1;
            } else {
                log_error("ham_connect", errno);
            }
            errno = 0;
            g_ham_ehdl = ham_attach_self("devp-ivshmem", 0u, 0, 0, 0u);
            if (g_ham_ehdl == NULL && errno == EEXIST) {
                (void)ham_detach_name(0, "devp-ivshmem", 0u);
                errno = 0;
                g_ham_ehdl = ham_attach_self("devp-ivshmem", 0u, 0, 0, 0u);
            }
            if (g_ham_ehdl != NULL) {
                errno = 0;
                ham_condition_t *chdl = ham_condition(g_ham_ehdl, CONDDEATH, "death", HREARMAFTERRESTART);
                if (chdl != NULL) {
                    errno = 0;
                    if (ham_action_restart(chdl, "restart", restart_cmd, HREARMAFTERRESTART) == NULL &&
                        errno != EEXIST) {
                        log_error("ham_action_restart", errno);
                    }
                } else if (errno != EEXIST) {
                    log_error("ham_condition", errno);
                }
            } else {
                log_error("ham_attach_self", errno);
            }
        }
    }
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

    if (g_ham_ehdl != NULL) {
        (void)ham_detach_self(g_ham_ehdl, 0u);
        g_ham_ehdl = NULL;
    }
    if (g_ham_connected) {
        (void)ham_disconnect(0u);
        g_ham_connected = 0;
    }

    (void)resmgr_detach(dpp, resmgr_id, _RESMGR_DETACH_ALL);
    ktrace_shutdown(dpp);
    dispatch_context_free(ctp);
    (void)ConnectDetach(coid);
    (void)pulse_detach(dpp, pulse_code, 0);
    (void)dispatch_destroy(dpp);
    pcimap_close(&g_map);
    return 0;
}
