/* Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0 */
#include "hover_ctl.h"

#include <errno.h>
#include <math.h>
#include <stddef.h>

#define HOVER_PI     3.14159265358979323846
#define HOVER_TZ_MIN 1e-6
#define HOVER_EPS    1e-12

static double clampd(double x, double lo, double hi)
{
    if (x < lo) {
        return lo;
    }
    if (x > hi) {
        return hi;
    }
    return x;
}

static int finite_vec(const double *v, int n)
{
    for (int i = 0; i < n; i++) {
        if (!isfinite(v[i])) {
            return 0;
        }
    }
    return 1;
}

static void cross3(const double a[3], const double b[3], double out[3])
{
    out[0] = a[1] * b[2] - a[2] * b[1];
    out[1] = a[2] * b[0] - a[0] * b[2];
    out[2] = a[0] * b[1] - a[1] * b[0];
}

static int params_valid(const struct hover_params *p)
{
    if (p == NULL) {
        return 0;
    }
    if (!isfinite(p->mass) || p->mass <= 0.0 ||
        !isfinite(p->g) || p->g <= 0.0 ||
        !isfinite(p->jxx) || p->jxx <= 0.0 ||
        !isfinite(p->jyy) || p->jyy <= 0.0 ||
        !isfinite(p->jzz) || p->jzz <= 0.0 ||
        !isfinite(p->arm) || p->arm <= 0.0 ||
        !isfinite(p->k_yaw) || p->k_yaw <= 0.0 ||
        !isfinite(p->f_max) || p->f_max <= 0.0 ||
        !isfinite(p->i_limit) || p->i_limit < 0.0 ||
        !isfinite(p->tilt_max_rad) || p->tilt_max_rad <= 0.0 ||
        p->tilt_max_rad >= 0.5 * HOVER_PI) {
        return 0;
    }
    for (int i = 0; i < 3; i++) {
        if (!isfinite(p->kp_pos[i]) || p->kp_pos[i] < 0.0 ||
            !isfinite(p->kd_pos[i]) || p->kd_pos[i] < 0.0 ||
            !isfinite(p->ki_pos[i]) || p->ki_pos[i] < 0.0 ||
            !isfinite(p->k_att[i]) || p->k_att[i] < 0.0 ||
            !isfinite(p->k_rate[i]) || p->k_rate[i] < 0.0) {
            return 0;
        }
    }
    return 1;
}

int hover_init(struct hover_ctl *c, const struct hover_params *p)
{
    if (c == NULL || !params_valid(p)) {
        return -EINVAL;
    }
    c->p = *p;
    hover_reset(c);
    return 0;
}

void hover_reset(struct hover_ctl *c)
{
    if (c == NULL) {
        return;
    }
    c->integ[0] = 0.0;
    c->integ[1] = 0.0;
    c->integ[2] = 0.0;
}

void hover_default_params(struct hover_params *p, double mass, double jxx, double jyy, double jzz,
                          double arm, double k_yaw, double f_max)
{
    if (p == NULL) {
        return;
    }
    p->mass = mass;
    p->g = 9.81;
    p->jxx = jxx;
    p->jyy = jyy;
    p->jzz = jzz;
    p->arm = arm;
    p->k_yaw = k_yaw;
    p->f_max = f_max;

    /*
     * Position PID (m/s^2 per m, m/s, m*s).
     * ki_pos is tuned from 0.5 to 0.15 so the integral windup during a 1 m takeoff
     * settles well inside the 0.05 m envelope by t = 6 s (~0.028 m vs 0.065 m at ki = 0.5).
     */
    for (int i = 0; i < 3; i++) {
        p->kp_pos[i] = 4.0;
        p->kd_pos[i] = 3.6;
        p->ki_pos[i] = 0.15;
    }
    p->i_limit = 2.0;

    /* Attitude SO(3) gains: roll/pitch wn = 15 rad/s, yaw wn = 6 rad/s, zeta = 0.9. */
    const double wn_rp = 15.0;
    const double wn_yaw = 6.0;
    const double zeta = 0.9;

    p->k_att[0] = jxx * (wn_rp * wn_rp);
    p->k_att[1] = jyy * (wn_rp * wn_rp);
    p->k_att[2] = jzz * (wn_yaw * wn_yaw);

    p->k_rate[0] = jxx * (2.0 * zeta * wn_rp);
    p->k_rate[1] = jyy * (2.0 * zeta * wn_rp);
    p->k_rate[2] = jzz * (2.0 * zeta * wn_yaw);

    p->tilt_max_rad = 30.0 * (HOVER_PI / 180.0);
}

