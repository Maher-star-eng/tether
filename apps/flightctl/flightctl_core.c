/*
 * flightctl_core: portable decision logic for TETHER's QNX 8.0 flight controller.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 */
#include "flightctl_core.h"

#include <errno.h>
#include <inttypes.h>
#include <math.h>
#include <stdio.h>
#include <string.h>

#define FC_CPU_MIN_WINDOW_NS 1000000ull /* 1 ms */

int fc_state_from_tether(const struct tether_state *in, struct hover_state *out)
{
    if (in == NULL || out == NULL) {
        return -EINVAL;
    }

    struct hover_state tmp;
    for (int i = 0; i < 3; i++) {
        double p = (double)in->pos[i];
        double v = (double)in->vel[i];
        double o = (double)in->omega[i];
        if (!isfinite(p) || !isfinite(v) || !isfinite(o)) {
            return -EINVAL;
        }
        tmp.pos[i] = p;
        tmp.vel[i] = v;
        tmp.omega[i] = o;
    }
    for (int i = 0; i < 4; i++) {
        double q = (double)in->quat[i];
        if (!isfinite(q)) {
            return -EINVAL;
        }
        tmp.quat[i] = q;
    }

    *out = tmp;
    return 0;
}

double fc_dt(uint64_t prev_sim_ns, uint64_t cur_sim_ns, int have_prev, int *reset_needed)
{
    if (have_prev && cur_sim_ns > prev_sim_ns) {
        uint64_t delta_ns = cur_sim_ns - prev_sim_ns;
        if (delta_ns <= FC_DT_MAX_NS) {
            if (reset_needed != NULL) {
                *reset_needed = 0;
            }
            return (double)delta_ns / 1e9;
        }
    }

    if (reset_needed != NULL) {
        *reset_needed = have_prev ? 1 : 0;
    }
    return FC_DT_DEFAULT_S;
}

int fc_cpu_init(struct fc_cpu_window *w, uint64_t window_ns, uint32_t threshold_permille)
{
    if (w == NULL || window_ns < FC_CPU_MIN_WINDOW_NS ||
        threshold_permille == 0u || threshold_permille > 1000u) {
        return -EINVAL;
    }

    memset(w, 0, sizeof *w);
    w->window_ns = window_ns;
    w->threshold_permille = threshold_permille;
    return 0;
}

int fc_cpu_update(struct fc_cpu_window *w, uint64_t now_ns, uint64_t cpu_ns)
{
    if (w == NULL || w->window_ns == 0u) {
        return 0;
    }

    if (!w->started) {
        w->started = 1;
        w->t0_ns = now_ns;
        w->cpu0_ns = cpu_ns;
        return 0;
    }

    if (now_ns < w->t0_ns || cpu_ns < w->cpu0_ns) {
        w->t0_ns = now_ns;
        w->cpu0_ns = cpu_ns;
        return 0;
    }

    uint64_t dt_ns = now_ns - w->t0_ns;
    if (dt_ns < w->window_ns) {
        return 0;
    }

    uint64_t dcpu_ns = cpu_ns - w->cpu0_ns;
    uint32_t permille;
    if (dcpu_ns >= dt_ns) {
        permille = 1000u;
    } else if (dcpu_ns <= UINT64_MAX / 1000ull) {
        permille = (uint32_t)((dcpu_ns * 1000ull) / dt_ns);
    } else {
        permille = (uint32_t)(dcpu_ns / (dt_ns / 1000ull));
        if (permille > 1000u) {
            permille = 1000u;
        }
    }

    w->last_permille = permille;
    w->blown = (permille > w->threshold_permille) ? 1 : 0;
    w->windows++;
    if (w->blown) {
        w->blown_windows++;
    }
    w->t0_ns = now_ns;
    w->cpu0_ns = cpu_ns;
    return 1;
}

