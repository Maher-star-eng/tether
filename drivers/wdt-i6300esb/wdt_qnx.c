/*
 * wdt-i6300esb: QNX 8.0 resource manager for the Intel 6300ESB watchdog (PCI 8086:25ab).
 * Exposes /dev/wdt0 with devctls defined in include/tether_devctl.h.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Usage: wdt-i6300esb [-u UID] [-g GID] [-m MODE] [-t STAGE1_MS] [-T STAGE2_MS] [-n] [-v]
 *   -u UID        owner user ID for /dev/wdt0, and process UID after drop (default 0)
 *   -g GID        owner group ID for /dev/wdt0, and process GID after drop (default 0)
 *   -m MODE       octal permissions for /dev/wdt0 (default 0600)
 *   -t STAGE1_MS  stage-1 timeout in milliseconds (default 500)
 *   -T STAGE2_MS  stage-2 timeout in milliseconds (default 500)
 *   -n            do not arm at start-up (writes neither 0x60 nor 0x68; still drops permissions)
 *   -v            also emit JSON Lines events on stdout (CLAUDE.md section 5, item 1)
 *
 * Hard design rules (docs/decisions.md WDT-01, CODELAB-03, ENV-06):
 *   - Writes only two vendor-specific PCI config registers, 0x60 and 0x68, once at start-up
 *     through the device's ECAM page with exact widths, then unmaps ECAM, detaches from the PCI
 *     server, and drops hardware permissions via procmgr_ability() before serving requests.
 *   - Never sets the LOCK bit (0x68 bit 0) or free-run (bit 2). Because config space is never
 *     written again after start-up, WDT_DISABLE and re-timing WDT_SET_TIMEOUT return EPERM
 *     ("nowayout in practice").
 *   - Tracks armed/scale/timeouts in its own state, not hardware read-back (QEMU-WDT-03, -04).
 *   - Never kicks autonomously (health-gated kicking belongs to the separate kicker process).
 *   - Never disables the watchdog at start-up, on SIGTERM, or on exit.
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
#include <sys/procmgr.h>
#include <sys/slog2.h>
#include <sys/stat.h>
#include <sys/trace.h>

#include "esb_hw.h"
#include "pcimap.h"
#include "tether_devctl.h"
#include "wdt_core.h"

#define WDT_ECAM_PAGE_BYTES 4096u

#define WDT_DENY_LOCK \
    (PROCMGR_ADN_ROOT | PROCMGR_ADN_NONROOT | PROCMGR_AOP_DENY | PROCMGR_AOP_LOCK)

/*
 * System Profiler trace_logf() user event codes (<sys/trace.h>).
 * Aligned 1:1 with slog2/JSONL events; every kick gets a trace marker while slog2 is rate-limited.
 * devp-ivshmem starts at _NTO_TRACE_USERFIRST + 16.
 */
#define WDT_TRACE_START       (_NTO_TRACE_USERFIRST + 0u)
#define WDT_TRACE_BOOT_CAUSE  (_NTO_TRACE_USERFIRST + 1u)
#define WDT_TRACE_SET_TIMEOUT (_NTO_TRACE_USERFIRST + 2u)
#define WDT_TRACE_ENABLE      (_NTO_TRACE_USERFIRST + 3u)
#define WDT_TRACE_DISABLE     (_NTO_TRACE_USERFIRST + 4u)
#define WDT_TRACE_KICK        (_NTO_TRACE_USERFIRST + 5u)
#define WDT_TRACE_ERROR       (_NTO_TRACE_USERFIRST + 6u)
#define WDT_TRACE_PRIV_DROP   (_NTO_TRACE_USERFIRST + 7u)

static struct pcimap g_map;
static struct wdt_core g_core;
static int g_cfg_closed;
static slog2_buffer_t g_slog_buf;
static int g_slog_ok;
static int g_verbose;
static volatile sig_atomic_t g_stop;

static uint64_t qnx_mono_ns(void *ctx)
{
    (void)ctx;
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        return 0u;
    }
    return (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;
}

