/*
 * pci-probe: find the two TETHER devices through the QNX 8.0 PCI server and print their
 * location, BARs, IRQs and capability list. With -d it also dumps the start of the ivshmem
 * shared memory (BAR2), which is the Nov 24 exit check: the guest reads bytes the host wrote
 * into /dev/shm/tether.
 *
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * UNTESTED: written on 2026-11-23, before the SDP was installed. The PCI server API names
 * used here are tracked as VERIFY-QNX-01 in docs/decisions.md until this file compiles
 * against the SDP 8.0 headers. This tool only reads: it never writes config space or BARs.
 *
 * Usage: pci-probe [-d] [-n BYTES]
 *   -d        hex-dump the start of the ivshmem shared memory (BAR2), read-only mapping
 *   -n BYTES  number of bytes to dump (default 64, max 4096)
 * Exit status: 0 if both devices were found, 1 otherwise, 2 on a usage error.
 */
#include <errno.h>
#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sys/mman.h>
#include <pci/pci.h>

#define NBA_MAX   6
#define NIRQ_MAX  8
#define DUMP_MAX  4096u

/* Standard PCI configuration-space offsets (PCI Local Bus Specification 3.0, section 6.1). */
#define CFG_STATUS          0x06
#define CFG_STATUS_CAPLIST  0x10
#define CFG_CAP_PTR         0x34

/* i6300esb configuration registers (docs/decisions.md QEMU-WDT-03, -04). */
#define ESB_CONFIG_REG  0x60 /* 16-bit */
#define ESB_LOCK_REG    0x68 /* 8-bit */

/* ivshmem shared-memory BAR (docs/decisions.md QEMU-IVSHMEM-03). */
#define IVSHMEM_SHM_BAR 2

enum dev_kind { DEV_WDT, DEV_IVSHMEM };

struct target {
    const char   *name;
    pci_vid_t     vid;
    pci_did_t     did;
    enum dev_kind kind;
};

static const struct target targets[] = {
    { "i6300esb watchdog", 0x8086, 0x25ab, DEV_WDT },     /* QEMU-WDT-01 */
    { "ivshmem",           0x1af4, 0x1110, DEV_IVSHMEM }, /* QEMU-IVSHMEM-01 */
};

static const char *cap_name(uint8_t id)
{
    switch (id) {
    case 0x01: return "power management";
    case 0x05: return "MSI";
    case 0x09: return "vendor specific";
    case 0x10: return "PCI Express";
    case 0x11: return "MSI-X";
    default:   return "other";
    }
}

static void print_caps(pci_bdf_t bdf)
{
    uint16_t status = 0;
    pci_err_t err = pci_device_cfg_rd16(bdf, CFG_STATUS, &status);
    if (err != PCI_ERR_OK) {
        printf("    capabilities: status read failed: %s\n", pci_strerror(err));
        return;
    }
    if ((status & CFG_STATUS_CAPLIST) == 0) {
        printf("    capabilities: none\n");
        return;
    }

    uint8_t ptr = 0;
    err = pci_device_cfg_rd8(bdf, CFG_CAP_PTR, &ptr);
    if (err != PCI_ERR_OK) {
        printf("    capabilities: pointer read failed: %s\n", pci_strerror(err));
        return;
    }

    /* Walk the list; the guard stops a malformed list from looping forever. */
    ptr &= 0xfc;
    for (int guard = 0; ptr >= 0x40 && guard < 48; guard++) {
        uint8_t id = 0;
        uint8_t next = 0;
        if (pci_device_cfg_rd8(bdf, ptr, &id) != PCI_ERR_OK ||
            pci_device_cfg_rd8(bdf, ptr + 1u, &next) != PCI_ERR_OK) {
            printf("    capability at 0x%02x: read failed\n", ptr);
            return;
        }
        printf("    capability 0x%02x (%s) at 0x%02x\n", id, cap_name(id), ptr);
        ptr = next & 0xfc;
    }
}

static void print_wdt_config(pci_bdf_t bdf)
{
    uint16_t config = 0;
    uint8_t lock = 0;
    pci_err_t err = pci_device_cfg_rd16(bdf, ESB_CONFIG_REG, &config);
    if (err != PCI_ERR_OK) {
        printf("    CONFIG 0x60: read failed: %s\n", pci_strerror(err));
    } else {
        printf("    CONFIG 0x60 = 0x%04x (reboot %s, %s scale, stage-1 int type %u)\n",
               config, (config & 0x20) ? "disabled" : "enabled",
               (config & 0x04) ? "1 MHz" : "1 kHz", config & 0x03u);
    }
    err = pci_device_cfg_rd8(bdf, ESB_LOCK_REG, &lock);
    if (err != PCI_ERR_OK) {
        printf("    LOCK   0x68: read failed: %s\n", pci_strerror(err));
    } else {
        printf("    LOCK   0x68 = 0x%02x (enabled %u, locked %u, free-run %u)\n",
               lock, (lock >> 1) & 1u, lock & 1u, (lock >> 2) & 1u);
    }
}

