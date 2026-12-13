// Run a generated SOFIE model once per input line and print the output: the pre-check's test program.
// Session is built once; doInfer writes into the caller's buffer. Compiled with -DMODEL_HEADER and -DMODEL_NS.
// Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
#include <cstddef>
#include <cstdio>

#include MODEL_HEADER

int main()
{
    static MODEL_NS::Session session;
    float x[8], y[1];
    while (std::scanf("%f %f %f %f %f %f %f %f", &x[0], &x[1], &x[2], &x[3], &x[4], &x[5], &x[6], &x[7]) == 8) {
        MODEL_NS::doInfer(session, x, y);
        std::printf("%.9g\n", y[0]);
    }
    return 0;
}
