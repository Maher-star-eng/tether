/*
 * wdtctl: QNX 8.0 guest CLI for /dev/wdt0 (wdt-i6300esb). Prints JSON Lines.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Usage:
 *   wdtctl status
 *   wdtctl boot-cause
 *   wdtctl set STAGE1_US STAGE2_US
 *   wdtctl enable
 *   wdtctl disable
 *   wdtctl kick
 *   wdtctl run -k MS -d SEC
 *   wdtctl bite
 *   wdtctl open-test
 */
#include <devctl.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include "tether_devctl.h"

static uint64_t mono_ns(void)
{
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t) != 0) {
        return 0u;
    }
    return (uint64_t)t.tv_sec * 1000000000ull + (uint64_t)t.tv_nsec;
}

static void sleep_ns(uint64_t ns)
{
    struct timespec t = { (time_t)(ns / 1000000000ull), (long)(ns % 1000000000ull) };
    while (nanosleep(&t, &t) == -1 && errno == EINTR) {
    }
}

static const char *errno_name(int err)
{
    switch (err) {
    case EACCES:  return "EACCES";
    case EPERM:   return "EPERM";
    case EBADF:   return "EBADF";
    case EINVAL:  return "EINVAL";
    case ENOENT:  return "ENOENT";
    case ENODEV:  return "ENODEV";
    case ENOSYS:  return "ENOSYS";
    case EIO:     return "EIO";
    case EBUSY:   return "EBUSY";
    case EINTR:   return "EINTR";
    case ENOTTY:  return "ENOTTY";
    case ENOMEM:  return "ENOMEM";
    case EFAULT:  return "EFAULT";
    case EAGAIN:  return "EAGAIN";
    case EROFS:   return "EROFS";
    case ENXIO:   return "ENXIO";
    default:      return "UNKNOWN";
    }
}

static void emit_error(const char *op, int err)
{
    printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdtctl\",\"event\":\"error\","
           "\"op\":\"%s\",\"errno\":%d,\"errno_name\":\"%s\",\"msg\":\"%s\"}\n",
           mono_ns(), op, err, errno_name(err), strerror(err));
    fflush(stdout);
}

static int open_wdt(int flags, const char *op)
{
    int fd = open(WDT_DEV_PATH, flags);
    if (fd < 0) {
        emit_error(op, errno);
        return -1;
    }
    return fd;
}

static int parse_u64(const char *s, uint64_t lo, uint64_t hi, uint64_t *out)
{
    if (s == NULL || s[0] == '\0' || s[0] == '-') {
        return -1;
    }
    char *end = NULL;
    errno = 0;
    unsigned long long v = strtoull(s, &end, 0);
    if (errno != 0 || end == s || *end != '\0' || v < lo || v > hi) {
        return -1;
    }
    *out = (uint64_t)v;
    return 0;
}

static void usage(const char *argv0)
{
    fprintf(stderr,
            "usage: %s status | boot-cause | set STAGE1_US STAGE2_US | "
            "enable | disable | kick | run -k MS -d SEC | bite | open-test\n",
            argv0);
}

static int cmd_status(void)
{
    int fd = open_wdt(O_RDONLY, "open");
    if (fd < 0) {
        return 1;
    }
    struct wdt_status st;
    memset(&st, 0, sizeof st);
    int err = devctl(fd, WDT_GET_STATUS, &st, sizeof st, NULL);
    (void)close(fd);
    if (err != EOK) {
        emit_error("status", err);
        return 1;
    }
    printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdtctl\",\"event\":\"status\","
           "\"version\":%" PRIu32 ",\"armed\":%" PRIu32 ",\"timing_set\":%" PRIu32 ","
           "\"scale\":\"%s\",\"preload1\":%" PRIu32 ",\"preload2\":%" PRIu32 ","
           "\"stage1_ns\":%" PRIu64 ",\"stage2_ns\":%" PRIu64 ",\"kicks\":%" PRIu64 ","
           "\"last_kick_mono_ns\":%" PRIu64 ",\"armed_at_mono_ns\":%" PRIu64 ","
           "\"boot_cause\":\"%s\",\"boot_raw\":\"0x%04x\"}\n",
           mono_ns(), st.version, st.armed, st.timing_set,
           st.scale == WDT_SCALE_1MHZ ? "1MHz" : "1kHz",
           st.preload1, st.preload2, st.stage1_ns, st.stage2_ns, st.kicks,
           st.last_kick_mono_ns, st.armed_at_mono_ns,
           st.boot_cause == WDT_BOOT_WATCHDOG ? "WATCHDOG" : "NORMAL",
           (unsigned)st.boot_raw);
    fflush(stdout);
    return 0;
}

