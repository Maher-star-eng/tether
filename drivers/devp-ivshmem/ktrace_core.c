/*
 * ktrace_core: portable C11 Ring-0 tracebuf sealer, .kev synthesizer, and 4-mode forensic
 * root-cause / PAUSE-01 classifier (zero QNX headers; zero heap allocations).
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 */
#include "ktrace_core.h"

#include <errno.h>
#include <inttypes.h>
#include <stdio.h>
#include <string.h>

#define KTRACE_EV_STRUCT(h) ((uint32_t)(h) & TETHER_QNX_STRUCT_MASK)
#define KTRACE_EV_CPU(h)    (((uint32_t)(h) >> 24) & 0x3fu)
#define KTRACE_EV_CLASS(h)  (((uint32_t)(h) >> 10) & 0x1fu)
#define KTRACE_EV_CODE(h)   ((uint32_t)(h) & 0x3ffu)

#define KTRACE_COMBINE_MAX_WORDS 64u
#define KTRACE_THREAD_TRACK_MAX  128u

static uint64_t cycles_to_ns(uint64_t cycles, uint64_t hz)
{
    if (hz == 0u) {
        return 0u;
    }
    return (cycles / hz) * 1000000000ull + ((cycles % hz) * 1000000000ull) / hz;
}

static uint64_t ns_to_cycles(uint64_t ns, uint64_t hz)
{
    if (hz == 0u) {
        return 0u;
    }
    return (ns / 1000000000ull) * hz + ((ns % 1000000000ull) * hz) / 1000000000ull;
}

static uint32_t crc32_update(uint32_t crc, const uint8_t *buf, size_t len)
{
    for (size_t i = 0u; i < len; i++) {
        crc ^= (uint32_t)buf[i];
        for (unsigned b = 0u; b < 8u; b++) {
            uint32_t mask = (crc & 1u) ? 0xedb88320u : 0u;
            crc = (crc >> 1) ^ mask;
        }
    }
    return crc;
}

uint32_t ktrace_hdr_compute_crc32(const struct tether_ktrace_hdr *hdr)
{
    if (hdr == NULL) {
        return 0u;
    }
    const uint8_t *raw = (const uint8_t *)hdr;
    size_t prefix_len = offsetof(struct tether_ktrace_hdr, pids);
    size_t seq_off = offsetof(struct tether_ktrace_hdr, hdr_seq);
    size_t crc_off = offsetof(struct tether_ktrace_hdr, hdr_crc32);
    uint8_t zero8[8] = { 0u, 0u, 0u, 0u, 0u, 0u, 0u, 0u };
    uint8_t zero4[4] = { 0u, 0u, 0u, 0u };

    uint32_t crc = 0xffffffffu;
    crc = crc32_update(crc, raw, seq_off);
    crc = crc32_update(crc, zero8, sizeof zero8);
    crc = crc32_update(crc, raw + seq_off + sizeof zero8, crc_off - (seq_off + sizeof zero8));
    crc = crc32_update(crc, zero4, sizeof zero4);
    crc = crc32_update(crc, raw + crc_off + sizeof zero4, prefix_len - (crc_off + sizeof zero4));
    return ~crc;
}

int ktrace_hdr_validate(const struct tether_ktrace_hdr *hdr)
{
    if (hdr == NULL) {
        return 0;
    }
    if (hdr->magic != TETHER_KTRACE_MAGIC || hdr->version != TETHER_KTRACE_VERSION) {
        return 0;
    }
    if (hdr->active_bank >= TETHER_KTRACE_NUM_BANKS || hdr->frozen_bank >= TETHER_KTRACE_NUM_BANKS) {
        return 0;
    }
    if (hdr->num_cpus == 0u || hdr->num_cpus > TETHER_KTRACE_MAX_CPUS) {
        return 0;
    }
    if (hdr->cycles_per_sec == 0u) {
        return 0;
    }
    if (hdr->hdr_crc32 != ktrace_hdr_compute_crc32(hdr)) {
        return 0;
    }
    return 1;
}

void ktrace_hdr_commit(struct tether_ktrace_hdr *hdr)
{
    if (hdr == NULL) {
        return;
    }
    uint64_t s = __atomic_load_n(&hdr->hdr_seq, __ATOMIC_RELAXED);
    if ((s & 1u) == 0u) {
        __atomic_store_n(&hdr->hdr_seq, s + 1u, __ATOMIC_RELAXED);
        __atomic_thread_fence(__ATOMIC_RELEASE);
        s += 1u;
    }
    hdr->hdr_crc32 = ktrace_hdr_compute_crc32(hdr);
    __atomic_thread_fence(__ATOMIC_RELEASE);
    __atomic_store_n(&hdr->hdr_seq, s + 1u, __ATOMIC_RELAXED);
}

static void extract_basename(const char *src, char out[TETHER_KTRACE_NAME_LEN])
{
    memset(out, 0, TETHER_KTRACE_NAME_LEN);
    if (src == NULL || src[0] == '\0') {
        return;
    }
    const char *base = src;
    for (const char *p = src; *p != '\0'; p++) {
        if (*p == '/' || *p == '\\') {
            if (p[1] != '\0') {
                base = p + 1;
            }
        }
    }
    size_t i = 0u;
    for (const unsigned char *p = (const unsigned char *)base;
         *p != '\0' && *p != ' ' && *p != '\n' && *p != '\r' && i + 1u < TETHER_KTRACE_NAME_LEN;
         p++) {
        if (*p >= 0x21u && *p <= 0x7eu && *p != '"' && *p != '\\') {
            out[i++] = (char)*p;
        }
    }
    out[i] = '\0';
}

static int is_pinned_daemon_name(const char *name)
{
    if (name == NULL) {
        return 0;
    }
    return strcmp(name, "kicker") == 0 ||
           strcmp(name, "flightctl") == 0 ||
           strcmp(name, "flightctl-ai") == 0 ||
           strcmp(name, "seu-inject") == 0 ||
           strcmp(name, "devp-ivshmem") == 0 ||
           strcmp(name, "wdt-i6300esb") == 0 ||
           strcmp(name, "ham") == 0;
}

void ktrace_pid_upsert(struct tether_ktrace_pid_entry *table, uint32_t *count_io,
                       int32_t pid, int32_t ppid, const char *path_or_name)
{
    if (table == NULL || pid <= 0 || path_or_name == NULL || path_or_name[0] == '\0') {
        return;
    }
    char clean[TETHER_KTRACE_NAME_LEN];
    extract_basename(path_or_name, clean);
    if (clean[0] == '\0') {
        return;
    }

    int empty_idx = -1;
    int evict_idx = -1;
    for (uint32_t i = 0u; i < TETHER_KTRACE_PID_MAX; i++) {
        if (table[i].pid == pid) {
            if (ppid > 0) {
                table[i].ppid = ppid;
            }
            memcpy(table[i].name, clean, TETHER_KTRACE_NAME_LEN);
            return;
        }
        if (table[i].pid <= 0 && empty_idx < 0) {
            empty_idx = (int)i;
        } else if (evict_idx < 0 && table[i].pid > 2 && !is_pinned_daemon_name(table[i].name)) {
            evict_idx = (int)i;
        }
    }

    int slot = (empty_idx >= 0) ? empty_idx : ((evict_idx >= 0) ? evict_idx : (int)(TETHER_KTRACE_PID_MAX - 1u));
    if (table[slot].pid <= 0 && count_io != NULL && *count_io < TETHER_KTRACE_PID_MAX) {
        (*count_io)++;
    }
    table[slot].pid = pid;
    table[slot].ppid = (ppid > 0) ? ppid : 0;
    memcpy(table[slot].name, clean, TETHER_KTRACE_NAME_LEN);
}

const char *ktrace_pid_lookup(const struct tether_ktrace_pid_entry *table, int32_t pid)
{
    if (table == NULL || pid <= 0) {
        return NULL;
    }
    for (uint32_t i = 0u; i < TETHER_KTRACE_PID_MAX; i++) {
        if (table[i].pid == pid && table[i].name[0] != '\0') {
            return table[i].name;
        }
    }
    return NULL;
}

enum ktrace_boot_action ktrace_boot_decide(struct tether_ktrace_hdr *hdr,
                                           int have_shmem_nonce, uint64_t shmem_nonce,
                                           uint64_t new_boot_nonce,
                                           uint64_t boot_time_sec,
                                           uint64_t cycles_per_sec,
                                           uint8_t num_cpus,
                                           struct ktrace_boot_decision *out)
{
    struct ktrace_boot_decision d;
    memset(&d, 0, sizeof d);

    uint8_t safe_cpus = (num_cpus == 0u || num_cpus > TETHER_KTRACE_MAX_CPUS) ? 1u : num_cpus;
    uint64_t safe_hz = (cycles_per_sec == 0u) ? 1000000000ull : cycles_per_sec;

    if (!ktrace_hdr_validate(hdr)) {
        memset(hdr, 0, sizeof(*hdr));
        hdr->magic = TETHER_KTRACE_MAGIC;
        hdr->version = TETHER_KTRACE_VERSION;
        hdr->active_bank = 0u;
        hdr->frozen_bank = 0u;
        hdr->has_frozen_autopsy = 0u;
        hdr->armed = 0u;
        hdr->clean_shutdown = 0u;
        hdr->num_cpus = safe_cpus;
        hdr->boot_nonce = new_boot_nonce;
        hdr->boot_time_sec = boot_time_sec;
        hdr->cycles_per_sec = safe_hz;
        ktrace_hdr_commit(hdr);

        d.action = KTRACE_BOOT_FRESH_INIT;
        d.new_active_bank = 0u;
        d.frozen_bank = 0u;
        d.run_watchdog_autopsy = 0u;
        if (out != NULL) {
            *out = d;
        }
        return d.action;
    }

