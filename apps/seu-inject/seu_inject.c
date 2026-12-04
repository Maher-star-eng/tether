/*
 * seu-inject: TETHER's QNX 8.0 fault sender for flightctl.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * One-shot mode: sends a single struct tether_fault_msg via QNX MsgSend and
 * prints one JSON Lines event on stdout reporting the result.
 *
 * Usage:
 *   seu-inject once -f crash|hang|overrun|seu -i FAULT_ID [-a ARG] [-b ARG2] [-n NAME]
 */
#include <errno.h>
#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include <sys/dispatch.h>
#include <sys/neutrino.h>

#include "tether_fault.h"
#include "tether_health.h"

static uint64_t mono_ns(void)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        return 0u;
    }
    return (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;
}

static int parse_u64(const char *s, uint64_t lo, uint64_t hi, uint64_t *out)
{
    if (s == NULL || s[0] < '0' || s[0] > '9') {
        return -1;
    }
    char *end = NULL;
    errno = 0;
    unsigned long long v = strtoull(s, &end, 10);
    if (errno != 0 || end == s || *end != '\0' || v < lo || v > hi) {
        return -1;
    }
    *out = (uint64_t)v;
    return 0;
}

static int parse_fault(const char *s, uint32_t *code_out, const char **name_out)
{
    if (strcmp(s, "crash") == 0) {
        *code_out = TETHER_FAULT_CRASH;
        *name_out = "crash";
        return 0;
    }
    if (strcmp(s, "hang") == 0) {
        *code_out = TETHER_FAULT_HANG;
        *name_out = "hang";
        return 0;
    }
    if (strcmp(s, "overrun") == 0) {
        *code_out = TETHER_FAULT_OVERRUN;
        *name_out = "overrun";
        return 0;
    }
    if (strcmp(s, "seu") == 0) {
        *code_out = TETHER_FAULT_SEU;
        *name_out = "seu";
        return 0;
    }
    return -1;
}

static void usage(const char *argv0)
{
    fprintf(stderr,
            "usage: %s once -f crash|hang|overrun|seu -i FAULT_ID "
            "[-a ARG] [-b ARG2] [-n NAME]\n",
            argv0);
}

static void emit_result(uint64_t t_mono_ns, uint64_t fault_id,
                        const char *fault_name, uint32_t fault_code,
                        uint32_t arg, uint32_t arg2, int ok, int err)
{
    printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"seu-inject\",\"event\":\"FAULT_SENT\","
           "\"fault_id\":%" PRIu64 ",\"tier\":null,\"fault\":\"%s\","
           "\"fault_code\":%" PRIu32 ",\"arg\":%" PRIu32 ",\"arg2\":%" PRIu32 ","
           "\"ok\":%s,\"errno\":%d}\n",
           t_mono_ns, fault_id, fault_name, fault_code, arg, arg2,
           ok ? "true" : "false", err);
    fflush(stdout);
}

static int cmd_once(int argc, char **argv)
{
    int have_fault = 0;
    uint32_t fault_code = 0u;
    const char *fault_name = NULL;
    int have_id = 0;
    uint64_t fault_id = 0u;
    uint32_t arg = 0u;
    uint32_t arg2 = 0u;
    const char *name = TETHER_FLIGHTCTL_NAME;

    /*
     * Do not validate fault-specific arg/arg2 ranges here: flightctl owns
     * validation (fc_fault_validate), and tests send out-of-range values on
     * purpose to verify that EINVAL comes back.
     */
    int opt;
    while ((opt = getopt(argc - 1, argv + 1, "f:i:a:b:n:")) != -1) {
        uint64_t v = 0u;
        switch (opt) {
        case 'f':
            if (parse_fault(optarg, &fault_code, &fault_name) != 0) {
                usage(argv[0]);
                return 2;
            }
            have_fault = 1;
            break;
        case 'i':
            if (parse_u64(optarg, 1u, UINT64_MAX, &fault_id) != 0) {
                usage(argv[0]);
                return 2;
            }
            have_id = 1;
            break;
        case 'a':
            if (parse_u64(optarg, 0u, UINT32_MAX, &v) != 0) {
                usage(argv[0]);
                return 2;
            }
            arg = (uint32_t)v;
            break;
        case 'b':
            if (parse_u64(optarg, 0u, UINT32_MAX, &v) != 0) {
                usage(argv[0]);
                return 2;
            }
            arg2 = (uint32_t)v;
            break;
        case 'n':
            if (optarg[0] == '\0') {
                usage(argv[0]);
                return 2;
            }
            name = optarg;
            break;
        default:
            usage(argv[0]);
            return 2;
        }
    }
    if (!have_fault || !have_id || optind != argc - 1) {
        usage(argv[0]);
        return 2;
    }

    int coid = name_open(name, 0);
    if (coid == -1) {
        int err = errno;
        emit_result(mono_ns(), fault_id, fault_name, fault_code, arg, arg2, 0, err);
        return 1;
    }

    struct tether_fault_msg msg;
    memset(&msg, 0, sizeof msg);
    msg.type = TETHER_FAULT_MSG_TYPE;
    msg.version = TETHER_FAULT_MSG_VERSION;
    msg.fault = fault_code;
    msg.arg = arg;
    msg.arg2 = arg2;
    msg.fault_id = fault_id;

    uint64_t t_ns = mono_ns();

    /*
     * A CRASH request is answered with EOK by flightctl's fault thread before
     * the control thread raises SIGSEGV, so ok:true is expected for crash.
     */
    errno = 0;
    long rc = MsgSend(coid, &msg, sizeof msg, NULL, 0);
    int err = (rc == 0) ? 0 : errno;
    (void)name_close(coid);

    int ok = (rc == 0) ? 1 : 0;
    emit_result(t_ns, fault_id, fault_name, fault_code, arg, arg2, ok, err);
    return ok ? 0 : 1;
}

int main(int argc, char **argv)
{
    if (argc < 2 || strcmp(argv[1], "once") != 0) {
        usage(argv[0]);
        return 2;
    }
    return cmd_once(argc, argv);
}
