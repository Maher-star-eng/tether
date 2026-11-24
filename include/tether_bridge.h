/*
 * TETHER bridge ABI: shared-memory layout in ivshmem BAR2, shared by the QNX guest and the Linux host.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * STUB. The layout is defined in docs/TETHER_PLAN.md Part B6 and is implemented in the
 * Nov 28-30 milestone, together with its Python mirror in host/bridge/abi.py.
 * Changing the ABI needs Maher's approval (plan Part G rule 12).
 */
#ifndef TETHER_BRIDGE_H
#define TETHER_BRIDGE_H

#define TETHER_MAGIC       0x54455448u /* "TETH" */
#define TETHER_ABI_VERSION 1

#endif /* TETHER_BRIDGE_H */