    if (have_shmem_nonce && shmem_nonce != 0u && shmem_nonce == hdr->boot_nonce) {
        /* Same QNX boot (e.g. mid-boot slay devp-ivshmem): keep bank, zero false autopsies. */
        hdr->same_boot_restarts++;
        hdr->clean_shutdown = 0u;
        hdr->num_cpus = safe_cpus;
        hdr->cycles_per_sec = safe_hz;
        ktrace_hdr_commit(hdr);

        d.action = KTRACE_BOOT_SAME_BOOT;
        d.new_active_bank = hdr->active_bank;
        d.frozen_bank = hdr->frozen_bank;
        d.run_watchdog_autopsy = 0u;
        if (out != NULL) {
            *out = d;
        }
        return d.action;
    }

    if (hdr->armed == 1u && hdr->clean_shutdown == 0u) {
        /* True cold VM reset while Ring-0 flight recorder was armed: 0-byte A/B bank flip! */
        uint8_t crashed_bank = hdr->active_bank & 1u;
        uint8_t next_bank = (uint8_t)(crashed_bank ^ 1u);
        hdr->frozen_bank = crashed_bank;
        hdr->active_bank = next_bank;
        hdr->has_frozen_autopsy = 1u;
        hdr->armed = 0u;
        hdr->clean_shutdown = 0u;
        hdr->reset_count++;
        hdr->num_cpus = safe_cpus;
        hdr->boot_nonce = new_boot_nonce;
        hdr->boot_time_sec = boot_time_sec;
        hdr->cycles_per_sec = safe_hz;
        ktrace_hdr_commit(hdr);

        d.action = KTRACE_BOOT_TRUE_RESET;
        d.new_active_bank = next_bank;
        d.frozen_bank = crashed_bank;
        d.run_watchdog_autopsy = 1u;
        if (out != NULL) {
            *out = d;
        }
        return d.action;
    }

    /* Previous driver detached cleanly via SIGTERM/SIGINT: preserve any prior frozen vault. */
    hdr->clean_shutdown = 0u;
    hdr->armed = 0u;
    hdr->num_cpus = safe_cpus;
    hdr->boot_nonce = new_boot_nonce;
    hdr->boot_time_sec = boot_time_sec;
    hdr->cycles_per_sec = safe_hz;
    ktrace_hdr_commit(hdr);

    d.action = KTRACE_BOOT_CLEAN_REINIT;
    d.new_active_bank = hdr->active_bank;
    d.frozen_bank = hdr->frozen_bank;
    d.run_watchdog_autopsy = 0u;
    if (out != NULL) {
        *out = d;
    }
    return d.action;
}

uint32_t ktrace_seal_tracebuf(const struct tether_qnx_tracebuf *raw_tb,
                              struct tether_qnx_traceevent *out_events,
                              struct ktrace_buf_info *info_out)
{
    if (info_out != NULL) {
        memset(info_out, 0, sizeof(*info_out));
    }
    if (raw_tb == NULL || out_events == NULL) {
        return 0u;
    }

    uint32_t h0 = raw_tb->data[0].header;
    if (h0 == 0u) {
        return 0u;
    }
    uint32_t cls0 = KTRACE_EV_CLASS(h0);
    if (cls0 == TETHER_QNX_CLASS_EMPTY || cls0 > TETHER_QNX_CLASS_MAX) {
        return 0u;
    }
    uint32_t cpu = KTRACE_EV_CPU(h0);
    if (cpu >= TETHER_KTRACE_MAX_CPUS) {
        return 0u;
    }

    uint32_t max_scan = TETHER_QNX_TRACELEMENTS;
    uint32_t header_num = raw_tb->h.num_events;
    uint32_t writing = (raw_tb->h.flags & TETHER_QNX_TRACE_FLAG_WRITING) ? 1u : 0u;
    uint32_t was_partial = 1u;

    uint32_t seq = raw_tb->h.seq_buff_num;
    int ctrl_buf_idx = -1;

    uint64_t msb = 0u;
    int have_msb = 0;
    int have_tsc = 0;
    uint64_t first_tsc = 0u;
    uint64_t last_tsc = 0u;
    uint32_t last_lsb = raw_tb->data[0].data[0];

    int in_combine = 0;
    uint32_t combine_start_idx = 0u;
    uint32_t count = 0u;
    int saw_end_cookie = 0;

    for (uint32_t i = 0u; i < max_scan; i++) {
        struct tether_qnx_traceevent ev = raw_tb->data[i];
        if (ev.header == 0u) {
            break;
        }

        uint32_t st = KTRACE_EV_STRUCT(ev.header);
        uint32_t cls = KTRACE_EV_CLASS(ev.header);
        uint32_t code = KTRACE_EV_CODE(ev.header);
        uint32_t ev_cpu = KTRACE_EV_CPU(ev.header);

        if (cls == TETHER_QNX_CLASS_EMPTY || cls > TETHER_QNX_CLASS_MAX || ev_cpu != cpu) {
            break;
        }

        /* Enforce combine-event state transitions (_TRACE_STRUCT_CB -> _CC* -> _CE). */
        if (st == TETHER_QNX_STRUCT_CC || st == TETHER_QNX_STRUCT_CE) {
            if (!in_combine) {
                /* Orphan continuation slot from a torn boundary: stop before it. */
                break;
            }
            out_events[count++] = ev;
            if (st == TETHER_QNX_STRUCT_CE) {
                in_combine = 0;
            }
            continue;
        }

        /* Starting a new S or CB while an earlier CB lacked CE => previous combine was torn! */
        if (in_combine) {
            count = combine_start_idx;
            in_combine = 0;
            break;
        }

        /* Timestamp monotonicity check against stale prior-lap slots in Ring Mode. */
        if (cls == TETHER_QNX_CLASS_CONTROL && code == TETHER_QNX_CONTROL_TIME) {
            uint64_t new_msb = ((uint64_t)ev.data[1]) << 32;
            uint64_t cand_tsc = new_msb | (uint64_t)ev.data[0];
            if (have_tsc && have_msb && cand_tsc < last_tsc) {
                /* Regressed into prior ring lap's _TRACE_CONTROL_TIME. */
                break;
            }
            msb = new_msb;
            have_msb = 1;
            last_lsb = ev.data[0];
            if (!have_tsc) {
                first_tsc = cand_tsc;
                have_tsc = 1;
            }
            last_tsc = cand_tsc;
        } else {
            uint32_t lsb = ev.data[0];
            if (have_tsc) {
                uint64_t cand_tsc = msb | (uint64_t)lsb;
                if (cand_tsc < last_tsc) {
                    /*
                     * procnto's get_timestamp() always emits _TRACE_CONTROL_TIME when tsc>>32
                     * advances, so a backward timestamp within the same buffer is a stale
                     * leftover event from the previous ring lap. Stop cleanly here.
                     */
                    break;
                }
                last_tsc = cand_tsc;
            } else {
                first_tsc = msb | (uint64_t)lsb;
                last_tsc = first_tsc;
                have_tsc = 1;
            }
            last_lsb = lsb;
        }

        if (cls == TETHER_QNX_CLASS_CONTROL && code == TETHER_QNX_CONTROL_BUFFER) {
            if (ctrl_buf_idx < 0) {
                ctrl_buf_idx = (int)count;
                seq = ev.data[1];
            } else {
                /* A second _TRACE_CONTROL_BUFFER inside one buffer is corrupt/stale. */
                break;
            }
        }

        if (cls == TETHER_QNX_CLASS_CONTROL && code == TETHER_QNX_CONTROL_BUFFER_END &&
            ev.data[1] == TETHER_QNX_TRACECOOKIE && ev.data[2] == TETHER_QNX_TRACECOOKIE) {
            out_events[count++] = ev;
            saw_end_cookie = 1;
            if (!writing && header_num == count) {
                was_partial = 0u;
            }
            break;
        }

        if (st == TETHER_QNX_STRUCT_CB) {
            in_combine = 1;
            combine_start_idx = count;
        }
        out_events[count++] = ev;
    }

    /* Trim any trailing unclosed _TRACE_STRUCT_CB / _CC sequence interrupted by VM reset. */
    if (in_combine) {
        count = combine_start_idx;
        in_combine = 0;
    }

    if (count == 0u) {
        return 0u;
    }

    if (!saw_end_cookie) {
        /* Make room for the sealing _TRACE_CONTROL_BUFFER_END event. */
        if (count >= TETHER_QNX_TRACELEMENTS) {
            /* Walk back cleanly so we never chop an ended combine in half. */
            uint32_t trim = TETHER_QNX_TRACELEMENTS - 1u;
            if (KTRACE_EV_STRUCT(out_events[trim].header) == TETHER_QNX_STRUCT_CE) {
                while (trim > 0u && KTRACE_EV_STRUCT(out_events[trim].header) != TETHER_QNX_STRUCT_CB) {
                    trim--;
                }
            }
            count = trim;
        }
        if (count == 0u) {
            return 0u;
        }
        struct tether_qnx_traceevent end_ev;
        end_ev.header = (cpu << 24) | (TETHER_QNX_CLASS_CONTROL << 10) | TETHER_QNX_CONTROL_BUFFER_END;
        end_ev.data[0] = last_lsb;
        end_ev.data[1] = TETHER_QNX_TRACECOOKIE;
        end_ev.data[2] = TETHER_QNX_TRACECOOKIE;
        out_events[count++] = end_ev;
    }

    /* Mirror libtracelog dump_buf (0x3808): patch _TRACE_CONTROL_BUFFER.data[2] = num_events. */
    if (ctrl_buf_idx >= 0 && (uint32_t)ctrl_buf_idx < count) {
        out_events[ctrl_buf_idx].data[2] = count;
    }

    if (info_out != NULL) {
        info_out->cpu = cpu;
        info_out->seq_buff_num = seq;
        info_out->num_events = count;
        info_out->was_partial = was_partial;
        info_out->first_tsc = first_tsc;
        info_out->last_tsc = last_tsc;
    }
    return count;
}

