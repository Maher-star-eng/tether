/*
 * sgemm_: single-precision matrix product in the Fortran BLAS column-major convention, the one symbol a SOFIE
 * header needs. C = alpha * op(A) * op(B) + beta * C. Plain loops: the models here are tiny.
 * Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
 */
#ifdef __cplusplus
extern "C"
#endif
void sgemm_(const char *transa, const char *transb, const int *m, const int *n, const int *k, const float *alpha,
            const float *a, const int *lda, const float *b, const int *ldb, const float *beta, float *c,
            const int *ldc)
{
    const int ta = (*transa != 'N' && *transa != 'n');
    const int tb = (*transb != 'N' && *transb != 'n');
    for (int j = 0; j < *n; j++) {
        for (int i = 0; i < *m; i++) {
            float s = 0.0f;
            for (int p = 0; p < *k; p++) {
                const float av = ta ? a[p + i * *lda] : a[i + p * *lda];
                const float bv = tb ? b[j + p * *ldb] : b[p + j * *ldb];
                s += av * bv;
            }
            float *dst = &c[i + j * *ldc];
            *dst = (*beta == 0.0f) ? *alpha * s : *alpha * s + *beta * *dst;
        }
    }
}
