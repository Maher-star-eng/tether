/*
 * clock-tick: prints the QNX system clock period and the resolution POSIX reports for
 * CLOCK_MONOTONIC, as one JSON line. Read-only: it never changes the clock.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Run it before kill test (b) (docs/gates/2026-11-28.md, VERIFY-QNX-07): a 1 kHz loop that sleeps
 * with clock_nanosleep() can wake no more precisely than the tick allows.
 *
 * Usage: clock-tick
 */
#include <errno.h>
#include <stdio.h>
#include <string.h>
#include <time.h>

#include <sys/neutrino.h>

int main(void)
{
    struct _clockperiod cp;
    struct timespec res;
    memset(&cp, 0, sizeof cp);
    memset(&res, 0, sizeof res);

    if (ClockPeriod(CLOCK_REALTIME, NULL, &cp, 0) != 0) {
        fprintf(stderr, "clock-tick: ClockPeriod: %s\n", strerror(errno));
        return 1;
    }
    if (clock_getres(CLOCK_MONOTONIC, &res) != 0) {
        fprintf(stderr, "clock-tick: clock_getres: %s\n", strerror(errno));
        return 1;
    }
    printf("{\"tool\":\"clock-tick\",\"clock_period_ns\":%u,\"clock_period_fract_fs\":%d,"
           "\"monotonic_getres_ns\":%ld}\n",
           (unsigned)cp.nsec, (int)cp.fract, (long)res.tv_nsec + (long)res.tv_sec * 1000000000L);
    return 0;
}
