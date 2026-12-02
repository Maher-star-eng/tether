/*
 * wdt-bite: guest side of kill test (a). Arms the i6300esb watchdog and (optionally) kicks it,
 * reads and clears the boot cause. Prints JSON Lines (CLAUDE.md section 5, item 1).
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Uses drivers/wdt-i6300esb/esb_hw.c, the same register layer the driver will use.
 * Tested on QNX 8.0.6 in QEMU 8.2.2 (kill test (a), docs/gates/2026-11-28.md). The PCI config
 * writes go through ECAM with exact widths, see the note above q_cfg_wr8 (decisions.md ENV-06).
 * Never sets the LOCK bit, so the watchdog can always be disarmed (until it bites).
 *
 * Usage:
 *   wdt-bite -s                         status and boot cause
 *   wdt-bite -c                         clear the boot-cause flag
 *   wdt-bite -t US -T US                arm (stage 1, stage 2 in microseconds) and never kick
 *   wdt-bite -t US -T US -k MS -d SEC   arm, kick every MS for SEC seconds, then disarm
 */
#include <errno.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include "esb_hw.h"
#include "pcimap.h"

static struct pcimap g_map;

static uint64_t mono_ns(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000000000ull + (uint64_t)t.tv_nsec;
}

static void sleep_ns(uint64_t ns)
{
    struct timespec t = { (time_t)(ns / 1000000000ull), (long)(ns % 1000000000ull) };
    while (nanosleep(&t, &t) == -1 && errno == EINTR) {
    }
}

/* ---- struct esb_io on QNX: PCI server for config space, BAR0 mapping for MMIO ---- */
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
 * Config writes go straight to the device's ECAM page with the exact width asked for. The PCI
 * server's pci_device_cfg_wr8/16 reach the device as 32-bit writes (QEMU trace, ENV-06), and the
 * QEMU i6300esb model acts on CONFIG (0x60) only for 2-byte and LOCK (0x68) only for 1-byte writes.
 * Reads still use the PCI server. NOTE: QEMU does not store what those two handlers accept, so
 * reading CONFIG/LOCK back (status) shows the reset value, not what was armed.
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

static void emit_status(const char *event)
{
    struct esb_state st;
    int by_wdt = 0;
    uint16_t raw = 0;
    int rc = esb_read_state(&g_io, &st);
    esb_read_boot_cause(&g_io, &by_wdt, &raw);
    if (rc != 0) {
        printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdt-bite\",\"event\":\"error\","
               "\"what\":\"read_state\",\"rc\":%d}\n", mono_ns(), rc);
        return;
    }
    printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdt-bite\",\"event\":\"%s\","
           "\"boot_cause\":\"%s\",\"reload_raw\":\"0x%04x\",\"config\":\"0x%04x\",\"lock\":\"0x%02x\","
           "\"enabled\":%d,\"locked\":%d,\"reboot_enabled\":%d,\"scale\":\"%s\"}\n",
           mono_ns(), event, by_wdt ? "WATCHDOG" : "NORMAL", raw, st.config, st.lock,
           st.enabled, st.locked, st.reboot_enabled, st.scale == ESB_SCALE_1MHZ ? "1MHz" : "1kHz");
}

static int parse_u64(const char *s, uint64_t lo, uint64_t hi, uint64_t *out)
{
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
    fprintf(stderr, "usage: %s -s | -c | -t US -T US [-k MS -d SEC]\n", argv0);
}

int main(int argc, char **argv)
{
    int do_status = 0, do_clear = 0;
    uint64_t t1 = 0, t2 = 0, kick_ms = 0, dur_s = 0;
    int opt;
    while ((opt = getopt(argc, argv, "sct:T:k:d:")) != -1) {
        int bad = 0;
        switch (opt) {
        case 's': do_status = 1; break;
        case 'c': do_clear = 1; break;
        case 't': bad = parse_u64(optarg, 1, 2000000000ull, &t1); break;
        case 'T': bad = parse_u64(optarg, 1, 2000000000ull, &t2); break;
        case 'k': bad = parse_u64(optarg, 1, 60000, &kick_ms); break;
        case 'd': bad = parse_u64(optarg, 1, 3600, &dur_s); break;
        default:  bad = -1; break;
        }
        if (bad) {
            usage(argv[0]);
            return 2;
        }
    }
    int arm = (t1 != 0 || t2 != 0);
    if ((arm && (t1 == 0 || t2 == 0)) || ((kick_ms != 0) != (dur_s != 0)) ||
        (kick_ms != 0 && !arm) || (do_status + do_clear + arm) != 1) {
        usage(argv[0]);
        return 2;
    }

    if (pcimap_open(&g_map, ESB_PCI_VENDOR, ESB_PCI_DEVICE, 0, 16, 1) != 0) {
        return 1;
    }

    int rc = 0;
    if (do_status) {
        emit_status("status");
    } else if (do_clear) {
        esb_clear_boot_cause(&g_io);
        emit_status("boot_cause_cleared");
    } else {
        struct esb_timing tm;
        if (pcimap_map_cfg(&g_map) != 0) {
            pcimap_close(&g_map);
            return 1;
        }
        rc = esb_compute_timing(t1, t2, &tm);
        if (rc == 0) {
            rc = esb_set_timing(&g_io, &tm);
        }
        if (rc == 0) {
            rc = esb_enable(&g_io);
        }
        if (rc != 0) {
            fprintf(stderr, "wdt-bite: arming failed: %s\n", strerror(-rc));
            pcimap_close(&g_map);
            return 1;
        }
        uint64_t bite_ns = esb_preload_to_ns(tm.preload1, tm.scale) +
                           esb_preload_to_ns(tm.preload2, tm.scale);
        printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdt-bite\",\"event\":\"armed\","
               "\"scale\":\"%s\",\"preload1\":%u,\"preload2\":%u,\"bite_after_ns\":%" PRIu64 ","
               "\"kick_ms\":%" PRIu64 ",\"kick_for_s\":%" PRIu64 "}\n",
               mono_ns(), tm.scale == ESB_SCALE_1MHZ ? "1MHz" : "1kHz", tm.preload1, tm.preload2,
               bite_ns, kick_ms, dur_s);
        fflush(stdout);

        if (kick_ms != 0) {
            uint64_t end = mono_ns() + dur_s * 1000000000ull;
            uint64_t kicks = 0;
            while (mono_ns() < end) {
                sleep_ns(kick_ms * 1000000ull);
                esb_kick(&g_io);
                kicks++;
            }
            rc = esb_disable(&g_io);
            printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdt-bite\",\"event\":\"disarmed\","
                   "\"kicks\":%" PRIu64 ",\"rc\":%d}\n", mono_ns(), kicks, rc);
        } else {
            /* Never kick. Report progress until the VM resets under us. */
            uint64_t start = mono_ns();
            for (;;) {
                sleep_ns(100000000ull);
                printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdt-bite\",\"event\":\"waiting\","
                       "\"elapsed_ms\":%" PRIu64 "}\n", mono_ns(),
                       (uint64_t)((mono_ns() - start) / 1000000ull));
                fflush(stdout);
            }
        }
    }
    pcimap_close(&g_map);
    return rc == 0 ? 0 : 1;
}