static int cmd_boot_cause(void)
{
    int fd = open_wdt(O_RDONLY, "open");
    if (fd < 0) {
        return 1;
    }
    struct wdt_boot_cause bc;
    memset(&bc, 0, sizeof bc);
    int err = devctl(fd, WDT_GET_BOOT_CAUSE, &bc, sizeof bc, NULL);
    (void)close(fd);
    if (err != EOK) {
        emit_error("boot_cause", err);
        return 1;
    }
    printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdtctl\",\"event\":\"boot_cause\","
           "\"boot_cause\":\"%s\",\"boot_raw\":\"0x%04x\"}\n",
           mono_ns(), bc.cause == WDT_BOOT_WATCHDOG ? "WATCHDOG" : "NORMAL",
           (unsigned)bc.raw);
    fflush(stdout);
    return 0;
}

static int cmd_set(int argc, char **argv)
{
    if (argc != 4) {
        usage(argv[0]);
        return 2;
    }
    uint64_t s1 = 0, s2 = 0;
    if (parse_u64(argv[2], 0, UINT64_MAX, &s1) != 0 ||
        parse_u64(argv[3], 0, UINT64_MAX, &s2) != 0) {
        usage(argv[0]);
        return 2;
    }
    int fd = open_wdt(O_RDWR, "open");
    if (fd < 0) {
        return 1;
    }
    struct wdt_timeout to;
    memset(&to, 0, sizeof to);
    to.stage1_us = s1;
    to.stage2_us = s2;
    int err = devctl(fd, WDT_SET_TIMEOUT, &to, sizeof to, NULL);
    (void)close(fd);
    if (err != EOK) {
        emit_error("set_timeout", err);
        return 1;
    }
    printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdtctl\",\"event\":\"set_timeout\","
           "\"req_stage1_us\":%" PRIu64 ",\"req_stage2_us\":%" PRIu64 ","
           "\"stage1_ns\":%" PRIu64 ",\"stage2_ns\":%" PRIu64 ",\"scale\":\"%s\"}\n",
           mono_ns(), to.stage1_us, to.stage2_us, to.stage1_ns, to.stage2_ns,
           to.scale == WDT_SCALE_1MHZ ? "1MHz" : "1kHz");
    fflush(stdout);
    return 0;
}

static int cmd_simple_wr(int dcmd, const char *name)
{
    int fd = open_wdt(O_RDWR, "open");
    if (fd < 0) {
        return 1;
    }
    int err = devctl(fd, dcmd, NULL, 0, NULL);
    (void)close(fd);
    if (err != EOK) {
        emit_error(name, err);
        return 1;
    }
    printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdtctl\",\"event\":\"%s\",\"ok\":1}\n",
           mono_ns(), name);
    fflush(stdout);
    return 0;
}

static int cmd_run(int argc, char **argv)
{
    uint64_t kick_ms = 0, dur_s = 0;
    int opt;
    while ((opt = getopt(argc - 1, argv + 1, "k:d:")) != -1) {
        int bad = 0;
        switch (opt) {
        case 'k': bad = parse_u64(optarg, 1, 60000, &kick_ms); break;
        case 'd': bad = parse_u64(optarg, 1, 3600, &dur_s); break;
        default:  bad = -1; break;
        }
        if (bad != 0) {
            usage(argv[0]);
            return 2;
        }
    }
    if (kick_ms == 0 || dur_s == 0 || optind != argc - 1) {
        usage(argv[0]);
        return 2;
    }

    int fd = open_wdt(O_RDWR, "open");
    if (fd < 0) {
        return 1;
    }

    /*
     * Verify armed (WDT_ENABLE is a no-op when armed at start-up, EPERM if started with -n),
     * then kick immediately and every kick_ms for dur_s seconds. Because WDT_DISABLE is refused
     * with EPERM ("nowayout in practice", CODELAB-03), run leaves the watchdog armed on exit.
     */
    struct wdt_status st;
    memset(&st, 0, sizeof st);
    int err = devctl(fd, WDT_GET_STATUS, &st, sizeof st, NULL);
    if (err != EOK) {
        (void)close(fd);
        emit_error("status", err);
        return 1;
    }
    if (!st.armed) {
        err = devctl(fd, WDT_ENABLE, NULL, 0, NULL);
        if (err != EOK) {
            (void)close(fd);
            emit_error("enable", err);
            return 1;
        }
    }

    uint64_t end = mono_ns() + dur_s * 1000000000ull;
    uint64_t kicks = 0;
    while (mono_ns() < end) {
        err = devctl(fd, WDT_KICK, NULL, 0, NULL);
        if (err != EOK) {
            (void)close(fd);
            emit_error("kick", err);
            return 1;
        }
        kicks++;
        sleep_ns(kick_ms * 1000000ull);
    }

    (void)close(fd);
    printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdtctl\",\"event\":\"run_done\","
           "\"kicks\":%" PRIu64 ",\"kick_ms\":%" PRIu64 ",\"duration_s\":%" PRIu64 "}\n",
           mono_ns(), kicks, kick_ms, dur_s);
    fflush(stdout);
    return 0;
}

