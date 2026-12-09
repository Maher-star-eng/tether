/*
 * fake_esb: a host-side model of the QEMU i6300esb watchdog, for unit tests of esb_hw.c.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Written from the behaviour recorded in docs/decisions.md (QEMU-WDT-*), not from QEMU's code.
 * It models access widths, the unlock state machine, two-stage expiry on a virtual clock, the
 * previous-reboot flag, and what a VM reset does to the device. It also logs every access.
 */
#ifndef FAKE_ESB_H
#define FAKE_ESB_H

#include <stdint.h>
#include "esb_hw.h"

#define FAKE_ESB_LOG_MAX  256
#define FAKE_ESB_CFG_SIZE 4096u

struct fake_esb_access {
    char     kind;    /* 'r' or 'w' for MMIO, 'R' or 'W' for config space */
    unsigned width;   /* bytes */
    unsigned off;
    uint32_t val;
};

struct fake_esb {
    int      reboot_enabled;
    int      scale_1mhz;
    unsigned int_type;
    int      locked, enabled, free_run;
    uint32_t preload1, preload2;
    int      unlock_state;      /* 0, 1 (saw 0x80), 2 (unlocked) */
    int      prev_reboot_flag;
    int      stage;
    int      timer_running;
    uint64_t now_ns, deadline_ns;
    unsigned bites;             /* stage-2 expiries with reboot enabled (each one resets the VM) */
    unsigned stage1_expiries;
    unsigned cfg_writes[FAKE_ESB_CFG_SIZE]; /* config write count per offset (survives VM reset) */
    unsigned cfg_writes_total;              /* total config writes across all offsets */
    unsigned cfg_reads_total;               /* total config reads across all offsets */
    struct fake_esb_access log[FAKE_ESB_LOG_MAX];
    unsigned nlog;
};

void fake_esb_power_on(struct fake_esb *f);
void fake_esb_vm_reset(struct fake_esb *f);          /* keeps the previous-reboot flag */
void fake_esb_advance(struct fake_esb *f, uint64_t ns);
void fake_esb_bind(struct fake_esb *f, struct esb_io *io);

/* Raw accesses at any width, for tests of the model itself. */
uint32_t fake_esb_mmio_read(struct fake_esb *f, unsigned off, unsigned width);
void     fake_esb_mmio_write(struct fake_esb *f, unsigned off, unsigned width, uint32_t val);
uint32_t fake_esb_cfg_read(struct fake_esb *f, unsigned off, unsigned width);
void     fake_esb_cfg_write(struct fake_esb *f, unsigned off, unsigned width, uint32_t val);

#endif /* FAKE_ESB_H */