static int append_token(char *dst, size_t cap, size_t *pos_io, const char *key, const char *val)
{
    size_t klen = strlen(key);
    size_t vlen = strlen(val);
    /* Reject embedded newlines so the .kev header stays zero-newline per libtracelog wire spec. */
    for (size_t i = 0u; i < vlen; i++) {
        if (val[i] == '\n' || val[i] == '\r') {
            return -EINVAL;
        }
    }
    if (*pos_io + klen + vlen > cap) {
        return -ENOSPC;
    }
    memcpy(dst + *pos_io, key, klen);
    *pos_io += klen;
    memcpy(dst + *pos_io, val, vlen);
    *pos_io += vlen;
    return 0;
}

int ktrace_format_kev_header(const struct tether_ktrace_kevmeta *km,
                             char *out_buf, size_t out_cap)
{
    if (km == NULL || out_buf == NULL || out_cap == 0u) {
        return -EINVAL;
    }
    if (km->magic != TETHER_KTRACE_KEVMETA_MAGIC || km->valid != 1u) {
        return -EINVAL;
    }
    if (km->syspage_len == 0u || km->syspage_len > TETHER_KTRACE_MAX_SYSPAGE_BYTES) {
        return -EINVAL;
    }
    if (km->num_cpus == 0u || km->num_cpus > TETHER_KTRACE_MAX_CPUS || km->cycles_per_sec == 0u) {
        return -EINVAL;
    }

    char num_cps[32];
    char num_cpu[16];
    char num_sp[16];
    (void)snprintf(num_cps, sizeof num_cps, "%" PRIu64, km->cycles_per_sec);
    (void)snprintf(num_cpu, sizeof num_cpu, "%" PRIu32, km->num_cpus);
    (void)snprintf(num_sp, sizeof num_sp, "%" PRIu32, km->syspage_len);

    const char *date_s = (km->date_str[0] != '\0') ? km->date_str : "Thu Jan 01 00:00:00 1970";
    const char *bdate_s = (km->boot_date_str[0] != '\0') ? km->boot_date_str : date_s;
    const char *sys_s = (km->sysname[0] != '\0') ? km->sysname : "QNX";
    const char *node_s = (km->nodename[0] != '\0') ? km->nodename : "localhost";
    const char *rel_s = (km->sys_release[0] != '\0') ? km->sys_release : "8.0.0";
    const char *ver_s = (km->sys_version[0] != '\0') ? km->sys_version : "2023/01/01-00:00:00UTC";
    const char *mach_s = (km->machine[0] != '\0') ? km->machine : "x86_64";

    size_t pos = 0u;
    int rc = 0;
#define PUT_TOK(k, v) do { rc = append_token(out_buf, out_cap, &pos, (k), (v)); if (rc != 0) return rc; } while (0)
    PUT_TOK("TRACE_HEADER_BEGIN::", "");
    PUT_TOK("TRACE_DATE::", date_s);
    PUT_TOK("TRACE_VER_MAJOR::", "2");
    PUT_TOK("TRACE_VER_MINOR::", "01");
    PUT_TOK("TRACE_LITTLE_ENDIAN::", "TRUE");
    PUT_TOK("TRACE_ENCODING::", "16 byte events");
    PUT_TOK("TRACE_BOOT_DATE::", bdate_s);
    PUT_TOK("TRACE_CYCLES_PER_SEC::", num_cps);
    PUT_TOK("TRACE_CPU_NUM::", num_cpu);
    PUT_TOK("TRACE_SYSNAME::", sys_s);
    PUT_TOK("TRACE_NODENAME::", node_s);
    PUT_TOK("TRACE_SYS_RELEASE::", rel_s);
    PUT_TOK("TRACE_SYS_VERSION::", ver_s);
    PUT_TOK("TRACE_MACHINE::", mach_s);
    PUT_TOK("TRACE_SYSPAGE_LEN::", num_sp);
    PUT_TOK("TRACE_HEADER_END::", "");
#undef PUT_TOK

    return (int)pos;
}

struct buf_order_entry {
    uint32_t idx;
    uint32_t cpu;
    uint32_t seq;
    uint64_t first_tsc;
    uint64_t last_tsc;
};

static int seq_comes_before(const struct buf_order_entry *a, const struct buf_order_entry *b)
{
    if (a->first_tsc != b->first_tsc) {
        return a->first_tsc < b->first_tsc;
    }
    int32_t diff = (int32_t)(a->seq - b->seq);
    if (diff != 0) {
        return diff < 0;
    }
    return a->cpu < b->cpu;
}

static uint32_t collect_sorted_bank_bufs(const struct tether_qnx_tracebuf *bank_bufs,
                                         uint32_t num_bank_bufs,
                                         struct buf_order_entry *order_out,
                                         uint32_t order_cap)
{
    if (bank_bufs == NULL || order_out == NULL) {
        return 0u;
    }
    struct tether_qnx_traceevent scratch[TETHER_QNX_TRACELEMENTS];
    uint32_t limit = (num_bank_bufs > order_cap) ? order_cap : num_bank_bufs;
    uint32_t n = 0u;

    for (uint32_t i = 0u; i < limit; i++) {
        struct ktrace_buf_info info;
        uint32_t nev = ktrace_seal_tracebuf(&bank_bufs[i], scratch, &info);
        if (nev == 0u) {
            continue;
        }
        struct buf_order_entry cur;
        cur.idx = i;
        cur.cpu = info.cpu;
        cur.seq = info.seq_buff_num;
        cur.first_tsc = info.first_tsc;
        cur.last_tsc = info.last_tsc;

        /* Insertion sort (<= 64 entries -> ~200 operations, zero qsort/heap). */
        uint32_t pos = n;
        while (pos > 0u && seq_comes_before(&cur, &order_out[pos - 1u])) {
            order_out[pos] = order_out[pos - 1u];
            pos--;
        }
        order_out[pos] = cur;
        n++;
    }
    return n;
}

