/*
 * abi_tool: host-side helper for host/bridge/test_abi.py. Compiled with the host C compiler
 * against include/tether_bridge.h, so the Python mirror can be checked against the real header.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 *   abi_tool layout       print sizes and offsets as JSON
 *   abi_tool write FILE   write a bridge image with known state/cmd values (via the seqlock)
 *   abi_tool read FILE    read state/cmd from a bridge image (via the seqlock), print JSON
 */
#include <inttypes.h>
#include <stdio.h>
#include <string.h>

#include "tether_bridge.h"

static uint64_t shm_words[TETHER_SHM_MIN / sizeof(uint64_t) + 1];

static int layout(void)
{
    printf("{\"hdr_size\":%zu,\"state_size\":%zu,\"cmd_size\":%zu,\"sync_size\":%zu,"
           "\"evring_size\":%zu,\"shm_min\":%zu,"
           "\"off\":{\"hdr\":%u,\"state\":%u,\"cmd\":%u,\"sync\":%u,\"evring\":%u},"
           "\"hdr\":{\"magic\":%zu,\"version\":%zu,\"host_seq\":%zu,\"guest_seq\":%zu,\"flags\":%zu},"
           "\"state\":{\"sim_time_ns\":%zu,\"pos\":%zu,\"vel\":%zu,\"quat\":%zu,\"omega\":%zu},"
           "\"cmd\":{\"guest_mono_ns\":%zu,\"motor\":%zu,\"heartbeat\":%zu},"
           "\"sync\":{\"guest_mono_ns\":%zu,\"host_echo_ns\":%zu},"
           "\"magic\":%u,\"version\":%u,\"flag_safe_state_req\":%u,\"seq_read_tries\":%d}\n",
           sizeof(struct tether_hdr), sizeof(struct tether_state), sizeof(struct tether_cmd),
           sizeof(struct tether_sync), sizeof(struct tether_evring), (size_t)TETHER_SHM_MIN,
           TETHER_OFF_HDR, TETHER_OFF_STATE, TETHER_OFF_CMD, TETHER_OFF_SYNC, TETHER_OFF_EVRING,
           offsetof(struct tether_hdr, magic), offsetof(struct tether_hdr, version),
           offsetof(struct tether_hdr, host_seq), offsetof(struct tether_hdr, guest_seq),
           offsetof(struct tether_hdr, flags),
           offsetof(struct tether_state, sim_time_ns), offsetof(struct tether_state, pos),
           offsetof(struct tether_state, vel), offsetof(struct tether_state, quat),
           offsetof(struct tether_state, omega),
           offsetof(struct tether_cmd, guest_mono_ns), offsetof(struct tether_cmd, motor),
           offsetof(struct tether_cmd, heartbeat),
           offsetof(struct tether_sync, guest_mono_ns), offsetof(struct tether_sync, host_echo_ns),
           TETHER_MAGIC, TETHER_ABI_VERSION, TETHER_FLAG_SAFE_STATE_REQ, TETHER_SEQ_READ_TRIES);
    return 0;
}

static int write_image(const char *path)
{
    void *base = shm_words;
    struct tether_hdr *h = tether_hdr_at(base);
    memset(base, 0, TETHER_SHM_MIN);
    h->magic = TETHER_MAGIC;
    h->version = TETHER_ABI_VERSION;
    h->flags = TETHER_FLAG_SAFE_STATE_REQ;

    struct tether_state st = { 123456789012ull, { 1.5f, -2.25f, 3.0f }, { 0.5f, 0.25f, -0.125f },
                               { 1.0f, 0.0f, 0.0f, 0.0f }, { 0.0625f, -0.5f, 2.0f }, 0u };
    struct tether_cmd cmd = { 987654321ull, { 0.25f, 0.5f, 0.75f, 1.0f }, 42u, 0u };
    tether_seq_write(&h->host_seq, tether_state_at(base), &st, sizeof st);
    tether_seq_write(&h->guest_seq, tether_cmd_at(base), &cmd, sizeof cmd);

    FILE *f = fopen(path, "wb");
    if (f == NULL) {
        perror("fopen");
        return 1;
    }
    size_t n = fwrite(base, 1, TETHER_SHM_MIN, f);
    if (fclose(f) != 0 || n != TETHER_SHM_MIN) {
        perror("write");
        return 1;
    }
    return 0;
}

static int read_image(const char *path)
{
    void *base = shm_words;
    FILE *f = fopen(path, "rb");
    if (f == NULL) {
        perror("fopen");
        return 1;
    }
    size_t n = fread(base, 1, TETHER_SHM_MIN, f);
    fclose(f);
    if (n != TETHER_SHM_MIN) {
        fprintf(stderr, "short read: %zu\n", n);
        return 1;
    }
    struct tether_hdr *h = tether_hdr_at(base);
    struct tether_state st;
    struct tether_cmd cmd;
    uint64_t sseq = 0, cseq = 0;
    int rs = tether_seq_read(&h->host_seq, &st, tether_state_at(base), sizeof st, &sseq);
    int rc = tether_seq_read(&h->guest_seq, &cmd, tether_cmd_at(base), sizeof cmd, &cseq);
    printf("{\"magic\":%u,\"version\":%u,\"flags\":%u,\"state_ok\":%d,\"cmd_ok\":%d,"
           "\"state_seq\":%" PRIu64 ",\"cmd_seq\":%" PRIu64 ","
           "\"sim_time_ns\":%" PRIu64 ",\"pos\":[%.9g,%.9g,%.9g],\"vel\":[%.9g,%.9g,%.9g],"
           "\"quat\":[%.9g,%.9g,%.9g,%.9g],\"omega\":[%.9g,%.9g,%.9g],"
           "\"guest_mono_ns\":%" PRIu64 ",\"motor\":[%.9g,%.9g,%.9g,%.9g],\"heartbeat\":%u}\n",
           h->magic, h->version, h->flags, rs == 0, rc == 0, sseq, cseq, st.sim_time_ns,
           st.pos[0], st.pos[1], st.pos[2], st.vel[0], st.vel[1], st.vel[2],
           st.quat[0], st.quat[1], st.quat[2], st.quat[3], st.omega[0], st.omega[1], st.omega[2],
           cmd.guest_mono_ns, cmd.motor[0], cmd.motor[1], cmd.motor[2], cmd.motor[3], cmd.heartbeat);
    return 0;
}

int main(int argc, char **argv)
{
    if (argc == 2 && strcmp(argv[1], "layout") == 0) {
        return layout();
    }
    if (argc == 3 && strcmp(argv[1], "write") == 0) {
        return write_image(argv[2]);
    }
    if (argc == 3 && strcmp(argv[1], "read") == 0) {
        return read_image(argv[2]);
    }
    fprintf(stderr, "usage: abi_tool layout | write FILE | read FILE\n");
    return 2;
}
