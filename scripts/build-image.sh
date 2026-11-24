#!/usr/bin/env bash
# Build a headless x86_64 QNX 8.0 image for QEMU with mkqnximage.
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
#
# UNTESTED: written on 2026-11-23, before the SDP was installed. The mkqnximage options used
# here are checked against `mkqnximage --help` at run time (docs/decisions.md VERIFY-QNX-02).
#
# Usage: scripts/build-image.sh [extra mkqnximage options]
# Environment:
#   QNX_ENV           path to qnxsdp-env.sh   (default: ~/qnx800/qnxsdp-env.sh)
#   TETHER_IMAGE_DIR  where the image is built (default: <repo>/build/image, git-ignored)
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
QNX_ENV="${QNX_ENV:-$HOME/qnx800/qnxsdp-env.sh}"
IMAGE_DIR="${TETHER_IMAGE_DIR:-$REPO/build/image}"

die() { echo "build-image: $*" >&2; exit 1; }

[ -f "$QNX_ENV" ] || die "QNX SDP environment script not found at $QNX_ENV (set QNX_ENV)."

# qnxsdp-env.sh is not written for `set -u`.
set +u
# shellcheck disable=SC1090
source "$QNX_ENV" >/dev/null
set -u

command -v mkqnximage >/dev/null || die "mkqnximage is not on PATH after sourcing $QNX_ENV."

help="$(mkqnximage --help 2>&1 || true)"
for opt in --type --arch --graphics --build; do
    grep -q -- "$opt" <<<"$help" \
        || die "mkqnximage --help does not list '$opt'. Fix this script and docs/decisions.md VERIFY-QNX-02."
done

mkdir -p "$IMAGE_DIR"
cd "$IMAGE_DIR"
echo "build-image: building in $IMAGE_DIR"
set -x
mkqnximage --type=qemu --arch=x86_64 --graphics=no --build "$@"