int ktrace_export_kev(const struct tether_ktrace_kevmeta *km,
                      const struct tether_ktrace_preamble *preamble,
                      const struct tether_qnx_tracebuf *bank_bufs,
                      uint32_t num_bank_bufs,
                      ktrace_write_fn write_fn,
                      void *write_ctx,
                      uint32_t *buffers_out,
                      uint64_t *events_out)
{
    if (km == NULL || bank_bufs == NULL || write_fn == NULL || num_bank_bufs == 0u) {
        return -EINVAL;
    }

    char hdr_ascii[1024];
    int hlen = ktrace_format_kev_header(km, hdr_ascii, sizeof hdr_ascii);
    if (hlen < 0) {
        return hlen;
    }

    int rc = write_fn(write_ctx, hdr_ascii, (size_t)hlen);
    if (rc != 0) {
        return rc;
    }
    /* Exact next byte after TRACE_HEADER_END:: MUST be raw _syspage_ptr image. */
    rc = write_fn(write_ctx, km->syspage_raw, (size_t)km->syspage_len);
    if (rc != 0) {
        return rc;
    }

    struct buf_order_entry order[TETHER_QNX_BUFS_PER_BANK];
    uint32_t n_bank = collect_sorted_bank_bufs(bank_bufs, num_bank_bufs,
                                               order, TETHER_QNX_BUFS_PER_BANK);

    uint64_t min_bank_tsc[TETHER_KTRACE_MAX_CPUS];
    uint8_t  have_cpu_bank[TETHER_KTRACE_MAX_CPUS];
    memset(min_bank_tsc, 0, sizeof min_bank_tsc);
    memset(have_cpu_bank, 0, sizeof have_cpu_bank);
    for (uint32_t i = 0u; i < n_bank; i++) {
        uint32_t c = order[i].cpu;
        if (c < TETHER_KTRACE_MAX_CPUS) {
            if (!have_cpu_bank[c] || order[i].first_tsc < min_bank_tsc[c]) {
                min_bank_tsc[c] = order[i].first_tsc;
                have_cpu_bank[c] = 1u;
            }
        }
    }

    struct tether_qnx_traceevent sealed[TETHER_QNX_TRACELEMENTS];
    uint32_t total_bufs = 0u;
    uint64_t total_evs = 0u;

    /* Emit deduplicated boot-preamble buffers first (preserves boot PROCCREATE_NAME across wraps). */
    uint64_t earliest_tsc = 0u;
    for (uint32_t i = 0u; i < n_bank; i++) {
        if (earliest_tsc == 0u || order[i].first_tsc < earliest_tsc) {
            earliest_tsc = order[i].first_tsc;
        }
    }

    if (preamble != NULL && preamble->magic == TETHER_KTRACE_PREAMBLE_MAGIC && preamble->valid == 1u) {
        uint32_t nb = preamble->num_boot_bufs;
        if (nb > TETHER_KTRACE_PREAMBLE_BUFS) {
            nb = TETHER_KTRACE_PREAMBLE_BUFS;
        }
        for (uint32_t b = 0u; b < nb; b++) {
            struct ktrace_buf_info binfo;
            uint32_t nev = ktrace_seal_tracebuf(&preamble->boot_bufs[b], sealed, &binfo);
            if (nev == 0u) {
                continue;
            }
            if (earliest_tsc == 0u || binfo.first_tsc < earliest_tsc) {
                earliest_tsc = binfo.first_tsc;
            }
            int dup = 0;
            for (uint32_t j = 0u; j < n_bank; j++) {
                if (order[j].cpu == binfo.cpu && order[j].seq == binfo.seq_buff_num) {
                    dup = 1;
                    break;
                }
            }
            if (dup) {
                continue;
            }
            if (binfo.cpu < TETHER_KTRACE_MAX_CPUS && have_cpu_bank[binfo.cpu] &&
                binfo.last_tsc > min_bank_tsc[binfo.cpu]) {
                continue;
            }
            rc = write_fn(write_ctx, sealed, (size_t)nev * sizeof(struct tether_qnx_traceevent));
            if (rc != 0) {
                return rc;
            }
            total_bufs++;
            total_evs += (uint64_t)nev;
        }

        /*
         * Synthesize one compact PROCCREATE_NAME directory buffer from the live BAR2 PID roster
         * (populated via /proc/<pid>/exefile + PROCMGR_EVENT_PROCESS_CREATE) so traceprinter and
         * QNX System Profiler resolve post-boot daemons (kicker, flightctl, ham) across arbitrary
         * 1.0 MiB ring wraps.
         */
        uint32_t d_idx = 0u;
        uint32_t d_lsb = (uint32_t)(earliest_tsc & 0xffffffffu);
        uint32_t d_msb = (uint32_t)(earliest_tsc >> 32);
        sealed[d_idx].header = TETHER_QNX_STRUCT_S | (TETHER_QNX_CLASS_CONTROL << 10) |
                               TETHER_QNX_CONTROL_TIME;
        sealed[d_idx].data[0] = d_lsb;
        sealed[d_idx].data[1] = d_msb;
        sealed[d_idx].data[2] = 0u;
        d_idx++;

        sealed[d_idx].header = TETHER_QNX_STRUCT_S | (TETHER_QNX_CLASS_CONTROL << 10) |
                               TETHER_QNX_CONTROL_BUFFER;
        sealed[d_idx].data[0] = d_lsb;
        sealed[d_idx].data[1] = 0u;
        sealed[d_idx].data[2] = 0u;
        d_idx++;

        uint32_t emitted_pids = 0u;
        for (uint32_t p = 0u; p < TETHER_KTRACE_PID_MAX; p++) {
            int32_t pid = preamble->pids[p].pid;
            if (pid <= 1 || preamble->pids[p].name[0] == '\0') {
                continue;
            }
            char clean[TETHER_KTRACE_NAME_LEN];
            extract_basename(preamble->pids[p].name, clean);
            if (clean[0] == '\0') {
                continue;
            }
            size_t slen = strlen(clean) + 1u;
            uint32_t nchunks = (uint32_t)((slen + 7u) / 8u);
            if (nchunks == 0u) {
                nchunks = 1u;
            }
            if (d_idx + 1u + nchunks + 1u > TETHER_QNX_TRACELEMENTS) {
                break;
            }
            uint8_t padded[32];
            memset(padded, 0, sizeof padded);
            memcpy(padded, clean, slen);

            sealed[d_idx].header = TETHER_QNX_STRUCT_CB | (TETHER_QNX_CLASS_PR_TH << 10) |
                                   TETHER_QNX_PR_CREATE_NAME;
            sealed[d_idx].data[0] = d_lsb;
            sealed[d_idx].data[1] = (uint32_t)(preamble->pids[p].ppid > 0 ? preamble->pids[p].ppid : 1);
            sealed[d_idx].data[2] = (uint32_t)pid;
            d_idx++;

            for (uint32_t ck = 0u; ck < nchunks; ck++) {
                uint32_t st_bits = (ck + 1u == nchunks) ? TETHER_QNX_STRUCT_CE : TETHER_QNX_STRUCT_CC;
                uint32_t w0 = 0u;
                uint32_t w1 = 0u;
                memcpy(&w0, padded + ck * 8u, 4u);
                memcpy(&w1, padded + ck * 8u + 4u, 4u);
                sealed[d_idx].header = st_bits | (TETHER_QNX_CLASS_PR_TH << 10) |
                                       TETHER_QNX_PR_CREATE_NAME;
                sealed[d_idx].data[0] = d_lsb;
                sealed[d_idx].data[1] = w0;
                sealed[d_idx].data[2] = w1;
                d_idx++;
            }
            emitted_pids++;
        }

        if (emitted_pids > 0u) {
            sealed[d_idx].header = TETHER_QNX_STRUCT_S | (TETHER_QNX_CLASS_CONTROL << 10) |
                                   TETHER_QNX_CONTROL_BUFFER_END;
            sealed[d_idx].data[0] = d_lsb;
            sealed[d_idx].data[1] = TETHER_QNX_TRACECOOKIE;
            sealed[d_idx].data[2] = TETHER_QNX_TRACECOOKIE;
            d_idx++;
            sealed[1].data[2] = d_idx;

            rc = write_fn(write_ctx, sealed, (size_t)d_idx * sizeof(struct tether_qnx_traceevent));
            if (rc != 0) {
                return rc;
            }
            total_bufs++;
            total_evs += (uint64_t)d_idx;
        }
    }

    for (uint32_t i = 0u; i < n_bank; i++) {
        struct ktrace_buf_info info;
        uint32_t nev = ktrace_seal_tracebuf(&bank_bufs[order[i].idx], sealed, &info);
        if (nev == 0u) {
            continue;
        }
        rc = write_fn(write_ctx, sealed, (size_t)nev * sizeof(struct tether_qnx_traceevent));
        if (rc != 0) {
            return rc;
        }
        total_bufs++;
        total_evs += (uint64_t)nev;
    }

    if (buffers_out != NULL) {
        *buffers_out = total_bufs;
    }
    if (events_out != NULL) {
        *events_out = total_evs;
    }
    return 0;
}

/* ---- Forensic root-cause state machine ---- */

struct tracked_thread {
    int32_t  pid;
    int32_t  tid;
    uint32_t prio;
    uint32_t policy;
    uint8_t  in_ready;
    uint8_t  reserved[3];
    uint64_t ready_since_tsc;
    uint64_t max_ready_wait_tsc;
    uint64_t win_run_cycles[TETHER_KTRACE_MAX_CPUS];
};

struct cpu_run_state {
    int32_t  pid;
    int32_t  tid;
    uint32_t prio;
    uint32_t policy;
    uint64_t since_tsc;
};

struct watchdog_forensic_ctx {
    struct tether_ktrace_pid_entry pids[TETHER_KTRACE_PID_MAX];
    uint32_t                       pid_count;
    struct tracked_thread          threads[KTRACE_THREAD_TRACK_MAX];
    uint32_t                       thread_count;
    struct cpu_run_state           cpu_run[TETHER_KTRACE_MAX_CPUS];

    uint64_t win_start_tsc;
    uint64_t min_tsc;
    uint64_t max_tsc;

    /* KD-01 signal / supervisor death tracking. */
    int      kicker_killed;
    int32_t  kill_sender_pid;
    int32_t  kicker_victim_pid;
    uint32_t kill_signo;
    uint64_t kill_tsc;
    uint32_t flightctl_frames_after_kill;

    /* Restart storm tracking. */
    uint32_t flightctl_deaths;
    uint32_t flightctl_pid_count;
    int32_t  flightctl_pids[TETHER_AUTOPSY_RESPAWN_PIDS_MAX];
};

static int is_flightctl_name(const char *name)
{
    return name != NULL && (strcmp(name, "flightctl") == 0 || strcmp(name, "flightctl-ai") == 0);
}

static int is_kicker_name(const char *name)
{
    return name != NULL && strcmp(name, "kicker") == 0;
}

static int is_idle_thread(const struct tether_ktrace_pid_entry *pids, int32_t pid, uint32_t prio)
{
    (void)pids;
    if (pid <= 1 || prio == 0u) {
        return 1;
    }
    return 0;
}

static void record_flightctl_pid(struct watchdog_forensic_ctx *fx, int32_t pid)
{
    if (pid <= 0) {
        return;
    }
    for (uint32_t i = 0u; i < fx->flightctl_pid_count; i++) {
        if (fx->flightctl_pids[i] == pid) {
            return;
        }
    }
    if (fx->flightctl_pid_count < TETHER_AUTOPSY_RESPAWN_PIDS_MAX) {
        fx->flightctl_pids[fx->flightctl_pid_count++] = pid;
    }
}

static struct tracked_thread *get_tracked_thread(struct watchdog_forensic_ctx *fx,
                                                 int32_t pid, int32_t tid,
                                                 uint32_t prio, uint32_t policy)
{
    if (pid <= 0 || tid <= 0) {
        return NULL;
    }
    for (uint32_t i = 0u; i < fx->thread_count; i++) {
        if (fx->threads[i].pid == pid && fx->threads[i].tid == tid) {
            if (prio > 0u) {
                fx->threads[i].prio = prio;
            }
            if (policy > 0u) {
                fx->threads[i].policy = policy;
            }
            return &fx->threads[i];
        }
    }
    uint32_t slot = fx->thread_count;
    if (slot >= KTRACE_THREAD_TRACK_MAX) {
        /* Replace lowest-priority non-pinned entry if full. */
        slot = KTRACE_THREAD_TRACK_MAX - 1u;
        for (uint32_t i = 0u; i < KTRACE_THREAD_TRACK_MAX; i++) {
            const char *nm = ktrace_pid_lookup(fx->pids, fx->threads[i].pid);
            if (!is_pinned_daemon_name(nm) && fx->threads[i].prio < prio) {
                slot = i;
                break;
            }
        }
        memset(&fx->threads[slot], 0, sizeof fx->threads[slot]);
    } else {
        fx->thread_count++;
    }
    fx->threads[slot].pid = pid;
    fx->threads[slot].tid = tid;
    fx->threads[slot].prio = prio;
    fx->threads[slot].policy = policy;
    return &fx->threads[slot];
}

static void credit_cpu_slice(struct watchdog_forensic_ctx *fx, uint32_t cpu, uint64_t end_tsc)
{
    if (cpu >= TETHER_KTRACE_MAX_CPUS) {
        return;
    }
    struct cpu_run_state *rs = &fx->cpu_run[cpu];
    if (rs->pid <= 0 || end_tsc <= rs->since_tsc) {
        return;
    }
    if (end_tsc > fx->win_start_tsc) {
        uint64_t lo = (rs->since_tsc > fx->win_start_tsc) ? rs->since_tsc : fx->win_start_tsc;
        if (end_tsc > lo) {
            struct tracked_thread *tt = get_tracked_thread(fx, rs->pid, rs->tid, rs->prio, rs->policy);
            if (tt != NULL) {
                tt->win_run_cycles[cpu] += (end_tsc - lo);
            }
        }
    }
}