static int dump_bar(const pci_ba_t *ba, int nba, int bar, size_t nbytes)
{
    for (int i = 0; i < nba; i++) {
        if (ba[i].bar_num != bar) {
            continue;
        }
        if ((uint64_t)nbytes > (uint64_t)ba[i].size) {
            nbytes = (size_t)ba[i].size;
        }
        void *p = mmap_device_memory(NULL, nbytes, PROT_READ | PROT_NOCACHE, 0, ba[i].addr);
        if (p == MAP_FAILED) {
            fprintf(stderr, "pci-probe: mmap_device_memory(BAR%d): %s\n", bar, strerror(errno));
            return -1;
        }
        const volatile uint8_t *b = p;
        printf("    BAR%d first %zu bytes:\n", bar, nbytes);
        for (size_t off = 0; off < nbytes; off += 16) {
            size_t row = (nbytes - off < 16) ? nbytes - off : 16;
            uint8_t line[16];
            for (size_t j = 0; j < row; j++) {
                line[j] = b[off + j];
            }
            printf("      %04zx:", off);
            for (size_t j = 0; j < 16; j++) {
                if (j < row) {
                    printf(" %02x", line[j]);
                } else {
                    printf("   ");
                }
            }
            printf("  |");
            for (size_t j = 0; j < row; j++) {
                putchar((line[j] >= 0x20 && line[j] < 0x7f) ? line[j] : '.');
            }
            printf("|\n");
        }
        if (munmap_device_memory(p, nbytes) == -1) {
            fprintf(stderr, "pci-probe: munmap_device_memory: %s\n", strerror(errno));
        }
        return 0;
    }
    fprintf(stderr, "pci-probe: BAR%d not reported for this device\n", bar);
    return -1;
}

static void probe(const struct target *t, int dump, size_t nbytes, int *found)
{
    pci_bdf_t bdf = pci_device_find(0, t->vid, t->did, PCI_CCODE_ANY);
    if (bdf == PCI_BDF_NONE) {
        printf("%s %04x:%04x: NOT FOUND\n", t->name, (unsigned)t->vid, (unsigned)t->did);
        return;
    }
    (*found)++;
    printf("%s %04x:%04x at %u:%u.%u\n", t->name, (unsigned)t->vid, (unsigned)t->did,
           (unsigned)PCI_BUS(bdf), (unsigned)PCI_DEV(bdf), (unsigned)PCI_FUNC(bdf));

    print_caps(bdf);
    if (t->kind == DEV_WDT) {
        print_wdt_config(bdf);
    }

    pci_err_t err = PCI_ERR_OK;
    pci_devhdl_t hdl = pci_device_attach(bdf, pci_attachFlags_DEFAULT, &err);
    if (hdl == NULL) {
        printf("    attach failed: %s\n", pci_strerror(err));
        return;
    }

    pci_ba_t ba[NBA_MAX];
    int_t nba = NBA_MAX;
    err = pci_device_read_ba(hdl, &nba, ba, pci_reqType_e_UNSPECIFIED);
    if (err != PCI_ERR_OK) {
        printf("    read_ba failed: %s\n", pci_strerror(err));
        nba = 0;
    }
    for (int i = 0; i < nba; i++) {
        printf("    BAR%d: addr 0x%016" PRIx64 " size 0x%" PRIx64 " type %d attr 0x%x\n",
               (int)ba[i].bar_num, (uint64_t)ba[i].addr, (uint64_t)ba[i].size,
               (int)ba[i].type, (unsigned)ba[i].attr);
    }

    pci_irq_t irq[NIRQ_MAX];
    int_t nirq = NIRQ_MAX;
    err = pci_device_read_irq(hdl, &nirq, irq);
    if (err != PCI_ERR_OK) {
        printf("    read_irq failed: %s\n", pci_strerror(err));
    } else if (nirq == 0) {
        printf("    IRQs: none\n");
    } else {
        for (int i = 0; i < nirq; i++) {
            printf("    IRQ[%d] = %d\n", i, (int)irq[i]);
        }
    }

    if (t->kind == DEV_IVSHMEM && dump) {
        (void)dump_bar(ba, (int)nba, IVSHMEM_SHM_BAR, nbytes);
    }

    err = pci_device_detach(hdl);
    if (err != PCI_ERR_OK) {
        printf("    detach failed: %s\n", pci_strerror(err));
    }
}

int main(int argc, char **argv)
{
    int dump = 0;
    size_t nbytes = 64;
    int opt;

    while ((opt = getopt(argc, argv, "dn:h")) != -1) {
        switch (opt) {
        case 'd':
            dump = 1;
            break;
        case 'n': {
            char *end = NULL;
            errno = 0;
            unsigned long v = strtoul(optarg, &end, 0);
            if (errno != 0 || end == optarg || *end != '\0' || v == 0 || v > DUMP_MAX) {
                fprintf(stderr, "pci-probe: -n must be 1..%u\n", DUMP_MAX);
                return 2;
            }
            nbytes = (size_t)v;
            break;
        }
        case 'h':
        default:
            fprintf(stderr, "usage: %s [-d] [-n BYTES]\n", argv[0]);
            return opt == 'h' ? 0 : 2;
        }
    }

    int found = 0;
    for (size_t i = 0; i < sizeof targets / sizeof targets[0]; i++) {
        probe(&targets[i], dump, nbytes, &found);
    }
    printf("found %d of %zu devices\n", found, sizeof targets / sizeof targets[0]);
    return found == (int)(sizeof targets / sizeof targets[0]) ? 0 : 1;
}
