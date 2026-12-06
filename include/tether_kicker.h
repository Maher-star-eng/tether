/*
 * TETHER kicker registration handshake ABI sent to TETHER_KICKER_NAME via QNX MsgSend.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * flightctl sends ONE tether_kicker_hello via MsgSend right after name_open(TETHER_KICKER_NAME)
 * and before its first beat pulse. The kicker replies EOK and learns the controller's pid and
 * effective uid from the connection.
 *
 * Portable fixed-width layout; QNX message-type range check is enabled under __QNXNTO__.
 */
#ifndef TETHER_KICKER_H
#define TETHER_KICKER_H

#include <stddef.h>
#include <stdint.h>

#define TETHER_KICKER_HELLO_TYPE    0x0301u
#define TETHER_KICKER_HELLO_VERSION 1u

struct tether_kicker_hello {
    uint16_t type;      /* TETHER_KICKER_HELLO_TYPE */
    uint16_t version;   /* TETHER_KICKER_HELLO_VERSION = 1 */
    uint32_t reserved;  /* must be 0 */
};

_Static_assert(sizeof(struct tether_kicker_hello) == 8, "tether_kicker_hello size");
_Static_assert(offsetof(struct tether_kicker_hello, type) == 0, "type offset");
_Static_assert(offsetof(struct tether_kicker_hello, version) == 2, "version offset");
_Static_assert(offsetof(struct tether_kicker_hello, reserved) == 4, "reserved offset");

#if defined(__QNXNTO__)
#include <sys/iomsg.h>
_Static_assert(TETHER_KICKER_HELLO_TYPE > _IO_MAX,
               "TETHER_KICKER_HELLO_TYPE must exceed _IO_MAX");
#endif

#endif /* TETHER_KICKER_H */
