/* Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0 */
#ifndef TETHER_HOVER_CTL_H
#define TETHER_HOVER_CTL_H

#if defined(_WIN32)
#define HOVER_CTL_API __declspec(dllexport)
#else
#define HOVER_CTL_API
#endif

#ifdef __cplusplus
extern "C" {
#endif

struct hover_params {
    double mass, g, jxx, jyy, jzz, arm, k_yaw, f_max;
    double kp_pos[3], kd_pos[3], ki_pos[3], i_limit;   /* accel units m/s^2 */
    double k_att[3], k_rate[3];                        /* moments N*m */
    double tilt_max_rad;
};

struct hover_state {
    double pos[3], vel[3], quat[4] /* w,x,y,z world<-body */, omega[3] /* body */;
};

struct hover_ref {
    double pos[3];
    double yaw;
};

struct hover_ctl {
    struct hover_params p;
    double integ[3];
};

HOVER_CTL_API int  hover_init(struct hover_ctl *c, const struct hover_params *p);  /* -EINVAL on bad params */
HOVER_CTL_API void hover_reset(struct hover_ctl *c);                                /* clears the integrator */
HOVER_CTL_API void hover_default_params(struct hover_params *p, double mass, double jxx, double jyy, double jzz,
                                        double arm, double k_yaw, double f_max);
HOVER_CTL_API int  hover_step(struct hover_ctl *c, const struct hover_state *s, const struct hover_ref *r,
                              double dt, float motor_out[4]);                       /* 0, or -EINVAL */

#ifdef __cplusplus
}
#endif

#endif /* TETHER_HOVER_CTL_H */
