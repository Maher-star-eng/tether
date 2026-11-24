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

#define NBA_MAX 6

int pcimap_open(struct pcimap *m, uint16_t vid, uint16_t did, int bar, size_t max_len,
                int uncached)
{
    memset(m, 0, sizeof *m);
    m->ptr = MAP_FAILED;

    m->bdf = pci_device_find(0, vid, did, PCI_CCODE_ANY);
    if (m->bdf == PCI_BDF_NONE) {
        fprintf(stderr, "pcimap: device %04x:%04x not found\n", vid, did);
        return -1;
    }

    pci_err_t err = PCI_ERR_OK;
    m->hdl = pci_device_attach(m->bdf, pci_attachFlags_DEFAULT, &err);   /* VERIFY-QNX-01 */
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

void pcimap_close(struct pcimap *m)
{
    if (m->ptr != MAP_FAILED && m->ptr != NULL) {
        (void)munmap_device_memory(m->ptr, m->len);
    }
    m->ptr = MAP_FAILED;
    if (m->hdl != NULL) {
        (void)pci_device_detach(m->hdl);
        m->hdl = NULL;
    }
}
