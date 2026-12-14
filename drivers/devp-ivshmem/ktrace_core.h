/*
 * ktrace_core: portable C11 Ring-0 tracebuf sealer, .kev synthesizer, and 4-mode forensic
 * root-cause / PAUSE-01 classifier (zero QNX headers; host- and guest-compiled).
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 */
#ifndef KTRACE_CORE_H
#define KTRACE_CORE_H

#include <stddef.h>
#include <stdint.h>

#include "tether_ktrace.h"

/* Outcome of boot-nonce discrimination at devp-ivshmem -T start-up. */
enum ktrace_boot_action {
    KTRACE_BOOT_FRESH_INIT   = 0, /* uninitialised/invalid BAR2 -> arm Bank A (0) */
    KTRACE_BOOT_CLEAN_REINIT = 1, /* previous driver shut down cleanly -> arm active_bank */
    KTRACE_BOOT_SAME_BOOT    = 2, /* /dev/shmem nonce matches BAR2 -> same boot, 0 false autopsies */
    KTRACE_BOOT_TRUE_RESET   = 3, /* armed==1 && clean_shutdown==0 && nonce gone -> flip bank & autopsy */
};

struct ktrace_boot_decision {
    enum ktrace_boot_action action;
    uint8_t                 new_active_bank;
    uint8_t                 frozen_bank;
    uint8_t                 run_watchdog_autopsy;
};

struct ktrace_buf_info {
    uint32_t cpu;
    uint32_t seq_buff_num;
    uint32_t num_events;
    uint32_t was_partial;
    uint64_t first_tsc;
    uint64_t last_tsc;
};

typedef int (*ktrace_write_fn)(void *ctx, const void *data, size_t len);

/* IEEE 802.3 CRC32 over the 88-byte header prefix (with hdr_crc32 treated as 0). */
uint32_t ktrace_hdr_compute_crc32(const struct tether_ktrace_hdr *hdr);
int      ktrace_hdr_validate(const struct tether_ktrace_hdr *hdr);
void     ktrace_hdr_commit(struct tether_ktrace_hdr *hdr);

/* Upsert/lookup process names in a 128-entry PID table (stores executable basename). */
void        ktrace_pid_upsert(struct tether_ktrace_pid_entry *table, uint32_t *count_io,
                              int32_t pid, int32_t ppid, const char *path_or_name);
const char *ktrace_pid_lookup(const struct tether_ktrace_pid_entry *table, int32_t pid);

/*
 * Decide boot transition and mutate *hdr in place (caller commits or initializes new boot_nonce).
 * Preserves any existing frozen autopsy across KTRACE_BOOT_SAME_BOOT and KTRACE_BOOT_CLEAN_REINIT.
 */
enum ktrace_boot_action ktrace_boot_decide(struct tether_ktrace_hdr *hdr,
                                           int have_shmem_nonce, uint64_t shmem_nonce,
                                           uint64_t new_boot_nonce,
                                           uint64_t boot_time_sec,
                                           uint64_t cycles_per_sec,
                                           uint8_t num_cpus,
                                           struct ktrace_boot_decision *out);

/*
 * Non-destructively seal one 16 KiB tracebuf_t into out_events[0..TETHER_QNX_TRACELEMENTS-1].
 * Never modifies *raw_tb. Stops at zeroed slots or RDTSC lap regression, trims any trailing
 * incomplete _TRACE_STRUCT_CB/_CC sequence lacking _TRACE_STRUCT_CE, appends _TRACECOOKIE
 * _TRACE_CONTROL_BUFFER_END if missing, and patches _TRACE_CONTROL_BUFFER.data[2] = num_events.
 * Returns sealed event count (0 if buffer is empty or corrupt).
 */
uint32_t ktrace_seal_tracebuf(const struct tether_qnx_tracebuf *raw_tb,
                              struct tether_qnx_traceevent *out_events,
                              struct ktrace_buf_info *info_out);

/*
 * Format the zero-newline QNX .kev ASCII header ("TRACE_HEADER_BEGIN::...TRACE_HEADER_END::")
 * into out_buf (returns byte length written, or -EINVAL / -ENOSPC on invalid metadata).
 */
int ktrace_format_kev_header(const struct tether_ktrace_kevmeta *km,
                             char *out_buf, size_t out_cap);

/*
 * Synthesize a complete QNX traceprinter-compatible .kev stream (zero-newline ASCII header +
 * raw _syspage_ptr image + deduplicated boot preamble buffers + chronologically ordered sealed
 * bank buffers) via write_fn. Purely non-destructive on BAR2. Returns 0 on success or -errno.
 */
int ktrace_export_kev(const struct tether_ktrace_kevmeta *km,
                      const struct tether_ktrace_preamble *preamble,
                      const struct tether_qnx_tracebuf *bank_bufs,
                      uint32_t num_bank_bufs,
                      ktrace_write_fn write_fn,
                      void *write_ctx,
                      uint32_t *buffers_out,
                      uint64_t *events_out);

/*
 * Decode a frozen 1.0 MiB bank into a cross-reset WATCHDOG_AUTOPSY report.
 * Classifies VCPU_STARVATION (STALL-01), SUPERVISOR_KILLED (KD-01), RESTART_STORM, or UNKNOWN_RESET.
 * Non-destructive on BAR2. Returns 0 on success or -errno.
 */
int ktrace_analyze_watchdog(const struct tether_ktrace_hdr *hdr,
                            const struct tether_ktrace_preamble *preamble,
                            const struct tether_qnx_tracebuf *bank_bufs,
                            uint32_t num_bank_bufs,
                            uint32_t bank_idx,
                            uint64_t captured_guest_mono_ns,
                            struct tether_autopsy_report *report_out);

/*
 * Fast (< 60 us) in-place trailing-window scan of the newest max_bufs_per_cpu buffers per vCPU
 * on the active bank for PAUSE-01 classification (HYPERVISOR_VCPU_STEAL vs GUEST_PREEMPTION).
 * Non-destructive on BAR2. Returns 0 on success or -errno.
 */
int ktrace_analyze_pause(const struct tether_ktrace_hdr *hdr,
                         const struct tether_ktrace_preamble *preamble,
                         const struct tether_qnx_tracebuf *bank_bufs,
                         uint32_t num_bank_bufs,
                         uint32_t bank_idx,
                         uint64_t trigger_tick_late_ns,
                         uint64_t window_ns,
                         uint32_t max_bufs_per_cpu,
                         uint64_t captured_guest_mono_ns,
                         struct tether_autopsy_report *report_out);

/* Seqlocked publish / read of an autopsy report in BAR2. */
void ktrace_publish_autopsy(struct tether_autopsy_report *dst_slot,
                            const struct tether_autopsy_report *src);
int  ktrace_read_autopsy(const struct tether_autopsy_report *src_slot,
                         struct tether_autopsy_report *dst_out);

#endif /* KTRACE_CORE_H */
