/*
 * TETHER controller health IPC names, pulse code, and beat packing.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Portable: depends only on <stdint.h> on the host; QNX pulse-code range check is
 * enabled under __QNXNTO__.
 */
#ifndef TETHER_HEALTH_H
#define TETHER_HEALTH_H

#include <stdint.h>

#define TETHER_KICKER_NAME     "tether_kicker"
#define TETHER_FLIGHTCTL_NAME  "tether_flightctl"

#define TETHER_PULSE_CODE_BEAT 1

#define TETHER_BEAT_COUNTER_MASK  0x0000FFFFu
#define TETHER_BEAT_CPU_SHIFT     16u
#define TETHER_BEAT_CPU_MASK      0x000003FFu
#define TETHER_BEAT_CPU_MAX       1023u
#define TETHER_BEAT_DATA_STALE    (1u << 30)
#define TETHER_BEAT_BUDGET_BLOWN  (1u << 31)

#if defined(__QNXNTO__)
#include <sys/neutrino.h>
_Static_assert(TETHER_PULSE_CODE_BEAT >= _PULSE_CODE_MINAVAIL &&
               TETHER_PULSE_CODE_BEAT <= _PULSE_CODE_MAXAVAIL,
               "TETHER_PULSE_CODE_BEAT must lie in [_PULSE_CODE_MINAVAIL, _PULSE_CODE_MAXAVAIL]");
#endif

/*
 * Pack a controller health beat into a uint32_t pulse value:
 *   bits  0..15 : beat counter (wraps modulo 65536)
 *   bits 16..25 : CPU permille of the control thread over the last closed window (clamped to 1023)
 *   bits 26..29 : zero
 *   bit  30     : data_stale
 *   bit  31     : budget_blown
 */
static inline uint32_t tether_beat_pack(uint32_t beat, uint32_t cpu_permille,
                                        int data_stale, int budget_blown)
{
    uint32_t cpu = (cpu_permille > TETHER_BEAT_CPU_MAX) ? TETHER_BEAT_CPU_MAX : cpu_permille;
    uint32_t v = (beat & TETHER_BEAT_COUNTER_MASK) | (cpu << TETHER_BEAT_CPU_SHIFT);
    if (data_stale) {
        v |= TETHER_BEAT_DATA_STALE;
    }
    if (budget_blown) {
        v |= TETHER_BEAT_BUDGET_BLOWN;
    }
    return v;
}

/* Unpack a beat pulse value; any output pointer may be NULL. */
static inline void tether_beat_unpack(uint32_t v, uint32_t *beat, uint32_t *cpu_permille,
                                      int *data_stale, int *budget_blown)
{
    if (beat) {
        *beat = v & TETHER_BEAT_COUNTER_MASK;
    }
    if (cpu_permille) {
        *cpu_permille = (v >> TETHER_BEAT_CPU_SHIFT) & TETHER_BEAT_CPU_MASK;
    }
    if (data_stale) {
        *data_stale = (v & TETHER_BEAT_DATA_STALE) ? 1 : 0;
    }
    if (budget_blown) {
        *budget_blown = (v & TETHER_BEAT_BUDGET_BLOWN) ? 1 : 0;
    }
}

#endif /* TETHER_HEALTH_H */