static void handle_forensic_event(struct watchdog_forensic_ctx *fx,
                                  uint32_t cpu, uint32_t cls, uint32_t code,
                                  uint64_t tsc, const uint32_t *words, uint32_t nwords)
{
    if (cpu >= TETHER_KTRACE_MAX_CPUS) {
        return;
    }

    if (cls == TETHER_QNX_CLASS_PR_TH) {
        if (code == TETHER_QNX_PR_CREATE_NAME && nwords >= 3u) {
            int32_t ppid = (int32_t)words[0];
            int32_t pid = (int32_t)words[1];
            char namebuf[192];
            size_t nbytes = (size_t)(nwords - 2u) * sizeof(uint32_t);
            if (nbytes >= sizeof namebuf) {
                nbytes = sizeof(namebuf) - 1u;
            }
            memcpy(namebuf, &words[2], nbytes);
            namebuf[nbytes] = '\0';
            ktrace_pid_upsert(fx->pids, &fx->pid_count, pid, ppid, namebuf);
            if (is_flightctl_name(ktrace_pid_lookup(fx->pids, pid))) {
                record_flightctl_pid(fx, pid);
            }
            return;
        }
        if (code == TETHER_QNX_PR_CREATE && nwords >= 2u) {
            int32_t ppid = (int32_t)words[0];
            int32_t pid = (int32_t)words[1];
            const char *existing = ktrace_pid_lookup(fx->pids, pid);
            if (existing != NULL && is_flightctl_name(existing)) {
                record_flightctl_pid(fx, pid);
            }
            (void)ppid;
            return;
        }
        if (code == TETHER_QNX_PR_DESTROY && nwords >= 2u) {
            int32_t pid = (int32_t)words[1];
            const char *nm = ktrace_pid_lookup(fx->pids, pid);
            if (is_flightctl_name(nm)) {
                record_flightctl_pid(fx, pid);
                fx->flightctl_deaths++;
            } else if (is_kicker_name(nm)) {
                if (!fx->kicker_killed) {
                    fx->kicker_killed = 1;
                    fx->kicker_victim_pid = pid;
                    fx->kill_tsc = tsc;
                }
            }
            return;
        }
        if (code <= TETHER_QNX_TH_MAX_STATE && nwords >= 2u) {
            int32_t pid = (int32_t)words[0];
            int32_t tid = (int32_t)words[1];
            uint32_t prio = (nwords >= 3u) ? words[2] : 0u;
            uint32_t policy = (nwords >= 4u) ? words[3] : 0u;
            const char *nm = ktrace_pid_lookup(fx->pids, pid);
            if (is_flightctl_name(nm)) {
                record_flightctl_pid(fx, pid);
            }

            struct tracked_thread *tt = get_tracked_thread(fx, pid, tid, prio, policy);

            if (code == TETHER_QNX_TH_RUNNING) {
                credit_cpu_slice(fx, cpu, tsc);
                fx->cpu_run[cpu].pid = pid;
                fx->cpu_run[cpu].tid = tid;
                fx->cpu_run[cpu].prio = (tt != NULL) ? tt->prio : prio;
                fx->cpu_run[cpu].policy = (tt != NULL) ? tt->policy : policy;
                fx->cpu_run[cpu].since_tsc = tsc;

                if (tt != NULL && tt->in_ready && tsc >= tt->ready_since_tsc) {
                    uint64_t w = tsc - tt->ready_since_tsc;
                    if (w > tt->max_ready_wait_tsc) {
                        tt->max_ready_wait_tsc = w;
                    }
                    tt->in_ready = 0u;
                }
                if (fx->kicker_killed && tsc > fx->kill_tsc && is_flightctl_name(nm)) {
                    fx->flightctl_frames_after_kill++;
                }
            } else {
                if (fx->cpu_run[cpu].pid == pid && fx->cpu_run[cpu].tid == tid) {
                    credit_cpu_slice(fx, cpu, tsc);
                    fx->cpu_run[cpu].pid = 0;
                    fx->cpu_run[cpu].tid = 0;
                }
                if (code == TETHER_QNX_TH_READY && tt != NULL) {
                    if (!tt->in_ready) {
                        tt->in_ready = 1u;
                        tt->ready_since_tsc = tsc;
                    }
                } else if ((code == TETHER_QNX_TH_DEAD || code == TETHER_QNX_TH_DESTROY) && tt != NULL) {
                    tt->in_ready = 0u;
                    if (is_kicker_name(nm) && !fx->kicker_killed) {
                        fx->kicker_killed = 1;
                        fx->kicker_victim_pid = pid;
                        fx->kill_tsc = tsc;
                    }
                } else if (tt != NULL) {
                    tt->in_ready = 0u;
                }
            }
            return;
        }
    }

    if (cls == TETHER_QNX_CLASS_KERCALL) {
        uint32_t base_call = code & (~TETHER_QNX_KERCALL64_BIT);
        if (base_call == TETHER_QNX_KER_SIGNAL_KILL || base_call == TETHER_QNX_KER_SIGNAL_KILL_SIGVAL) {
            int32_t target_pid = 0;
            uint32_t signo = 0u;
            if (nwords >= 4u) {
                /* Wide SignalKill: [0]=nd, [1]=pid, [2]=tid, [3]=signo */
                target_pid = (int32_t)words[1];
                signo = words[3];
            } else if (nwords >= 2u) {
                /* Fast SignalKill fallback: [0]=pid, [1]=signo */
                target_pid = (int32_t)words[0];
                signo = words[1];
            }
            const char *vname = ktrace_pid_lookup(fx->pids, target_pid);
            if (target_pid > 0 && is_kicker_name(vname) && signo != 0u) {
                fx->kicker_killed = 1;
                fx->kicker_victim_pid = target_pid;
                fx->kill_signo = signo;
                fx->kill_sender_pid = fx->cpu_run[cpu].pid;
                fx->kill_tsc = tsc;
            }
        }
        return;
    }

    if (cls == TETHER_QNX_CLASS_COMM && code == TETHER_QNX_COMM_SIGNAL && nwords >= 2u) {
        int32_t target_pid = (int32_t)words[0];
        uint32_t signo = words[1];
        int32_t sender_pid = (nwords >= 5u && (int32_t)words[4] > 0)
                             ? (int32_t)words[4] : fx->cpu_run[cpu].pid;
        const char *vname = ktrace_pid_lookup(fx->pids, target_pid);
        if (target_pid > 0 && is_kicker_name(vname) &&
            (signo == 9u || signo == 15u || signo == 6u || signo == 11u)) {
            fx->kicker_killed = 1;
            fx->kicker_victim_pid = target_pid;
            fx->kill_signo = signo;
            if (sender_pid > 0) {
                fx->kill_sender_pid = sender_pid;
            }
            if (fx->kill_tsc == 0u || tsc < fx->kill_tsc) {
                fx->kill_tsc = tsc;
            }
        }
        return;
    }

    if (cls == TETHER_QNX_CLASS_USER && code == TETHER_QNX_USER_PUT_CMD) {
        if (fx->kicker_killed && tsc > fx->kill_tsc) {
            fx->flightctl_frames_after_kill++;
        }
    }
}

static void walk_sealed_events(const struct tether_qnx_traceevent *evs, uint32_t nev,
                               struct watchdog_forensic_ctx *fx)
{
    uint64_t msb = 0u;
    int in_cb = 0;
    uint32_t cb_hdr = 0u;
    uint64_t cb_tsc = 0u;
    uint32_t cb_words[KTRACE_COMBINE_MAX_WORDS];
    uint32_t cb_nwords = 0u;

    for (uint32_t i = 0u; i < nev; i++) {
        uint32_t h = evs[i].header;
        uint32_t st = KTRACE_EV_STRUCT(h);
        uint32_t cls = KTRACE_EV_CLASS(h);
        uint32_t code = KTRACE_EV_CODE(h);
        uint32_t cpu = KTRACE_EV_CPU(h);

        if (st == TETHER_QNX_STRUCT_S) {
            in_cb = 0;
            if (cls == TETHER_QNX_CLASS_CONTROL && code == TETHER_QNX_CONTROL_TIME) {
                msb = ((uint64_t)evs[i].data[1]) << 32;
                continue;
            }
            if (cls == TETHER_QNX_CLASS_CONTROL) {
                continue;
            }
            uint64_t tsc = msb | (uint64_t)evs[i].data[0];
            uint32_t w[2] = { evs[i].data[1], evs[i].data[2] };
            handle_forensic_event(fx, cpu, cls, code, tsc, w, 2u);
        } else if (st == TETHER_QNX_STRUCT_CB) {
            in_cb = 1;
            cb_hdr = h;
            cb_tsc = msb | (uint64_t)evs[i].data[0];
            cb_words[0] = evs[i].data[1];
            cb_words[1] = evs[i].data[2];
            cb_nwords = 2u;
        } else if (in_cb && (st == TETHER_QNX_STRUCT_CC || st == TETHER_QNX_STRUCT_CE)) {
            /* In QNX 8.0 traceevent_t, data[0] is ALWAYS timestamp LSB; payload is data[1..2]. */
            for (unsigned k = 1u; k < 3u && cb_nwords < KTRACE_COMBINE_MAX_WORDS; k++) {
                cb_words[cb_nwords++] = evs[i].data[k];
            }
            if (st == TETHER_QNX_STRUCT_CE) {
                handle_forensic_event(fx, KTRACE_EV_CPU(cb_hdr), KTRACE_EV_CLASS(cb_hdr),
                                      KTRACE_EV_CODE(cb_hdr), cb_tsc, cb_words, cb_nwords);
                in_cb = 0;
            }
        }
    }
}

int ktrace_analyze_watchdog(const struct tether_ktrace_hdr *hdr,
                            const struct tether_ktrace_preamble *preamble,
                            const struct tether_qnx_tracebuf *bank_bufs,
                            uint32_t num_bank_bufs,
                            uint32_t bank_idx,
                            uint64_t captured_guest_mono_ns,
                            struct tether_autopsy_report *report_out)
{
    if (hdr == NULL || bank_bufs == NULL || report_out == NULL || num_bank_bufs == 0u) {
        return -EINVAL;
    }

