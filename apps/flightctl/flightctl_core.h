/*
 * flightctl_core: portable decision logic for TETHER's QNX 8.0 flight controller.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 *
 * No QNX headers and no heap allocation; host-tested under -Wconversion.
 */
#ifndef TETHER_FLIGHTCTL_CORE_H
#define TETHER_FLIGHTCTL_CORE_H

#include <stddef.h>
#include <stdint.h>

#include "hover_ctl.h"
#include "tether_bridge.h"
#include "tether_fault.h"

/* Plant parameter defaults matching host/sim/plant.py QuadPlant().params(). */
#define FC_PLANT_MASS 1.0
#define FC_PLANT_JXX 0.00342
#define FC_PLANT_JYY 0.00342
#define FC_PLANT_JZZ 0.0065
#define FC_PLANT_ARM 0.12
#define FC_PLANT_K_YAW 0.016
#define FC_PLANT_F_MAX 6.0

/* Control-step dt bounds. */
#define FC_DT_MAX_NS    50000000ull
#define FC_DT_DEFAULT_S 0.002

/* Event line limit (fits TETHER_EVENT_MAX_BYTES = 512 including NUL). */
#define FC_EVENT_MAX_LEN 511u

/* Maximum length of a HAM restart command line (excluding NUL). */
#define FC_RESTART_CMD_MAX 1024u

/* Data-stale episode transitions. */
#define FC_STALE_NONE  0
#define FC_STALE_BEGIN 1
#define FC_STALE_END   2

/* SEU sanity-check return codes. */
#define FC_SEU_OK     0
#define FC_SEU_PARAMS 1
#define FC_SEU_REF    2
#define FC_SEU_INTEG  3

/* Fault argument bounds for OVERRUN. */
#define FC_OVERRUN_MS_MIN 1u
#define FC_OVERRUN_MS_MAX 10000u
#define FC_OVERRUN_US_MIN 1u
#define FC_OVERRUN_US_MAX 10000u
/* Shortest ramp of a CREEP fault; the longest is FC_OVERRUN_MS_MAX. */
#define FC_CREEP_RAMP_MS_MIN 100u

/* Tumbling CPU utilization window for the control thread. */
struct fc_cpu_window {
    uint64_t window_ns;
    uint32_t threshold_permille;
    int      started;
    uint64_t t0_ns;
    uint64_t cpu0_ns;
    uint32_t last_permille;
    int      blown;
    uint64_t windows;
    uint64_t blown_windows;
};

/* Data-stale episode tracker. */
struct fc_stale {
    int      stale;
    uint64_t since_ns;
    uint64_t episodes;
    uint64_t max_ns;
};

/* Designated state block in which SEU fault injection flips bits. */
struct fc_seu_block {
    struct hover_ctl ctl;
    struct hover_ref ref;
};

/* Convert float bridge state to double hover_state; returns -EINVAL on NaN/Inf. */
int fc_state_from_tether(const struct tether_state *in, struct hover_state *out);

/* Compute step dt in seconds from simulation timestamps; flags integrator reset on discontinuities. */
double fc_dt(uint64_t prev_sim_ns, uint64_t cur_sim_ns, int have_prev, int *reset_needed);

/* Tumbling CPU utilization window: -EINVAL if window_ns < 1 ms or threshold not in 1..1000. */
int fc_cpu_init(struct fc_cpu_window *w, uint64_t window_ns, uint32_t threshold_permille);

/* Update CPU window; returns 1 when a window closed on this call, else 0. */
int fc_cpu_update(struct fc_cpu_window *w, uint64_t now_ns, uint64_t cpu_ns);

/* Update data-stale state; returns FC_STALE_BEGIN, FC_STALE_END (sets *dur_ns), or FC_STALE_NONE. */
int fc_stale_update(struct fc_stale *s, int got_frame, uint64_t now_ns, uint64_t *dur_ns);

/* Format one JSON object (no trailing newline, <= 511 bytes); returns length or -1 on error. */
int fc_fmt_event(char *buf, size_t size, uint64_t t_mono_ns, const char *event,
                 uint64_t fault_id, int tier, const char *extra);

/* Flip bit (byte bit/8, bit bit%8) in the SEU block; -EINVAL if bit >= 8*sizeof(*b). */
int fc_seu_flip(struct fc_seu_block *b, uint32_t bit);

/* Sanity-check SEU block against start-up golden copies; returns FC_SEU_OK/PARAMS/REF/INTEG. */
int fc_seu_check(const struct fc_seu_block *b, const struct hover_params *golden_p,
                 const struct hover_ref *golden_ref);

/* A CREEP fault's extra CPU per pass: rises linearly from 0 to peak_us over ramp_ns, then stays. */
uint32_t fc_creep_extra_us(uint64_t elapsed_ns, uint64_t ramp_ns, uint32_t peak_us);

/* Validate a received tether_fault_msg; returns 0 if valid, else -EINVAL. */
int fc_fault_validate(const struct tether_fault_msg *m, uint32_t seu_bits);

/*
 * Build a HAM restart command line from an absolute executable path and argv[1..argc-1].
 * Wraps exe_path or any argv[i] containing spaces/tabs (or empty) in double quotes.
 * Returns written length (<= FC_RESTART_CMD_MAX and < buf_size), -EINVAL if exe_path does
 * not start with '/' or inputs are invalid, or -ERANGE if it exceeds the limit/buffer.
 */
int fc_build_restart_cmd(char *buf, size_t buf_size, const char *exe_path,
                         int argc, char *const *argv);

#endif /* TETHER_FLIGHTCTL_CORE_H */