int fc_stale_update(struct fc_stale *s, int got_frame, uint64_t now_ns, uint64_t *dur_ns)
{
    if (s == NULL) {
        return FC_STALE_NONE;
    }

    if (!got_frame) {
        if (!s->stale) {
            s->stale = 1;
            s->since_ns = now_ns;
            s->episodes++;
            return FC_STALE_BEGIN;
        }
        return FC_STALE_NONE;
    }

    if (s->stale) {
        uint64_t dur = (now_ns >= s->since_ns) ? (now_ns - s->since_ns) : 0ull;
        if (dur > s->max_ns) {
            s->max_ns = dur;
        }
        if (dur_ns != NULL) {
            *dur_ns = dur;
        }
        s->stale = 0;
        s->since_ns = 0ull;
        return FC_STALE_END;
    }

    return FC_STALE_NONE;
}

int fc_fmt_event(char *buf, size_t size, uint64_t t_mono_ns, const char *event,
                 uint64_t fault_id, int tier, const char *extra)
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

    char fault_buf[32];
    if (fault_id == 0u) {
        snprintf(fault_buf, sizeof fault_buf, "null");
    } else {
        snprintf(fault_buf, sizeof fault_buf, "%" PRIu64, fault_id);
    }

    char tier_buf[32];
    if (tier < 0) {
        snprintf(tier_buf, sizeof tier_buf, "null");
    } else {
        snprintf(tier_buf, sizeof tier_buf, "%d", tier);
    }

    char tmp[FC_EVENT_MAX_LEN + 2u];
    int n;
    if (extra != NULL && extra[0] != '\0') {
        n = snprintf(tmp, sizeof tmp,
                     "{\"t_mono_ns\":%" PRIu64 ",\"src\":\"flightctl\",\"event\":\"%s\","
                     "\"fault_id\":%s,\"tier\":%s,%s}",
                     t_mono_ns, event, fault_buf, tier_buf, extra);
    } else {
        n = snprintf(tmp, sizeof tmp,
                     "{\"t_mono_ns\":%" PRIu64 ",\"src\":\"flightctl\",\"event\":\"%s\","
                     "\"fault_id\":%s,\"tier\":%s}",
                     t_mono_ns, event, fault_buf, tier_buf);
    }

    if (n < 0 || (size_t)n > FC_EVENT_MAX_LEN || (size_t)n >= size) {
        buf[0] = '\0';
        return -1;
    }

    memcpy(buf, tmp, (size_t)n + 1u);
    return n;
}

int fc_seu_flip(struct fc_seu_block *b, uint32_t bit)
{
    if (b == NULL) {
        return -EINVAL;
    }
    size_t total_bits = 8u * sizeof(*b);
    if ((size_t)bit >= total_bits) {
        return -EINVAL;
    }

    uint8_t *bytes = (uint8_t *)b;
    size_t byte_idx = (size_t)(bit / 8u);
    uint8_t mask = (uint8_t)(1u << (bit % 8u));
    bytes[byte_idx] = (uint8_t)(bytes[byte_idx] ^ mask);
    return 0;
}

int fc_seu_check(const struct fc_seu_block *b, const struct hover_params *golden_p,
                 const struct hover_ref *golden_ref)
{
    if (b == NULL || golden_p == NULL || golden_ref == NULL) {
        return -EINVAL;
    }

    if (memcmp(&b->ctl.p, golden_p, sizeof(*golden_p)) != 0) {
        return FC_SEU_PARAMS;
    }
    if (memcmp(&b->ref, golden_ref, sizeof(*golden_ref)) != 0) {
        return FC_SEU_REF;
    }

    for (int i = 0; i < 3; i++) {
        double v = b->ctl.integ[i];
        if (!isfinite(v)) {
            return FC_SEU_INTEG;
        }
        if (golden_p->ki_pos[i] > 0.0) {
            double lim = golden_p->i_limit / golden_p->ki_pos[i];
            if (fabs(v) > lim) {
                return FC_SEU_INTEG;
            }
        } else {
            if (v != 0.0) {
                return FC_SEU_INTEG;
            }
        }
    }

    return FC_SEU_OK;
}