static int cmd_bite(void)
{
    int fd = open_wdt(O_RDWR, "open");
    if (fd < 0) {
        return 1;
    }
    /*
     * WDT_ENABLE verifies the driver is armed (no-op when armed at start-up; EPERM if started
     * with -n). One WDT_KICK right before printing "armed" resets stage 1 so the time from the
     * "armed" line to the QMP WATCHDOG event spans a full stage1 + stage2 window.
     */
    int err = devctl(fd, WDT_ENABLE, NULL, 0, NULL);
    if (err != EOK) {
        (void)close(fd);
        emit_error("enable", err);
        return 1;
    }
    err = devctl(fd, WDT_KICK, NULL, 0, NULL);
    if (err != EOK) {
        (void)close(fd);
        emit_error("kick", err);
        return 1;
    }
    printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdtctl\",\"event\":\"armed\"}\n", mono_ns());
    fflush(stdout);

    /* Never kick. Report progress every 100 ms until the VM resets under us. */
    uint64_t start = mono_ns();
    for (;;) {
        sleep_ns(100000000ull);
        uint64_t now = mono_ns();
        uint64_t elapsed_ms = (uint64_t)((now - start) / 1000000ull);
        printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdtctl\",\"event\":\"waiting\","
               "\"elapsed_ms\":%" PRIu64 "}\n", now, elapsed_ms);
        fflush(stdout);
    }
}

static int cmd_open_test(void)
{
    int fd = open(WDT_DEV_PATH, O_RDWR);
    if (fd < 0) {
        int err = errno;
        printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdtctl\",\"event\":\"open\","
               "\"ok\":0,\"errno\":%d,\"errno_name\":\"%s\",\"msg\":\"%s\"}\n",
               mono_ns(), err, errno_name(err), strerror(err));
        fflush(stdout);
        return 1;
    }
    (void)close(fd);
    printf("{\"t_mono_ns\":%" PRIu64 ",\"src\":\"wdtctl\",\"event\":\"open\",\"ok\":1}\n",
           mono_ns());
    fflush(stdout);
    return 0;
}

int main(int argc, char **argv)
{
    if (argc < 2) {
        usage(argv[0]);
        return 2;
    }

    const char *cmd = argv[1];
    if (strcmp(cmd, "status") == 0 && argc == 2) {
        return cmd_status();
    }
    if (strcmp(cmd, "boot-cause") == 0 && argc == 2) {
        return cmd_boot_cause();
    }
    if (strcmp(cmd, "set") == 0) {
        return cmd_set(argc, argv);
    }
    if (strcmp(cmd, "enable") == 0 && argc == 2) {
        return cmd_simple_wr(WDT_ENABLE, "enable");
    }
    if (strcmp(cmd, "disable") == 0 && argc == 2) {
        return cmd_simple_wr(WDT_DISABLE, "disable");
    }
    if (strcmp(cmd, "kick") == 0 && argc == 2) {
        return cmd_simple_wr(WDT_KICK, "kick");
    }
    if (strcmp(cmd, "run") == 0) {
        return cmd_run(argc, argv);
    }
    if (strcmp(cmd, "bite") == 0 && argc == 2) {
        return cmd_bite();
    }
    if (strcmp(cmd, "open-test") == 0 && argc == 2) {
        return cmd_open_test();
    }

    usage(argv[0]);
    return 2;
}