/* ---- struct esb_io on QNX: start-up-only PCI config access, runtime BAR0 MMIO only ---- */
static int q_cfg_rd8(void *ctx, unsigned off, uint8_t *v)
{
    (void)ctx;
    if (g_cfg_closed) {
        return -EPERM;
    }
    return pci_device_cfg_rd8(g_map.bdf, off, v) == PCI_ERR_OK ? 0 : -EIO;
}
static int q_cfg_rd16(void *ctx, unsigned off, uint16_t *v)
{
    (void)ctx;
    if (g_cfg_closed) {
        return -EPERM;
    }
    return pci_device_cfg_rd16(g_map.bdf, off, v) == PCI_ERR_OK ? 0 : -EIO;
}
/*
 * Config writes go straight to the device's ECAM page with the exact width asked for (ENV-06).
 * QEMU's i6300esb model only accepts exact-width config writes; the PCI server cfg_wr8/16 path
 * widened them to 32-bit writes, so CONFIG (0x60, 16-bit) and LOCK (0x68, 8-bit) were ignored.
 *
 * Strict allow-list (CODELAB-03):
 *   - only 0x60 (16-bit) and 0x68 (8-bit, ESB_LOCK_ENABLE bit 1 only) are ever accepted;
 *   - once wdt_core_init() completes, g_cfg_closed is set and g_map.cfg is unmapped before
 *     hardware permissions are dropped, so no config write can ever occur again.
 */
static int q_cfg_wr8(void *ctx, unsigned off, uint8_t v)
{
    (void)ctx;
    if (g_cfg_closed || off != ESB_CFG_LOCK || v != ESB_LOCK_ENABLE) {
        return -EPERM;
    }
    if (g_map.cfg == NULL) {
        return -EIO;
    }
    *(volatile uint8_t *)(g_map.cfg + off) = v;
    return 0;
}
static int q_cfg_wr16(void *ctx, unsigned off, uint16_t v)
{
    (void)ctx;
    if (g_cfg_closed || off != ESB_CFG_CONFIG) {
        return -EPERM;
    }
    if (g_map.cfg == NULL) {
        return -EIO;
    }
    *(volatile uint16_t *)(g_map.cfg + off) = v;
    return 0;
}
static uint16_t q_mmio_rd16(void *ctx, unsigned off)
{
    (void)ctx;
    return *(volatile uint16_t *)((volatile uint8_t *)g_map.ptr + off);
}
static void q_mmio_wr16(void *ctx, unsigned off, uint16_t v)
{
    (void)ctx;
    *(volatile uint16_t *)((volatile uint8_t *)g_map.ptr + off) = v;
}
static void q_mmio_wr32(void *ctx, unsigned off, uint32_t v)
{
    (void)ctx;
    *(volatile uint32_t *)((volatile uint8_t *)g_map.ptr + off) = v;
}

static const struct esb_io g_io = {
    NULL, q_cfg_rd8, q_cfg_rd16, q_cfg_wr8, q_cfg_wr16, q_mmio_rd16, q_mmio_wr16, q_mmio_wr32,
};

/* ---- Logging helpers (slog2 + trace_logf + optional JSONL on stdout) ---- */

static void init_slog2(void)
{
    slog2_buffer_set_config_t cfg;
    memset(&cfg, 0, sizeof cfg);
    cfg.buffer_set_name = "wdt-i6300esb";
    cfg.num_buffers = 1;
    cfg.verbosity_level = SLOG2_INFO;
    cfg.buffer_config[0].buffer_name = "main";
    cfg.buffer_config[0].num_pages = 4;

    if (slog2_register(&cfg, &g_slog_buf, 0) == 0) {
        g_slog_ok = 1;
    } else {
        fprintf(stderr, "wdt-i6300esb: slog2_register failed: %s\n", strerror(errno));
    }
}

static void log_error(const char *op, int err)
{
    uint64_t t = qnx_mono_ns(NULL);
    if (g_slog_ok) {
        (void)slog2f(g_slog_buf, 0, SLOG2_ERROR, "error op=%s errno=%d (%s)",
                     op, err, strerror(err));
    }
    (void)trace_logf(WDT_TRACE_ERROR, "wdt error op=%s errno=%d", op, err);
    if (g_verbose) {
        printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdt-i6300esb\",\"event\":\"error\","
               "\"op\":\"%s\",\"errno\":%d}\n", t, op, err);
        fflush(stdout);
    }
}