    memset(report_out, 0, sizeof(*report_out));
    report_out->magic = TETHER_AUTOPSY_MAGIC;
    report_out->version = TETHER_AUTOPSY_VERSION;
    report_out->kind = TETHER_AUTOPSY_KIND_WATCHDOG;
    report_out->bank = bank_idx & 1u;
    report_out->num_cpus = (hdr->num_cpus > 0u && hdr->num_cpus <= TETHER_KTRACE_MAX_CPUS)
                           ? hdr->num_cpus : 1u;
    report_out->cycles_per_sec = (hdr->cycles_per_sec > 0u) ? hdr->cycles_per_sec : 1000000000ull;
    report_out->boot_nonce = (preamble != NULL && preamble->magic == TETHER_KTRACE_PREAMBLE_MAGIC &&
                              preamble->boot_nonce != 0u) ? preamble->boot_nonce : hdr->boot_nonce;
    report_out->captured_guest_mono_ns = captured_guest_mono_ns;

    struct buf_order_entry order[TETHER_QNX_BUFS_PER_BANK];
    uint32_t n_bank = collect_sorted_bank_bufs(bank_bufs, num_bank_bufs,
                                               order, TETHER_QNX_BUFS_PER_BANK);
    if (n_bank == 0u) {
        return -ENOENT;
    }

    uint64_t min_tsc = UINT64_MAX;
    uint64_t max_tsc = 0u;
    for (uint32_t i = 0u; i < n_bank; i++) {
        if (order[i].first_tsc < min_tsc) {
            min_tsc = order[i].first_tsc;
        }
        if (order[i].last_tsc > max_tsc) {
            max_tsc = order[i].last_tsc;
        }
    }
    if (min_tsc > max_tsc) {
        min_tsc = max_tsc;
    }

    struct watchdog_forensic_ctx fx;
    memset(&fx, 0, sizeof fx);
    fx.min_tsc = min_tsc;
    fx.max_tsc = max_tsc;

    /* Trailing 1.0 s window before the hardware reset for per-vCPU hog attribution. */
    uint64_t one_sec_cyc = report_out->cycles_per_sec;
    fx.win_start_tsc = (max_tsc > min_tsc + one_sec_cyc) ? (max_tsc - one_sec_cyc) : min_tsc;

    /* Seed frozen boot's PID roster first (never clobbered by post-reboot PIDs), then hdr fallback. */
    if (preamble != NULL && preamble->magic == TETHER_KTRACE_PREAMBLE_MAGIC && preamble->valid == 1u) {
        for (uint32_t i = 0u; i < TETHER_KTRACE_PID_MAX; i++) {
            if (preamble->pids[i].pid > 0 && preamble->pids[i].name[0] != '\0') {
                ktrace_pid_upsert(fx.pids, &fx.pid_count, preamble->pids[i].pid,
                                  preamble->pids[i].ppid, preamble->pids[i].name);
                const char *nm = ktrace_pid_lookup(fx.pids, preamble->pids[i].pid);
                if (is_flightctl_name(nm)) {
                    record_flightctl_pid(&fx, preamble->pids[i].pid);
                }
            }
        }
    } else {
        for (uint32_t i = 0u; i < TETHER_KTRACE_PID_MAX; i++) {
            if (hdr->pids[i].pid > 0 && hdr->pids[i].name[0] != '\0') {
                ktrace_pid_upsert(fx.pids, &fx.pid_count, hdr->pids[i].pid,
                                  hdr->pids[i].ppid, hdr->pids[i].name);
                const char *nm = ktrace_pid_lookup(fx.pids, hdr->pids[i].pid);
                if (is_flightctl_name(nm)) {
                    record_flightctl_pid(&fx, hdr->pids[i].pid);
                }
            }
        }
    }

    struct tether_qnx_traceevent sealed[TETHER_QNX_TRACELEMENTS];
    uint64_t total_evs = 0u;

    /* Walk boot preamble first for initial PROCCREATE_NAME / THCREATE records. */
    if (preamble != NULL && preamble->magic == TETHER_KTRACE_PREAMBLE_MAGIC && preamble->valid == 1u) {
        uint32_t nb = preamble->num_boot_bufs;
        if (nb > TETHER_KTRACE_PREAMBLE_BUFS) {
            nb = TETHER_KTRACE_PREAMBLE_BUFS;
        }
        for (uint32_t b = 0u; b < nb; b++) {
            struct ktrace_buf_info binfo;
            uint32_t nev = ktrace_seal_tracebuf(&preamble->boot_bufs[b], sealed, &binfo);
            if (nev > 0u) {
                walk_sealed_events(sealed, nev, &fx);
            }
        }
    }

    for (uint32_t i = 0u; i < n_bank; i++) {
        struct ktrace_buf_info info;
        uint32_t nev = ktrace_seal_tracebuf(&bank_bufs[order[i].idx], sealed, &info);
        if (nev == 0u) {
            continue;
        }
        total_evs += (uint64_t)nev;
        walk_sealed_events(sealed, nev, &fx);
    }

    /* Flush in-flight running threads and ready-starved victims up to max_tsc (moment of reset!). */
    for (uint32_t c = 0u; c < report_out->num_cpus; c++) {
        credit_cpu_slice(&fx, c, max_tsc);
    }
    for (uint32_t i = 0u; i < fx.thread_count; i++) {
        if (fx.threads[i].in_ready && max_tsc > fx.threads[i].ready_since_tsc) {
            uint64_t w = max_tsc - fx.threads[i].ready_since_tsc;
            if (w > fx.threads[i].max_ready_wait_tsc) {
                fx.threads[i].max_ready_wait_tsc = w;
            }
        }
    }

    report_out->valid = 1u;
    report_out->buffers_sealed = n_bank;
    report_out->total_events = total_evs;
    report_out->span_cycles = max_tsc - min_tsc;
    report_out->span_ns = cycles_to_ns(report_out->span_cycles, report_out->cycles_per_sec);

    /* Find top non-idle CPU hog across vCPUs in [win_start_tsc, max_tsc] and starved kicker/flightctl. */
    uint64_t win_cycles = (max_tsc > fx.win_start_tsc) ? (max_tsc - fx.win_start_tsc) : 1u;
    int hog_idx = -1;
    uint64_t hog_total_cyc = 0u;
    uint64_t hog_self_cyc = 0u;
    int starved_idx = -1;
    uint64_t starved_wait_cyc = 0u;

    for (uint32_t i = 0u; i < fx.thread_count; i++) {
        const struct tracked_thread *tt = &fx.threads[i];
        const char *nm = ktrace_pid_lookup(fx.pids, tt->pid);

        if ((is_kicker_name(nm) || is_flightctl_name(nm)) && tt->max_ready_wait_tsc > starved_wait_cyc) {
            /* Prefer kicker as the primary watchdog-kicking victim when both are starved. */
            if (starved_idx < 0 || is_kicker_name(nm) ||
                !is_kicker_name(ktrace_pid_lookup(fx.pids, fx.threads[starved_idx].pid))) {
                starved_idx = (int)i;
                starved_wait_cyc = tt->max_ready_wait_tsc;
            }
        }

        if (is_idle_thread(fx.pids, tt->pid, tt->prio)) {
            continue;
        }
        uint64_t sum_cyc = 0u;
        for (uint32_t c = 0u; c < report_out->num_cpus; c++) {
            sum_cyc += tt->win_run_cycles[c];
        }
        /* Group sibling worker threads of the same hog process (e.g. dual-vCPU seu-inject stall). */
        uint64_t proc_cyc = 0u;
        for (uint32_t j = 0u; j < fx.thread_count; j++) {
            if (fx.threads[j].pid == tt->pid && !is_idle_thread(fx.pids, fx.threads[j].pid, fx.threads[j].prio)) {
                for (uint32_t c = 0u; c < report_out->num_cpus; c++) {
                    proc_cyc += fx.threads[j].win_run_cycles[c];
                }
            }
        }
        if (proc_cyc > hog_total_cyc ||
            (proc_cyc == hog_total_cyc && proc_cyc > 0u &&
             (hog_idx < 0 || sum_cyc > hog_self_cyc ||
              (sum_cyc == hog_self_cyc && tt->prio > fx.threads[hog_idx].prio)))) {
            hog_total_cyc = proc_cyc;
            hog_self_cyc = sum_cyc;
            hog_idx = (int)i;
        }
    }

    uint32_t max_cpu_hog_pm = 0u;
    if (hog_idx >= 0) {
        int32_t hpid = fx.threads[hog_idx].pid;
        for (uint32_t c = 0u; c < report_out->num_cpus; c++) {
            uint64_t c_cyc = 0u;
            for (uint32_t j = 0u; j < fx.thread_count; j++) {
                if (fx.threads[j].pid == hpid && !is_idle_thread(fx.pids, fx.threads[j].pid, fx.threads[j].prio)) {
                    c_cyc += fx.threads[j].win_run_cycles[c];
                }
            }
            uint64_t pm = (c_cyc * 1000ull) / win_cycles;
            if (pm > 1000ull) {
                pm = 1000ull;
            }
            report_out->cpu_hog_permille[c] = (uint32_t)pm;
            if ((uint32_t)pm > max_cpu_hog_pm) {
                max_cpu_hog_pm = (uint32_t)pm;
            }
        }
    }

    uint64_t starved_ns = cycles_to_ns(starved_wait_cyc, report_out->cycles_per_sec);

