/*
 * TETHER bridge ABI: shared-memory layout in ivshmem BAR2 (guest) and /dev/shm/tether (host).
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Defined in docs/TETHER_PLAN.md Part B6; described in docs/bridge-abi.md.
 * Python mirror: host/bridge/abi.py (host/bridge/test checks that the two agree).
 * Changing this layout needs Maher's approval (plan Part G rule 12) and a TETHER_ABI_VERSION bump.
 *
 * Little-endian, naturally aligned, all padding explicit (reserved fields are written as 0).
 *
 * Seqlocks: the host writes struct tether_state under hdr.host_seq; the guest writes
 * struct tether_cmd under hdr.guest_seq. Writer: seq+1 (odd), write, seq+1 (even).
 * Reader: retry if seq is odd or changed. Readers retry a bounded number of times, so a
 * real-time loop never spins forever on a stalled writer.
 */
#ifndef TETHER_BRIDGE_H
#define TETHER_BRIDGE_H

#include <stddef.h>
#include <stdint.h>
#include <string.h>

#define TETHER_MAGIC       0x54455448u /* "TETH" */
#define TETHER_ABI_VERSION 1u

/* hdr.flags */
#define TETHER_FLAG_SAFE_STATE_REQ (1u << 0)

struct tether_hdr {
    uint32_t magic;
    uint32_t version;
    uint64_t host_seq;    /* seqlock for struct tether_state (host writes) */
    uint64_t guest_seq;   /* seqlock for struct tether_cmd (guest writes)  */
    uint32_t flags;       /* bit 0: safe_state_req */
    uint32_t reserved0;
};

/* Host -> guest: plant state. */
struct tether_state {
    uint64_t sim_time_ns;
    float    pos[3];
    float    vel[3];
    float    quat[4];
    float    omega[3];
    uint32_t reserved0;
};

/* Guest -> host: actuator command. */
struct tether_cmd {
    uint64_t guest_mono_ns;
    float    motor[4];
    uint32_t heartbeat;
    uint32_t reserved0;
};

/* Time alignment. Each field has one writer and is a single aligned 64-bit store. */
struct tether_sync {
    uint64_t guest_mono_ns;
    uint64_t host_echo_ns;
};

/* Guest -> host event ring (JSON Lines), so guest events survive guest resets. */
#define TETHER_EVRING_SIZE (64u * 1024u)
struct tether_evring {
    uint32_t head;   /* written by the guest */
    uint32_t tail;   /* written by the host  */
    uint8_t  buf[TETHER_EVRING_SIZE];
};

/* Byte offsets from the start of the shared memory. */
#define TETHER_OFF_HDR    0x0000u
#define TETHER_OFF_STATE  0x0040u
#define TETHER_OFF_CMD    0x0080u
#define TETHER_OFF_SYNC   0x00c0u
#define TETHER_OFF_EVRING 0x1000u
#define TETHER_SHM_MIN    (TETHER_OFF_EVRING + sizeof(struct tether_evring))
#define TETHER_SHM_SIZE   (4u * 1024u * 1024u) /* run-qemu.sh default */

