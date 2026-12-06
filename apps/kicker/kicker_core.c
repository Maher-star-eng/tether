/*
 * kicker_core: portable health-gated watchdog state machine for TETHER's QNX 8.0 kicker.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 */
#include "kicker_core.h"

#include <errno.h>
#include <inttypes.h>
#include <stdio.h>
#include <string.h>

#include "tether_health.h"

static inline uint64_t kc_elapsed(uint64_t now_ns, uint64_t since_ns)
{
    return (now_ns >= since_ns) ? (now_ns - since_ns) : 0ull;
}

static int kc_reason_tier(enum kc_reason r)
{
    switch (r) {
    case KC_REASON_DEATH:
        return 1;
    case KC_REASON_HANG:
    case KC_REASON_OVERRUN:
        return 2;
    default:
        return -1;
    }
}

static void kc_result_init(struct kc_result *out)
{
    memset(out, 0, sizeof *out);
    out->event_tier = -1;
}

static void kc_clear_ctl(struct kc_state *kc)
{
    kc->have_ctl = 0;
    kc->ctl_pid = 0;
    kc->ctl_scoid = 0;
    kc->ctl_reg_ns = 0ull;
    kc->have_beat = 0;
    kc->last_budget_blown = 0;
    kc->last_data_stale = 0;
    kc->last_cpu_permille = 0u;
    kc->last_beat_counter = 0u;
    kc->grace_have_new_ctl = 0;
    kc->healthy_streak_active = 0;
    kc->healthy_since_ns = 0ull;
}

static uint32_t kc_record_recovery(struct kc_state *kc, uint64_t now_ns)
{
    uint32_t keep = 0u;
    for (uint32_t i = 0u; i < kc->recovery_count; i++) {
        if (kc_elapsed(now_ns, kc->recovery_ts[i]) <= kc->params.recovery_window_ns) {
            kc->recovery_ts[keep++] = kc->recovery_ts[i];
        }
    }
    kc->recovery_count = keep;

    if (kc->recovery_count < KC_RECOVERY_SLOTS) {
        kc->recovery_ts[kc->recovery_count++] = now_ns;
    } else {
        memmove(&kc->recovery_ts[0], &kc->recovery_ts[1],
                (KC_RECOVERY_SLOTS - 1u) * sizeof(uint64_t));
        kc->recovery_ts[KC_RECOVERY_SLOTS - 1u] = now_ns;
    }
    return kc->recovery_count;
}

void kc_default_params(struct kc_params *p)
{
    if (p == NULL) {
        return;
    }
    p->beat_timeout_ns = KC_DEFAULT_BEAT_TIMEOUT_NS;
    p->grace_ns = KC_DEFAULT_GRACE_NS;
    p->healthy_hold_ns = KC_DEFAULT_HEALTHY_HOLD_NS;
    p->flag_after_death_ns = KC_DEFAULT_FLAG_AFTER_DEATH_NS;
    p->max_recoveries = KC_DEFAULT_MAX_RECOVERIES;
    p->recovery_window_ns = KC_DEFAULT_RECOVERY_WINDOW_NS;
}

int kc_init(struct kc_state *kc, const struct kc_params *p)
{
    if (kc == NULL || p == NULL) {
        return -EINVAL;
    }
    if (p->beat_timeout_ns == 0ull || p->grace_ns == 0ull ||
        p->recovery_window_ns == 0ull || p->max_recoveries > KC_MAX_RECOVERIES_MAX) {
        return -EINVAL;
    }

    memset(kc, 0, sizeof *kc);
    kc->params = *p;
    kc->state = KC_WAIT_CTL;
    return 0;
}

uint32_t kc_on_hello(struct kc_state *kc, uint64_t now_ns, int32_t pid, int32_t scoid,
                     struct kc_result *res)
{
    struct kc_result out;
    kc_result_init(&out);

    if (kc == NULL) {
        if (res != NULL) {
            *res = out;
        }
        return 0u;
    }

    kc->have_ctl = 1;
    kc->ctl_pid = pid;
    kc->ctl_scoid = scoid;
    kc->ctl_reg_ns = now_ns;
    kc->last_budget_blown = 0;
    kc->last_data_stale = 0;
    kc->last_cpu_permille = 0u;
    kc->last_beat_counter = 0u;

    if (kc->state == KC_WAIT_CTL) {
        kc->have_beat = 0;
    } else if (kc->state == KC_GRACE) {
        kc->have_beat = 0;
        kc->grace_have_new_ctl = 1;
        kc->healthy_streak_active = 0;
        kc->healthy_since_ns = 0ull;
    }

