/*
 * pcimap: find a PCI device through the QNX PCI server and map one of its BARs (see pcimap.h).
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 */
#include "pcimap.h"

#include <errno.h>
#include <inttypes.h>
#include <stdio.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>

#define NBA_MAX 6

int pcimap_open(struct pcimap *m, uint16_t vid, uint16_t did, int bar, size_t max_len,
                int uncached)
{
    memset(m, 0, sizeof *m);
    m->ptr = MAP_FAILED;
    m->vid = vid;
    m->did = did;

    m->bdf = pci_device_find(0, vid, did, PCI_CCODE_ANY);
    if (m->bdf == PCI_BDF_NONE) {
        fprintf(stderr, "pcimap: device %04x:%04x not found\n", vid, did);
        return -1;
    }

    pci_err_t err = PCI_ERR_OK;
    for (int retries = 0; retries <= 25; retries++) {
        m->hdl = pci_device_attach(m->bdf, pci_attachFlags_DEFAULT, &err);   /* VERIFY-QNX-01 */
        if (m->hdl != NULL || err != PCI_ERR_ATTACH_OWNED || retries == 25) {
            break;
        }
        struct timespec ts = {0, 1000000L};
        nanosleep(&ts, NULL);
    }
    if (m->hdl == NULL) {
        fprintf(stderr, "pcimap: attach %04x:%04x: %s\n", vid, did, pci_strerror(err));
        return -1;
    }

    pci_ba_t ba[NBA_MAX];
    int_t nba = NBA_MAX;
    err = pci_device_read_ba(m->hdl, &nba, ba, pci_reqType_e_UNSPECIFIED);
    if (err != PCI_ERR_OK) {
        fprintf(stderr, "pcimap: read_ba: %s\n", pci_strerror(err));
        pcimap_close(m);
        return -1;
    }
    for (int i = 0; i < nba; i++) {
        if (ba[i].bar_num != bar) {
            continue;
        }
        m->phys = (uint64_t)ba[i].addr;
        m->len = (size_t)ba[i].size;
        if (max_len != 0 && max_len < m->len) {
            m->len = max_len;
        }
        int prot = PROT_READ | PROT_WRITE | (uncached ? PROT_NOCACHE : 0);
        m->ptr = mmap_device_memory(NULL, m->len, prot, 0, m->phys);
        if (m->ptr == MAP_FAILED) {
            fprintf(stderr, "pcimap: mmap_device_memory BAR%d @0x%" PRIx64 ": %s\n",
                    bar, m->phys, strerror(errno));
            pcimap_close(m);
            return -1;
        }
        return 0;
    }
    fprintf(stderr, "pcimap: BAR%d not reported for %04x:%04x\n", bar, vid, did);
    pcimap_close(m);
    return -1;
}

#define MCH_VID      0x8086u   /* QEMU q35 host bridge (Intel Q35 MCH) */
#define MCH_DID      0x29c0u
#define MCH_PCIEXBAR 0x60u     /* 64-bit: bit 0 enable, bits 2:1 size (0 = 256 MB), base above */
#define ECAM_PAGE    4096u