static void on_term_signal(int sig)
{
    (void)sig;
    /* Leave hardware watchdog untouched: exit must not disarm it. */
    g_stop = 1;
}

/* ---- Resource manager devctl handler (BAR0 MMIO and driver state only; no allocation) ---- */

static int io_devctl(resmgr_context_t *ctp, io_devctl_t *msg, RESMGR_OCB_T *ocb)
{
    int sts = iofunc_devctl_default(ctp, msg, ocb);
    if (sts != _RESMGR_DEFAULT) {
        return sts;
    }

    int64_t in_nbytes = (int64_t)msg->i.nbytes;
    size_t out_nbytes = 0;

    switch ((uint32_t)msg->i.dcmd) {
    case (uint32_t)WDT_SET_TIMEOUT: {
        if ((ocb->ioflag & _IO_FLAG_WR) == 0) {
            log_error("set_timeout", EBADF);
            return EBADF;
        }
        if (in_nbytes < (int64_t)sizeof(struct wdt_timeout) ||
            (int64_t)ctp->size < (int64_t)(sizeof(msg->i) + sizeof(struct wdt_timeout))) {
            log_error("set_timeout", EINVAL);
            return EINVAL;
        }
        struct wdt_timeout req;
        struct wdt_timeout resp;
        memcpy(&req, _DEVCTL_DATA(msg->i), sizeof req);

        int rc = wdt_core_set_timeout(&g_core, req.stage1_us, req.stage2_us, &resp);
        if (rc != 0) {
            log_error("set_timeout", -rc);
            return -rc;
        }

        const char *scale_s = (resp.scale == WDT_SCALE_1MHZ) ? "1MHz" : "1kHz";
        uint64_t t = qnx_mono_ns(NULL);
        if (g_slog_ok) {
            (void)slog2f(g_slog_buf, 0, SLOG2_INFO,
                         "set_timeout req=(%" PRIu64 ",%" PRIu64 ")us "
                         "actual=(%" PRIu64 ",%" PRIu64 ")ns scale=%s",
                         req.stage1_us, req.stage2_us, resp.stage1_ns, resp.stage2_ns, scale_s);
        }
        (void)trace_logf(WDT_TRACE_SET_TIMEOUT,
                         "wdt set_timeout req=%" PRIu64 "/%" PRIu64 "us act=%" PRIu64 "/%" PRIu64 "ns %s",
                         req.stage1_us, req.stage2_us, resp.stage1_ns, resp.stage2_ns, scale_s);
        if (g_verbose) {
            printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdt-i6300esb\",\"event\":\"set_timeout\","
                   "\"req_stage1_us\":%" PRIu64 ",\"req_stage2_us\":%" PRIu64 ","
                   "\"stage1_ns\":%" PRIu64 ",\"stage2_ns\":%" PRIu64 ",\"scale\":\"%s\"}\n",
                   t, req.stage1_us, req.stage2_us, resp.stage1_ns, resp.stage2_ns, scale_s);
            fflush(stdout);
        }

        memset(&msg->o, 0, sizeof msg->o);
        memcpy(_DEVCTL_DATA(msg->o), &resp, sizeof resp);
        out_nbytes = sizeof resp;
        break;
    }

    case (uint32_t)WDT_KICK: {
        if ((ocb->ioflag & _IO_FLAG_WR) == 0) {
            log_error("kick", EBADF);
            return EBADF;
        }
        int log_it = 0;
        int rc = wdt_core_kick(&g_core, &log_it);
        if (rc != 0) {
            log_error("kick", -rc);
            return -rc;
        }

        /* Every kick gets a System Profiler trace marker; only slog2/JSONL is rate-limited. */
        (void)trace_logf(WDT_TRACE_KICK, "wdt kick #%" PRIu64 " armed=%d",
                         g_core.kicks, g_core.armed);
        if (log_it) {
            if (g_slog_ok) {
                (void)slog2f(g_slog_buf, 0, SLOG2_INFO,
                             "kick count=%" PRIu64 " armed=%d", g_core.kicks, g_core.armed);
            }
            if (g_verbose) {
                printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdt-i6300esb\",\"event\":\"kick\","
                       "\"kicks\":%" PRIu64 ",\"armed\":%d}\n",
                       g_core.last_kick_ns, g_core.kicks, g_core.armed);
                fflush(stdout);
            }
        }
        memset(&msg->o, 0, sizeof msg->o);
        out_nbytes = 0;
        break;
    }

    case (uint32_t)WDT_GET_STATUS: {
        if ((ocb->ioflag & _IO_FLAG_RD) == 0) {
            log_error("get_status", EBADF);
            return EBADF;
        }
        if (in_nbytes < (int64_t)sizeof(struct wdt_status)) {
            log_error("get_status", EINVAL);
            return EINVAL;
        }
        struct wdt_status st;
        wdt_core_status(&g_core, &st);
        memset(&msg->o, 0, sizeof msg->o);
        memcpy(_DEVCTL_DATA(msg->o), &st, sizeof st);
        out_nbytes = sizeof st;
        break;
    }

    case (uint32_t)WDT_GET_BOOT_CAUSE: {
        if ((ocb->ioflag & _IO_FLAG_RD) == 0) {
            log_error("get_boot_cause", EBADF);
            return EBADF;
        }
        if (in_nbytes < (int64_t)sizeof(struct wdt_boot_cause)) {
            log_error("get_boot_cause", EINVAL);
            return EINVAL;
        }
        struct wdt_boot_cause bc;
        wdt_core_boot_cause(&g_core, &bc);
        memset(&msg->o, 0, sizeof msg->o);
        memcpy(_DEVCTL_DATA(msg->o), &bc, sizeof bc);
        out_nbytes = sizeof bc;
        break;
    }

    case (uint32_t)WDT_ENABLE: {
        if ((ocb->ioflag & _IO_FLAG_WR) == 0) {
            log_error("enable", EBADF);
            return EBADF;
        }
        int rc = wdt_core_enable(&g_core);
        if (rc != 0) {
            log_error("enable", -rc);
            return -rc;
        }
        uint64_t t = qnx_mono_ns(NULL);
        if (g_slog_ok) {
            (void)slog2f(g_slog_buf, 0, SLOG2_INFO,
                         "enable stage1=%" PRIu64 "ns stage2=%" PRIu64 "ns noop=1",
                         g_core.stage1_ns, g_core.stage2_ns);
        }
        (void)trace_logf(WDT_TRACE_ENABLE, "wdt enable noop s1=%" PRIu64 "ns s2=%" PRIu64 "ns",
                         g_core.stage1_ns, g_core.stage2_ns);
        if (g_verbose) {
            printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdt-i6300esb\",\"event\":\"enable\","
                   "\"stage1_ns\":%" PRIu64 ",\"stage2_ns\":%" PRIu64 ",\"noop\":1}\n",
                   t, g_core.stage1_ns, g_core.stage2_ns);
            fflush(stdout);
        }
        memset(&msg->o, 0, sizeof msg->o);
        out_nbytes = 0;
        break;
    }

    case (uint32_t)WDT_DISABLE: {
        if ((ocb->ioflag & _IO_FLAG_WR) == 0) {
            log_error("disable", EBADF);
            return EBADF;
        }
        int rc = wdt_core_disable(&g_core);
        if (rc != 0) {
            log_error("disable", -rc);
            return -rc;
        }
        memset(&msg->o, 0, sizeof msg->o);
        out_nbytes = 0;
        break;
    }

    default:
        return ENOSYS;
    }

    msg->o.ret_val = 0;
    msg->o.nbytes = (int32_t)out_nbytes;
    return _RESMGR_PTR(ctp, &msg->o, sizeof msg->o + out_nbytes);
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
    fprintf(stderr,
            "usage: %s [-u UID] [-g GID] [-m MODE] [-t STAGE1_MS] [-T STAGE2_MS] [-n] [-v]\n",
            argv0);
}