    out.actions = KC_ACT_EVENT;
    out.event_name = "CTL_REGISTERED";
    out.event_tier = -1;
    out.ctl_pid = pid;
    out.ctl_scoid = scoid;

    if (res != NULL) {
        *res = out;
    }
    return out.actions;
}

uint32_t kc_on_beat(struct kc_state *kc, uint64_t now_ns, int32_t scoid, uint32_t beat_value,
                    struct kc_result *res)
{
    struct kc_result out;
    kc_result_init(&out);

    if (kc == NULL) {
        if (res != NULL) {
            *res = out;
        }
        return 0u;
    }

    if (!kc->have_ctl || scoid != kc->ctl_scoid) {
        kc->beats_ignored++;
        if (res != NULL) {
            *res = out;
        }
        return 0u;
    }

    uint32_t counter = 0u;
    uint32_t cpu_permille = 0u;
    int data_stale = 0;
    int budget_blown = 0;
    tether_beat_unpack(beat_value, &counter, &cpu_permille, &data_stale, &budget_blown);

    kc->beats++;
    kc->have_beat = 1;
    kc->last_beat_ns = now_ns;
    kc->last_beat_counter = counter;
    kc->last_cpu_permille = cpu_permille;
    kc->last_data_stale = data_stale;
    kc->last_budget_blown = budget_blown;

    int healthy = (budget_blown == 0) ? 1 : 0;

    if (kc->state == KC_WAIT_CTL) {
        if (healthy) {
            kc->state = KC_HEALTHY;
            out.actions = KC_ACT_ARM | KC_ACT_EVENT;
            out.event_name = "WDT_ARM_REQ";
            out.event_tier = -1;
            out.ctl_pid = kc->ctl_pid;
        }
    } else if (kc->state == KC_GRACE) {
        if (kc->grace_have_new_ctl) {
            if (healthy) {
                if (!kc->healthy_streak_active) {
                    kc->healthy_streak_active = 1;
                    kc->healthy_since_ns = now_ns;
                }
            } else {
                kc->healthy_streak_active = 0;
                kc->healthy_since_ns = 0ull;
            }
        }
    }
    /* KC_HEALTHY: ticks make the kick/trigger decision. KC_STOPPED: terminal, never kicks. */

    if (res != NULL) {
        *res = out;
    }
    return out.actions;
}

uint32_t kc_on_disconnect(struct kc_state *kc, uint64_t now_ns, int32_t scoid,
                          struct kc_result *res)
{
    struct kc_result out;
    kc_result_init(&out);

    if (kc == NULL) {
        if (res != NULL) {
            *res = out;
        }
        return 0u;
    }

    if (!kc->have_ctl || scoid != kc->ctl_scoid) {
        if (res != NULL) {
            *res = out;
        }
        return 0u;
    }

    int32_t died_pid = kc->ctl_pid;
    int32_t died_scoid = kc->ctl_scoid;

    switch (kc->state) {
    case KC_WAIT_CTL:
        kc_clear_ctl(kc);
        break;

    case KC_HEALTHY: {
        kc->deaths++;
        kc_clear_ctl(kc);
        uint32_t rec_cnt = kc_record_recovery(kc, now_ns);
        if (rec_cnt > kc->params.max_recoveries) {
            kc->state = KC_STOPPED;
            out.actions = KC_ACT_EVENT;
            if (!kc->flag_raised) {
                kc->flag_raised = 1;
                out.actions |= KC_ACT_SET_FLAG;
            }
            out.event_name = "KICKS_WITHHELD";
            out.event_tier = 3;
            out.reason = "too_many_recoveries";
            out.trigger = KC_REASON_DEATH;
            out.recoveries_in_window = rec_cnt;
            out.ctl_pid = died_pid;
            out.ctl_scoid = died_scoid;
        } else {
            kc->state = KC_GRACE;
            kc->grace_t0_ns = now_ns;
            kc->grace_reason = KC_REASON_DEATH;
            out.actions = KC_ACT_EVENT;
            out.event_name = "CTL_DIED";
            out.event_tier = 1;
            out.trigger = KC_REASON_DEATH;
            out.ctl_pid = died_pid;
            out.ctl_scoid = died_scoid;
        }
        break;
    }

    case KC_GRACE:
        /* New controller died during grace: stay in GRACE with the same t0. */
        kc_clear_ctl(kc);
        break;

    case KC_STOPPED:
        kc_clear_ctl(kc);
        break;
    }

    if (res != NULL) {
        *res = out;
    }
    return out.actions;
}

