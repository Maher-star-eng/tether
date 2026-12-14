/*
 * TETHER BlackBox (devp-ivshmem -T): Ring-0 persistent microkernel flight-recorder ABI in BAR2.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Portable C11 header (fixed-width types, explicit padding, zero QNX headers) shared by:
 *   - QNX guest driver: drivers/devp-ivshmem (opt-in -T mode) and tools/tetherctl
 *   - Portable C11 sealer/classifier: drivers/devp-ivshmem/ktrace_core.{h,c}
 *   - Host Python QMP extractor & test mirror: host/bridge/ktrace.py
 *
 * BAR2 memory map (leaves existing TETHER v1 ABI at 0x000000..0x011008 untouched):
 *   0x000000 .. 0x011008 [ 69.6 KiB] Existing TETHER v1 ABI (include/tether_bridge.h) - UNTOUCHED
 *   0x012000 .. 0x013FFF [  8.0 KiB] struct tether_ktrace_hdr ("TKTR" v1 + 128-entry live PID table)
 *   0x014000 .. 0x017FFF [ 16.0 KiB] struct tether_autopsy_report[2] ([0]=WATCHDOG, [1]=PAUSE)
 *   0x018000 .. 0x027FFF [ 64.0 KiB] struct tether_ktrace_kevmeta[2] (32 KiB x 2: .kev hdr + syspage)
 *   0x028000 .. 0x03FFFF [ 96.0 KiB] struct tether_ktrace_preamble[2] (48 KiB x 2: boot tracebufs + PIDs)
 *   0x040000 .. 0x13FFFF [  1.0 MiB] BANK A Ring-0 Trace Ring (64 x 16 KiB tracebuf_t)
 *   0x140000 .. 0x23FFFF [  1.0 MiB] BANK B Ring-0 Trace Ring (64 x 16 KiB tracebuf_t)
 *   0x240000 .. 0x3FFFFF [ 1.75 MiB] Free BAR2 tail
 */
#ifndef TETHER_KTRACE_H
#define TETHER_KTRACE_H

#include <stddef.h>
#include <stdint.h>

#include "tether_bridge.h"

/* Magic words (little-endian: "TKTR", "KEVM", "PREM", "AUTP"). */
#define TETHER_KTRACE_MAGIC          0x52544b54u /* "TKTR" */
#define TETHER_KTRACE_VERSION        1u
#define TETHER_KTRACE_KEVMETA_MAGIC  0x4d56454bu /* "KEVM" */
#define TETHER_KTRACE_PREAMBLE_MAGIC 0x4d455250u /* "PREM" */
#define TETHER_AUTOPSY_MAGIC         0x50545541u /* "AUTP" */
#define TETHER_AUTOPSY_VERSION       1u

/* Volatile guest-RAM nonce path used to distinguish same-boot driver restart from VM reset. */
#define TETHER_KTRACE_NONCE_SHM_PATH "/dev/shmem/tether_ktrace_nonce"

/* BAR2 byte offsets and region sizes. */
#define TETHER_KTRACE_OFF_HDR            0x012000u
#define TETHER_KTRACE_HDR_REGION_BYTES   0x002000u /*   8 KiB */

#define TETHER_KTRACE_OFF_AUTOPSY        0x014000u
#define TETHER_KTRACE_AUTOPSY_REGION_BYTES 0x004000u /* 16 KiB */

#define TETHER_KTRACE_OFF_KEVMETA        0x018000u
#define TETHER_KTRACE_KEVMETA_STRIDE     0x008000u /*  32 KiB per bank */

#define TETHER_KTRACE_OFF_PREAMBLE       0x028000u
#define TETHER_KTRACE_PREAMBLE_STRIDE    0x00c000u /*  48 KiB per bank */

#define TETHER_KTRACE_OFF_BANK_A         0x040000u
#define TETHER_KTRACE_OFF_BANK_B         0x140000u
#define TETHER_KTRACE_BANK_BYTES         0x100000u /* 1.0 MiB per bank */
#define TETHER_KTRACE_NUM_BANKS          2u

#define TETHER_KTRACE_SHM_MIN            0x240000u /* 2.25 MiB mapped when -T is active */

