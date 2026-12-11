/*
 * tether-latency: cyclictest-style wake-up error of a periodic QNX thread, as one JSON line.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * A SCHED_FIFO thread sleeps with clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME) to absolute
 * deadlines one period apart. Wake-up error = the CLOCK_MONOTONIC time right after the sleep
 * minus the deadline, in ns, on the guest's clock only. Nothing is allocated in the loop.
 *
 * Usage: tether-latency [-p PERIOD_US] [-d SECONDS] [-P PRIO] [-c CPU] [-s NSTRESS] [-S PRIO]
 *   -p  period in us (default 1000, 1 kHz)         -d  duration in s (default 60, at most 600)
 *   -P  SCHED_FIFO priority of the timer thread (default 100)
 *   -c  pin the timer thread to this CPU (default: not pinned)
 *   -s  number of busy "guest stress" threads (default 0)   -S  their SCHED_RR priority (default 10)
 */
#include <errno.h>
#include <pthread.h>
#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include <sys/neutrino.h>
#include <sys/syspage.h>

#define MAX_SAMPLES 600000
#define MAX_STRESS 16
#define NS 1000000000LL

static int32_t g_err[MAX_SAMPLES]; /* wake-up error, ns (clamped to int32) */
static volatile int g_stop;

static int64_t now_ns(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (int64_t)t.tv_sec * NS + t.tv_nsec;
}

static void *stress(void *arg)
{
    (void)arg;
    volatile uint64_t x = 0;
    while (!g_stop)
        x++;
    return NULL;
}

static int cmp32(const void *a, const void *b)
{
    int32_t x = *(const int32_t *)a, y = *(const int32_t *)b;
    return (x > y) - (x < y);
}

/* Nearest rank, like the host tools. */
static double pct(const int32_t *s, int n, double p)
{
    int r = (int)(p / 100.0 * n + 0.999999999);
    if (r < 1)
        r = 1;
    if (r > n)
        r = n;
    return s[r - 1] / 1000.0;
}

int main(int argc, char **argv)
{
    long period_us = 1000, duration_s = 60, prio = 100, cpu = -1, nstress = 0, sprio = 10;
    int opt;
    while ((opt = getopt(argc, argv, "p:d:P:c:s:S:")) != -1) {
        switch (opt) {
        case 'p': period_us = atol(optarg); break;
        case 'd': duration_s = atol(optarg); break;
        case 'P': prio = atol(optarg); break;
        case 'c': cpu = atol(optarg); break;
        case 's': nstress = atol(optarg); break;
        case 'S': sprio = atol(optarg); break;
        default:
            fprintf(stderr, "usage: tether-latency [-p us] [-d s] [-P prio] [-c cpu] [-s n] [-S prio]\n");
            return 2;
        }
    }
    long total = duration_s * 1000000L / (period_us > 0 ? period_us : 1);
    if (period_us < 100 || duration_s < 1 || total > MAX_SAMPLES || nstress < 0 || nstress > MAX_STRESS) {
        fprintf(stderr, "tether-latency: bad options (period >= 100 us, 1 <= samples <= %d)\n", MAX_SAMPLES);
        return 2;
    }

    struct sched_param sp = {.sched_priority = (int)prio};
    if (pthread_setschedparam(pthread_self(), SCHED_FIFO, &sp) != 0) {
        fprintf(stderr, "tether-latency: SCHED_FIFO %ld: %s (run as root)\n", prio, strerror(errno));
        return 1;
    }
    if (cpu >= 0) {
        unsigned mask = 1u << cpu;
        if (ThreadCtl(_NTO_TCTL_RUNMASK, (void *)(uintptr_t)mask) == -1) {
            fprintf(stderr, "tether-latency: runmask: %s\n", strerror(errno));
            return 1;
        }
    }
    pthread_t th[MAX_STRESS];
    for (long i = 0; i < nstress; i++) {
        pthread_attr_t at;
        struct sched_param ssp = {.sched_priority = (int)sprio};
        pthread_attr_init(&at);
        pthread_attr_setinheritsched(&at, PTHREAD_EXPLICIT_SCHED);
        pthread_attr_setschedpolicy(&at, SCHED_RR);
        pthread_attr_setschedparam(&at, &ssp);
        if (pthread_create(&th[i], &at, stress, NULL) != 0) {
            fprintf(stderr, "tether-latency: stress thread: %s\n", strerror(errno));
            g_stop = 1;
            return 1;
        }
    }

    const int64_t period = (int64_t)period_us * 1000;
    int64_t next = now_ns() + 10 * period; /* the first deadline is a few periods away */
    long n = 0, resynced = 0;
    while (n < total) {
        struct timespec ts = {.tv_sec = next / NS, .tv_nsec = next % NS};
        clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &ts, NULL);
        int64_t e = now_ns() - next;
        g_err[n++] = e > INT32_MAX ? INT32_MAX : (int32_t)e;
        next += period;
        if (e >= period) { /* missed whole periods: count them once and skip ahead */
            resynced++;
            next = now_ns() + period;
        }
    }
    g_stop = 1;
    for (long i = 0; i < nstress; i++)
        pthread_join(th[i], NULL);

    double sum = 0;
    long over_100us = 0, over_1ms = 0, over_100ms = 0;
    for (long i = 0; i < n; i++) {
        sum += g_err[i];
        over_100us += g_err[i] > 100000;
        over_1ms += g_err[i] > 1000000;
        over_100ms += g_err[i] > 100000000;
    }
    qsort(g_err, (size_t)n, sizeof g_err[0], cmp32);
    printf("{\"tool\":\"tether-latency\",\"clock\":\"guest CLOCK_MONOTONIC\",\"period_us\":%ld,\"samples\":%ld,"
           "\"prio\":%ld,\"cpu\":%ld,\"stress_threads\":%ld,\"min_us\":%.3f,\"avg_us\":%.3f,\"p50_us\":%.3f,"
           "\"p99_us\":%.3f,\"p99_9_us\":%.3f,\"max_us\":%.3f,\"over_100us\":%ld,\"over_1ms\":%ld,"
           "\"over_100ms\":%ld,\"resynced\":%ld}\n",
           period_us, n, prio, cpu, nstress, g_err[0] / 1000.0, sum / (double)n / 1000.0, pct(g_err, (int)n, 50),
           pct(g_err, (int)n, 99), pct(g_err, (int)n, 99.9), g_err[n - 1] / 1000.0, over_100us, over_1ms,
           over_100ms, resynced);
    return 0;
}