uint32_t kc_on_tick(struct kc_state *kc, uint64_t now_ns, struct kc_result *res)
{
    struct kc_result out;
    kc_result_init(&out);

    if (kc == NULL) {
        if (res != NULL) {
            *res = out;
        }
        return 0u;
    }

    switch (kc->state) {
    case KC_WAIT_CTL:
    case KC_STOPPED:
        break;

    case KC_HEALTHY: {
        uint64_t beat_age_ns = kc_elapsed(now_ns, kc->last_beat_ns);
        int is_hang = (beat_age_ns > kc->params.beat_timeout_ns) ? 1 : 0;
        int is_overrun = (!is_hang && kc->last_budget_blown != 0) ? 1 : 0;

        if (!is_hang && !is_overrun) {
            kc->kicks++;
            out.actions = KC_ACT_KICK;
            break;
        }

        enum kc_reason reason = is_hang ? KC_REASON_HANG : KC_REASON_OVERRUN;
        int32_t target_pid = kc->ctl_pid;
        uint32_t cpu_pm = kc->last_cpu_permille;

        if (is_hang) {
            kc->triggers_hang++;
        } else {
            kc->triggers_overrun++;
        }

        /*
         * Invalidate the old controller registration before entering GRACE/STOPPED so
         * stale beats or a late disconnect pulse from the killed process are ignored.
         */
        kc_clear_ctl(kc);

        out.actions = KC_ACT_SET_FLAG | KC_ACT_KILL | KC_ACT_EVENT;
        kc->flag_raised = 1;
        out.kill_pid = target_pid;
        out.ctl_pid = target_pid;
        out.trigger = reason;

        uint32_t rec_cnt = kc_record_recovery(kc, now_ns);
        if (rec_cnt > kc->params.max_recoveries) {
            kc->state = KC_STOPPED;
            out.event_name = "KICKS_WITHHELD";
            out.event_tier = 3;
            out.reason = "too_many_recoveries";
            out.recoveries_in_window = rec_cnt;
        } else {
            kc->state = KC_GRACE;
            kc->grace_t0_ns = now_ns;
            kc->grace_reason = reason;
            kc->kicks++;
            out.actions |= KC_ACT_KICK;
            out.event_tier = 2;
            if (is_hang) {
                out.event_name = "HANG";
                out.beat_age_ms = beat_age_ns / KC_NS_PER_MS;
            } else {
                out.event_name = "OVERRUN";
                out.cpu_permille = cpu_pm;
            }
        }
        break;
    }

    case KC_GRACE: {
        uint64_t grace_elapsed_ns = kc_elapsed(now_ns, kc->grace_t0_ns);

        /*
         * Check recovery condition (b) first so rule (a) ("and the controller isn't
         * healthy yet") does not raise the flag on the very tick recovery completes.
         */
        int recovered = 0;
        if (kc->grace_have_new_ctl && kc->have_ctl && kc->healthy_streak_active &&
            kc->have_beat && kc->last_budget_blown == 0) {
            uint64_t streak_ns = kc_elapsed(now_ns, kc->healthy_since_ns);
            uint64_t last_age_ns = kc_elapsed(now_ns, kc->last_beat_ns);
            if (streak_ns >= kc->params.healthy_hold_ns &&
                last_age_ns <= kc->params.beat_timeout_ns) {
                recovered = 1;
            }
        }

        if (recovered) {
            enum kc_reason orig = kc->grace_reason;
            out.actions = KC_ACT_KICK | KC_ACT_EVENT;
            if (kc->flag_raised) {
                out.actions |= KC_ACT_CLEAR_FLAG;
                kc->flag_raised = 0;
            }
            kc->state = KC_HEALTHY;
            kc->grace_reason = KC_REASON_NONE;
            kc->grace_have_new_ctl = 0;
            kc->healthy_streak_active = 0;
            kc->healthy_since_ns = 0ull;
            kc->recoveries_ok++;
            kc->kicks++;

            out.event_name = "RECOVERED";
            out.event_tier = kc_reason_tier(orig);
            out.trigger = orig;
            out.ctl_pid = kc->ctl_pid;
            out.recovery_ms = grace_elapsed_ns / KC_NS_PER_MS;
            break;
        }

        /* Rule (a): after a DEATH, raise safe_state_req once flag_after_death_ns has elapsed. */
        if (kc->grace_reason == KC_REASON_DEATH && !kc->flag_raised &&
            grace_elapsed_ns >= kc->params.flag_after_death_ns) {
            kc->flag_raised = 1;
            out.actions |= KC_ACT_SET_FLAG;
        }

        /* Rules (c) and (d): kick while within grace_ns inclusive, else stop permanently. */
        if (grace_elapsed_ns <= kc->params.grace_ns) {
            kc->kicks++;
            out.actions |= KC_ACT_KICK;
        } else {
            enum kc_reason orig = kc->grace_reason;
            kc->state = KC_STOPPED;
            out.actions |= KC_ACT_EVENT;
            out.event_name = "KICKS_WITHHELD";
            out.event_tier = 3;
            out.reason = "grace_expired";
            out.trigger = orig;
        }
        break;
    }
    }

    if (res != NULL) {
        *res = out;
    }
    return out.actions;
}