/* Capacities and limits. */
#define TETHER_KTRACE_MAX_CPUS           8u
#define TETHER_KTRACE_PID_MAX            128u
#define TETHER_KTRACE_NAME_LEN           24u
#define TETHER_KTRACE_PREAMBLE_BUFS      2u
#define TETHER_KTRACE_MAX_SYSPAGE_BYTES  32320u
#define TETHER_AUTOPSY_RESPAWN_PIDS_MAX  8u
#define TETHER_AUTOPSY_SUMMARY_LEN       216u

/* Portable mirror of QNX SDP 8.0.6 x86_64 traceevent_t (16 B) and tracebuf_t (16 KiB). */
#define TETHER_QNX_TRACEBUFSIZE          16384u
#define TETHER_QNX_TRACEHEADER_BYTES     208u
#define TETHER_QNX_TRACELEMENTS          1011u
#define TETHER_QNX_BUFS_PER_BANK         (TETHER_KTRACE_BANK_BYTES / TETHER_QNX_TRACEBUFSIZE) /* 64 */
#define TETHER_QNX_TRACECOOKIE           0xe6e6e6e6u

/* QNX 8.0 trace event header bitfields (<sys/trace.h>). */
#define TETHER_QNX_STRUCT_MASK           (0x3u << 30)
#define TETHER_QNX_STRUCT_S              (0x0u << 30)
#define TETHER_QNX_STRUCT_CB             (0x1u << 30)
#define TETHER_QNX_STRUCT_CC             (0x2u << 30)
#define TETHER_QNX_STRUCT_CE             (0x3u << 30)

#define TETHER_QNX_TRACE_FLAG_RING       0x00010000u
#define TETHER_QNX_TRACE_FLAG_WRITING    0x00020000u

/* Internal trace classes ((header >> 10) & 0x1f). */
#define TETHER_QNX_CLASS_EMPTY           0u
#define TETHER_QNX_CLASS_CONTROL         1u
#define TETHER_QNX_CLASS_KERCALL         2u
#define TETHER_QNX_CLASS_INT             3u
#define TETHER_QNX_CLASS_PR_TH           4u
#define TETHER_QNX_CLASS_SYSTEM          5u
#define TETHER_QNX_CLASS_USER            6u
#define TETHER_QNX_CLASS_COMM            7u
#define TETHER_QNX_CLASS_MAX             11u

/* _TRACE_CONTROL_C event codes. */
#define TETHER_QNX_CONTROL_TIME          1u
#define TETHER_QNX_CONTROL_BUFFER        2u
#define TETHER_QNX_CONTROL_BUFFER_END    4u
#define TETHER_QNX_CONTROL_DROPPED       8u

/* _TRACE_PR_TH_C thread states & process event codes (<sys/states.h>, <sys/trace.h>). */
#define TETHER_QNX_TH_DEAD               0u
#define TETHER_QNX_TH_RUNNING            1u
#define TETHER_QNX_TH_READY              2u
#define TETHER_QNX_TH_CREATE             24u
#define TETHER_QNX_TH_DESTROY            25u
#define TETHER_QNX_TH_MAX_STATE          30u

#define TETHER_QNX_PR_CREATE             64u   /* 1u << 6 */
#define TETHER_QNX_PR_DESTROY            128u  /* 2u << 6 */
#define TETHER_QNX_PR_CREATE_NAME        192u  /* 3u << 6 */
#define TETHER_QNX_PR_DESTROY_NAME       256u  /* 4u << 6 */
#define TETHER_QNX_PR_THREAD_NAME        320u  /* 5u << 6 */

/* _TRACE_KER_CALL_C & _TRACE_COMM_C & _TRACE_USER_C event codes. */
#define TETHER_QNX_KER_SIGNAL_KILL       26u   /* 0x1a */
#define TETHER_QNX_KER_SIGNAL_KILL_SIGVAL 33u  /* 0x21 */
#define TETHER_QNX_KER_THREAD_CTL        52u   /* 0x34 */
#define TETHER_QNX_KER_SCHED_SET         89u   /* 0x59 */
#define TETHER_QNX_KERCALL64_BIT         0x200u
#define TETHER_QNX_COMM_SIGNAL           9u
#define TETHER_QNX_USER_PUT_CMD          21u   /* _NTO_TRACE_USERFIRST + 21 */

struct tether_qnx_traceevent {
    uint32_t header;
    uint32_t data[3];
};

