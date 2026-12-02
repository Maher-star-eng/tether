#!/usr/bin/env bash
# Boot the QNX image under QEMU/KVM (q35) with the two TETHER devices and a QMP socket.
# Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
#
# Tested 2026-12-02 with QEMU 8.2.2 and the SDP 8.0.6 image (docs/decisions.md ENV-05).
#
# Usage: scripts/run-qemu.sh [--doorbell] [--print] [-- extra QEMU args]
#   --doorbell  ivshmem-doorbell (always MSI-X) through ivshmem-server, instead of ivshmem-plain
#   --print     print the QEMU command line and exit
#
# Boot-specific arguments (IFS or kernel, disk, memory, console) come from scripts/qemu-base.args,
# one argument per line, '#' for comments, taken from what mkqnximage itself uses
# (docs/decisions.md VERIFY-QNX-03). @IMAGE_DIR@ in that file becomes the image directory. A file
# named qemu-base.args inside the image directory takes precedence. This script adds the
# accelerator, machine, CPU, watchdog, shared memory and QMP. Device facts: docs/decisions.md QEMU-*.
#
# Environment (defaults in brackets):
#   QEMU                   [qemu-system-x86_64]
#   TETHER_IMAGE_DIR       [<repo>/build/image]
#   TETHER_QEMU_BASE_ARGS  [$TETHER_IMAGE_DIR/qemu-base.args if it exists, else scripts/qemu-base.args]
#   TETHER_SHM             [/dev/shm/tether]       shared memory file (plain mode)
#   TETHER_SHM_SIZE        [4M]                    must be a power of two
#   TETHER_QMP             [/tmp/tether-qmp.sock]
#   TETHER_IVSHMEM_SOCK    [/tmp/tether.sock]      ivshmem-server socket (doorbell mode)
#   TETHER_SMP             [2]
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
QEMU="${QEMU:-qemu-system-x86_64}"
IMAGE_DIR="${TETHER_IMAGE_DIR:-$REPO/build/image}"
BASE_ARGS_FILE="${TETHER_QEMU_BASE_ARGS:-}"
if [ -z "$BASE_ARGS_FILE" ]; then
    BASE_ARGS_FILE="$IMAGE_DIR/qemu-base.args"
    [ -f "$BASE_ARGS_FILE" ] || BASE_ARGS_FILE="$REPO/scripts/qemu-base.args"
fi
SHM_PATH="${TETHER_SHM:-/dev/shm/tether}"
SHM_SIZE="${TETHER_SHM_SIZE:-4M}"
QMP_SOCK="${TETHER_QMP:-/tmp/tether-qmp.sock}"
IVSHMEM_SOCK="${TETHER_IVSHMEM_SOCK:-/tmp/tether.sock}"
SMP="${TETHER_SMP:-2}"

die()   { echo "run-qemu: $*" >&2; exit 1; }
usage() { sed -n '2,/^set -euo/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; }

mode=plain
print_only=0
extra=()
while [ $# -gt 0 ]; do
    case "$1" in
        --doorbell) mode=doorbell ;;
        --print)    print_only=1 ;;
        --)         shift; extra=("$@"); break ;;
        -h|--help)  usage; exit 0 ;;
        *)          die "unknown option '$1' (try --help)" ;;
    esac
    shift
done

# ---- Pre-flight checks ----
command -v "$QEMU" >/dev/null || die "$QEMU not found."
if [ "$print_only" -eq 0 ]; then
    [ -r /dev/kvm ] && [ -w /dev/kvm ] || die "/dev/kvm is missing or not writable (is your user in the 'kvm' group?)."
fi
devices="$("$QEMU" -device help 2>&1)"
for d in i6300esb ivshmem-plain ivshmem-doorbell; do
    grep -q "\"$d\"" <<<"$devices" || die "this QEMU build has no '$d' device."
done
[ -f "$BASE_ARGS_FILE" ] || die "missing $BASE_ARGS_FILE.
It holds the boot arguments, one per line (docs/decisions.md VERIFY-QNX-03)."

base=()
while IFS= read -r line; do
    case "$line" in ''|'#'*) continue ;; esac
    base+=("${line//@IMAGE_DIR@/$IMAGE_DIR}")
done <"$BASE_ARGS_FILE"

has_arg() { local a; for a in "${base[@]}" "${extra[@]}"; do [ "$a" = "$1" ] && return 0; done; return 1; }

for a in -machine -M -cpu -enable-kvm -accel -smp -qmp -watchdog-action -action; do
    has_arg "$a" && die "$BASE_ARGS_FILE sets $a; this script sets it. Remove it from the file."
done

# ---- TETHER arguments ----
args=(-accel kvm -machine q35 -cpu host -smp "$SMP")
has_arg -m || args+=(-m 1G)
if ! has_arg -nographic && ! has_arg -display; then args+=(-display none); fi
if ! has_arg -nographic && ! has_arg -serial;  then args+=(-serial mon:stdio); fi

# Watchdog: stage-2 expiry sends QMP WATCHDOG, then resets the VM (QEMU-ACT-01, -04).
args+=(-device i6300esb -action watchdog=reset)
args+=(-qmp "unix:$QMP_SOCK,server=on,wait=off")

server_pid=""
cleanup() { [ -n "$server_pid" ] && kill "$server_pid" 2>/dev/null || true; }

if [ "$mode" = plain ]; then
    args+=(-object "memory-backend-file,id=hm,share=on,mem-path=$SHM_PATH,size=$SHM_SIZE")
    args+=(-device ivshmem-plain,memdev=hm)
else
    args+=(-chardev "socket,path=$IVSHMEM_SOCK,id=ivsh")
    args+=(-device ivshmem-doorbell,chardev=ivsh,vectors=1)
fi

cmd=("$QEMU" "${base[@]}" "${args[@]}" "${extra[@]}")

if [ "$print_only" -eq 1 ]; then
    printf '%q ' "${cmd[@]}"; echo
    exit 0
fi

if [ "$mode" = plain ]; then
    # Create the file up front so the host bridge can open it before QEMU starts.
    [ -e "$SHM_PATH" ] || truncate -s "$SHM_SIZE" "$SHM_PATH"
    exec "${cmd[@]}"
fi

# Doorbell mode: start ivshmem-server in the foreground (-F), in the background of this script.
command -v ivshmem-server >/dev/null || die "ivshmem-server not found."
trap cleanup EXIT INT TERM
ivshmem-server -F -S "$IVSHMEM_SOCK" -M tether -l "$SHM_SIZE" -n 1 &
server_pid=$!
for _ in $(seq 50); do [ -S "$IVSHMEM_SOCK" ] && break; sleep 0.1; done
[ -S "$IVSHMEM_SOCK" ] || die "ivshmem-server did not create $IVSHMEM_SOCK."
"${cmd[@]}"
