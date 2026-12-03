/*
 * Per-cycle frame-delta summary for kill test (b): is a skipped frame next to a repeated read?
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * d[i] = (host frame number read in cycle i) - (last frame number seen before it).
 * Plain C, so the host test (test_dsummary.py) checks the same code the guest runs.
 */
#ifndef TETHER_DSUMMARY_H
#define TETHER_DSUMMARY_H

#include <stdint.h>
#include <string.h>

#define D_BUSY 255u /* the seqlock read gave up this cycle: no d */
#define D_NONE 254u /* no earlier frame to compare with: no d */
#define D_MAX  250u /* larger deltas are stored as D_MAX */

struct d_summary {
    uint64_t hist[5];              /* d = 0, 1, 2, 3, >= 4 */
    uint64_t busy, none;
    uint64_t skips;                /* cycles with d >= 2 */
    uint64_t skips_next_to_repeat; /* ... whose previous or next cycle has d = 0 */
};

static inline void summarise_d(const uint8_t *d, uint64_t n, struct d_summary *s)
{
    memset(s, 0, sizeof *s);
    for (uint64_t i = 0; i < n; i++) {
        if (d[i] == D_BUSY) {
            s->busy++;
        } else if (d[i] == D_NONE) {
            s->none++;
        } else {
            s->hist[d[i] >= 4u ? 4 : d[i]]++;
            if (d[i] >= 2u) {
                s->skips++;
                if ((i > 0 && d[i - 1] == 0u) || (i + 1 < n && d[i + 1] == 0u)) {
                    s->skips_next_to_repeat++;
                }
            }
        }
    }
}

#endif /* TETHER_DSUMMARY_H */
