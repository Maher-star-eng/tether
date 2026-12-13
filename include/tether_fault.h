/*
 * TETHER fault-injection message ABI sent to TETHER_FLIGHTCTL_NAME via QNX MsgSend.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Portable fixed-width layout; QNX message-type range check is enabled under __QNXNTO__.
 */
#ifndef TETHER_FAULT_H
#define TETHER_FAULT_H

#include <stddef.h>
#include <stdint.h>

#define TETHER_FAULT_MSG_TYPE    0x0300u
#define TETHER_FAULT_MSG_VERSION 1u

#define TETHER_FAULT_CRASH       1u
#define TETHER_FAULT_HANG        2u
#define TETHER_FAULT_OVERRUN     3u
#define TETHER_FAULT_SEU         4u
#define TETHER_FAULT_CREEP       5u /* an overrun that ramps up (SOFIE-04), then holds for TETHER_CREEP_HOLD_MS */
#define TETHER_CREEP_HOLD_MS     3000u

struct tether_fault_msg {
    uint16_t type;      /* TETHER_FAULT_MSG_TYPE */
    uint16_t version;   /* TETHER_FAULT_MSG_VERSION = 1 */
    uint32_t fault;     /* TETHER_FAULT_CRASH/HANG/OVERRUN/SEU */
    uint32_t arg;       /* OVERRUN: duration ms (1..10000); CREEP: ramp ms (100..10000); SEU: bit index in the SEU block; CRASH/HANG: 0 */
    uint32_t arg2;      /* OVERRUN and CREEP (its peak): extra CPU per pass in us (1..10000); others 0 */
    uint64_t fault_id;  /* carried into every event this fault causes; 0 is not allowed */
};

_Static_assert(sizeof(struct tether_fault_msg) == 24, "tether_fault_msg size");
_Static_assert(offsetof(struct tether_fault_msg, type) == 0, "type offset");
_Static_assert(offsetof(struct tether_fault_msg, version) == 2, "version offset");
_Static_assert(offsetof(struct tether_fault_msg, fault) == 4, "fault offset");
_Static_assert(offsetof(struct tether_fault_msg, arg) == 8, "arg offset");
_Static_assert(offsetof(struct tether_fault_msg, arg2) == 12, "arg2 offset");
_Static_assert(offsetof(struct tether_fault_msg, fault_id) == 16, "fault_id offset");

#if defined(__QNXNTO__)
#include <sys/iomsg.h>
_Static_assert(TETHER_FAULT_MSG_TYPE > _IO_MAX,
               "TETHER_FAULT_MSG_TYPE must exceed _IO_MAX");
#endif

#endif /* TETHER_FAULT_H */
