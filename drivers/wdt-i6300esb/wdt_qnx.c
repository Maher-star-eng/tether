/*
 * wdt-i6300esb: QNX 8.0 resource manager for the Intel 6300ESB watchdog (PCI 8086:25ab).
 * Exposes /dev/wdt0 with devctls defined in include/tether_devctl.h.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Usage: wdt-i6300esb [-u UID] [-g GID] [-m MODE] [-v]
 *   -u UID   owner user ID for /dev/wdt0 (default 0)
 *   -g GID   owner group ID for /dev/wdt0 (default 0)
 *   -m MODE  octal permissions for /dev/wdt0 (default 0600)
 *   -v       also emit JSON Lines events on stdout (CLAUDE.md section 5, item 1)
 *
 * Hard design rules (docs/decisions.md):
 *   - Never sets the LOCK bit (0x68 bit 0, nowayout; QEMU-WDT-04).
 *   - Tracks armed/scale/timeouts in its own state, not hardware read-back (QEMU-WDT-03, -04, ENV-06).
 *   - Never kicks autonomously (health-gated kicking belongs to the separate kicker process).
 *   - Never disables the watchdog at start-up, on SIGTERM, or on exit.
 *   - Config writes use the device's ECAM page with exact widths (ENV-06).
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
#include <sys/neutrino.h>
#include <sys/slog2.h>
#include <sys/stat.h>
#include <sys/trace.h>

#include "esb_hw.h"
#include "pcimap.h"
#include "tether_devctl.h"
#include "wdt_core.h"

/*
 * System Profiler trace_logf() user event codes (<sys/trace.h>).
 * Aligned 1:1 with slog2/JSONL events; every kick gets a trace marker while slog2 is rate-limited.
 */
#define WDT_TRACE_START       (_NTO_TRACE_USERFIRST + 0u)
#define WDT_TRACE_BOOT_CAUSE  (_NTO_TRACE_USERFIRST + 1u)
#define WDT_TRACE_SET_TIMEOUT (_NTO_TRACE_USERFIRST + 2u)
#define WDT_TRACE_ENABLE      (_NTO_TRACE_USERFIRST + 3u)
#define WDT_TRACE_DISABLE     (_NTO_TRACE_USERFIRST + 4u)
#define WDT_TRACE_KICK        (_NTO_TRACE_USERFIRST + 5u)
#define WDT_TRACE_ERROR       (_NTO_TRACE_USERFIRST + 6u)

static struct pcimap g_map;
static struct wdt_core g_core;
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

/* ---- struct esb_io on QNX: PCI server for config reads, ECAM for config writes, BAR0 MMIO ---- */
static int q_cfg_rd8(void *ctx, unsigned off, uint8_t *v)
{
    (void)ctx;
    return pci_device_cfg_rd8(g_map.bdf, off, v) == PCI_ERR_OK ? 0 : -EIO;
}
static int q_cfg_rd16(void *ctx, unsigned off, uint16_t *v)
{
    (void)ctx;
    return pci_device_cfg_rd16(g_map.bdf, off, v) == PCI_ERR_OK ? 0 : -EIO;
}
/*
 * Config writes go straight to the device's ECAM page with the exact width asked for (ENV-06).
 * QEMU's i6300esb model only accepts exact-width config writes; the PCI server cfg_wr8/16 path
 * widened them to 32-bit writes, so CONFIG (0x60, 16-bit) and LOCK (0x68, 8-bit) were ignored.
 * Reads still use the PCI server.
 */