int main(int argc, char **argv)
{
    uid_t uid = 0;
    gid_t gid = 0;
    mode_t mode = 0600;
    unsigned long stage1_ms = WDT_DEFAULT_STAGE_MS;
    unsigned long stage2_ms = WDT_DEFAULT_STAGE_MS;
    int have_t1 = 0;
    int have_t2 = 0;
    int opt_arm = 1;
    int opt;

    while ((opt = getopt(argc, argv, "u:g:m:t:T:nv")) != -1) {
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
        case 't':
            if (parse_ul(optarg, 10, 1ul, 2000000ul, &stage1_ms) != 0) {
                usage(argv[0]);
                return 2;
            }
            have_t1 = 1;
            break;
        case 'T':
            if (parse_ul(optarg, 10, 1ul, 2000000ul, &stage2_ms) != 0) {
                usage(argv[0]);
                return 2;
            }
            have_t2 = 1;
            break;
        case 'n':
            opt_arm = 0;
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
    if (!opt_arm && (have_t1 || have_t2)) {
        fprintf(stderr, "wdt-i6300esb: -n (no-arm) cannot be combined with -t/-T\n");
        usage(argv[0]);
        return 2;
    }

    struct wdt_core_cfg core_cfg;
    memset(&core_cfg, 0, sizeof core_cfg);
    core_cfg.arm = opt_arm;
    core_cfg.stage1_us = (uint64_t)stage1_ms * 1000u;
    core_cfg.stage2_us = (uint64_t)stage2_ms * 1000u;
    if (opt_arm) {
        struct esb_timing chk_tm;
        if (esb_compute_timing(core_cfg.stage1_us, core_cfg.stage2_us, &chk_tm) != 0) {
            fprintf(stderr, "wdt-i6300esb: stage timeout (%lu, %lu) ms out of hardware range\n",
                    stage1_ms, stage2_ms);
            usage(argv[0]);
            return 2;
        }
    }

    init_slog2();

    /*
     * Step 1: discover 8086:25ab via PCI server and map BAR0 (16 bytes, uncached).
     * Note: ThreadCtl(_NTO_TCTL_IO) is intentionally NOT called (mmap_device_memory uses
     * PROCMGR_AID_MEM_PHYS, verified by tools/killtest/wdt-bite.c), so x86 port-I/O privilege
     * (IOPL) is never raised in this process.
     */
    if (pcimap_open(&g_map, ESB_PCI_VENDOR, ESB_PCI_DEVICE, 0, 16, 1) != 0) {
        log_error("pcimap_open", ENODEV);
        return 1;
    }

    /* Step 2: map the device's own 4 KB ECAM page only when arming at start-up (ENV-06). */
    if (opt_arm && pcimap_map_cfg(&g_map) != 0) {
        log_error("pcimap_map_cfg", EIO);
        pcimap_close(&g_map);
        return 1;
    }

    /*
     * Step 3: read + clear boot cause (BAR0 0x0c) and, when opt_arm != 0, perform the one-time
     * start-up arming sequence: ONE write to 0x60 -> BAR0 stage-1/stage-2 preloads -> ONE write
     * to 0x68 (enable bit 1 only; never LOCK bit 0 or free-run bit 2).
     */
    int rc = wdt_core_init(&g_core, &g_io, &core_cfg, qnx_mono_ns, NULL);
    if (rc != 0) {
        log_error("wdt_core_init", -rc);
        pcimap_close(&g_map);
        return 1;
    }

    /*
     * Step 4: permanently close config-space access, unmap the ECAM page, and detach from the
     * PCI server before dropping hardware abilities. Only BAR0 (g_map.ptr) stays mapped.
     */
    g_cfg_closed = 1;
    unsigned bus = (unsigned)PCI_BUS(g_map.bdf);
    unsigned dev = (unsigned)PCI_DEV(g_map.bdf);
    unsigned fn  = (unsigned)PCI_FUNC(g_map.bdf);

    if (g_map.cfg != NULL) {
        if (munmap_device_memory((void *)(uintptr_t)g_map.cfg, WDT_ECAM_PAGE_BYTES) != 0) {
            int err = errno;
            fprintf(stderr, "wdt-i6300esb: munmap_device_memory(ECAM): %s\n", strerror(err));
            log_error("munmap_ecam", err);
            pcimap_close(&g_map);
            return 1;
        }
        g_map.cfg = NULL;
    }
    if (g_map.hdl != NULL) {
        (void)pci_device_detach(g_map.hdl);
        g_map.hdl = NULL;
    }

    /*
     * Step 5: attach /dev/wdt0 resource manager while PROCMGR_AID_PATHSPACE is still held, so
     * PATHSPACE can also be denied and locked in Step 6.
     */
    dispatch_t *dpp = dispatch_create();
    if (dpp == NULL) {
        int err = errno;
        fprintf(stderr, "wdt-i6300esb: dispatch_create: %s\n", strerror(err));
        log_error("dispatch_create", err);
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

    iofunc_attr_t attr;
    iofunc_attr_init(&attr, (mode_t)(S_IFCHR | mode), NULL, NULL);
    attr.uid = uid;
    attr.gid = gid;

    int resmgr_id = resmgr_attach(dpp, &rattr, WDT_DEV_PATH, _FTYPE_ANY, 0,
                                  &connect_funcs, &io_funcs, &attr);
    if (resmgr_id == -1) {
        int err = errno;
        fprintf(stderr, "wdt-i6300esb: resmgr_attach(%s): %s\n", WDT_DEV_PATH, strerror(err));
        log_error("resmgr_attach", err);
        (void)dispatch_destroy(dpp);
        pcimap_close(&g_map);
        return 1;
    }

    dispatch_context_t *ctp = dispatch_context_alloc(dpp);
    if (ctp == NULL) {
        int err = errno;
        fprintf(stderr, "wdt-i6300esb: dispatch_context_alloc: %s\n", strerror(err));
        log_error("dispatch_context_alloc", err);
        (void)resmgr_detach(dpp, resmgr_id, _RESMGR_DETACH_ALL);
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

    /*
     * Step 6: drop and lock hardware and privilege-escalation abilities in both root and
     * non-root domains via procmgr_ability() (CODELAB-03, VERIFY-QNX-11).
     *   - PROCMGR_AID_MEM_PHYS blocks any future mmap_device_memory()/MAP_PHYS (including ECAM);
     *     the already-mapped 16-byte BAR0 virtual mapping (g_map.ptr) remains usable for kicks.
     *   - PROCMGR_AID_IO blocks ThreadCtl(_NTO_TCTL_IO*) and port I/O (including 0xCF8/0xCFC).
     *   - PROCMGR_AID_INTERRUPT, SPAWN, PRIORITY, PATHSPACE are denied and locked as well.
     *   - If -u or -g is non-zero, SETGID/SETUID remain temporarily allowed in ROOT only until
     *     Step 7 completes setgid()/setuid(), and are already denied+locked in NONROOT.
     */
    int pa_rc;
    if (uid == 0 && gid == 0) {
        pa_rc = procmgr_ability(0,
                                WDT_DENY_LOCK | PROCMGR_AID_IO,
                                WDT_DENY_LOCK | PROCMGR_AID_MEM_PHYS,
                                WDT_DENY_LOCK | PROCMGR_AID_INTERRUPT,
                                WDT_DENY_LOCK | PROCMGR_AID_SPAWN,
                                WDT_DENY_LOCK | PROCMGR_AID_PRIORITY,
                                WDT_DENY_LOCK | PROCMGR_AID_PATHSPACE,
                                WDT_DENY_LOCK | PROCMGR_AID_SETGID,
                                WDT_DENY_LOCK | PROCMGR_AID_SETUID,
                                PROCMGR_AID_EOL);
    } else {
        pa_rc = procmgr_ability(0,
                                WDT_DENY_LOCK | PROCMGR_AID_IO,
                                WDT_DENY_LOCK | PROCMGR_AID_MEM_PHYS,
                                WDT_DENY_LOCK | PROCMGR_AID_INTERRUPT,
                                WDT_DENY_LOCK | PROCMGR_AID_SPAWN,
                                WDT_DENY_LOCK | PROCMGR_AID_PRIORITY,
                                WDT_DENY_LOCK | PROCMGR_AID_PATHSPACE,
                                PROCMGR_ADN_NONROOT | PROCMGR_AOP_DENY | PROCMGR_AOP_LOCK |
                                    PROCMGR_AID_SETGID,
                                PROCMGR_ADN_NONROOT | PROCMGR_AOP_DENY | PROCMGR_AOP_LOCK |
                                    PROCMGR_AID_SETUID,
                                PROCMGR_AID_EOL);
    }
    if (pa_rc != 0) {
        int err = (pa_rc == -1) ? errno : pa_rc;
        fprintf(stderr, "wdt-i6300esb: procmgr_ability: %s\n", strerror(err));
        if (g_slog_ok) {
            (void)slog2f(g_slog_buf, 0, SLOG2_ERROR,
                         "priv_drop ok=0 ability_err=%d (%s)", err, strerror(err));
        }
        log_error("procmgr_ability", err);
        (void)resmgr_detach(dpp, resmgr_id, _RESMGR_DETACH_ALL);
        dispatch_context_free(ctp);
        (void)dispatch_destroy(dpp);
        pcimap_close(&g_map);
        return 1;
    }

    /* Self-check: both _NTO_TCTL_IO and a new physical-memory map must now fail with EPERM. */
    int io_errno = 0;
    errno = 0;
    if (ThreadCtl(_NTO_TCTL_IO, 0) == -1) {
        io_errno = errno;
    }
    int mem_errno = 0;
    errno = 0;
    void *probe = mmap_device_memory(NULL, 16u, PROT_READ | PROT_NOCACHE, 0, g_map.phys);
    if (probe == MAP_FAILED) {
        mem_errno = errno;
    } else {
        (void)munmap_device_memory(probe, 16u);
        mem_errno = 0;
    }
    int drop_ok = (io_errno == EPERM && mem_errno == EPERM) ? 1 : 0;
    if (!drop_ok) {
        fprintf(stderr,
                "wdt-i6300esb: WARNING: permission-drop self-check unexpected "
                "(io_errno=%d, mem_phys_errno=%d)\n",
                io_errno, mem_errno);
    }

    uint64_t t_drop = qnx_mono_ns(NULL);
    if (g_slog_ok) {
        (void)slog2f(g_slog_buf, 0, drop_ok ? SLOG2_INFO : SLOG2_WARNING,
                     "priv_drop ok=%d ability_rc=0 io_errno=%d mem_phys_errno=%d ecam=unmapped",
                     drop_ok, io_errno, mem_errno);
    }
    (void)trace_logf(WDT_TRACE_PRIV_DROP,
                     "wdt priv_drop ok=%d io_errno=%d mem_phys_errno=%d",
                     drop_ok, io_errno, mem_errno);
    if (g_verbose) {
        printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdt-i6300esb\",\"event\":\"priv_drop\","
               "\"ok\":%d,\"ability_rc\":0,\"io_errno\":%d,\"mem_phys_errno\":%d,"
               "\"ecam_unmapped\":1}\n",
               t_drop, drop_ok, io_errno, mem_errno);
        fflush(stdout);
    }

    /* Step 7: drop process GID/UID (-g/-u) and lock SETGID/SETUID if still root. */
    if (gid != 0) {
        if (setgid(gid) != 0) {
            int err = errno;
            fprintf(stderr, "wdt-i6300esb: setgid(%u): %s\n", (unsigned)gid, strerror(err));
            log_error("setgid", err);
            (void)resmgr_detach(dpp, resmgr_id, _RESMGR_DETACH_ALL);
            dispatch_context_free(ctp);
            (void)dispatch_destroy(dpp);
            pcimap_close(&g_map);
            return 1;
        }
    }
    if (uid != 0) {
        if (setuid(uid) != 0) {
            int err = errno;
            fprintf(stderr, "wdt-i6300esb: setuid(%u): %s\n", (unsigned)uid, strerror(err));
            log_error("setuid", err);
            (void)resmgr_detach(dpp, resmgr_id, _RESMGR_DETACH_ALL);
            dispatch_context_free(ctp);
            (void)dispatch_destroy(dpp);
            pcimap_close(&g_map);
            return 1;
        }
    } else if (gid != 0) {
        int id_rc = procmgr_ability(0,
                                    WDT_DENY_LOCK | PROCMGR_AID_SETGID,
                                    WDT_DENY_LOCK | PROCMGR_AID_SETUID,
                                    PROCMGR_AID_EOL);
        if (id_rc != 0) {
            int err = (id_rc == -1) ? errno : id_rc;
            fprintf(stderr, "wdt-i6300esb: procmgr_ability(SETGID/SETUID): %s\n", strerror(err));
            log_error("procmgr_ability_setid", err);
            (void)resmgr_detach(dpp, resmgr_id, _RESMGR_DETACH_ALL);
            dispatch_context_free(ctp);
            (void)dispatch_destroy(dpp);
            pcimap_close(&g_map);
            return 1;
        }
    }

    /* Step 8: log start, start-up arming (when armed), and cached boot cause. */
    uint64_t t_start = qnx_mono_ns(NULL);
    if (g_slog_ok) {
        (void)slog2f(g_slog_buf, 0, SLOG2_INFO,
                     "start path=%s pci=%u:%u.%u bar0=0x%" PRIx64 " armed=%d "
                     "stage1=%" PRIu64 "ns stage2=%" PRIu64 "ns uid=%u gid=%u mode=%04o",
                     WDT_DEV_PATH, bus, dev, fn, g_map.phys, g_core.armed,
                     g_core.stage1_ns, g_core.stage2_ns,
                     (unsigned)uid, (unsigned)gid, (unsigned)mode);
    }
    (void)trace_logf(WDT_TRACE_START,
                     "wdt start pci=%u:%u.%u bar0=0x%" PRIx64 " armed=%d",
                     bus, dev, fn, g_map.phys, g_core.armed);
    if (g_verbose) {
        printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdt-i6300esb\",\"event\":\"start\","
               "\"path\":\"%s\",\"pci\":\"%u:%u.%u\",\"bar0_phys\":\"0x%" PRIx64 "\","
               "\"armed\":%d,\"stage1_ns\":%" PRIu64 ",\"stage2_ns\":%" PRIu64 ","
               "\"uid\":%u,\"gid\":%u,\"mode\":\"%04o\"}\n",
               t_start, WDT_DEV_PATH, bus, dev, fn, g_map.phys,
               g_core.armed, g_core.stage1_ns, g_core.stage2_ns,
               (unsigned)uid, (unsigned)gid, (unsigned)mode);
        fflush(stdout);
    }

    if (g_core.armed) {
        const char *scale_s = (g_core.timing.scale == ESB_SCALE_1MHZ) ? "1MHz" : "1kHz";
        if (g_slog_ok) {
            (void)slog2f(g_slog_buf, 0, SLOG2_NOTICE,
                         "enable stage1=%" PRIu64 "ns stage2=%" PRIu64 "ns scale=%s startup=1",
                         g_core.stage1_ns, g_core.stage2_ns, scale_s);
        }
        (void)trace_logf(WDT_TRACE_ENABLE,
                         "wdt enable startup s1=%" PRIu64 "ns s2=%" PRIu64 "ns %s",
                         g_core.stage1_ns, g_core.stage2_ns, scale_s);
        if (g_verbose) {
            printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdt-i6300esb\",\"event\":\"enable\","
                   "\"stage1_ns\":%" PRIu64 ",\"stage2_ns\":%" PRIu64 ","
                   "\"scale\":\"%s\",\"startup\":1}\n",
                   g_core.armed_at_ns, g_core.stage1_ns, g_core.stage2_ns, scale_s);
            fflush(stdout);
        }
    }

    const char *cause_s = g_core.boot_by_watchdog ? "WATCHDOG" : "NORMAL";
    uint64_t t_boot = qnx_mono_ns(NULL);
    if (g_slog_ok) {
        (void)slog2f(g_slog_buf, 0,
                     g_core.boot_by_watchdog ? SLOG2_NOTICE : SLOG2_INFO,
                     "boot_cause=%s raw=0x%04x", cause_s, (unsigned)g_core.boot_raw);
    }
    (void)trace_logf(WDT_TRACE_BOOT_CAUSE, "wdt boot_cause=%s raw=0x%04x",
                     cause_s, (unsigned)g_core.boot_raw);
    if (g_verbose) {
        printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdt-i6300esb\",\"event\":\"boot_cause\","
               "\"boot_cause\":\"%s\",\"boot_raw\":\"0x%04x\"}\n",
               t_boot, cause_s, (unsigned)g_core.boot_raw);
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

    /*
     * On SIGTERM or exit, DO NOT disable the hardware watchdog. If the driver terminates
     * unexpectedly while the system is running, the watchdog must keep counting and reset
     * the VM rather than leaving the system unprotected.
     */
    (void)resmgr_detach(dpp, resmgr_id, _RESMGR_DETACH_ALL);
    dispatch_context_free(ctp);
    (void)dispatch_destroy(dpp);
    pcimap_close(&g_map);
    return 0;
}