struct tether_qnx_traceheader {
    uint64_t reserved1;
    uint64_t reserved2;
    uint32_t flags;
    uint32_t num_events;
    uint32_t seq_buff_num;
    uint32_t reserved3[45];
};

struct tether_qnx_tracebuf {
    struct tether_qnx_traceheader h;
    struct tether_qnx_traceevent  data[TETHER_QNX_TRACELEMENTS];
};

/* Autopsy slot indices and kinds. */
#define TETHER_AUTOPSY_SLOT_WATCHDOG     0u
#define TETHER_AUTOPSY_SLOT_PAUSE        1u

#define TETHER_AUTOPSY_KIND_NONE         0u
#define TETHER_AUTOPSY_KIND_WATCHDOG     1u
#define TETHER_AUTOPSY_KIND_PAUSE        2u

/* Forensic root-cause verdicts. */
enum tether_autopsy_verdict {
    TETHER_VERDICT_NONE                  = 0,
    TETHER_VERDICT_VCPU_STARVATION       = 1, /* STALL-01: prio-255 vCPU hog starved kicker/flightctl */
    TETHER_VERDICT_SUPERVISOR_KILLED     = 2, /* KD-01: fatal signal killed kicker before watchdog bite */
    TETHER_VERDICT_RESTART_STORM         = 3, /* too_many_recoveries: repeated flightctl respawns */
    TETHER_VERDICT_HYPERVISOR_VCPU_STEAL = 4, /* PAUSE-01: multi-ms RDTSC jump with 0 guest Ring-0 events */
    TETHER_VERDICT_GUEST_PREEMPTION      = 5, /* PAUSE-01: guest IRQ / thread activity occupied the gap */
    TETHER_VERDICT_UNKNOWN_RESET         = 6, /* Ring-0 trace present, no specific fault rule matched */
};

struct tether_ktrace_pid_entry {
    int32_t pid;                              /* <= 0 means unused slot */
    int32_t ppid;
    char    name[TETHER_KTRACE_NAME_LEN];     /* NUL-terminated executable basename */
};

/* Control header at BAR2 + 0x012000 (4,184 bytes inside 8 KiB slot). */
struct tether_ktrace_hdr {
    uint32_t magic;                           /* TETHER_KTRACE_MAGIC ("TKTR") */
    uint32_t version;                         /* TETHER_KTRACE_VERSION (1) */
    uint64_t hdr_seq;                         /* seqlock: odd during update, even when stable */
    uint8_t  active_bank;                     /* 0 = Bank A, 1 = Bank B */
    uint8_t  frozen_bank;                     /* 0 = Bank A, 1 = Bank B (valid if has_frozen_autopsy) */
    uint8_t  has_frozen_autopsy;              /* 1 after cross-reset flip froze prior bank */
    uint8_t  armed;                           /* 1 while Ring-0 trace is active on active_bank */
    uint8_t  clean_shutdown;                  /* 1 on orderly SIGTERM/SIGINT detach, 0 while live */
    uint8_t  num_cpus;                        /* guest vCPU count (e.g. 2) */
    uint16_t reserved0;
    uint64_t boot_nonce;                      /* paired with /dev/shmem/tether_ktrace_nonce */
    uint64_t boot_time_sec;                   /* qtime->boot_time (epoch seconds) */
    uint64_t cycles_per_sec;                  /* qtime->cycles_per_sec (guest RDTSC Hz) */
    uint64_t anchor_cycles;                   /* ClockCycles() sampled with anchor_guest_mono_ns */
    uint64_t anchor_guest_mono_ns;            /* guest CLOCK_MONOTONIC ns sampled at anchor */
    uint32_t reset_count;                     /* count of cross-reset bank flips */
    uint32_t same_boot_restarts;              /* count of mid-boot restarts discriminated via shmem */
    uint32_t pause_snap_count;                /* count of PAUSE-01 in-place scans recorded */
    uint32_t hdr_crc32;                       /* IEEE CRC32 of header (with hdr_crc32 treated as 0) */
    uint32_t pid_count;                       /* active entries in pids[] */
    uint32_t reserved1;
    struct tether_ktrace_pid_entry pids[TETHER_KTRACE_PID_MAX];
};

