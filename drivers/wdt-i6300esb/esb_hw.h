/*
 * esb_hw: register sequences for the Intel 6300ESB watchdog as modelled by QEMU (-device i6300esb).
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Portable C with no QNX headers: all device access goes through struct esb_io, so the same code
 * runs in the QNX driver (real PCI config space and MMIO) and in host unit tests (fake device).
 *
 * Access widths matter on this device. Every rule below comes from docs/decisions.md:
 *   CONFIG 0x60 is written 16-bit, LOCK 0x68 is written 8-bit         (QEMU-WDT-03, -04)
 *   unlock = 0x80 then 0x86 to 0x0c; the next write consumes it       (QEMU-WDT-06)
 *   preloads 0x00/0x04 are 32-bit writes; kick/flag-clear are 16-bit  (QEMU-WDT-07)
 *   boot cause is a 16-bit read of 0x0c                               (QEMU-WDT-08)
 */
#ifndef ESB_HW_H
#define ESB_HW_H

#include <stdint.h>

/* PCI identity (QEMU-WDT-01). */
#define ESB_PCI_VENDOR 0x8086u
#define ESB_PCI_DEVICE 0x25abu

/* PCI configuration registers. */
#define ESB_CFG_CONFIG      0x60u   /* 16-bit */
#define ESB_CFG_LOCK        0x68u   /* 8-bit  */

#define ESB_CONFIG_INT_MASK     0x0003u  /* stage-1 interrupt type        */
#define ESB_CONFIG_INT_DISABLED 0x0003u  /* type 3: no stage-1 interrupt  */
#define ESB_CONFIG_SCALE_1MHZ   0x0004u  /* set: 1 MHz, clear: 1 kHz       */
#define ESB_CONFIG_NO_REBOOT    0x0020u  /* set: reboot DISABLED           */

#define ESB_LOCK_LOCKED   0x01u   /* nowayout: never set during development */
#define ESB_LOCK_ENABLE   0x02u
#define ESB_LOCK_FREERUN  0x04u

/* BAR0 memory-mapped registers. */
#define ESB_MMIO_TIMER1   0x00u   /* 32-bit write, after unlock */
#define ESB_MMIO_TIMER2   0x04u   /* 32-bit write, after unlock */
#define ESB_MMIO_GINTSR   0x08u
#define ESB_MMIO_RELOAD   0x0cu   /* 16-bit */

#define ESB_UNLOCK1       0x80u
#define ESB_UNLOCK2       0x86u
#define ESB_RELOAD_KICK   0x0100u /* bit 8 */
#define ESB_RELOAD_FLAG   0x0200u /* bit 9: previous reboot was caused by the watchdog */

#define ESB_PRELOAD_MAX   0xfffffu /* 20-bit (QEMU-WDT-07) */

/* Device access callbacks. Config callbacks return 0 or a negative errno value. */
struct esb_io {
    void *ctx;
    int      (*cfg_rd8)(void *ctx, unsigned off, uint8_t *val);
    int      (*cfg_rd16)(void *ctx, unsigned off, uint16_t *val);
    int      (*cfg_wr8)(void *ctx, unsigned off, uint8_t val);
    int      (*cfg_wr16)(void *ctx, unsigned off, uint16_t val);
    uint16_t (*mmio_rd16)(void *ctx, unsigned off);
    void     (*mmio_wr16)(void *ctx, unsigned off, uint16_t val);
    void     (*mmio_wr32)(void *ctx, unsigned off, uint32_t val);
};

enum esb_scale { ESB_SCALE_1KHZ = 0, ESB_SCALE_1MHZ = 1 };

struct esb_timing {
    enum esb_scale scale;
    uint32_t preload1;   /* stage 1 */
    uint32_t preload2;   /* stage 2 */
};

struct esb_state {
    uint16_t config;     /* raw CONFIG */
    uint8_t  lock;       /* raw LOCK   */
    int      enabled;
    int      locked;
    int      reboot_enabled;
    enum esb_scale scale;
};

/* Nanoseconds per preload count on each scale (QEMU-WDT-11): 32 x 30 ns and 32768 x 30 ns. */
#define ESB_NS_PER_COUNT_1MHZ 960ull
#define ESB_NS_PER_COUNT_1KHZ 983040ull

/*
 * Pure arithmetic. Picks the 1 MHz scale when both stages fit (finer resolution), otherwise 1 kHz.
 * Preloads are rounded up, so the real timeout is never shorter than requested.
 * Returns 0, or -EINVAL if a stage is 0 or too long for either scale.
 */
int esb_compute_timing(uint64_t stage1_us, uint64_t stage2_us, struct esb_timing *out);

/* Timeout in nanoseconds that one preload value gives on a scale. */
uint64_t esb_preload_to_ns(uint32_t preload, enum esb_scale scale);

/* Device sequences. All return 0 or a negative errno value. */
int  esb_read_state(const struct esb_io *io, struct esb_state *st);
/* Writes CONFIG (reboot enabled, stage-1 interrupt disabled, scale) and both preloads.
 * New preloads take effect at the next enable or kick. */
int  esb_set_timing(const struct esb_io *io, const struct esb_timing *t);
/* Sets ENABLE in LOCK. Never sets the lock bit. -EPERM if the device is locked. */
int  esb_enable(const struct esb_io *io);
/* Clears ENABLE. -EPERM if the device is locked (it cannot be disabled until VM reset). */
int  esb_disable(const struct esb_io *io);
void esb_kick(const struct esb_io *io);
/* Sets *by_watchdog to 1 if the previous reboot was a watchdog bite. Also returns the raw value. */
void esb_read_boot_cause(const struct esb_io *io, int *by_watchdog, uint16_t *raw);
void esb_clear_boot_cause(const struct esb_io *io);

#endif /* ESB_HW_H */