    /* Rule 1: VCPU_STARVATION (STALL-01) — high-prio hog (>= 70% vCPU) starving kicker/flightctl. */
    if (hog_idx >= 0 && max_cpu_hog_pm >= 700u &&
        (fx.threads[hog_idx].prio > 45u || starved_ns >= 100000000ull)) {
        const struct tracked_thread *hog = &fx.threads[hog_idx];
        const char *hname = ktrace_pid_lookup(fx.pids, hog->pid);
        report_out->verdict = TETHER_VERDICT_VCPU_STARVATION;
        report_out->culprit_pid = hog->pid;
        report_out->culprit_tid = hog->tid;
        report_out->culprit_prio = hog->prio;
        report_out->culprit_policy = hog->policy;
        extract_basename(hname != NULL ? hname : "unknown", report_out->culprit_name);

        if (starved_idx >= 0) {
            const struct tracked_thread *vic = &fx.threads[starved_idx];
            const char *vname = ktrace_pid_lookup(fx.pids, vic->pid);
            report_out->victim_pid = vic->pid;
            report_out->victim_tid = vic->tid;
            report_out->victim_prio = vic->prio;
            extract_basename(vname != NULL ? vname : "kicker", report_out->victim_name);
            report_out->victim_ready_starved_ns = starved_ns;
        }
        (void)snprintf(report_out->summary, sizeof report_out->summary,
                       "VCPU_STARVATION: %s (pid=%d prio=%u) hogged vCPU0=%u/vCPU1=%u permille; "
                       "%s ready-starved %.1f ms",
                       report_out->culprit_name, (int)report_out->culprit_pid,
                       (unsigned)report_out->culprit_prio,
                       (unsigned)report_out->cpu_hog_permille[0],
                       (unsigned)report_out->cpu_hog_permille[1],
                       report_out->victim_name[0] ? report_out->victim_name : "kicker",
                       (double)report_out->victim_ready_starved_ns / 1e6);
        return 0;
    }

    /* Rule 2: SUPERVISOR_KILLED (KD-01) — fatal signal / kill of kicker before watchdog bite. */
    if (fx.kicker_killed) {
        const char *sname = ktrace_pid_lookup(fx.pids, fx.kill_sender_pid);
        const char *vname = ktrace_pid_lookup(fx.pids, fx.kicker_victim_pid);
        report_out->verdict = TETHER_VERDICT_SUPERVISOR_KILLED;
        report_out->culprit_pid = fx.kill_sender_pid;
        extract_basename(sname != NULL ? sname : "signal", report_out->culprit_name);
        report_out->victim_pid = fx.kicker_victim_pid;
        report_out->signal_num = (fx.kill_signo != 0u) ? fx.kill_signo : 9u;
        extract_basename(vname != NULL ? vname : "kicker", report_out->victim_name);
        report_out->kill_to_bite_ns = (max_tsc > fx.kill_tsc)
                                      ? cycles_to_ns(max_tsc - fx.kill_tsc, report_out->cycles_per_sec)
                                      : 0u;
        report_out->flightctl_frames_after_kill = fx.flightctl_frames_after_kill;
        (void)snprintf(report_out->summary, sizeof report_out->summary,
                       "SUPERVISOR_KILLED: %s (pid=%d) sent sig=%u to %s (pid=%d) %.1f ms before bite "
                       "(flightctl active=%u events)",
                       report_out->culprit_name, (int)report_out->culprit_pid,
                       (unsigned)report_out->signal_num, report_out->victim_name,
                       (int)report_out->victim_pid,
                       (double)report_out->kill_to_bite_ns / 1e6,
                       (unsigned)report_out->flightctl_frames_after_kill);
        return 0;
    }

    /* Rule 3: RESTART_STORM (too_many_recoveries) — repeated flightctl crashes/respawns. */
    uint32_t storm_n = (fx.flightctl_deaths >= fx.flightctl_pid_count)
                       ? fx.flightctl_deaths
                       : (fx.flightctl_pid_count > 0u ? fx.flightctl_pid_count - 1u : 0u);
    if (storm_n >= 3u || fx.flightctl_pid_count >= 4u) {
        report_out->verdict = TETHER_VERDICT_RESTART_STORM;
        report_out->respawn_count = (storm_n >= 3u) ? storm_n : fx.flightctl_pid_count;
        for (uint32_t i = 0u; i < fx.flightctl_pid_count && i < TETHER_AUTOPSY_RESPAWN_PIDS_MAX; i++) {
            report_out->respawn_pids[i] = fx.flightctl_pids[i];
        }
        report_out->victim_pid = (fx.flightctl_pid_count > 0u)
                                 ? fx.flightctl_pids[fx.flightctl_pid_count - 1u] : 0;
        extract_basename("flightctl", report_out->victim_name);
        extract_basename("flightctl", report_out->culprit_name);
        report_out->culprit_pid = report_out->victim_pid;
        (void)snprintf(report_out->summary, sizeof report_out->summary,
                       "RESTART_STORM: flightctl respawned/died %u times (%u distinct PIDs) -> "
                       "kicker withheld kicks",
                       (unsigned)report_out->respawn_count,
                       (unsigned)fx.flightctl_pid_count);
        return 0;
    }

    report_out->verdict = TETHER_VERDICT_UNKNOWN_RESET;
    (void)snprintf(report_out->summary, sizeof report_out->summary,
                   "UNKNOWN_RESET: sealed %u Ring-0 buffers (%" PRIu64 " events, %.1f ms span)",
                   (unsigned)n_bank, total_evs, (double)report_out->span_ns / 1e6);
    return 0;
}

int ktrace_analyze_pause(const struct tether_ktrace_hdr *hdr,
                         const struct tether_ktrace_preamble *preamble,
                         const struct tether_qnx_tracebuf *bank_bufs,
                         uint32_t num_bank_bufs,
                         uint32_t bank_idx,
                         uint64_t trigger_tick_late_ns,
                         uint64_t window_ns,
                         uint32_t max_bufs_per_cpu,
                         uint64_t captured_guest_mono_ns,
                         struct tether_autopsy_report *report_out)
{
    if (hdr == NULL || bank_bufs == NULL || report_out == NULL || num_bank_bufs == 0u) {
        return -EINVAL;
    }

    memset(report_out, 0, sizeof(*report_out));
    report_out->magic = TETHER_AUTOPSY_MAGIC;
    report_out->version = TETHER_AUTOPSY_VERSION;
    report_out->kind = TETHER_AUTOPSY_KIND_PAUSE;
    report_out->bank = bank_idx & 1u;
    report_out->num_cpus = (hdr->num_cpus > 0u && hdr->num_cpus <= TETHER_KTRACE_MAX_CPUS)
                           ? hdr->num_cpus : 1u;
    report_out->cycles_per_sec = (hdr->cycles_per_sec > 0u) ? hdr->cycles_per_sec : 1000000000ull;
    report_out->boot_nonce = hdr->boot_nonce;
    report_out->captured_guest_mono_ns = captured_guest_mono_ns;
    report_out->trigger_tick_late_ns = trigger_tick_late_ns;

    uint32_t cap_per_cpu = (max_bufs_per_cpu == 0u || max_bufs_per_cpu > 4u) ? 2u : max_bufs_per_cpu;

    /* Fast O(num_bank_bufs) header scan to pick ONLY the newest cap_per_cpu buffers per vCPU! */
    int32_t  top_idx[TETHER_KTRACE_MAX_CPUS][4];
    uint32_t top_seq[TETHER_KTRACE_MAX_CPUS][4];
    uint32_t top_cnt[TETHER_KTRACE_MAX_CPUS];
    memset(top_cnt, 0, sizeof top_cnt);

    for (uint32_t i = 0u; i < num_bank_bufs; i++) {
        uint32_t h0 = bank_bufs[i].data[0].header;
        if (h0 == 0u) {
            continue;
        }
        uint32_t c = KTRACE_EV_CPU(h0);
        if (c >= report_out->num_cpus) {
            continue;
        }
        uint32_t seq = bank_bufs[i].h.seq_buff_num;
        for (uint32_t k = 0u; k < 3u; k++) {
            uint32_t hk = bank_bufs[i].data[k].header;
            if (hk != 0u && KTRACE_EV_CLASS(hk) == TETHER_QNX_CLASS_CONTROL &&
                KTRACE_EV_CODE(hk) == TETHER_QNX_CONTROL_BUFFER) {
                seq = bank_bufs[i].data[k].data[1];
                break;
            }
        }

        /* Maintain ascending list of up to cap_per_cpu highest seq buffers on CPU c. */
        uint32_t n = top_cnt[c];
        if (n < cap_per_cpu) {
            uint32_t p = n;
            while (p > 0u && (int32_t)(seq - top_seq[c][p - 1u]) < 0) {
                top_seq[c][p] = top_seq[c][p - 1u];
                top_idx[c][p] = top_idx[c][p - 1u];
                p--;
            }
            top_seq[c][p] = seq;
            top_idx[c][p] = (int32_t)i;
            top_cnt[c] = n + 1u;
        } else if ((int32_t)(seq - top_seq[c][0]) > 0) {
            uint32_t p = 0u;
            while (p + 1u < cap_per_cpu && (int32_t)(seq - top_seq[c][p + 1u]) > 0) {
                top_seq[c][p] = top_seq[c][p + 1u];
                top_idx[c][p] = top_idx[c][p + 1u];
                p++;
            }
            top_seq[c][p] = seq;
            top_idx[c][p] = (int32_t)i;
        }
    }

    struct tether_qnx_traceevent sealed_cache[4][TETHER_QNX_TRACELEMENTS];
    struct tether_qnx_traceevent fallback_sealed[TETHER_QNX_TRACELEMENTS];
    uint64_t global_max_tsc = 0u;
    uint64_t global_min_tsc = UINT64_MAX;
    uint32_t total_bufs = 0u;
    uint64_t total_evs = 0u;

    /* Single-seal pass over selected tail buffers (~2-4 buffers total). */
    struct ktrace_buf_info sel_info[TETHER_KTRACE_MAX_CPUS][4];
    uint32_t sel_nev[TETHER_KTRACE_MAX_CPUS][4];
    int32_t  sel_slot[TETHER_KTRACE_MAX_CPUS][4];
    memset(sel_nev, 0, sizeof sel_nev);
    uint32_t cache_used = 0u;

    for (uint32_t c = 0u; c < report_out->num_cpus; c++) {
        for (uint32_t k = 0u; k < top_cnt[c]; k++) {
            struct tether_qnx_traceevent *dst = fallback_sealed;
            sel_slot[c][k] = -1;
            if (cache_used < 4u) {
                dst = sealed_cache[cache_used];
                sel_slot[c][k] = (int32_t)cache_used;
                cache_used++;
            }
            uint32_t nev = ktrace_seal_tracebuf(&bank_bufs[top_idx[c][k]], dst, &sel_info[c][k]);
            sel_nev[c][k] = nev;
            if (nev > 0u) {
                total_bufs++;
                total_evs += (uint64_t)nev;
                if (sel_info[c][k].last_tsc > global_max_tsc) {
                    global_max_tsc = sel_info[c][k].last_tsc;
                }
                if (sel_info[c][k].first_tsc < global_min_tsc) {
                    global_min_tsc = sel_info[c][k].first_tsc;
                }
            }
        }
    }
    if (total_bufs == 0u) {
        return -ENOENT;
    }

