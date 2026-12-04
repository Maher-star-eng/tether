# codelab

Codelab: **"Why your QNX watchdog never fires"** (qnx/codelabs template; `docs/decisions.md` CODELAB-01, CODELAB-02).

- Draft: [`qnx-watchdog-never-fires/qnx-watchdog-never-fires.md`](qnx-watchdog-never-fires/qnx-watchdog-never-fires.md) (status: draft).
- Hook: QEMU's i6300esb model only accepts exact-width config writes, and the obvious QNX config-write path widened them (ENV-06), so the watchdog was never enabled. The codelab shows how to see that and how the TETHER driver writes the two registers with the exact width.
- Open item before it is final: the "written once at init, before dropping privileges" sentence (CODELAB-02) does not match the driver yet; see the DRAFT NOTE in the draft.
- Plan: proposal issue on qnx/codelabs, then the PR on Dec 10 (REPO-01).