_Static_assert(sizeof(struct tether_hdr) == 32, "tether_hdr size");
_Static_assert(offsetof(struct tether_hdr, host_seq) == 8, "host_seq offset");
_Static_assert(offsetof(struct tether_hdr, guest_seq) == 16, "guest_seq offset");
_Static_assert(offsetof(struct tether_hdr, flags) == 24, "flags offset");
_Static_assert(sizeof(struct tether_state) == 64, "tether_state size");
_Static_assert(offsetof(struct tether_state, pos) == 8, "pos offset");
_Static_assert(offsetof(struct tether_state, vel) == 20, "vel offset");
_Static_assert(offsetof(struct tether_state, quat) == 32, "quat offset");
_Static_assert(offsetof(struct tether_state, omega) == 48, "omega offset");
_Static_assert(sizeof(struct tether_cmd) == 32, "tether_cmd size");
_Static_assert(offsetof(struct tether_cmd, motor) == 8, "motor offset");
_Static_assert(offsetof(struct tether_cmd, heartbeat) == 24, "heartbeat offset");
_Static_assert(sizeof(struct tether_sync) == 16, "tether_sync size");
_Static_assert(sizeof(struct tether_evring) == 8 + TETHER_EVRING_SIZE, "tether_evring size");
_Static_assert(TETHER_OFF_STATE >= TETHER_OFF_HDR + sizeof(struct tether_hdr), "state overlaps hdr");
_Static_assert(TETHER_OFF_CMD >= TETHER_OFF_STATE + sizeof(struct tether_state), "cmd overlaps state");
_Static_assert(TETHER_OFF_SYNC >= TETHER_OFF_CMD + sizeof(struct tether_cmd), "sync overlaps cmd");
_Static_assert(TETHER_OFF_EVRING >= TETHER_OFF_SYNC + sizeof(struct tether_sync), "evring overlaps sync");
_Static_assert(TETHER_SHM_MIN <= TETHER_SHM_SIZE, "layout exceeds shared memory");

/* Typed views of a mapped shared-memory base address. */
static inline struct tether_hdr *tether_hdr_at(void *base)
{
    return (struct tether_hdr *)((uint8_t *)base + TETHER_OFF_HDR);
}
static inline struct tether_state *tether_state_at(void *base)
{
    return (struct tether_state *)((uint8_t *)base + TETHER_OFF_STATE);
}
static inline struct tether_cmd *tether_cmd_at(void *base)
{
    return (struct tether_cmd *)((uint8_t *)base + TETHER_OFF_CMD);
}
static inline struct tether_sync *tether_sync_at(void *base)
{
    return (struct tether_sync *)((uint8_t *)base + TETHER_OFF_SYNC);
}
static inline struct tether_evring *tether_evring_at(void *base)
{
    return (struct tether_evring *)((uint8_t *)base + TETHER_OFF_EVRING);
}

/* ---- Seqlock (GCC/qcc __atomic builtins; no locks, no allocation) ---- */

#define TETHER_SEQ_READ_TRIES 8

static inline void tether_seq_write(uint64_t *seq, void *dst, const void *src, size_t n)
{
    uint64_t s = __atomic_load_n(seq, __ATOMIC_RELAXED);
    __atomic_store_n(seq, s + 1u, __ATOMIC_RELAXED);   /* odd: write in progress */
    __atomic_thread_fence(__ATOMIC_RELEASE);
    memcpy(dst, src, n);
    __atomic_thread_fence(__ATOMIC_RELEASE);
    __atomic_store_n(seq, s + 2u, __ATOMIC_RELAXED);   /* even: stable */
}

/*
 * Copies a consistent snapshot into dst. Returns 0 and the snapshot's sequence number in
 * *seq_out, or -1 if the writer was busy for TETHER_SEQ_READ_TRIES attempts (dst then holds
 * an unusable copy and must be ignored).
 */
static inline int tether_seq_read(const uint64_t *seq, void *dst, const void *src, size_t n,
                                  uint64_t *seq_out)
{
    for (int i = 0; i < TETHER_SEQ_READ_TRIES; i++) {
        uint64_t s1 = __atomic_load_n(seq, __ATOMIC_RELAXED);
        __atomic_thread_fence(__ATOMIC_ACQUIRE);
        if (s1 & 1u) {
            continue;
        }
        memcpy(dst, src, n);
        __atomic_thread_fence(__ATOMIC_ACQUIRE);
        uint64_t s2 = __atomic_load_n(seq, __ATOMIC_RELAXED);
        if (s1 == s2) {
            if (seq_out != NULL) {
                *seq_out = s1;
            }
            return 0;
        }
    }
    return -1;
}

#endif /* TETHER_BRIDGE_H */