/* Per-bank .kev header metadata + raw _syspage_ptr image (32 KiB exact per bank at 0x018000). */
struct tether_ktrace_kevmeta {
    uint32_t magic;                           /* TETHER_KTRACE_KEVMETA_MAGIC ("KEVM") */
    uint32_t valid;                           /* 1 when populated */
    uint64_t capture_epoch_sec;
    uint64_t boot_time_sec;
    uint64_t cycles_per_sec;
    uint32_t num_cpus;
    uint32_t syspage_len;                     /* <= TETHER_KTRACE_MAX_SYSPAGE_BYTES */
    char     date_str[32];                    /* 24-char ctime() without newline */
    char     boot_date_str[32];               /* 24-char ctime() without newline */
    char     sysname[32];                     /* "QNX" */
    char     nodename[64];
    char     sys_release[32];                 /* "8.0.0" */
    char     sys_version[64];
    char     machine[32];                     /* "x86_64" */
    uint8_t  reserved[120];
    uint8_t  syspage_raw[TETHER_KTRACE_MAX_SYSPAGE_BYTES];
};

/* Per-bank boot tracebuf snapshot + frozen-boot PID roster (48 KiB exact per bank at 0x028000). */
struct tether_ktrace_preamble {
    uint32_t magic;                           /* TETHER_KTRACE_PREAMBLE_MAGIC ("PREM") */
    uint32_t valid;                           /* 1 when populated */
    uint64_t boot_nonce;
    uint32_t num_boot_bufs;                   /* 0..TETHER_KTRACE_PREAMBLE_BUFS */
    uint32_t pid_count;
    uint8_t  reserved_hdr[40];
    struct tether_ktrace_pid_entry pids[TETHER_KTRACE_PID_MAX];
    struct tether_qnx_tracebuf     boot_bufs[TETHER_KTRACE_PREAMBLE_BUFS];
    uint8_t                        reserved_tail[12224];
};

/*
 * Structured forensic autopsy report (512 bytes exact).
 * Two reports sit at BAR2 + 0x014000:
 *   reports[0] = WATCHDOG_AUTOPSY (cross-reset frozen bank)
 *   reports[1] = PAUSE_AUTOPSY    (live PAUSE-01 trailing-30 ms scan)
 * All cycle/duration timings inside an autopsy report are on the guest RDTSC clock (CLOCK-01).
 */
struct tether_autopsy_report {
    uint32_t magic;                           /* TETHER_AUTOPSY_MAGIC ("AUTP") */
    uint32_t version;                         /* TETHER_AUTOPSY_VERSION (1) */
    uint64_t report_seq;                      /* seqlock: odd during write, even when stable */
    uint32_t valid;                           /* 1 when populated */
    uint32_t kind;                            /* TETHER_AUTOPSY_KIND_WATCHDOG or _PAUSE */
    uint32_t verdict;                         /* enum tether_autopsy_verdict */
    uint32_t bank;                            /* 0 (Bank A) or 1 (Bank B) */
    uint32_t num_cpus;
    uint32_t buffers_sealed;
    uint64_t total_events;
    uint64_t span_cycles;
    uint64_t span_ns;                         /* guest TSC clock */
    uint64_t cycles_per_sec;
    uint64_t boot_nonce;
    uint64_t captured_guest_mono_ns;          /* guest CLOCK_MONOTONIC ns (0 if host-decoded) */

    /* Primary culprit evidence (VCPU_STARVATION / SUPERVISOR_KILLED sender / GUEST_PREEMPTION). */
    int32_t  culprit_pid;
    int32_t  culprit_tid;
    uint32_t culprit_prio;
    uint32_t culprit_policy;
    char     culprit_name[TETHER_KTRACE_NAME_LEN];
    uint32_t cpu_hog_permille[TETHER_KTRACE_MAX_CPUS];

    /* Victim / signal / storm evidence. */
    int32_t  victim_pid;
    int32_t  victim_tid;
    uint32_t victim_prio;
    uint32_t signal_num;
    char     victim_name[TETHER_KTRACE_NAME_LEN];
    uint64_t victim_ready_starved_ns;         /* guest TSC clock */
    uint64_t kill_to_bite_ns;                 /* guest TSC clock */
    uint32_t flightctl_frames_after_kill;
    uint32_t respawn_count;
    int32_t  respawn_pids[TETHER_AUTOPSY_RESPAWN_PIDS_MAX];

