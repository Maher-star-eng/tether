# Pinned versions

Every results JSON also records these values at run time (CLAUDE.md §5 item 6).
"TBD" means the tool is not installed yet. Fill it in from real command output.

| Component | Version | How it was checked |
|---|---|---|
| Host OS | TBD (Ubuntu; decision pending, see `docs/decisions.md` ENV-01) | `lsb_release -a` |
| Host kernel | TBD | `uname -r` |
| QEMU (installed) | TBD | `qemu-system-x86_64 --version` |
| QEMU source used to verify the device models | master `2bfbe39d0fff`, `v11.1.3`, `v8.2.2` | `docs/decisions.md` QEMU-* |
| QNX SDP | 8.0 (exact build TBD) | `qcc -V`, `uname -a` in the guest |
| qcc / gcc target | TBD | `qcc -V` |
| Python (host) | TBD on the Ubuntu host (Windows dev box: 3.12.10) | `python3 --version` |
| MuJoCo | 4.0.1 (Windows dev box venv; numpy 2.5.5); pinned in `host/requirements.txt` | `python3 -c "import mujoco; print(mujoco.__version__)"` |
| Host CPU | Intel Core i7-14650HX (16 cores / 24 threads), 31.6 GB RAM | Windows `Win32_Processor`, 2026-11-23 |
