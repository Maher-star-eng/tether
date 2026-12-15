/*
 * wdt_lab.c: Hands-on wrong-vs-right Intel 6300ESB watchdog demo for QNX 8.0 on QEMU q35.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Compares the two PCI configuration-space write paths side by side:
 *   1. -m wrong : pci_device_cfg_wr16(0x60) and pci_device_cfg_wr8(0x68).
 *                 Both return PCI_ERR_OK, yet in this QEMU setup they arrive as 4-byte
 *                 writes (ENV-06), so QEMU's exact-width i6300esb handler never starts
 *                 the timer.
 *   2. -m ecam  : exact uint16_t (0x60) and uint8_t (0x68) stores to the watchdog's
 *                 own 4 KB ECAM page (verified 8086:25ab). Starts the 2-stage timer.
 *   3. -b       : reads and clears the 16-bit previous-reboot flag (0x1200) at BAR0+0x0c.
 *
 * Never sets LOCK bit 0 (nowayout).
 */
#include <errno.h>
#include <inttypes.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include "esb_hw.h"
#include "pcimap.h"

static struct pcimap g_map;
static volatile sig_atomic_t g_stop;
static int g_wr16_pci_rc = -1;
static int g_wr8_pci_rc = -1;

static void on_sig(int sig)
{
    (void)sig;
    g_stop = 1;
}

static uint64_t mono_ns(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000000000ull + (uint64_t)t.tv_nsec;
}

static void sleep_ms(uint32_t ms)
{
    struct timespec t = { (time_t)(ms / 1000u), (long)((ms % 1000u) * 1000000ul) };
    while (!g_stop && nanosleep(&t, &t) == -1 && errno == EINTR) {
    }
}

/* Shared PCI config reads and BAR0 MMIO helpers. */
static int lab_cfg_rd8(void *ctx, unsigned off, uint8_t *v)
{
    (void)ctx;
    return pci_device_cfg_rd8(g_map.bdf, off, v) == PCI_ERR_OK ? 0 : -EIO;
}

static int lab_cfg_rd16(void *ctx, unsigned off, uint16_t *v)
{
    (void)ctx;
    return pci_device_cfg_rd16(g_map.bdf, off, v) == PCI_ERR_OK ? 0 : -EIO;
}

static uint16_t lab_mmio_rd16(void *ctx, unsigned off)
{
    (void)ctx;
    return *(volatile uint16_t *)((volatile uint8_t *)g_map.ptr + off);
}

static void lab_mmio_wr16(void *ctx, unsigned off, uint16_t v)
{
    (void)ctx;
    *(volatile uint16_t *)((volatile uint8_t *)g_map.ptr + off) = v;
}

static void lab_mmio_wr32(void *ctx, unsigned off, uint32_t v)
{
    (void)ctx;
    *(volatile uint32_t *)((volatile uint8_t *)g_map.ptr + off) = v;
}

/* Path A ("wrong"): textbook pci_device_cfg_wr16/wr8 calls. Both return PCI_ERR_OK (0). */
static int wrong_cfg_wr8(void *ctx, unsigned off, uint8_t v)
{
    (void)ctx;
    pci_err_t err = pci_device_cfg_wr8(g_map.hdl, off, v, NULL);
    g_wr8_pci_rc = (int)err;
    return err == PCI_ERR_OK ? 0 : -EIO;
}

static int wrong_cfg_wr16(void *ctx, unsigned off, uint16_t v)
{
    (void)ctx;
    pci_err_t err = pci_device_cfg_wr16(g_map.hdl, off, v, NULL);
    g_wr16_pci_rc = (int)err;
    return err == PCI_ERR_OK ? 0 : -EIO;
}

/* Path B ("ecam"): exact 1-byte and 2-byte stores to the device's verified 4 KB ECAM page. */
static int ecam_cfg_wr8(void *ctx, unsigned off, uint8_t v)
{
    (void)ctx;
    if (g_map.cfg == NULL || off >= 4096u) {
        return -EIO;
    }
    *(volatile uint8_t *)(g_map.cfg + off) = v;
    return 0;
}

static int ecam_cfg_wr16(void *ctx, unsigned off, uint16_t v)
{
    (void)ctx;
    if (g_map.cfg == NULL || off >= 4095u || (off & 1u) != 0u) {
        return -EIO;
    }
    *(volatile uint16_t *)(g_map.cfg + off) = v;
    return 0;
}

static const struct esb_io g_io_wrong = {
    NULL, lab_cfg_rd8, lab_cfg_rd16, wrong_cfg_wr8, wrong_cfg_wr16,
    lab_mmio_rd16, lab_mmio_wr16, lab_mmio_wr32,
};