    /* PAUSE-01 gap analysis fields. */
    uint64_t trigger_tick_late_ns;            /* guest CLOCK_MONOTONIC ns from tick_handler */
    uint64_t max_gap_cycles;                  /* largest single-step RDTSC jump in window */
    uint64_t max_gap_ns;                      /* guest TSC clock */
    uint32_t max_gap_cpu;
    uint32_t events_in_gap;                   /* 0 => HYPERVISOR_VCPU_STEAL */
    uint32_t irqs_in_window;
    uint32_t scan_duration_ns;                /* guest CLOCK_MONOTONIC ns spent scanning */

    char     summary[TETHER_AUTOPSY_SUMMARY_LEN];
};

struct tether_autopsy_pair {
    struct tether_autopsy_report reports[2];
};

/* Bounded chunk read payload for TETHER_READ_KTRACE_CHUNK (1,040 B <= 2,048 msg_max_size). */
#define TETHER_KTRACE_CHUNK_MAX          1024u
#define TETHER_KTRACE_REGION_TOTAL_BYTES (TETHER_KTRACE_SHM_MIN - TETHER_KTRACE_OFF_HDR) /* 0x22E000 */

struct tether_ktrace_chunk {
    uint32_t rel_offset; /* byte offset relative to TETHER_KTRACE_OFF_HDR */
    uint32_t req_bytes;  /* 1 .. TETHER_KTRACE_CHUNK_MAX */
    uint32_t got_bytes;  /* out: bytes copied into data[] */
    uint32_t reserved;
    uint8_t  data[TETHER_KTRACE_CHUNK_MAX];
};

/* Compile-time ABI layout proofs. */
_Static_assert(sizeof(struct tether_ktrace_chunk) == 1040, "ktrace_chunk 1040 B");
_Static_assert(TETHER_SHM_MIN <= TETHER_KTRACE_OFF_HDR, "v1 ABI overlaps ktrace header");
_Static_assert(sizeof(struct tether_qnx_traceevent) == 16, "traceevent size");
_Static_assert(sizeof(struct tether_qnx_traceheader) == TETHER_QNX_TRACEHEADER_BYTES, "traceheader size");
_Static_assert(sizeof(struct tether_qnx_tracebuf) == TETHER_QNX_TRACEBUFSIZE, "tracebuf size");
_Static_assert(sizeof(struct tether_ktrace_pid_entry) == 32, "pid_entry size");
_Static_assert(sizeof(struct tether_ktrace_hdr) == 4184, "ktrace_hdr size");
_Static_assert(sizeof(struct tether_ktrace_hdr) <= TETHER_KTRACE_HDR_REGION_BYTES, "ktrace_hdr region");
_Static_assert(sizeof(struct tether_ktrace_kevmeta) == TETHER_KTRACE_KEVMETA_STRIDE, "kevmeta 32 KiB");
_Static_assert(sizeof(struct tether_ktrace_preamble) == TETHER_KTRACE_PREAMBLE_STRIDE, "preamble 48 KiB");
_Static_assert(sizeof(struct tether_autopsy_report) == 512, "autopsy_report 512 B");
_Static_assert(sizeof(struct tether_autopsy_pair) == 1024, "autopsy_pair 1024 B");
_Static_assert(sizeof(struct tether_autopsy_pair) <= TETHER_KTRACE_AUTOPSY_REGION_BYTES, "autopsy region");
_Static_assert(TETHER_KTRACE_OFF_HDR + TETHER_KTRACE_HDR_REGION_BYTES == TETHER_KTRACE_OFF_AUTOPSY, "hdr->autopsy");
_Static_assert(TETHER_KTRACE_OFF_AUTOPSY + TETHER_KTRACE_AUTOPSY_REGION_BYTES == TETHER_KTRACE_OFF_KEVMETA, "autopsy->kevmeta");
_Static_assert(TETHER_KTRACE_OFF_KEVMETA + 2u * TETHER_KTRACE_KEVMETA_STRIDE == TETHER_KTRACE_OFF_PREAMBLE, "kevmeta->preamble");
_Static_assert(TETHER_KTRACE_OFF_PREAMBLE + 2u * TETHER_KTRACE_PREAMBLE_STRIDE == TETHER_KTRACE_OFF_BANK_A, "preamble->bankA");
_Static_assert(TETHER_KTRACE_OFF_BANK_A + TETHER_KTRACE_BANK_BYTES == TETHER_KTRACE_OFF_BANK_B, "bankA->bankB");
_Static_assert(TETHER_KTRACE_OFF_BANK_B + TETHER_KTRACE_BANK_BYTES == TETHER_KTRACE_SHM_MIN, "bankB->end");
_Static_assert(TETHER_KTRACE_SHM_MIN <= TETHER_SHM_SIZE, "ktrace exceeds 4 MiB BAR2");

