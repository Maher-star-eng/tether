/*
 * pcimap: find a PCI device through the QNX PCI server and map one of its BARs.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Shared by the TETHER drivers. Same code as tools/killtest/pcimap.{c,h}, which ran in the guest:
 * the BAR mapping in the boot check (ENV-05), the ECAM config page in kill test (a) (ENV-06).
 */
#ifndef PCIMAP_H
#define PCIMAP_H

#include <stddef.h>
#include <stdint.h>
#include <pci/pci.h>

struct pcimap {
    pci_bdf_t    bdf;
    pci_devhdl_t hdl;
    void        *ptr;
    size_t       len;
    uint64_t     phys;
    uint16_t     vid, did;
    volatile uint8_t *cfg;   /* the device's own 4 KB config page (ECAM), see pcimap_map_cfg() */
};

/*
 * Finds vid:did, attaches, and maps BAR `bar` (at most max_len bytes; 0 = whole BAR).
 * `uncached` selects PROT_NOCACHE: use it for registers, not for ivshmem's RAM-backed BAR2.
 * Returns 0, or -1 after printing the reason to stderr.
 */
int  pcimap_open(struct pcimap *m, uint16_t vid, uint16_t did, int bar, size_t max_len,
                 int uncached);
void pcimap_close(struct pcimap *m);

/*
 * Maps the device's own 4 KB PCI config page through ECAM, so config writes can be issued with
 * the exact width the code asks for (pci_device_cfg_wr8/16 reach the device as 32-bit writes on
 * QNX 8.0.6, and the QEMU i6300esb model only acts on 1-byte LOCK and 2-byte CONFIG writes;
 * docs/decisions.md ENV-06). The ECAM base is read from the q35 host bridge's PCIEXBAR.
 * Returns 0, or -1 after printing the reason to stderr.
 */
int  pcimap_map_cfg(struct pcimap *m);

/*
 * Maps an additional BAR on an already-attached device (reusing m->hdl, no second attach).
 * `max_len == 0` maps the whole BAR. `uncached` selects PROT_NOCACHE (use for register BARs).
 * Caller is responsible for unmapping `*ptr` with munmap_device_memory().
 * Returns 0, or -1 after printing the reason to stderr.
 */
int  pcimap_map_bar(struct pcimap *m, int bar, size_t max_len, int uncached,
                    volatile void **ptr, size_t *len, uint64_t *phys);

#endif /* PCIMAP_H */