    uint64_t eff_win_ns = (window_ns > 0u) ? window_ns : 30000000ull;
    uint64_t win_cyc = ns_to_cycles(eff_win_ns, report_out->cycles_per_sec);
    uint64_t cutoff_tsc = (global_max_tsc > win_cyc) ? (global_max_tsc - win_cyc) : 0u;

    uint64_t max_gap_cyc = 0u;
    uint32_t max_gap_cpu = 0u;
    uint32_t irqs_in_win = 0u;
    uint32_t non_ctrl_in_win = 0u;
    int32_t  preempt_pid = 0;
    int32_t  preempt_tid = 0;
    uint32_t preempt_prio = 0u;

    for (uint32_t c = 0u; c < report_out->num_cpus; c++) {
        int have_prev = 0;
        uint64_t prev_tsc = 0u;
        for (uint32_t k = 0u; k < top_cnt[c]; k++) {
            uint32_t nev = sel_nev[c][k];
            if (nev == 0u) {
                continue;
            }
            const struct tether_qnx_traceevent *sealed = fallback_sealed;
            if (sel_slot[c][k] >= 0) {
                sealed = sealed_cache[sel_slot[c][k]];
            } else {
                struct ktrace_buf_info tmp_info;
                nev = ktrace_seal_tracebuf(&bank_bufs[top_idx[c][k]], fallback_sealed, &tmp_info);
            }
            uint64_t msb = 0u;
            for (uint32_t i = 0u; i < nev; i++) {
                uint32_t h = sealed[i].header;
                uint32_t st = KTRACE_EV_STRUCT(h);
                uint32_t cls = KTRACE_EV_CLASS(h);
                uint32_t code = KTRACE_EV_CODE(h);

                if (st == TETHER_QNX_STRUCT_CC || st == TETHER_QNX_STRUCT_CE) {
                    continue;
                }
                if (cls == TETHER_QNX_CLASS_CONTROL && code == TETHER_QNX_CONTROL_TIME) {
                    msb = ((uint64_t)sealed[i].data[1]) << 32;
                }
                if (cls == TETHER_QNX_CLASS_CONTROL && code == TETHER_QNX_CONTROL_BUFFER_END) {
                    continue;
                }
                uint64_t tsc = msb | (uint64_t)sealed[i].data[0];
                if (tsc < cutoff_tsc) {
                    prev_tsc = tsc;
                    have_prev = 1;
                    continue;
                }
                if (have_prev && tsc > prev_tsc) {
                    uint64_t gap = tsc - prev_tsc;
                    if (gap > max_gap_cyc) {
                        max_gap_cyc = gap;
                        max_gap_cpu = c;
                    }
                }
                prev_tsc = tsc;
                have_prev = 1;

                if (cls != TETHER_QNX_CLASS_CONTROL) {
                    non_ctrl_in_win++;
                }
                if (cls == TETHER_QNX_CLASS_INT ||
                    (cls == TETHER_QNX_CLASS_SYSTEM && code == 0x12u /* _NTO_TRACE_SYS_TIMER */)) {
                    irqs_in_win++;
                }
                if (cls == TETHER_QNX_CLASS_PR_TH && code == TETHER_QNX_TH_RUNNING) {
                    int32_t rpid = (int32_t)sealed[i].data[1];
                    int32_t rtid = (int32_t)sealed[i].data[2];
                    uint32_t rprio = 0u;
                    if (st == TETHER_QNX_STRUCT_CB && i + 1u < nev &&
                        (KTRACE_EV_STRUCT(sealed[i + 1u].header) == TETHER_QNX_STRUCT_CC ||
                         KTRACE_EV_STRUCT(sealed[i + 1u].header) == TETHER_QNX_STRUCT_CE)) {
                        rprio = sealed[i + 1u].data[1];
                    }
                    if (rprio >= preempt_prio && rpid > 1) {
                        preempt_pid = rpid;
                        preempt_tid = rtid;
                        preempt_prio = rprio;
                    }
                }
            }
        }
    }

    uint64_t max_gap_ns = cycles_to_ns(max_gap_cyc, report_out->cycles_per_sec);
    report_out->valid = 1u;
    report_out->buffers_sealed = total_bufs;
    report_out->total_events = total_evs;
    report_out->span_cycles = (global_max_tsc >= global_min_tsc) ? (global_max_tsc - global_min_tsc) : 0u;
    report_out->span_ns = cycles_to_ns(report_out->span_cycles, report_out->cycles_per_sec);
    report_out->max_gap_cycles = max_gap_cyc;
    report_out->max_gap_ns = max_gap_ns;
    report_out->max_gap_cpu = max_gap_cpu;
    report_out->irqs_in_window = irqs_in_win;

    /*
     * PAUSE-01 criterion:
     * Under a live 1 ms QNX tick + 500 Hz bridge, a single-step RDTSC jump >= 3.0 ms (or >= 50%
     * of trigger_tick_late_ns when >= 5 ms) between two adjacent Ring-0 events means 0 guest
     * kernel/IRQ/timer events executed during that RDTSC span => HYPERVISOR_VCPU_STEAL.
     */
    uint64_t steal_thresh_ns = 3000000ull;
    if (trigger_tick_late_ns >= 5000000ull && (trigger_tick_late_ns / 2u) > steal_thresh_ns) {
        steal_thresh_ns = trigger_tick_late_ns / 2u;
    }

    if (max_gap_ns >= steal_thresh_ns) {
        report_out->verdict = TETHER_VERDICT_HYPERVISOR_VCPU_STEAL;
        report_out->events_in_gap = 0u;
        (void)snprintf(report_out->summary, sizeof report_out->summary,
                       "HYPERVISOR_VCPU_STEAL: %.2f ms RDTSC jump on vCPU%u with 0 Ring-0 guest "
                       "events (tick_late=%.2f ms)",
                       (double)max_gap_ns / 1e6, (unsigned)max_gap_cpu,
                       (double)trigger_tick_late_ns / 1e6);
    } else {
        report_out->verdict = TETHER_VERDICT_GUEST_PREEMPTION;
        report_out->events_in_gap = non_ctrl_in_win;
        report_out->culprit_pid = preempt_pid;
        report_out->culprit_tid = preempt_tid;
        report_out->culprit_prio = preempt_prio;
        const char *nm = ktrace_pid_lookup(hdr->pids, preempt_pid);
        if (nm == NULL && preamble != NULL && preamble->magic == TETHER_KTRACE_PREAMBLE_MAGIC) {
            nm = ktrace_pid_lookup(preamble->pids, preempt_pid);
        }
        extract_basename(nm != NULL ? nm : "guest", report_out->culprit_name);
        (void)snprintf(report_out->summary, sizeof report_out->summary,
                       "GUEST_PREEMPTION: max RDTSC gap %.2f ms < steal threshold; %u Ring-0 "
                       "events (%u IRQs) ran (top=%s pid=%d prio=%u)",
                       (double)max_gap_ns / 1e6, (unsigned)non_ctrl_in_win,
                       (unsigned)irqs_in_win, report_out->culprit_name,
                       (int)preempt_pid, (unsigned)preempt_prio);
    }
    return 0;
}

void ktrace_publish_autopsy(struct tether_autopsy_report *dst_slot,
                            const struct tether_autopsy_report *src)
{
    if (dst_slot == NULL || src == NULL) {
        return;
    }
    uint64_t s = __atomic_load_n(&dst_slot->report_seq, __ATOMIC_RELAXED);
    if ((s & 1u) == 0u) {
        s += 1u;
    }
    __atomic_store_n(&dst_slot->report_seq, s, __ATOMIC_RELAXED);
    __atomic_thread_fence(__ATOMIC_RELEASE);

    struct tether_autopsy_report copy = *src;
    copy.magic = TETHER_AUTOPSY_MAGIC;
    copy.version = TETHER_AUTOPSY_VERSION;
    copy.report_seq = s;
    memcpy((uint8_t *)dst_slot + offsetof(struct tether_autopsy_report, valid),
           (const uint8_t *)&copy + offsetof(struct tether_autopsy_report, valid),
           sizeof(copy) - offsetof(struct tether_autopsy_report, valid));
    dst_slot->magic = TETHER_AUTOPSY_MAGIC;
    dst_slot->version = TETHER_AUTOPSY_VERSION;

    __atomic_thread_fence(__ATOMIC_RELEASE);
    __atomic_store_n(&dst_slot->report_seq, s + 1u, __ATOMIC_RELAXED);
}

int ktrace_read_autopsy(const struct tether_autopsy_report *src_slot,
                        struct tether_autopsy_report *dst_out)
{
    if (src_slot == NULL || dst_out == NULL) {
        return -EINVAL;
    }
    for (int i = 0; i < TETHER_SEQ_READ_TRIES; i++) {
        uint64_t s1 = __atomic_load_n(&src_slot->report_seq, __ATOMIC_RELAXED);
        __atomic_thread_fence(__ATOMIC_ACQUIRE);
        if ((s1 & 1u) != 0u) {
            continue;
        }
        memcpy(dst_out, src_slot, sizeof(*dst_out));
        __atomic_thread_fence(__ATOMIC_ACQUIRE);
        uint64_t s2 = __atomic_load_n(&src_slot->report_seq, __ATOMIC_RELAXED);
        if (s1 == s2) {
            if (dst_out->magic != TETHER_AUTOPSY_MAGIC || dst_out->version != TETHER_AUTOPSY_VERSION) {
                return -ENOENT;
            }
            return 0;
        }
    }
    return -EBUSY;
}
