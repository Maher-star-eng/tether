/*
 * test_seqlock: two-thread stress test of tether_seq_write / tether_seq_read.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * The writer publishes states whose every field equals k. The reader must never accept a
 * snapshot that mixes two values of k (a torn read). Host-only; build with -pthread.
 */
#include <inttypes.h>
#include <pthread.h>
#include <stdio.h>

#include "tether_bridge.h"

#define WRITES 2000000u

static uint64_t shm_words[TETHER_SHM_MIN / sizeof(uint64_t) + 1];
static int done;

static void *writer(void *arg)
{
    (void)arg;
    void *base = shm_words;
    struct tether_hdr *h = tether_hdr_at(base);
    for (uint32_t k = 1; k <= WRITES; k++) {
        float v = (float)k;
        struct tether_state st = { k, { v, v, v }, { v, v, v }, { v, v, v, v }, { v, v, v }, 0u };
        tether_seq_write(&h->host_seq, tether_state_at(base), &st, sizeof st);
    }
    __atomic_store_n(&done, 1, __ATOMIC_RELEASE);
    return NULL;
}

int main(void)
{
    void *base = shm_words;
    struct tether_hdr *h = tether_hdr_at(base);
    pthread_t t;
    if (pthread_create(&t, NULL, writer, NULL) != 0) {
        perror("pthread_create");
        return 1;
    }

    uint64_t ok = 0, busy = 0, torn = 0, last_seq = 0, backwards = 0;
    while (!__atomic_load_n(&done, __ATOMIC_ACQUIRE)) {
        struct tether_state st;
        uint64_t seq = 0;
        if (tether_seq_read(&h->host_seq, &st, tether_state_at(base), sizeof st, &seq) != 0) {
            busy++;
            continue;
        }
        ok++;
        if (seq < last_seq) {
            backwards++;
        }
        last_seq = seq;
        float v = (float)st.sim_time_ns;
        int mixed = 0;
        for (int i = 0; i < 3; i++) {
            mixed |= st.pos[i] != v || st.vel[i] != v || st.omega[i] != v;
        }
        for (int i = 0; i < 4; i++) {
            mixed |= st.quat[i] != v;
        }
        torn += (uint64_t)mixed;
    }
    pthread_join(t, NULL);

    printf("writes %u, reads ok %" PRIu64 ", busy %" PRIu64 ", torn %" PRIu64
           ", seq backwards %" PRIu64 "\n", WRITES, ok, busy, torn, backwards);
    return (torn == 0 && backwards == 0 && ok > 0) ? 0 : 1;
}
