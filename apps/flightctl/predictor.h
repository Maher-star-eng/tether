/*
 * Deadline-miss warning from a SOFIE model (docs/decisions.md SOFIE-03). Advisory only:
 * the result goes into the FEATURES event and nowhere else.
 *
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 */
#ifndef TETHER_PREDICTOR_H
#define TETHER_PREDICTOR_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define PREDICTOR_BASE 6 /* cpu_permille, passes, passes_at_low_prio, frames, timeouts, max_interarrival_us */

/* Build the Session and time 10,000 inferences on the calling thread's CPU clock; call once, before the RT loop.
 * Returns the mean CPU time of one inference in ns. */
uint64_t predictor_init(void);

/* One 10 ms window in; returns p in 0..1000 and sets *warn to 1 at or above the fixed threshold. No allocation. */
uint32_t predictor_push(const uint64_t base[PREDICTOR_BASE], int *warn);

#ifdef __cplusplus
}
#endif
#endif
