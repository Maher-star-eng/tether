# Pinned versions

Every results JSON also records these values at run time (CLAUDE.md §5 item 6).
"TBD" means the tool is not installed yet (QNX SDP and `qcc` only). Fill it in from real command output.

| Component | Version | How it was checked |
|---|---|---|
| Host OS | Ubuntu 24.04.5 LTS under WSL2 (WSL 3.0.5.0, WSLg 1.0.79) on Windows 11 Home 10.0.26300; KVM nested under Hyper-V (`docs/decisions.md` ENV-02) | `head -4 /etc/os-release`, `wsl --version` |
| Host kernel | 6.18.58.1-microsoft-standard-WSL2 | `uname -r` |
| WSL VM resources | 20 CPUs, 23 GB RAM visible, from the user's existing `%UserProfile%\.wslconfig` (`memory=24GB`, `swap=32GB`, `processors=20`; unchanged) | `nproc`, `free -h` |
| QEMU (installed) | 8.2.2 (Debian 1:8.2.2+ds-0ubuntu1.18), run with `-accel kvm`; `query-kvm` enabled | `qemu-system-x86_64 --version`; `results/env-wsl2-smoke.json` |
| QEMU source used to verify the device models | master `2bfbe39d0fff`, `v11.1.3`, `v8.2.2` | `docs/decisions.md` QEMU-* |
| QNX SDP | 8.0 (exact build TBD) | `qcc -V`, `uname -a` in the guest |
| qcc / gcc target | TBD | `qcc -V` |
| Host C compiler (WSL) | gcc 13.3.0 (Ubuntu 13.3.0-6ubuntu2~24.04.1), from `build-essential` | `gcc --version` |
| Python (host) | WSL: 3.12.3 (system, repo venv `~/tether/.venv`); Windows dev box: 3.12.10 | `python3 --version` |
| MuJoCo | 4.0.1 (numpy 2.5.5) in both the WSL venv and the Windows dev box venv; pinned in `host/requirements.txt` | `python3 -c "import mujoco; print(mujoco.__version__)"` |
| Video encoder (tools/video only) | imageio-ffmpeg 0.8.1, bundling ffmpeg 9.0.2 (gyan.dev essentials); pinned in `host/requirements-video.txt`; installed only in the repo `.venv` (Maher approved, 2026-11-24) | `python -c "import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())"` then `-version` |
| Browser for dashboard capture | Chrome 158.0.8127.88 (headless, throwaway profile) | `/json/version` over CDP; recorded in each video `manifest.json` |
| Host CPU | Intel Core i7-14650HX (16 cores / 24 threads), 31.6 GB RAM | Windows `Win32_Processor`, 2026-11-23 |
| Timing label | Every timing number is "QEMU/KVM nested in WSL2" and reported as a comparison (`docs/decisions.md` ENV-02) | |
