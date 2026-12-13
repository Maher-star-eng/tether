/*
 * The load ramp of `seu-inject creep-stall` (docs/decisions.md SOFIE-04), as pure arithmetic.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 */
#ifndef SEU_RAMP_H
#define SEU_RAMP_H

#include <stdint.h>

/* Busy time of the period that starts t_ns after the ramp began: 0 at the start, the whole period from ramp_ns on. */
static inline uint64_t seu_ramp_busy_ns(uint64_t t_ns, uint64_t ramp_ns, uint64_t period_ns)
{
    if (ramp_ns == 0u || t_ns >= ramp_ns) {
        return period_ns;
    }
    return period_ns * t_ns / ramp_ns; /* at most 1e7 * 1e10, no overflow */
}

/* The load runs below the controller while the duty is under one half, at the maximum priority from then on. */
static inline int seu_ramp_at_max(uint64_t t_ns, uint64_t ramp_ns)
{
    return t_ns >= ramp_ns / 2u;
}

#endif
