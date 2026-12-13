#!/usr/bin/env bash
# Build a headless x86_64 QNX 8.0 image for QEMU with mkqnximage.
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
#
# Tested 2026-12-02 with SDP 8.0.6 (docs/decisions.md ENV-05). The mkqnximage options used here
# are checked against `mkqnximage --help` at run time (VERIFY-QNX-02).
#
# The guest programs that are already built (make -C tools/probe, make -C tools/killtest) are added
# to the image's system partition, so they are in /system/bin when the guest boots.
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

mkdir -p "$IMAGE_DIR/local/snippets"
snippet="$IMAGE_DIR/local/snippets/system_files.custom"
{
    echo "# local/snippets/system_files.custom (written by scripts/build-image.sh)"
    for tool in tools/probe/pci-probe tools/killtest/wdt-bite tools/killtest/shm-pingpong tools/killtest/clock-tick drivers/wdt-i6300esb/wdt-i6300esb tools/wdtctl/wdtctl drivers/devp-ivshmem/devp-ivshmem tools/tetherctl/tetherctl apps/flightctl/flightctl apps/flightctl/flightctl-ai apps/kicker/kicker apps/seu-inject/seu-inject tools/latency/tether-latency; do
        [ -f "$REPO/$tool" ] && echo "[perms=0755] bin/$(basename "$tool")=$REPO/$tool"
    done
    # flightctl links libham.so.2, which the default image does not carry (goes to /system/lib).
    # The HAM daemon itself and hamctrl are not in the default image either (KH-01); both come from the
    # SDK's target tree (usr/sbin). `slay` is already in the default image, at /system/bin/slay (not /proc/boot).
    if [ -f "$REPO/apps/flightctl/flightctl" ]; then
        echo "[uid=0 gid=0 perms=0755] lib/libham.so.2=usr/lib/libham.so.2"
        echo "[uid=0 gid=0 perms=0755] bin/ham=usr/sbin/ham"
        echo "[uid=0 gid=0 perms=0755] bin/hamctrl=usr/sbin/hamctrl"
    fi
} >"$snippet"
cd "$IMAGE_DIR"
echo "build-image: building in $IMAGE_DIR"
echo "build-image: guest programs added to /system/bin: $(grep -c '^\[perms' "$snippet" || true)"
set -x
mkqnximage --type=qemu --arch=x86_64 --graphics=no --build "$@"
