/*
 * cfg-width: which access width does a PCI config write reach the device with? (ENV-06)
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Issues one 8-, 16- and 32-bit write to the i6300esb's own config registers by one method, so the
 * widths can be read from QEMU's `-trace memory_region_ops_write`. The values never arm or lock the
 * watchdog (LOCK bits 0..2 and the CONFIG enable path stay clear) and carry a tag byte per method,
 * so the trace lines can be told apart.
 *
 *   cfg-width server   pci_device_cfg_wr8/16/32()   <pci/pci.h>, -lpci          (tag 0x1_)
 *   cfg-width hwlib    _pci_device_cfg_wr8/16/32()  <pci/hw_cfgspace.h>,
 *                      -lpci_hw_common, only when built with -DWITH_HWLIB       (tag 0x2_)
 *   cfg-width ecam     stores through the device's own ECAM page (pcimap)       (tag 0x4_)
 *
 * With SDP 8.0.6 the hwlib variant does not link into a program: libpci_hw_common needs hw_rd,
 * hw_wr and hw_get_mod_version from its caller (a PCI hardware module), and no SDP library or
 * module exports them (results/env06-cfg-width.json). The branch stays as the record of the try.
 * Run it with tools/killtest/run_cfg_width.py.
 */
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "pcimap.h"
#ifdef WITH_HWLIB
#include <pci/hw_cfgspace.h>
#endif

#define ESB_VID 0x8086u
#define ESB_DID 0x25abu
#define ESB_BAR 0
#define REG_CONFIG 0x60u
#define REG_LOCK   0x68u

static void report(const char *method, unsigned width, unsigned off, uint32_t value, int rc)
{
    printf("{\"tool\":\"cfg-width\",\"method\":\"%s\",\"asked_bits\":%u,\"offset\":\"0x%02x\","
           "\"value\":\"0x%x\",\"rc\":%d}\n", method, width, off, value, rc);
    fflush(stdout);
}

int main(int argc, char **argv)
{
    const char *method = argc > 1 ? argv[1] : "";
    struct pcimap m;
    if (pcimap_open(&m, ESB_VID, ESB_DID, ESB_BAR, 4096, 1) != 0) {
        return 1;
    }
    printf("{\"tool\":\"cfg-width\",\"event\":\"device\",\"bus\":%u,\"dev\":%u,\"func\":%u}\n",
           (unsigned)PCI_BUS(m.bdf), (unsigned)PCI_DEV(m.bdf), (unsigned)PCI_FUNC(m.bdf));
    fflush(stdout);
    int status = 0;

    if (strcmp(method, "server") == 0) {
        report("server", 8, REG_LOCK, 0x10u, (int)pci_device_cfg_wr8(m.hdl, REG_LOCK, 0x10u, NULL));
        report("server", 16, REG_CONFIG, 0x1103u,
               (int)pci_device_cfg_wr16(m.hdl, REG_CONFIG, 0x1103u, NULL));
        report("server", 32, REG_CONFIG, 0x11000003u,
               (int)pci_device_cfg_wr32(m.hdl, REG_CONFIG, 0x11000003u, NULL));
#ifdef WITH_HWLIB
    } else if (strcmp(method, "hwlib") == 0) {
        report("hwlib", 8, REG_LOCK, 0x20u, (int)_pci_device_cfg_wr8(m.bdf, REG_LOCK, 0x20u));
        report("hwlib", 16, REG_CONFIG, 0x2203u, (int)_pci_device_cfg_wr16(m.bdf, REG_CONFIG, 0x2203u));
        report("hwlib", 32, REG_CONFIG, 0x22000003u,
               (int)_pci_device_cfg_wr32(m.bdf, REG_CONFIG, 0x22000003u));
#endif
    } else if (strcmp(method, "ecam") == 0) {
        if (pcimap_map_cfg(&m) != 0) {
            pcimap_close(&m);
            return 1;
        }
        *(volatile uint8_t *)(m.cfg + REG_LOCK) = 0x40u;
        report("ecam", 8, REG_LOCK, 0x40u, 0);
        *(volatile uint16_t *)(m.cfg + REG_CONFIG) = 0x4403u;
        report("ecam", 16, REG_CONFIG, 0x4403u, 0);
        *(volatile uint32_t *)(m.cfg + REG_CONFIG) = 0x44000003u;
        report("ecam", 32, REG_CONFIG, 0x44000003u, 0);
    } else {
        fprintf(stderr, "usage: %s server|hwlib|ecam\n", argv[0]);
        status = 2;
    }

    pcimap_close(&m);
    return status;
}