int hover_step(struct hover_ctl *c, const struct hover_state *s, const struct hover_ref *r,
               double dt, float motor_out[4])
{
    if (c == NULL || s == NULL || r == NULL || motor_out == NULL) {
        return -EINVAL;
    }
    if (!params_valid(&c->p) || !isfinite(dt) || dt <= 0.0) {
        return -EINVAL;
    }
    if (!finite_vec(s->pos, 3) || !finite_vec(s->vel, 3) ||
        !finite_vec(s->quat, 4) || !finite_vec(s->omega, 3) ||
        !finite_vec(r->pos, 3) || !isfinite(r->yaw)) {
        return -EINVAL;
    }

    double qnorm2 = s->quat[0] * s->quat[0] + s->quat[1] * s->quat[1] +
                    s->quat[2] * s->quat[2] + s->quat[3] * s->quat[3];
    if (qnorm2 < HOVER_EPS) {
        return -EINVAL;
    }

    /* a) Position PID in world frame + thrust vector + tilt limit. */
    double a_cmd[3];
    for (int i = 0; i < 3; i++) {
        double e = r->pos[i] - s->pos[i];
        double ki = c->p.ki_pos[i];
        if (ki > HOVER_EPS) {
            double lim = c->p.i_limit / ki;
            c->integ[i] = clampd(c->integ[i] + e * dt, -lim, lim);
        } else {
            c->integ[i] = 0.0;
        }
        a_cmd[i] = c->p.kp_pos[i] * e - c->p.kd_pos[i] * s->vel[i] + ki * c->integ[i];
    }

    double T[3] = {
        c->p.mass * a_cmd[0],
        c->p.mass * a_cmd[1],
        c->p.mass * (a_cmd[2] + c->p.g),
    };
    if (T[2] <= HOVER_TZ_MIN) {
        T[0] = 0.0;
        T[1] = 0.0;
        T[2] = HOVER_TZ_MIN;
    } else {
        double t_horiz = sqrt(T[0] * T[0] + T[1] * T[1]);
        double t_horiz_max = T[2] * tan(c->p.tilt_max_rad);
        if (t_horiz > t_horiz_max && t_horiz > HOVER_EPS) {
            double scale = t_horiz_max / t_horiz;
            T[0] *= scale;
            T[1] *= scale;
        }
    }

    /* b) Desired attitude R_d = [x_d y_d z_d] (columns). */
    double t_norm = sqrt(T[0] * T[0] + T[1] * T[1] + T[2] * T[2]);
    double z_d[3] = {T[0] / t_norm, T[1] / t_norm, T[2] / t_norm};
    double x_c[3] = {cos(r->yaw), sin(r->yaw), 0.0};
    double y_d[3];
    cross3(z_d, x_c, y_d);
    double yd_norm = sqrt(y_d[0] * y_d[0] + y_d[1] * y_d[1] + y_d[2] * y_d[2]);
    if (yd_norm > HOVER_EPS) {
        y_d[0] /= yd_norm;
        y_d[1] /= yd_norm;
        y_d[2] /= yd_norm;
    } else {
        y_d[0] = -sin(r->yaw);
        y_d[1] = cos(r->yaw);
        y_d[2] = 0.0;
    }
    double x_d[3];
    cross3(y_d, z_d, x_d);

    double R_d[3][3] = {
        {x_d[0], y_d[0], z_d[0]},
        {x_d[1], y_d[1], z_d[1]},
        {x_d[2], y_d[2], z_d[2]},
    };

    /* c) Current R from quat (w,x,y,z) and geometric SO(3) attitude error. */
    double inv_q = 1.0 / sqrt(qnorm2);
    double qw = s->quat[0] * inv_q;
    double qx = s->quat[1] * inv_q;
    double qy = s->quat[2] * inv_q;
    double qz = s->quat[3] * inv_q;

    double R[3][3] = {
        {1.0 - 2.0 * (qy * qy + qz * qz), 2.0 * (qx * qy - qw * qz),       2.0 * (qx * qz + qw * qy)},
        {2.0 * (qx * qy + qw * qz),       1.0 - 2.0 * (qx * qx + qz * qz), 2.0 * (qy * qz - qw * qx)},
        {2.0 * (qx * qz - qw * qy),       2.0 * (qy * qz + qw * qx),       1.0 - 2.0 * (qx * qx + qy * qy)},
    };

    double E[3][3];
    for (int i = 0; i < 3; i++) {
        for (int j = 0; j < 3; j++) {
            E[i][j] = R_d[0][i] * R[0][j] + R_d[1][i] * R[1][j] + R_d[2][i] * R[2][j];
        }
    }
    double e_R[3] = {
        0.5 * (E[2][1] - E[1][2]),
        0.5 * (E[0][2] - E[2][0]),
        0.5 * (E[1][0] - E[0][1]),
    };

    double j_omega[3] = {
        c->p.jxx * s->omega[0],
        c->p.jyy * s->omega[1],
        c->p.jzz * s->omega[2],
    };
    double gyro[3];
    cross3(s->omega, j_omega, gyro);

    double M[3] = {
        -c->p.k_att[0] * e_R[0] - c->p.k_rate[0] * s->omega[0] + gyro[0],
        -c->p.k_att[1] * e_R[1] - c->p.k_rate[1] * s->omega[1] + gyro[1],
        -c->p.k_att[2] * e_R[2] - c->p.k_rate[2] * s->omega[2] + gyro[2],
    };

    /* d) Collective thrust projected onto current body z, clamped to [0, 4*f_max]. */
    double f_coll = T[0] * R[0][2] + T[1] * R[1][2] + T[2] * R[2][2];
    f_coll = clampd(f_coll, 0.0, 4.0 * c->p.f_max);

    /* e) Orthogonal mixer for rotors 0..3 at (+d,-d), (+d,+d), (-d,+d), (-d,-d). */
    double d = c->p.arm;
    double k = c->p.k_yaw;
    double inv_4d2 = 1.0 / (4.0 * d * d);
    double inv_4k2 = 1.0 / (4.0 * k * k);
    double rx[4] = { d,  d, -d, -d};
    double ry[4] = {-d,  d,  d, -d};
    double rc[4] = {-k,  k, -k,  k};

    for (int i = 0; i < 4; i++) {
        double f_i = 0.25 * f_coll
                     + ry[i] * M[0] * inv_4d2
                     - rx[i] * M[1] * inv_4d2
                     + rc[i] * M[2] * inv_4k2;
        f_i = clampd(f_i, 0.0, c->p.f_max);
        motor_out[i] = (float)(f_i / c->p.f_max);
    }

    return 0;
}
