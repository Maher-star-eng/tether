# pci-probe

Finds the two TETHER devices through the QNX 8.0 PCI server and prints their location, BARs,
IRQs and capabilities. It only reads; it never writes config space or registers.

Status: **untested**. Written on 2026-11-23, before the SDP was installed. API names are
tracked as `VERIFY-QNX-01` in `docs/decisions.md`.

## Build (host)

```bash
source ~/qnx800/qnxsdp-env.sh
make -C tools/probe
```

## Environment exit check (by Nov 25)

1. On the host, before or after boot, write a marker into the shared memory:
   ```bash
   printf 'TETHER-HELLO-%s' "$(date +%s)" | dd of=/dev/shm/tether conv=notrunc status=none
   ```
2. Copy `pci-probe` into the guest and run it as root:
   ```
   pci-tool -v          # the QNX listing should show 8086:25ab and 1af4:1110
   ./pci-probe -d       # both devices found; BAR2 dump starts with TETHER-HELLO-...
   ```
3. Paste the real output into `docs/gates/` or `results/`.

Expected shape of the output (device numbers and addresses will differ):

```
i6300esb watchdog 8086:25ab at 0:N.0
    capability 0x05 (MSI): absent
    capability 0x10 (PCI Express): absent
    capability 0x11 (MSI-X): absent
    CONFIG 0x60 = 0x0000 (reboot enabled, 1 kHz scale, stage-1 int type 0)
    LOCK   0x68 = 0x00 (enabled 0, locked 0, free-run 0)
    BAR0: addr 0x... size 0x10 ...
ivshmem 1af4:1110 at 0:M.0
    BAR0: addr 0x... size 0x100 ...
    BAR2: addr 0x... size 0x400000 ...
    BAR2 first 64 bytes:
      0000: 54 45 54 48 45 52 2d 48 45 4c 4c 4f ...  |TETHER-HELLO...|
found 2 of 2 devices
```