uint32_t fc_creep_extra_us(uint64_t elapsed_ns, uint64_t ramp_ns, uint32_t peak_us)
{
    if (ramp_ns == 0u || elapsed_ns >= ramp_ns) {
        return peak_us;
    }
    return (uint32_t)((uint64_t)peak_us * (elapsed_ns / 1000u) / (ramp_ns / 1000u + 1u));
}

int fc_fault_validate(const struct tether_fault_msg *m, uint32_t seu_bits)
{
    if (m == NULL) {
        return -EINVAL;
    }
    if (m->type != TETHER_FAULT_MSG_TYPE ||
        m->version != TETHER_FAULT_MSG_VERSION ||
        m->fault_id == 0u) {
        return -EINVAL;
    }

    switch (m->fault) {
    case TETHER_FAULT_CRASH:
    case TETHER_FAULT_HANG:
        if (m->arg != 0u || m->arg2 != 0u) {
            return -EINVAL;
        }
        return 0;

    case TETHER_FAULT_OVERRUN:
        if (m->arg < FC_OVERRUN_MS_MIN || m->arg > FC_OVERRUN_MS_MAX ||
            m->arg2 < FC_OVERRUN_US_MIN || m->arg2 > FC_OVERRUN_US_MAX) {
            return -EINVAL;
        }
        return 0;

    case TETHER_FAULT_CREEP:
        if (m->arg < FC_CREEP_RAMP_MS_MIN || m->arg > FC_OVERRUN_MS_MAX ||
            m->arg2 < FC_OVERRUN_US_MIN || m->arg2 > FC_OVERRUN_US_MAX) {
            return -EINVAL;
        }
        return 0;

    case TETHER_FAULT_SEU:
        if (m->arg >= seu_bits || m->arg2 != 0u) {
            return -EINVAL;
        }
        return 0;

    default:
        return -EINVAL;
    }
}

static int fc_append_arg(char *buf, size_t *pos, size_t limit, const char *arg, int need_sep)
{
    if (arg == NULL) {
        return -EINVAL;
    }

    int quote = (arg[0] == '\0') ? 1 : 0;
    size_t len = 0u;
    for (const char *p = arg; *p != '\0'; p++) {
        if (*p == '"' || *p == '\n' || *p == '\r') {
            return -EINVAL;
        }
        if (*p == ' ' || *p == '\t') {
            quote = 1;
        }
        len++;
    }
    if (len > limit) {
        return -ERANGE;
    }

    size_t need = len + (need_sep ? 1u : 0u) + (quote ? 2u : 0u);
    if (need > limit - *pos) {
        return -ERANGE;
    }

    if (need_sep) {
        buf[(*pos)++] = ' ';
    }
    if (quote) {
        buf[(*pos)++] = '"';
    }
    if (len > 0u) {
        memcpy(buf + *pos, arg, len);
        *pos += len;
    }
    if (quote) {
        buf[(*pos)++] = '"';
    }
    return 0;
}

int fc_build_restart_cmd(char *buf, size_t buf_size, const char *exe_path,
                         int argc, char *const *argv)
{
    if (buf == NULL || buf_size == 0u) {
        return -EINVAL;
    }
    buf[0] = '\0';

    if (exe_path == NULL || exe_path[0] != '/' || argc < 1 ||
        (argc > 1 && argv == NULL)) {
        return -EINVAL;
    }

    size_t limit = buf_size - 1u;
    if (limit > FC_RESTART_CMD_MAX) {
        limit = FC_RESTART_CMD_MAX;
    }

    size_t pos = 0u;
    int rc = fc_append_arg(buf, &pos, limit, exe_path, 0);
    if (rc != 0) {
        buf[0] = '\0';
        return rc;
    }

    for (int i = 1; i < argc; i++) {
        rc = fc_append_arg(buf, &pos, limit, argv[i], 1);
        if (rc != 0) {
            buf[0] = '\0';
            return rc;
        }
    }

    buf[pos] = '\0';
    return (int)pos;
}
