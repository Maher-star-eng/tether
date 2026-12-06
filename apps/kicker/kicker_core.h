/*
 * kicker_core: portable health-gated watchdog state machine for TETHER's QNX 8.0 kicker.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * Pure state machine driven by uint64_t nanosecond timestamps on one monotonic clock
 * (the kicker's own CLOCK_MONOTONIC, docs/decisions.md CLOCK-01). No QNX headers and
 * no heap allocation; host-tested under -Wconversion.
 */
#ifndef TETHER_KICKER_CORE_H
#define TETHER_KICKER_CORE_H

#include <stddef.h>
#include <stdint.h>

#define KC_NS_PER_MS 1000000ull
#define KC_NS_PER_S  1000000000ull

/* Provisional defaults (docs/decisions.md HANG-01, THRESH-02). */
#define KC_DEFAULT_BEAT_TIMEOUT_NS     (300ull * KC_NS_PER_MS)
#define KC_DEFAULT_GRACE_NS            (286ull * KC_NS_PER_MS) /* THRESH-02a: KH-01 kill->RECOVERED p99 156.9 ms + 129 ms */
#define KC_DEFAULT_HEALTHY_HOLD_NS     (100ull * KC_NS_PER_MS)
#define KC_DEFAULT_FLAG_AFTER_DEATH_NS (300ull * KC_NS_PER_MS)
#define KC_DEFAULT_MAX_RECOVERIES      3u
#define KC_DEFAULT_RECOVERY_WINDOW_NS  (10ull * KC_NS_PER_S)

#define KC_MAX_RECOVERIES_MAX 64u
#define KC_RECOVERY_SLOTS     (KC_MAX_RECOVERIES_MAX + 1u)

/* Event line limit (fits TETHER_EVENT_MAX_BYTES = 512 including NUL). */
#define KC_EVENT_MAX_LEN 511u

/* Action bitmask returned by kc_on_* inputs. */
#define KC_ACT_KICK       (1u << 0)
#define KC_ACT_ARM        (1u << 1)
#define KC_ACT_SET_FLAG   (1u << 2)
#define KC_ACT_CLEAR_FLAG (1u << 3)
#define KC_ACT_KILL       (1u << 4)
#define KC_ACT_EVENT      (1u << 5)

enum kc_state_id {
    KC_WAIT_CTL = 0, /* no healthy controller seen yet; watchdog not armed; no kicks */
    KC_HEALTHY  = 1, /* watchdog armed; controller healthy */
    KC_GRACE    = 2, /* recovery grace window; still kicking until grace_ns expires */
    KC_STOPPED  = 3  /* terminal: never kick again until reboot */
};

enum kc_reason {
    KC_REASON_NONE    = 0,
    KC_REASON_DEATH   = 1,
    KC_REASON_HANG    = 2,
    KC_REASON_OVERRUN = 3
};

struct kc_params {
    uint64_t beat_timeout_ns;
    uint64_t grace_ns;
    uint64_t healthy_hold_ns;
    uint64_t flag_after_death_ns;
    uint32_t max_recoveries;
    uint64_t recovery_window_ns;
};

struct kc_result {
    uint32_t       actions;              /* copy of returned KC_ACT_* bitmask */
    int32_t        kill_pid;             /* valid when KC_ACT_KILL is set */

    const char    *event_name;           /* static event name when KC_ACT_EVENT is set */
    int            event_tier;           /* -1 => JSON null; 1, 2, or 3 => integer tier */
    const char    *reason;               /* static reason string for KICKS_WITHHELD */

    int32_t        ctl_pid;              /* CTL_REGISTERED, WDT_ARM_REQ, CTL_DIED, RECOVERED */
    int32_t        ctl_scoid;            /* CTL_REGISTERED, CTL_DIED */
    uint64_t       beat_age_ms;          /* HANG */
    uint32_t       cpu_permille;         /* OVERRUN */
    uint64_t       recovery_ms;          /* RECOVERED */
    uint32_t       recoveries_in_window; /* KICKS_WITHHELD (too_many_recoveries) */
    enum kc_reason trigger;              /* trigger associated with GRACE/RECOVERED/STOPPED */
};

struct kc_state {
    struct kc_params params;
    enum kc_state_id state;

    /* Current controller registration. */
    int      have_ctl;
    int32_t  ctl_pid;
    int32_t  ctl_scoid;
    uint64_t ctl_reg_ns;

    /* Latest beat from the current controller. */
    int      have_beat;
    uint64_t last_beat_ns;
    uint32_t last_beat_counter;
    uint32_t last_cpu_permille;
    int      last_data_stale;
    int      last_budget_blown;

    /* Safe-state flag ownership (never cleared unless raised in this run). */
    int      flag_raised;

    /* Grace-window tracking. */
    uint64_t       grace_t0_ns;
    enum kc_reason grace_reason;
    int            grace_have_new_ctl;
    int            healthy_streak_active;
    uint64_t       healthy_since_ns;

    /* Sliding window of recovery trigger timestamps. */
    uint64_t recovery_ts[KC_RECOVERY_SLOTS];
    uint32_t recovery_count;

    /* Counters. */
    uint64_t kicks;
    uint64_t triggers_hang;
    uint64_t triggers_overrun;
    uint64_t deaths;
    uint64_t recoveries_ok;
    uint64_t beats;
    uint64_t beats_ignored;
};

/* Fill *p with the provisional THRESH-02 defaults. */
void kc_default_params(struct kc_params *p);

/* Initialise state machine; returns 0 or -EINVAL on invalid parameters. */
int kc_init(struct kc_state *kc, const struct kc_params *p);

/* Controller registered via hello handshake. Replaces any previous registration. */
uint32_t kc_on_hello(struct kc_state *kc, uint64_t now_ns, int32_t pid, int32_t scoid,
                     struct kc_result *res);

/* Packed beat pulse received from scoid. Ignored unless scoid matches current registration. */
uint32_t kc_on_beat(struct kc_state *kc, uint64_t now_ns, int32_t scoid, uint32_t beat_value,
                    struct kc_result *res);

/* Connection disconnect pulse received for scoid. Ignored unless scoid matches current registration. */
uint32_t kc_on_disconnect(struct kc_state *kc, uint64_t now_ns, int32_t scoid,
                          struct kc_result *res);

/* Periodic kick timer tick. Decides whether to kick, trigger recovery, recover, or stop. */
uint32_t kc_on_tick(struct kc_state *kc, uint64_t now_ns, struct kc_result *res);

/* Static string name for a trigger reason ("death", "hang", "overrun", "none"). */
const char *kc_reason_str(enum kc_reason r);

/* Format JSON extras for res into buf (empty string if none); returns length or -1 on error. */
int kc_fmt_result_extra(const struct kc_result *res, char *buf, size_t size);

/* Format one JSON Lines event object (no trailing newline, <= 511 bytes); returns length or -1. */
int kc_fmt_event(char *buf, size_t size, uint64_t t_mono_ns, const char *event,
                 int tier, const char *extra);

#endif /* TETHER_KICKER_CORE_H */