const char *kc_reason_str(enum kc_reason r)
{
    switch (r) {
    case KC_REASON_DEATH:
        return "death";
    case KC_REASON_HANG:
        return "hang";
    case KC_REASON_OVERRUN:
        return "overrun";
    default:
        return "none";
    }
}

int kc_fmt_result_extra(const struct kc_result *res, char *buf, size_t size)
{
    if (buf == NULL || size == 0u) {
        return -1;
    }
    buf[0] = '\0';

    if (res == NULL || res->event_name == NULL) {
        return 0;
    }

    int n = 0;
    if (strcmp(res->event_name, "CTL_REGISTERED") == 0 ||
        strcmp(res->event_name, "CTL_DIED") == 0) {
        n = snprintf(buf, size, "\"pid\":%" PRId32 ",\"scoid\":%" PRId32,
                     res->ctl_pid, res->ctl_scoid);
    } else if (strcmp(res->event_name, "WDT_ARM_REQ") == 0) {
        n = snprintf(buf, size, "\"pid\":%" PRId32, res->ctl_pid);
    } else if (strcmp(res->event_name, "HANG") == 0) {
        n = snprintf(buf, size, "\"pid\":%" PRId32 ",\"beat_age_ms\":%" PRIu64,
                     res->kill_pid, res->beat_age_ms);
    } else if (strcmp(res->event_name, "OVERRUN") == 0) {
        n = snprintf(buf, size, "\"pid\":%" PRId32 ",\"cpu_permille\":%" PRIu32,
                     res->kill_pid, res->cpu_permille);
    } else if (strcmp(res->event_name, "RECOVERED") == 0) {
        n = snprintf(buf, size,
                     "\"pid\":%" PRId32 ",\"trigger\":\"%s\",\"recovery_ms\":%" PRIu64,
                     res->ctl_pid, kc_reason_str(res->trigger), res->recovery_ms);
    } else if (strcmp(res->event_name, "KICKS_WITHHELD") == 0) {
        const char *rs = (res->reason != NULL) ? res->reason : "unknown";
        if (res->recoveries_in_window > 0u) {
            n = snprintf(buf, size,
                         "\"reason\":\"%s\",\"trigger\":\"%s\",\"recoveries\":%" PRIu32,
                         rs, kc_reason_str(res->trigger), res->recoveries_in_window);
        } else {
            n = snprintf(buf, size, "\"reason\":\"%s\",\"trigger\":\"%s\"",
                         rs, kc_reason_str(res->trigger));
        }
    } else {
        return 0;
    }

    if (n < 0 || (size_t)n >= size) {
        buf[0] = '\0';
        return -1;
    }
    return n;
}

int kc_fmt_event(char *buf, size_t size, uint64_t t_mono_ns, const char *event,
                 int tier, const char *extra)
{
    if (buf == NULL || size == 0u) {
        return -1;
    }
    buf[0] = '\0';

    if (event == NULL || event[0] == '\0') {
        return -1;
    }
    if (strchr(event, '"') != NULL || strchr(event, '\n') != NULL) {
        return -1;
    }
    if (extra != NULL && strchr(extra, '\n') != NULL) {
        return -1;
    }

    char tier_buf[32];
    if (tier < 0) {
        snprintf(tier_buf, sizeof tier_buf, "null");
    } else {
        snprintf(tier_buf, sizeof tier_buf, "%d", tier);
    }

    char tmp[KC_EVENT_MAX_LEN + 2u];
    int n;
    if (extra != NULL && extra[0] != '\0') {
        n = snprintf(tmp, sizeof tmp,
                     "{\"t_mono_ns\":%" PRIu64 ",\"src\":\"kicker\",\"event\":\"%s\","
                     "\"fault_id\":null,\"tier\":%s,%s}",
                     t_mono_ns, event, tier_buf, extra);
    } else {
        n = snprintf(tmp, sizeof tmp,
                     "{\"t_mono_ns\":%" PRIu64 ",\"src\":\"kicker\",\"event\":\"%s\","
                     "\"fault_id\":null,\"tier\":%s}",
                     t_mono_ns, event, tier_buf);
    }

    if (n < 0 || (size_t)n > KC_EVENT_MAX_LEN || (size_t)n >= size) {
        buf[0] = '\0';
        return -1;
    }

    memcpy(buf, tmp, (size_t)n + 1u);
    return n;
}