static const struct esb_io g_io_ecam = {
    NULL, lab_cfg_rd8, lab_cfg_rd16, ecam_cfg_wr8, ecam_cfg_wr16,
    lab_mmio_rd16, lab_mmio_wr16, lab_mmio_wr32,
};

static void usage(const char *argv0)
{
    fprintf(stderr,
            "usage:\n"
            "  %s -m wrong|ecam [-t STAGE_US] [-k KICK_MS] [-n]\n"
            "  %s -b\n",
            argv0, argv0);
}

int main(int argc, char **argv)
{
    const char *mode = NULL;
    uint32_t stage_us = 500000u; /* 500 ms + 500 ms = ~1.0 s total timeout */
    uint32_t kick_ms = 50u;      /* kick every 50 ms unless -n (no-kick) */
    int no_kick = 0;
    int boot_only = 0;
    int opt;

    while ((opt = getopt(argc, argv, "m:t:k:nb")) != -1) {
        switch (opt) {
        case 'm': mode = optarg; break;
        case 't': stage_us = (uint32_t)strtoul(optarg, NULL, 0); break;
        case 'k': kick_ms = (uint32_t)strtoul(optarg, NULL, 0); break;
        case 'n': no_kick = 1; break;
        case 'b': boot_only = 1; break;
        default:
            usage(argv[0]);
            return 2;
        }
    }

    if (boot_only == (mode != NULL)) {
        usage(argv[0]);
        return 2;
    }

    int use_ecam = 0;
    if (!boot_only) {
        if (strcmp(mode, "wrong") == 0) {
            use_ecam = 0;
        } else if (strcmp(mode, "ecam") == 0) {
            use_ecam = 1;
        } else {
            usage(argv[0]);
            return 2;
        }
        if (stage_us == 0u || (!no_kick && kick_ms == 0u)) {
            usage(argv[0]);
            return 2;
        }
    }

    signal(SIGINT, on_sig);
    signal(SIGTERM, on_sig);

    if (pcimap_open(&g_map, ESB_PCI_VENDOR, ESB_PCI_DEVICE, 0, 16, 1) != 0) {
        return 1;
    }

    if (boot_only) {
        int by_wdt = 0;
        uint16_t raw = 0;
        esb_read_boot_cause(&g_io_wrong, &by_wdt, &raw);
        esb_clear_boot_cause(&g_io_wrong);
        printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdt-lab\",\"event\":\"boot_cause\","
               "\"boot_cause\":\"%s\",\"reload_raw\":\"0x%04x\"}\n",
               mono_ns(), by_wdt ? "WATCHDOG" : "NORMAL", raw);
        fflush(stdout);
        pcimap_close(&g_map);
        return 0;
    }

    if (use_ecam && pcimap_map_cfg(&g_map) != 0) {
        pcimap_close(&g_map);
        return 1;
    }

    const struct esb_io *io = use_ecam ? &g_io_ecam : &g_io_wrong;
    struct esb_timing tm;
    int rc = esb_compute_timing(stage_us, stage_us, &tm);
    if (rc == 0) {
        rc = esb_set_timing(io, &tm);
    }
    if (rc == 0) {
        rc = esb_enable(io);
    }
    if (rc != 0) {
        fprintf(stderr, "wdt-lab: arm failed (%d)\n", rc);
        pcimap_close(&g_map);
        return 1;
    }

    uint64_t bite_ms = (esb_preload_to_ns(tm.preload1, tm.scale) +
                        esb_preload_to_ns(tm.preload2, tm.scale)) / 1000000ull;
    if (use_ecam) {
        printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdt-lab\",\"event\":\"armed\","
               "\"mode\":\"ecam\",\"cfg_widths\":\"16bit_0x60_8bit_0x68\","
               "\"bite_after_ms\":%" PRIu64 ",\"kick_ms\":%u}\n",
               mono_ns(), bite_ms, no_kick ? 0u : kick_ms);
    } else {
        printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdt-lab\",\"event\":\"armed\","
               "\"mode\":\"wrong\",\"cfg_wr16_rc\":%d,\"cfg_wr8_rc\":%d,"
               "\"bite_after_ms\":%" PRIu64 ",\"kick_ms\":%u}\n",
               mono_ns(), g_wr16_pci_rc, g_wr8_pci_rc, bite_ms, no_kick ? 0u : kick_ms);
    }
    fflush(stdout);

    uint64_t kicks = 0;
    while (!g_stop) {
        sleep_ms(no_kick ? 200u : kick_ms);
        if (!no_kick && !g_stop) {
            esb_kick(io);
            kicks++;
        }
    }

    (void)esb_disable(io);
    printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdt-lab\",\"event\":\"stopped\","
           "\"mode\":\"%s\",\"kicks\":%" PRIu64 "}\n",
           mono_ns(), mode, kicks);
    fflush(stdout);
    pcimap_close(&g_map);
    return 0;
}