/* Typed BAR2 views. */
static inline struct tether_ktrace_hdr *tether_ktrace_hdr_at(void *base)
{
    return (struct tether_ktrace_hdr *)((uint8_t *)base + TETHER_KTRACE_OFF_HDR);
}

static inline const struct tether_ktrace_hdr *tether_ktrace_hdr_const_at(const void *base)
{
    return (const struct tether_ktrace_hdr *)((const uint8_t *)base + TETHER_KTRACE_OFF_HDR);
}

static inline struct tether_autopsy_report *tether_autopsy_at(void *base, uint32_t slot)
{
    return (struct tether_autopsy_report *)((uint8_t *)base + TETHER_KTRACE_OFF_AUTOPSY) + slot;
}

static inline const struct tether_autopsy_report *tether_autopsy_const_at(const void *base, uint32_t slot)
{
    return (const struct tether_autopsy_report *)((const uint8_t *)base + TETHER_KTRACE_OFF_AUTOPSY) + slot;
}

static inline struct tether_ktrace_kevmeta *tether_ktrace_kevmeta_at(void *base, uint32_t bank)
{
    return (struct tether_ktrace_kevmeta *)((uint8_t *)base + TETHER_KTRACE_OFF_KEVMETA
                                            + bank * TETHER_KTRACE_KEVMETA_STRIDE);
}

static inline const struct tether_ktrace_kevmeta *tether_ktrace_kevmeta_const_at(const void *base, uint32_t bank)
{
    return (const struct tether_ktrace_kevmeta *)((const uint8_t *)base + TETHER_KTRACE_OFF_KEVMETA
                                                  + bank * TETHER_KTRACE_KEVMETA_STRIDE);
}

static inline struct tether_ktrace_preamble *tether_ktrace_preamble_at(void *base, uint32_t bank)
{
    return (struct tether_ktrace_preamble *)((uint8_t *)base + TETHER_KTRACE_OFF_PREAMBLE
                                             + bank * TETHER_KTRACE_PREAMBLE_STRIDE);
}

static inline const struct tether_ktrace_preamble *tether_ktrace_preamble_const_at(const void *base, uint32_t bank)
{
    return (const struct tether_ktrace_preamble *)((const uint8_t *)base + TETHER_KTRACE_OFF_PREAMBLE
                                                   + bank * TETHER_KTRACE_PREAMBLE_STRIDE);
}

static inline uint32_t tether_ktrace_bank_offset(uint32_t bank)
{
    return (bank == 0u) ? TETHER_KTRACE_OFF_BANK_A : TETHER_KTRACE_OFF_BANK_B;
}

static inline const struct tether_qnx_tracebuf *tether_ktrace_bank_const_at(const void *base, uint32_t bank)
{
    return (const struct tether_qnx_tracebuf *)((const uint8_t *)base + tether_ktrace_bank_offset(bank));
}

static inline const char *tether_autopsy_verdict_name(uint32_t verdict)
{
    switch (verdict) {
    case TETHER_VERDICT_NONE:                  return "NONE";
    case TETHER_VERDICT_VCPU_STARVATION:       return "VCPU_STARVATION";
    case TETHER_VERDICT_SUPERVISOR_KILLED:     return "SUPERVISOR_KILLED";
    case TETHER_VERDICT_RESTART_STORM:         return "RESTART_STORM";
    case TETHER_VERDICT_HYPERVISOR_VCPU_STEAL: return "HYPERVISOR_VCPU_STEAL";
    case TETHER_VERDICT_GUEST_PREEMPTION:      return "GUEST_PREEMPTION";
    case TETHER_VERDICT_UNKNOWN_RESET:         return "UNKNOWN_RESET";
    default:                                   return "UNKNOWN";
    }
}

#endif /* TETHER_KTRACE_H */
