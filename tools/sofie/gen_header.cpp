// Parse an ONNX model with SOFIE and write its inference header, weights embedded (Options::kNoWeightFile).
// Built on the host against SOFIE's own sources (tools/sofie/build_sofie.sh); no ROOT install.
// Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
#include <cstdio>

#include "TMVA/RModel.hxx"
#include "TMVA/RModelParser_ONNX.hxx"

using namespace TMVA::Experimental::SOFIE;

int main(int argc, char **argv)
{
    if (argc != 3) {
        std::fprintf(stderr, "usage: gen_header MODEL.onnx OUT.hxx\n");
        return 2;
    }
    RModelParser_ONNX parser;
    RModel model = parser.Parse(argv[1]);
    model.Generate(Options::kNoWeightFile);
    model.OutputGenerated(argv[2]);
    return 0;
}
