# tools/latency

`tether-latency`: a cyclictest-style wake-up error histogram for a QNX 8.0 guest (rules: `docs/decisions.md` LAT-01).

- `tether_latency.c` (QNX guest): a `SCHED_FIFO` thread sleeps with `clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME)` to deadlines one period apart. The wake-up error is the guest `CLOCK_MONOTONIC` time right after the sleep minus the deadline. Options: `-p` period in µs (default 1000), `-d` seconds, `-P` priority, `-c` CPU to pin to, `-s` number of busy guest-stress threads, `-S` their priority. It prints one JSON line with min, average, p50, p99, p99.9 and max in µs, and counts over 100 µs, 1 ms and 100 ms.
- `run_latency_qemu.py` (WSL2 host): boots the image once and runs six conditions: idle, host stress and guest stress, each unpinned and pinned to CPU 1, 60 s at 1 kHz each. Writes `results/tether-latency.json`.
- Build: `source ~/qnx800/qnxsdp-env.sh && make -C tools/latency`. Tests: `python -m unittest discover -s tools/latency -p "test_*.py"`.

QEMU/KVM nested in WSL2. Virtualisation-dominated: use the numbers to compare conditions, not as absolute latencies. The QNX clock tick is 1 ms (`clock-tick`), which bounds how precisely a 1 kHz sleep can wake.