static int q_cfg_wr8(void *ctx, unsigned off, uint8_t v)
{
    (void)ctx;
    if (g_map.cfg == NULL || off >= 4096u) {
        return -EIO;
    }
    *(volatile uint8_t *)(g_map.cfg + off) = v;
    return 0;
}
static int q_cfg_wr16(void *ctx, unsigned off, uint16_t v)
{
    (void)ctx;
    if (g_map.cfg == NULL || off >= 4095u || (off & 1u) != 0u) {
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

/* ---- Resource manager devctl handler (no dynamic allocation) ---- */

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
        if (g_slog_ok) {
            (void)slog2f(g_slog_buf, 0, SLOG2_NOTICE,
                         "enable stage1=%" PRIu64 "ns stage2=%" PRIu64 "ns",
                         g_core.stage1_ns, g_core.stage2_ns);
        }
        (void)trace_logf(WDT_TRACE_ENABLE, "wdt enable s1=%" PRIu64 "ns s2=%" PRIu64 "ns",
                         g_core.stage1_ns, g_core.stage2_ns);
        if (g_verbose) {
            printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdt-i6300esb\",\"event\":\"enable\","
                   "\"stage1_ns\":%" PRIu64 ",\"stage2_ns\":%" PRIu64 "}\n",
                   g_core.armed_at_ns, g_core.stage1_ns, g_core.stage2_ns);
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
        uint64_t t = qnx_mono_ns(NULL);
        if (g_slog_ok) {
            (void)slog2f(g_slog_buf, 0, SLOG2_NOTICE, "disable kicks=%" PRIu64, g_core.kicks);
        }
        (void)trace_logf(WDT_TRACE_DISABLE, "wdt disable kicks=%" PRIu64, g_core.kicks);
        if (g_verbose) {
            printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdt-i6300esb\",\"event\":\"disable\","
                   "\"kicks\":%" PRIu64 "}\n", t, g_core.kicks);
            fflush(stdout);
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

static int parse_ul(const char *s, int base, unsigned long hi, unsigned long *out)
{
    if (s == NULL || s[0] == '\0' || s[0] == '-') {
        return -1;
    }
    char *end = NULL;
    errno = 0;
    unsigned long v = strtoul(s, &end, base);
    if (errno != 0 || end == s || *end != '\0' || v > hi) {
        return -1;
    }
    *out = v;
    return 0;
}

static void usage(const char *argv0)
{
    fprintf(stderr, "usage: %s [-u UID] [-g GID] [-m MODE] [-v]\n", argv0);
}

int main(int argc, char **argv)
{
    uid_t uid = 0;
    gid_t gid = 0;
    mode_t mode = 0600;
    int opt;

    while ((opt = getopt(argc, argv, "u:g:m:v")) != -1) {
        unsigned long v = 0;
        switch (opt) {
        case 'u':
            if (parse_ul(optarg, 10, UINT32_MAX, &v) != 0) {
                usage(argv[0]);
                return 2;
            }
            uid = (uid_t)v;
            break;
        case 'g':
            if (parse_ul(optarg, 10, UINT32_MAX, &v) != 0) {
                usage(argv[0]);
                return 2;
            }
            gid = (gid_t)v;
            break;
        case 'm':
            if (parse_ul(optarg, 8, 0777ul, &v) != 0) {
                usage(argv[0]);
                return 2;
            }
            mode = (mode_t)v;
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

    /* Step 1: request I/O privilege for BAR0 and ECAM device memory mappings (plan B4). */
    if (ThreadCtl(_NTO_TCTL_IO, 0) == -1) {
        int err = errno;
        fprintf(stderr, "wdt-i6300esb: ThreadCtl(_NTO_TCTL_IO): %s\n", strerror(err));
        log_error("threadctl_io", err);
        return 1;
    }

    /* Step 2: discover 8086:25ab via PCI server and map BAR0 (16 bytes, uncached). */
    if (pcimap_open(&g_map, ESB_PCI_VENDOR, ESB_PCI_DEVICE, 0, 16, 1) != 0) {
        log_error("pcimap_open", ENODEV);
        return 1;
    }

    /* Step 3: map the device's own 4 KB ECAM page for exact-width CONFIG/LOCK writes (ENV-06). */
    if (pcimap_map_cfg(&g_map) != 0) {
        log_error("pcimap_map_cfg", EIO);
        pcimap_close(&g_map);
        return 1;
    }

    /* Step 4 & 5: initialise core state (reads and clears boot cause; does not alter enable). */
    int rc = wdt_core_init(&g_core, &g_io, qnx_mono_ns, NULL);
    if (rc != 0) {
        log_error("wdt_core_init", -rc);
        pcimap_close(&g_map);
        return 1;
    }

    /* Step 6: attach /dev/wdt0 resource manager (single-threaded dispatch loop). */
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

    /* Log start and cached boot cause. */
    unsigned bus = (unsigned)PCI_BUS(g_map.bdf);
    unsigned dev = (unsigned)PCI_DEV(g_map.bdf);
    unsigned fn  = (unsigned)PCI_FUNC(g_map.bdf);
    uint64_t t_start = qnx_mono_ns(NULL);
    if (g_slog_ok) {
        (void)slog2f(g_slog_buf, 0, SLOG2_INFO,
                     "start path=%s pci=%u:%u.%u bar0=0x%" PRIx64 " ecam=ok uid=%u gid=%u mode=%04o",
                     WDT_DEV_PATH, bus, dev, fn, g_map.phys,
                     (unsigned)uid, (unsigned)gid, (unsigned)mode);
    }
    (void)trace_logf(WDT_TRACE_START, "wdt start pci=%u:%u.%u bar0=0x%" PRIx64 " ecam=ok",
                     bus, dev, fn, g_map.phys);
    if (g_verbose) {
        printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdt-i6300esb\",\"event\":\"start\","
               "\"path\":\"%s\",\"pci\":\"%u:%u.%u\",\"bar0_phys\":\"0x%" PRIx64 "\","
               "\"ecam_ok\":1,\"uid\":%u,\"gid\":%u,\"mode\":\"%04o\"}\n",
               t_start, WDT_DEV_PATH, bus, dev, fn, g_map.phys,
               (unsigned)uid, (unsigned)gid, (unsigned)mode);
        fflush(stdout);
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
