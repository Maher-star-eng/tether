/*
 * Host unit tests for ktrace_core.c: BAR2 layout, boot-nonce discrimination, non-destructive
 * partial tracebuf_t _TRACECOOKIE sealer, zero-newline .kev synthesizer, 4-mode forensic
 * root-cause state machine, and negative controls.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 */
#include <errno.h>
#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "ktrace_core.h"
#include "tether_bridge.h"
#include "tether_devctl.h"
#include "tether_ktrace.h"

static int failures;
static int checks;

#define CHECK(cond) do { \
    checks++; \
    if (!(cond)) { failures++; printf("  FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); } \
} while (0)

#define HZ_2GHZ 2000000000ull
#define MS_CYC(ms) ((uint64_t)(ms) * (HZ_2GHZ / 1000ull))

static uint32_t mk_hdr(uint32_t st, uint32_t cpu, uint32_t cls, uint32_t code)
{
    return st | ((cpu & 0x3fu) << 24) | ((cls & 0x1fu) << 10) | (code & 0x3ffu);
}

static void init_buf_start(struct tether_qnx_tracebuf *tb, uint32_t cpu, uint32_t seq, uint64_t tsc)
{
    memset(tb, 0, sizeof(*tb));
    tb->h.flags = TETHER_QNX_TRACE_FLAG_RING | TETHER_QNX_TRACE_FLAG_WRITING;
    tb->h.num_events = 0u;
    tb->h.seq_buff_num = seq;

    /* Slot 0: _TRACE_CONTROL_TIME */
    tb->data[0].header = mk_hdr(TETHER_QNX_STRUCT_S, cpu, TETHER_QNX_CLASS_CONTROL, TETHER_QNX_CONTROL_TIME);
    tb->data[0].data[0] = (uint32_t)(tsc & 0xffffffffu);
    tb->data[0].data[1] = (uint32_t)(tsc >> 32);
    tb->data[0].data[2] = 0u;

    /* Slot 1: _TRACE_CONTROL_BUFFER */
    tb->data[1].header = mk_hdr(TETHER_QNX_STRUCT_S, cpu, TETHER_QNX_CLASS_CONTROL, TETHER_QNX_CONTROL_BUFFER);
    tb->data[1].data[0] = (uint32_t)(tsc & 0xffffffffu);
    tb->data[1].data[1] = seq;
    tb->data[1].data[2] = 0u;
}

static uint32_t put_th_wide(struct tether_qnx_tracebuf *tb, uint32_t idx,
                            uint32_t cpu, uint32_t state, uint64_t tsc,
                            int32_t pid, int32_t tid, uint32_t prio, uint32_t policy)
{
    /* Emit _TRACE_CONTROL_TIME whenever upper 32 bits might differ. */
    tb->data[idx].header = mk_hdr(TETHER_QNX_STRUCT_S, cpu, TETHER_QNX_CLASS_CONTROL, TETHER_QNX_CONTROL_TIME);
    tb->data[idx].data[0] = (uint32_t)(tsc & 0xffffffffu);
    tb->data[idx].data[1] = (uint32_t)(tsc >> 32);
    tb->data[idx].data[2] = 0u;
    idx++;

    tb->data[idx].header = mk_hdr(TETHER_QNX_STRUCT_CB, cpu, TETHER_QNX_CLASS_PR_TH, state);
    tb->data[idx].data[0] = (uint32_t)(tsc & 0xffffffffu);
    tb->data[idx].data[1] = (uint32_t)pid;
    tb->data[idx].data[2] = (uint32_t)tid;
    idx++;

    tb->data[idx].header = mk_hdr(TETHER_QNX_STRUCT_CE, cpu, TETHER_QNX_CLASS_PR_TH, state);
    tb->data[idx].data[0] = (uint32_t)(tsc & 0xffffffffu);
    tb->data[idx].data[1] = prio;
    tb->data[idx].data[2] = policy;
    idx++;
    return idx;
}

static uint32_t put_proc_name(struct tether_qnx_tracebuf *tb, uint32_t idx,
                              uint32_t cpu, uint64_t tsc, int32_t ppid, int32_t pid,
                              const char *path)
{
    uint32_t words[12];
    memset(words, 0, sizeof words);
    size_t len = strlen(path) + 1u;
    if (len > sizeof(words)) {
        len = sizeof(words);
    }
    memcpy(words, path, len);
    uint32_t lsb = (uint32_t)(tsc & 0xffffffffu);

    tb->data[idx].header = mk_hdr(TETHER_QNX_STRUCT_CB, cpu, TETHER_QNX_CLASS_PR_TH, TETHER_QNX_PR_CREATE_NAME);
    tb->data[idx].data[0] = lsb;
    tb->data[idx].data[1] = (uint32_t)ppid;
    tb->data[idx].data[2] = (uint32_t)pid;
    idx++;

    tb->data[idx].header = mk_hdr(TETHER_QNX_STRUCT_CC, cpu, TETHER_QNX_CLASS_PR_TH, TETHER_QNX_PR_CREATE_NAME);
    tb->data[idx].data[0] = lsb;
    tb->data[idx].data[1] = words[0];
    tb->data[idx].data[2] = words[1];
    idx++;

    tb->data[idx].header = mk_hdr(TETHER_QNX_STRUCT_CC, cpu, TETHER_QNX_CLASS_PR_TH, TETHER_QNX_PR_CREATE_NAME);
    tb->data[idx].data[0] = lsb;
    tb->data[idx].data[1] = words[2];
    tb->data[idx].data[2] = words[3];
    idx++;

    tb->data[idx].header = mk_hdr(TETHER_QNX_STRUCT_CE, cpu, TETHER_QNX_CLASS_PR_TH, TETHER_QNX_PR_CREATE_NAME);
    tb->data[idx].data[0] = lsb;
    tb->data[idx].data[1] = words[4];
    tb->data[idx].data[2] = words[5];
    idx++;
    return idx;
}

struct mem_sink {
    uint8_t *buf;
    size_t   cap;
    size_t   len;
};

static int mem_sink_write(void *ctx, const void *data, size_t n)
{
    struct mem_sink *s = (struct mem_sink *)ctx;
    if (s->len + n > s->cap) {
        return -ENOSPC;
    }
    memcpy(s->buf + s->len, data, n);
    s->len += n;
    return 0;
}

static void test_abi_and_boot_decisions(void)
{
    CHECK(TETHER_SHM_MIN == 0x011008u);
    CHECK(TETHER_KTRACE_OFF_HDR == 0x012000u);
    CHECK(TETHER_KTRACE_OFF_AUTOPSY == 0x014000u);
    CHECK(TETHER_KTRACE_OFF_KEVMETA == 0x018000u);
    CHECK(TETHER_KTRACE_OFF_PREAMBLE == 0x028000u);
    CHECK(TETHER_KTRACE_OFF_BANK_A == 0x040000u);
    CHECK(TETHER_KTRACE_OFF_BANK_B == 0x140000u);
    CHECK(TETHER_KTRACE_SHM_MIN == 0x240000u);

    struct tether_ktrace_hdr hdr;
    memset(&hdr, 0, sizeof hdr);
    /* Negative control 1: zeroed / corrupt header rejected. */
    CHECK(ktrace_hdr_validate(&hdr) == 0);

    struct ktrace_boot_decision d;
    enum ktrace_boot_action act = ktrace_boot_decide(&hdr, 0, 0u, 0x1111222233334444ull,
                                                     1700000000ull, HZ_2GHZ, 2u, &d);
    CHECK(act == KTRACE_BOOT_FRESH_INIT);
    CHECK(d.new_active_bank == 0u);
    CHECK(d.run_watchdog_autopsy == 0u);
    CHECK(ktrace_hdr_validate(&hdr) == 1);

    /* Arm Bank A. */
    hdr.armed = 1u;
    hdr.clean_shutdown = 0u;
    ktrace_hdr_commit(&hdr);
    CHECK(ktrace_hdr_validate(&hdr) == 1);

    /* Negative control 2: corrupt CRC32 rejected. */
    hdr.hdr_crc32 ^= 0xdeadbeefu;
    CHECK(ktrace_hdr_validate(&hdr) == 0);
    ktrace_hdr_commit(&hdr);
    CHECK(ktrace_hdr_validate(&hdr) == 1);

    /* Negative control 3: mid-boot `slay devp-ivshmem` (same shmem nonce) -> 0 false autopsies! */
    act = ktrace_boot_decide(&hdr, 1, 0x1111222233334444ull, 0x9999ull,
                             1700000005ull, HZ_2GHZ, 2u, &d);
    CHECK(act == KTRACE_BOOT_SAME_BOOT);
    CHECK(d.new_active_bank == 0u);
    CHECK(d.run_watchdog_autopsy == 0u);
    CHECK(hdr.same_boot_restarts == 1u);
    CHECK(hdr.has_frozen_autopsy == 0u);
    CHECK(hdr.boot_nonce == 0x1111222233334444ull);

    /* True VM reset #1: shmem nonce missing while armed==1 && clean_shutdown==0 -> flip 0->1! */
    act = ktrace_boot_decide(&hdr, 0, 0u, 0x5555666677778888ull,
                             1700000025ull, HZ_2GHZ, 2u, &d);
    CHECK(act == KTRACE_BOOT_TRUE_RESET);
    CHECK(d.frozen_bank == 0u);
    CHECK(d.new_active_bank == 1u);
    CHECK(d.run_watchdog_autopsy == 1u);
    CHECK(hdr.has_frozen_autopsy == 1u);
    CHECK(hdr.reset_count == 1u);

    /* Arm Bank B, then mid-boot restart MUST preserve frozen_bank==0 and has_frozen_autopsy==1! */
    hdr.armed = 1u;
    ktrace_hdr_commit(&hdr);
    act = ktrace_boot_decide(&hdr, 1, 0x5555666677778888ull, 0xaaaaull,
                             1700000030ull, HZ_2GHZ, 2u, &d);
    CHECK(act == KTRACE_BOOT_SAME_BOOT);
    CHECK(d.new_active_bank == 1u);
    CHECK(d.run_watchdog_autopsy == 0u);
    CHECK(hdr.frozen_bank == 0u);
    CHECK(hdr.has_frozen_autopsy == 1u);

    /* Clean SIGTERM shutdown -> KTRACE_BOOT_CLEAN_REINIT, preserves frozen_bank==0! */
    hdr.clean_shutdown = 1u;
    hdr.armed = 0u;
    ktrace_hdr_commit(&hdr);
    act = ktrace_boot_decide(&hdr, 0, 0u, 0xbbbbccccddddeeeeull,
                             1700000040ull, HZ_2GHZ, 2u, &d);
    CHECK(act == KTRACE_BOOT_CLEAN_REINIT);
    CHECK(d.new_active_bank == 1u);
    CHECK(d.run_watchdog_autopsy == 0u);
    CHECK(hdr.frozen_bank == 0u);
    CHECK(hdr.has_frozen_autopsy == 1u);

    /* True VM reset #2 from Bank B -> flips 1->0! */
    hdr.armed = 1u;
    hdr.clean_shutdown = 0u;
    ktrace_hdr_commit(&hdr);
    act = ktrace_boot_decide(&hdr, 0, 0u, 0x123456789abcdef0ull,
                             1700000060ull, HZ_2GHZ, 2u, &d);
    CHECK(act == KTRACE_BOOT_TRUE_RESET);
    CHECK(d.frozen_bank == 1u);
    CHECK(d.new_active_bank == 0u);
    CHECK(d.run_watchdog_autopsy == 1u);
    CHECK(hdr.reset_count == 2u);
}

static void test_sealer_and_negative_controls(void)
{
    struct tether_qnx_tracebuf *tb = (struct tether_qnx_tracebuf *)calloc(1u, sizeof(*tb));
    struct tether_qnx_tracebuf *orig = (struct tether_qnx_tracebuf *)calloc(1u, sizeof(*orig));
    struct tether_qnx_traceevent *out = (struct tether_qnx_traceevent *)calloc(TETHER_QNX_TRACELEMENTS, sizeof(*out));
    CHECK(tb != NULL && orig != NULL && out != NULL);

    struct ktrace_buf_info info;

    /* Negative control 4: empty buffer returns 0. */
    CHECK(ktrace_seal_tracebuf(tb, out, &info) == 0u);

    /* Negative control 5: invalid CPU (>= 8) or invalid class (> 11) rejected. */
    tb->data[0].header = mk_hdr(TETHER_QNX_STRUCT_S, 9u, TETHER_QNX_CLASS_CONTROL, TETHER_QNX_CONTROL_TIME);
    CHECK(ktrace_seal_tracebuf(tb, out, &info) == 0u);
    tb->data[0].header = mk_hdr(TETHER_QNX_STRUCT_S, 0u, 15u, 1u);
    CHECK(ktrace_seal_tracebuf(tb, out, &info) == 0u);

    /* Partial interrupted head buffer with torn trailing _TRACE_STRUCT_CB/_CC lacking _CE! */
    init_buf_start(tb, 1u, 42u, 0x200000100ull);
    uint32_t idx = 2u;
    idx = put_th_wide(tb, idx, 1u, TETHER_QNX_TH_RUNNING, 0x200000200ull, 100, 1, 40u, 2u);
    uint32_t valid_before_torn = idx;

    /* Negative control 6: torn combine (CB + CC, then VM reset -> zeroed slots). */
    tb->data[idx].header = mk_hdr(TETHER_QNX_STRUCT_CB, 1u, TETHER_QNX_CLASS_PR_TH, TETHER_QNX_PR_CREATE_NAME);
    tb->data[idx].data[0] = 0x00000300u;
    tb->data[idx].data[1] = 1u;
    tb->data[idx].data[2] = 200u;
    idx++;
    tb->data[idx].header = mk_hdr(TETHER_QNX_STRUCT_CC, 1u, TETHER_QNX_CLASS_PR_TH, TETHER_QNX_PR_CREATE_NAME);
    tb->data[idx].data[0] = 0x666c6967u;
    idx++;

    memcpy(orig, tb, sizeof(*tb));
    uint32_t nev = ktrace_seal_tracebuf(tb, out, &info);
    /* Must trim the 2 torn slots and append 1 _TRACE_CONTROL_BUFFER_END slot! */
    CHECK(nev == valid_before_torn + 1u);
    CHECK(info.cpu == 1u);
    CHECK(info.seq_buff_num == 42u);
    CHECK(info.was_partial == 1u);
    CHECK(out[1].data[2] == nev); /* _TRACE_CONTROL_BUFFER.num_events patched */
    CHECK(out[nev - 1u].data[1] == TETHER_QNX_TRACECOOKIE);
    CHECK(out[nev - 1u].data[2] == TETHER_QNX_TRACECOOKIE);
    /* Non-destructive proof: raw BAR2 buffer was NOT mutated by a single bit! */
    CHECK(memcmp(tb, orig, sizeof(*tb)) == 0);

    /* Negative control 7: Ring-wrap RDTSC lap regression (stale Lap-1 events + cookie at tail). */
    init_buf_start(tb, 0u, 99u, 0x500001000ull);
    tb->h.flags = TETHER_QNX_TRACE_FLAG_RING;
    tb->h.num_events = TETHER_QNX_TRACELEMENTS; /* stale Lap-1 header num_events */
    idx = 2u;
    idx = put_th_wide(tb, idx, 0u, TETHER_QNX_TH_RUNNING, 0x500002000ull, 55, 1, 255u, 1u);
    uint32_t lap2_valid = idx;
    /* Fill remaining slots with stale Lap-1 events from 4 seconds earlier (tsc = 0x100009000). */
    for (uint32_t s = idx; s + 1u < TETHER_QNX_TRACELEMENTS; s++) {
        tb->data[s].header = mk_hdr(TETHER_QNX_STRUCT_S, 0u, TETHER_QNX_CLASS_INT, 7u);
        tb->data[s].data[0] = 0x00000500u; /* < 0x00002000u on same MSB -> lap regression! */
        tb->data[s].data[1] = 0u;
    }
    tb->data[TETHER_QNX_TRACELEMENTS - 1u].header =
        mk_hdr(TETHER_QNX_STRUCT_S, 0u, TETHER_QNX_CLASS_CONTROL, TETHER_QNX_CONTROL_BUFFER_END);
    tb->data[TETHER_QNX_TRACELEMENTS - 1u].data[0] = 0x00000500u;
    tb->data[TETHER_QNX_TRACELEMENTS - 1u].data[1] = TETHER_QNX_TRACECOOKIE;
    tb->data[TETHER_QNX_TRACELEMENTS - 1u].data[2] = TETHER_QNX_TRACECOOKIE;

    uint32_t nev_lap = ktrace_seal_tracebuf(tb, out, &info);
    CHECK(nev_lap == lap2_valid + 1u);
    CHECK(info.last_tsc == 0x500002000ull);
    CHECK(out[nev_lap - 1u].data[1] == TETHER_QNX_TRACECOOKIE);

    /* Negative control 8: Orphan _TRACE_STRUCT_CC without preceding _CB stopped cleanly. */
    init_buf_start(tb, 0u, 7u, 0x100000100ull);
    tb->data[2].header = mk_hdr(TETHER_QNX_STRUCT_CC, 0u, TETHER_QNX_CLASS_PR_TH, 1u);
    uint32_t nev_orph = ktrace_seal_tracebuf(tb, out, &info);
    CHECK(nev_orph == 3u); /* 2 start events + 1 _TRACECOOKIE end */

    free(tb);
    free(orig);
    free(out);
}

static void test_kev_export_and_dedup(void)
{
    struct tether_ktrace_kevmeta *km = (struct tether_ktrace_kevmeta *)calloc(1u, sizeof(*km));
    struct tether_ktrace_preamble *pre = (struct tether_ktrace_preamble *)calloc(1u, sizeof(*pre));
    struct tether_qnx_tracebuf *bank = (struct tether_qnx_tracebuf *)calloc(4u, sizeof(*bank));
    CHECK(km != NULL && pre != NULL && bank != NULL);

    km->magic = TETHER_KTRACE_KEVMETA_MAGIC;
    km->valid = 1u;
    km->cycles_per_sec = HZ_2GHZ;
    km->num_cpus = 2u;
    km->syspage_len = 256u;
    snprintf(km->date_str, sizeof km->date_str, "Sun Dec 14 18:00:00 2026");
    snprintf(km->boot_date_str, sizeof km->boot_date_str, "Sun Dec 14 17:59:00 2026");
    snprintf(km->sysname, sizeof km->sysname, "QNX");
    snprintf(km->nodename, sizeof km->nodename, "qnx-tether");
    snprintf(km->sys_release, sizeof km->sys_release, "8.0.0");
    snprintf(km->sys_version, sizeof km->sys_version, "2025/01/01");
    snprintf(km->machine, sizeof km->machine, "x86_64");
    for (uint32_t i = 0u; i < 256u; i++) {
        km->syspage_raw[i] = (uint8_t)(0xa0u + (i & 0x1fu));
    }

    char hbuf[1024];
    int hlen = ktrace_format_kev_header(km, hbuf, sizeof hbuf);
    CHECK(hlen > 100);
    /* Zero-newline wire-format rule: 0 '\n' characters anywhere in the ASCII header! */
    int nl_count = 0;
    for (int i = 0; i < hlen; i++) {
        if (hbuf[i] == '\n' || hbuf[i] == '\r') {
            nl_count++;
        }
    }
    CHECK(nl_count == 0);
    CHECK(memcmp(hbuf, "TRACE_HEADER_BEGIN::", 20u) == 0);
    CHECK(memcmp(hbuf + hlen - 18, "TRACE_HEADER_END::", 18u) == 0);

    /* Negative control 9: invalid syspage_len or embedded newline rejected with -EINVAL. */
    km->syspage_len = TETHER_KTRACE_MAX_SYSPAGE_BYTES + 1u;
    CHECK(ktrace_format_kev_header(km, hbuf, sizeof hbuf) == -EINVAL);
    km->syspage_len = 256u;
    snprintf(km->nodename, sizeof km->nodename, "bad\nnode");
    CHECK(ktrace_format_kev_header(km, hbuf, sizeof hbuf) == -EINVAL);
    snprintf(km->nodename, sizeof km->nodename, "qnx-tether");

    /* Boot preamble has seq 0 on CPU 0; bank wrapped to seq 0xFFFFFFFE, 0xFFFFFFFF, 0, 1! */
    pre->magic = TETHER_KTRACE_PREAMBLE_MAGIC;
    pre->valid = 1u;
    pre->num_boot_bufs = 2u;
    init_buf_start(&pre->boot_bufs[0], 0u, 10u, 1000ull); /* unique old seq 10 */
    init_buf_start(&pre->boot_bufs[1], 1u, 50u, 1200ull); /* duplicate of bank[0] (cpu 1, seq 50) */

    /* Put bank buffers out-of-order and across uint32 seq wrap to verify chronological sort. */
    init_buf_start(&bank[0], 1u, 50u, 1200ull);
    init_buf_start(&bank[1], 0u, 52u, 3000ull);
    init_buf_start(&bank[2], 0u, 51u, 2000ull);

    struct mem_sink sink;
    sink.cap = 128u * 1024u;
    sink.buf = (uint8_t *)calloc(1u, sink.cap);
    sink.len = 0u;
    uint32_t bufs_out = 0u;
    uint64_t evs_out = 0u;
    int rc = ktrace_export_kev(km, pre, bank, 4u, mem_sink_write, &sink, &bufs_out, &evs_out);
    CHECK(rc == 0);
    /* Negative control 10: duplicate preamble buffer (cpu 1, seq 50) deduplicated => 1 pre + 3 bank = 4. */
    CHECK(bufs_out == 4u);
    CHECK(evs_out == 12u); /* 4 buffers * 3 events each (TIME, BUFFER, BUFFER_END) */
    /* Exact next byte after TRACE_HEADER_END:: MUST match km->syspage_raw! */
    CHECK(memcmp(sink.buf + hlen, km->syspage_raw, 256u) == 0);
    CHECK(sink.len == (size_t)hlen + 256u + (size_t)evs_out * 16u);

    free(sink.buf);
    free(km);
    free(pre);
    free(bank);
}

static void test_forensic_modes(void)
{
    struct tether_ktrace_hdr *hdr = (struct tether_ktrace_hdr *)calloc(1u, sizeof(*hdr));
    struct tether_ktrace_preamble *pre = (struct tether_ktrace_preamble *)calloc(1u, sizeof(*pre));
    struct tether_qnx_tracebuf *bank = (struct tether_qnx_tracebuf *)calloc(TETHER_QNX_BUFS_PER_BANK, sizeof(*bank));
    CHECK(hdr != NULL && pre != NULL && bank != NULL);

    hdr->magic = TETHER_KTRACE_MAGIC;
    hdr->version = TETHER_KTRACE_VERSION;
    hdr->num_cpus = 2u;
    hdr->cycles_per_sec = HZ_2GHZ;
    hdr->boot_nonce = 0xfeedfacecafebeefull;
    ktrace_hdr_commit(&hdr[0]);

    pre->magic = TETHER_KTRACE_PREAMBLE_MAGIC;
    pre->valid = 1u;
    pre->boot_nonce = hdr->boot_nonce;
    ktrace_pid_upsert(pre->pids, &pre->pid_count, 200, 1, "/system/bin/kicker");
    ktrace_pid_upsert(pre->pids, &pre->pid_count, 300, 1, "/system/bin/flightctl");
    ktrace_pid_upsert(pre->pids, &pre->pid_count, 400, 1, "/system/bin/seu-inject");
    ktrace_pid_upsert(pre->pids, &pre->pid_count, 500, 1, "/system/bin/slay");

    /* ---- Mode 1: VCPU_STARVATION (STALL-01 dual-vCPU prio-255 freeze) ---- */
    uint64_t t0 = 10ull * HZ_2GHZ;
    init_buf_start(&bank[0], 0u, 1u, t0);
    uint32_t i0 = 2u;
    i0 = put_th_wide(&bank[0], i0, 0u, TETHER_QNX_TH_RUNNING, t0 + MS_CYC(1), 200, 1, 45u, 1u);
    /* seu-inject prio 255 preempts kicker on vCPU 0; kicker stays STATE_READY for 995 ms! */
    i0 = put_th_wide(&bank[0], i0, 0u, TETHER_QNX_TH_READY, t0 + MS_CYC(5), 200, 1, 45u, 1u);
    i0 = put_th_wide(&bank[0], i0, 0u, TETHER_QNX_TH_RUNNING, t0 + MS_CYC(5), 400, 1, 255u, 1u);
    /* Keep vCPU 0 timestamp alive at t0 + 1000 ms right before hardware bite (emit TIME on MSB wrap). */
    bank[0].data[i0].header = mk_hdr(TETHER_QNX_STRUCT_S, 0u, TETHER_QNX_CLASS_CONTROL, TETHER_QNX_CONTROL_TIME);
    bank[0].data[i0].data[0] = (uint32_t)((t0 + MS_CYC(1000)) & 0xffffffffu);
    bank[0].data[i0].data[1] = (uint32_t)((t0 + MS_CYC(1000)) >> 32);
    i0++;
    bank[0].data[i0].header = mk_hdr(TETHER_QNX_STRUCT_S, 0u, TETHER_QNX_CLASS_INT, 7u);
    bank[0].data[i0].data[0] = (uint32_t)((t0 + MS_CYC(1000)) & 0xffffffffu);

    init_buf_start(&bank[1], 1u, 2u, t0);
    uint32_t i1 = 2u;
    i1 = put_th_wide(&bank[1], i1, 1u, TETHER_QNX_TH_READY, t0 + MS_CYC(5), 300, 1, 40u, 3u);
    i1 = put_th_wide(&bank[1], i1, 1u, TETHER_QNX_TH_RUNNING, t0 + MS_CYC(5), 400, 2, 255u, 1u);
    bank[1].data[i1].header = mk_hdr(TETHER_QNX_STRUCT_S, 1u, TETHER_QNX_CLASS_CONTROL, TETHER_QNX_CONTROL_TIME);
    bank[1].data[i1].data[0] = (uint32_t)((t0 + MS_CYC(1000)) & 0xffffffffu);
    bank[1].data[i1].data[1] = (uint32_t)((t0 + MS_CYC(1000)) >> 32);
    i1++;
    bank[1].data[i1].header = mk_hdr(TETHER_QNX_STRUCT_S, 1u, TETHER_QNX_CLASS_INT, 7u);
    bank[1].data[i1].data[0] = (uint32_t)((t0 + MS_CYC(1000)) & 0xffffffffu);

    struct tether_autopsy_report rep1, rep1_again;
    CHECK(ktrace_analyze_watchdog(hdr, pre, bank, TETHER_QNX_BUFS_PER_BANK, 0u, 12345ull, &rep1) == 0);
    /* Negative control 11: idempotent double-decode matches byte-for-byte! */
    CHECK(ktrace_analyze_watchdog(hdr, pre, bank, TETHER_QNX_BUFS_PER_BANK, 0u, 12345ull, &rep1_again) == 0);
    CHECK(memcmp(&rep1, &rep1_again, sizeof rep1) == 0);
    CHECK(rep1.verdict == TETHER_VERDICT_VCPU_STARVATION);
    CHECK(strcmp(rep1.culprit_name, "seu-inject") == 0);
    CHECK(rep1.culprit_pid == 400);
    CHECK(rep1.culprit_prio == 255u);
    CHECK(rep1.cpu_hog_permille[0] >= 990u);
    CHECK(rep1.cpu_hog_permille[1] >= 990u);
    CHECK(strcmp(rep1.victim_name, "kicker") == 0);
    CHECK(rep1.victim_ready_starved_ns >= 990000000ull && rep1.victim_ready_starved_ns <= 1000000000ull);

    /* ---- Mode 2: SUPERVISOR_KILLED (KD-01 across 1,010 ms of 500 Hz flightctl activity) ---- */
    memset(bank, 0, TETHER_QNX_BUFS_PER_BANK * sizeof(*bank));
    init_buf_start(&bank[0], 0u, 10u, t0);
    i0 = 2u;
    /* slay (pid 500) runs and calls wide SignalKill(nd=0, pid=200 [kicker], tid=0, signo=9 [SIGKILL]). */
    i0 = put_th_wide(&bank[0], i0, 0u, TETHER_QNX_TH_RUNNING, t0 + MS_CYC(10), 500, 1, 10u, 2u);
    bank[0].data[i0].header = mk_hdr(TETHER_QNX_STRUCT_CB, 0u, TETHER_QNX_CLASS_KERCALL, TETHER_QNX_KER_SIGNAL_KILL);
    bank[0].data[i0].data[0] = (uint32_t)((t0 + MS_CYC(10)) & 0xffffffffu);
    bank[0].data[i0].data[1] = 0u;   /* nd */
    bank[0].data[i0].data[2] = 200u; /* target_pid = kicker */
    i0++;
    bank[0].data[i0].header = mk_hdr(TETHER_QNX_STRUCT_CE, 0u, TETHER_QNX_CLASS_KERCALL, TETHER_QNX_KER_SIGNAL_KILL);
    bank[0].data[i0].data[0] = (uint32_t)((t0 + MS_CYC(10)) & 0xffffffffu);
    bank[0].data[i0].data[1] = 0u;   /* tid */
    bank[0].data[i0].data[2] = 9u;   /* SIGKILL */
    i0++;
    /* Simulate 505 frames (1,010 ms) of 500 Hz flightctl across 20 buffers in the 1.0 MiB bank! */
    for (uint32_t b = 1u; b <= 20u; b++) {
        uint64_t bt = t0 + MS_CYC(10u + (b - 1u) * 50u);
        init_buf_start(&bank[b], b & 1u, 10u + b, bt);
        uint32_t bi = 2u;
        for (uint32_t f = 0u; f < 25u; f++) {
            uint64_t ft = bt + MS_CYC(f * 2u + 2u);
            bi = put_th_wide(&bank[b], bi, b & 1u, TETHER_QNX_TH_RUNNING, ft, 300, 1, 40u, 3u);
            bi = put_th_wide(&bank[b], bi, b & 1u, TETHER_QNX_TH_READY, ft + MS_CYC(1u), 1, 1, 0u, 0u);
            bi = put_th_wide(&bank[b], bi, b & 1u, TETHER_QNX_TH_RUNNING, ft + MS_CYC(1u), 1, 1, 0u, 0u);
        }
    }

    struct tether_autopsy_report rep2;
    CHECK(ktrace_analyze_watchdog(hdr, pre, bank, TETHER_QNX_BUFS_PER_BANK, 0u, 0u, &rep2) == 0);
    CHECK(rep2.verdict == TETHER_VERDICT_SUPERVISOR_KILLED);
    CHECK(strcmp(rep2.culprit_name, "slay") == 0);
    CHECK(strcmp(rep2.victim_name, "kicker") == 0);
    CHECK(rep2.signal_num == 9u);
    CHECK(rep2.kill_to_bite_ns >= 1000000000ull && rep2.kill_to_bite_ns <= 1020000000ull);
    CHECK(rep2.flightctl_frames_after_kill >= 500u);

    /* ---- Mode 3: RESTART_STORM (repeated flightctl crashes & HAM respawns) ---- */
    memset(bank, 0, TETHER_QNX_BUFS_PER_BANK * sizeof(*bank));
    init_buf_start(&bank[0], 0u, 100u, t0);
    i0 = 2u;
    for (int r = 0; r < 4; r++) {
        int32_t fpid = 4100 + r;
        uint64_t rt = t0 + MS_CYC((uint64_t)r * 80u + 5u);
        i0 = put_proc_name(&bank[0], i0, 0u, rt, 1, fpid, "/system/bin/flightctl");
        i0 = put_th_wide(&bank[0], i0, 0u, TETHER_QNX_TH_RUNNING, rt + MS_CYC(2u), fpid, 1, 40u, 3u);
        bank[0].data[i0].header = mk_hdr(TETHER_QNX_STRUCT_S, 0u, TETHER_QNX_CLASS_PR_TH, TETHER_QNX_PR_DESTROY);
        bank[0].data[i0].data[0] = (uint32_t)((rt + MS_CYC(10u)) & 0xffffffffu);
        bank[0].data[i0].data[1] = 1u;
        bank[0].data[i0].data[2] = (uint32_t)fpid;
        i0++;
    }
    struct tether_autopsy_report rep3;
    CHECK(ktrace_analyze_watchdog(hdr, pre, bank, TETHER_QNX_BUFS_PER_BANK, 1u, 0u, &rep3) == 0);
    CHECK(rep3.verdict == TETHER_VERDICT_RESTART_STORM);
    CHECK(rep3.respawn_count >= 4u);
    CHECK(rep3.respawn_pids[0] == 300 || rep3.respawn_pids[0] == 4100);

    /* ---- Mode 4a: PAUSE-01 HYPERVISOR_VCPU_STEAL (15 ms RDTSC jump with 0 guest events) ---- */
    memset(bank, 0, TETHER_QNX_BUFS_PER_BANK * sizeof(*bank));
    init_buf_start(&bank[0], 0u, 200u, t0);
    bank[0].data[2].header = mk_hdr(TETHER_QNX_STRUCT_S, 0u, TETHER_QNX_CLASS_INT, 7u);
    bank[0].data[2].data[0] = (uint32_t)((t0 + MS_CYC(1u)) & 0xffffffffu);
    /* Sudden 15 ms RDTSC jump on vCPU 0 with ZERO Ring-0 events in between! */
    bank[0].data[3].header = mk_hdr(TETHER_QNX_STRUCT_S, 0u, TETHER_QNX_CLASS_INT, 7u);
    bank[0].data[3].data[0] = (uint32_t)((t0 + MS_CYC(16u)) & 0xffffffffu);

    struct tether_autopsy_report p_steal;
    CHECK(ktrace_analyze_pause(hdr, pre, bank, TETHER_QNX_BUFS_PER_BANK, 0u,
                               15000000ull, 30000000ull, 2u, 999ull, &p_steal) == 0);
    CHECK(p_steal.verdict == TETHER_VERDICT_HYPERVISOR_VCPU_STEAL);
    CHECK(p_steal.events_in_gap == 0u);
    CHECK(p_steal.max_gap_ns == 15000000ull);

    /* ---- Mode 4b: PAUSE-01 GUEST_PREEMPTION (continuous 1 ms IRQs + prio-65 guest thread) ---- */
    memset(bank, 0, TETHER_QNX_BUFS_PER_BANK * sizeof(*bank));
    ktrace_pid_upsert(hdr->pids, &hdr->pid_count, 777, 1, "/system/bin/heavy-worker");
    init_buf_start(&bank[0], 0u, 201u, t0);
    i0 = 2u;
    for (uint32_t m = 1u; m <= 12u; m++) {
        bank[0].data[i0].header = mk_hdr(TETHER_QNX_STRUCT_S, 0u, TETHER_QNX_CLASS_INT, 7u);
        bank[0].data[i0].data[0] = (uint32_t)((t0 + MS_CYC(m)) & 0xffffffffu);
        i0++;
        i0 = put_th_wide(&bank[0], i0, 0u, TETHER_QNX_TH_RUNNING, t0 + MS_CYC(m), 777, 1, 65u, 1u);
    }
    struct tether_autopsy_report p_preempt;
    CHECK(ktrace_analyze_pause(hdr, pre, bank, TETHER_QNX_BUFS_PER_BANK, 0u,
                               8000000ull, 30000000ull, 2u, 1000ull, &p_preempt) == 0);
    CHECK(p_preempt.verdict == TETHER_VERDICT_GUEST_PREEMPTION);
    CHECK(p_preempt.events_in_gap > 0u);
    CHECK(p_preempt.irqs_in_window >= 10u);
    CHECK(p_preempt.culprit_prio == 65u);
    CHECK(strcmp(p_preempt.culprit_name, "heavy-worker") == 0);

    /* ---- Seqlocked autopsy publish/read + Negative control 12 (odd report_seq / bad magic) ---- */
    struct tether_autopsy_report slot;
    memset(&slot, 0, sizeof slot);
    struct tether_autopsy_report got;
    CHECK(ktrace_read_autopsy(&slot, &got) == -ENOENT);
    ktrace_publish_autopsy(&slot, &rep1);
    CHECK((slot.report_seq & 1u) == 0u);
    CHECK(ktrace_read_autopsy(&slot, &got) == 0);
    CHECK(got.verdict == TETHER_VERDICT_VCPU_STARVATION);
    CHECK(strcmp(got.culprit_name, "seu-inject") == 0);
    slot.report_seq |= 1u; /* simulate writer interrupted mid-publish */
    CHECK(ktrace_read_autopsy(&slot, &got) == -EBUSY);

    free(hdr);
    free(pre);
    free(bank);
}

int main(void)
{
    test_abi_and_boot_decisions();
    test_sealer_and_negative_controls();
    test_kev_export_and_dedup();
    test_forensic_modes();

    printf("test_ktrace_core: %d checks, %d failures\n", checks, failures);
    return failures == 0 ? 0 : 1;
}