int pcimap_map_cfg(struct pcimap *m)
{
    pci_bdf_t mch = pci_device_find(0, MCH_VID, MCH_DID, PCI_CCODE_ANY);
    if (mch == PCI_BDF_NONE) {
        fprintf(stderr, "pcimap: q35 host bridge %04x:%04x not found\n", MCH_VID, MCH_DID);
        return -1;
    }
    uint32_t lo = 0, hi = 0;
    if (pci_device_cfg_rd32(mch, MCH_PCIEXBAR, &lo) != PCI_ERR_OK ||
        pci_device_cfg_rd32(mch, MCH_PCIEXBAR + 4u, &hi) != PCI_ERR_OK) {
        fprintf(stderr, "pcimap: cannot read PCIEXBAR of the host bridge\n");
        return -1;
    }
    unsigned size_code = (lo >> 1) & 3u;           /* 0: 256 MB, 1: 128 MB, 2: 64 MB */
    if ((lo & 1u) == 0 || size_code == 3u) {
        fprintf(stderr, "pcimap: PCIEXBAR is not enabled or has a reserved size (0x%08x)\n", lo);
        return -1;
    }
    unsigned shift = 28u - size_code;
    uint64_t base = (((uint64_t)hi << 32) | lo) & ~((1ull << shift) - 1ull);
    uint64_t phys = base + (((uint64_t)PCI_BUS(m->bdf) << 20) | ((uint64_t)PCI_DEV(m->bdf) << 15) |
                            ((uint64_t)PCI_FUNC(m->bdf) << 12));

    void *p = mmap_device_memory(NULL, ECAM_PAGE, PROT_READ | PROT_WRITE | PROT_NOCACHE, 0, phys);
    if (p == MAP_FAILED) {
        fprintf(stderr, "pcimap: mmap_device_memory ECAM @0x%" PRIx64 ": %s\n", phys, strerror(errno));
        return -1;
    }
    volatile uint8_t *page = p;
    uint16_t vid = *(volatile uint16_t *)(page + 0);
    uint16_t did = *(volatile uint16_t *)(page + 2);
    if (vid != m->vid || did != m->did) {
        fprintf(stderr, "pcimap: ECAM page @0x%" PRIx64 " holds %04x:%04x, expected %04x:%04x\n",
                phys, vid, did, m->vid, m->did);
        (void)munmap_device_memory(p, ECAM_PAGE);
        return -1;
    }
    m->cfg = page;
    return 0;
}

int pcimap_map_bar(struct pcimap *m, int bar, size_t max_len, int uncached,
                   volatile void **ptr, size_t *len, uint64_t *phys)
{
    if (m == NULL || m->hdl == NULL || ptr == NULL) {
        return -1;
    }
    *ptr = NULL;

    pci_ba_t ba[NBA_MAX];
    int_t nba = NBA_MAX;
    pci_err_t err = pci_device_read_ba(m->hdl, &nba, ba, pci_reqType_e_UNSPECIFIED);
    if (err != PCI_ERR_OK) {
        fprintf(stderr, "pcimap: read_ba: %s\n", pci_strerror(err));
        return -1;
    }
    for (int i = 0; i < nba; i++) {
        if (ba[i].bar_num != bar) {
            continue;
        }
        uint64_t bar_phys = (uint64_t)ba[i].addr;
        size_t bar_len = (size_t)ba[i].size;
        if (max_len != 0 && max_len < bar_len) {
            bar_len = max_len;
        }
        int prot = PROT_READ | PROT_WRITE | (uncached ? PROT_NOCACHE : 0);
        void *p = mmap_device_memory(NULL, bar_len, prot, 0, bar_phys);
        if (p == MAP_FAILED) {
            fprintf(stderr, "pcimap: mmap_device_memory BAR%d @0x%" PRIx64 ": %s\n",
                    bar, bar_phys, strerror(errno));
            return -1;
        }
        *ptr = p;
        if (len != NULL) {
            *len = bar_len;
        }
        if (phys != NULL) {
            *phys = bar_phys;
        }
        return 0;
    }
    fprintf(stderr, "pcimap: BAR%d not reported for %04x:%04x\n", bar, m->vid, m->did);
    return -1;
}

void pcimap_close(struct pcimap *m)
{
    if (m->cfg != NULL) {
        (void)munmap_device_memory((void *)(uintptr_t)m->cfg, ECAM_PAGE);
        m->cfg = NULL;
    }
    if (m->ptr != MAP_FAILED && m->ptr != NULL) {
        (void)munmap_device_memory(m->ptr, m->len);
    }
    m->ptr = MAP_FAILED;
    if (m->hdl != NULL) {
        (void)pci_device_detach(m->hdl);
        m->hdl = NULL;
    }
}
