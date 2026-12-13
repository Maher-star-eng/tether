/* Host test of seu_ramp.h. Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0 */
#include <inttypes.h>
#include <stdio.h>

#include "seu_ramp.h"

static int checks, failures;
#define CHECK(x) do { checks++; if (!(x)) { failures++; printf("FAIL line %d: %s\n", __LINE__, #x); } } while (0)

int main(void)
{
    const uint64_t ms = 1000000u, period = 10u * ms, ramp = 4000u * ms;
    CHECK(seu_ramp_busy_ns(0u, ramp, period) == 0u);
    CHECK(seu_ramp_busy_ns(1000u * ms, ramp, period) == period / 4u);
    CHECK(seu_ramp_busy_ns(2000u * ms, ramp, period) == period / 2u);
    CHECK(seu_ramp_busy_ns(ramp - 1u, ramp, period) < period);
    CHECK(seu_ramp_busy_ns(ramp, ramp, period) == period);
    CHECK(seu_ramp_busy_ns(ramp + 1u, ramp, period) == period);
    CHECK(seu_ramp_busy_ns(0u, 0u, period) == period);
    CHECK(seu_ramp_busy_ns(10000u * ms - 1u, 10000u * ms, period) < period); /* the longest ramp */
    CHECK(seu_ramp_busy_ns(5000u * ms, 10000u * ms, period) == period / 2u);
    CHECK(!seu_ramp_at_max(0u, ramp));
    CHECK(!seu_ramp_at_max(ramp / 2u - 1u, ramp));
    CHECK(seu_ramp_at_max(ramp / 2u, ramp));
    CHECK(seu_ramp_at_max(ramp, ramp));
    printf("%d checks, %d failures\n", checks, failures);
    return failures ? 1 : 0;
}
