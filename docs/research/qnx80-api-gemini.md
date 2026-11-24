# QNX SDP 8.0 API research (Gemini, 2026-11-24)

**Provenance:** written by Gemini (`gemini-4-carbon-high`) through the Antigravity CLI, read-only,
using web search only. Prompt: the VERIFY-QNX items in `docs/decisions.md`. Kept verbatim below
apart from this header.

**Status: leads, not facts.** Only the items we re-read on the official pages ourselves are recorded as
facts, in `docs/decisions.md` (QNX-DOC-01 to -05): config-space write signature, the 0x40 offset
rule, attach flags, `pci_device_find_capid`, and `ClockPeriod()` being read-only. One cited page
(`qemu_specs.html`) returned 404 when we fetched it. Every API name here closes only when `qcc`
compiles it against the SDP 8.0 headers.

---


- **Headers & link library**: Primary header `#include <pci/pci.h>` (class-code helpers in `#include <pci/pci_ccode.h>`, vendor IDs in `#include <pci/pci_id.h>`); link with `libpci` via `-lpci` (`-l pci`). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_device_find.html
- **`pci_device_find`**: `pci_bdf_t pci_device_find(const uint_t idx, const pci_vid_t vid, const pci_did_t did, const pci_ccode_t classcode);` (`idx` is 0-based match index; wildcards `PCI_VID_ANY`, `PCI_DID_ANY`, `PCI_CCODE_ANY`; returns `PCI_BDF_NONE` if not found). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_device_find.html
- **`pci_device_attach`**: `pci_devhdl_t pci_device_attach(pci_bdf_t bdf, pci_attachFlags_t flags, pci_err_t *err);` (returns `NULL` on failure and stores error in `*err` if non-`NULL`). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_device_attach.html
- **Attach flags (`pci_attachFlags_t` / `pci_attachFlags_e`)**: Base sharing mode (must pick one): `pci_attachFlags_e_EXCLUSIVE` (implies `OWNER`), `pci_attachFlags_e_SHARED`; optional ORed bits: `pci_attachFlags_e_OWNER`, `pci_attachFlags_e_MULTI`. Convenience composite macros in `<pci/pci.h>`: `pci_attachFlags_OWNER` (`pci_attachFlags_e_SHARED | pci_attachFlags_e_OWNER`), `pci_attachFlags_DEFAULT` (`= pci_attachFlags_OWNER`), `pci_attachFlags_MULTI_OWNER` (`pci_attachFlags_e_SHARED | pci_attachFlags_e_OWNER | pci_attachFlags_e_MULTI`), `pci_attachFlags_EXCLUSIVE_OWNER` (`pci_attachFlags_e_EXCLUSIVE | pci_attachFlags_e_OWNER`). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_device_attach.html
- **`pci_device_detach`**: `pci_err_t pci_device_detach(pci_devhdl_t hdl);`. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_device_detach.html
- **`pci_device_read_ba`**: `pci_err_t pci_device_read_ba(pci_devhdl_t hdl, int_t *nba, pci_ba_t *ba, pci_reqType_t reqType);` (pass `ba = NULL` to query count in `*nba`; requires `OWNER` attachment). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_device_read_ba.html
- **`pci_ba_t` struct & enums**: `typedef struct { pci_ba_val_t addr; uint64_t size; pci_asType_e type; pci_asAttr_e attr; int_t bar_num; } pci_ba_t;` where `pci_asType_e` has `pci_asType_e_NONE`, `pci_asType_e_MEM`, `pci_asType_e_IO`, and `pci_asAttr_e` has `pci_asAttr_e_INBOUND`, `pci_asAttr_e_OUTBOUND`, `pci_asAttr_e_16BIT`, `pci_asAttr_e_32BIT`, `pci_asAttr_e_64BIT`, `pci_asAttr_e_PREFETCH`, `pci_asAttr_e_CONTIG`, `pci_asAttr_e_EXPANSION_ROM`, `pci_asAttr_e_ENABLED`, `pci_asAttr_e_SHARED`. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_device_map_as.html
- **`pci_reqType_e` values & 64-bit prefetchable BAR reporting**: `pci_reqType_e` values for `pci_device_read_ba` are `pci_reqType_e_UNSPECIFIED` and `pci_reqType_e_MANDATORY` (`pci_reqType_e_ADVISORY` also exists for capabilities). A 64-bit prefetchable BAR occupies **one** `pci_ba_t` entry (not two) with full 64-bit `addr`/`size`, `type == pci_asType_e_MEM`, `attr` containing `pci_asAttr_e_64BIT | pci_asAttr_e_PREFETCH`, and `bar_num` set to the starting BAR index (e.g., `2` for BAR2/3). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_device_read_ba.html
- **`pci_device_read_irq`**: `pci_err_t pci_device_read_irq(pci_devhdl_t hdl, int_t *nirq, pci_irq_t *irq);`. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_device_read_irq.html
- **`pci_device_cfg_rd8/16/32`**: `pci_err_t pci_device_cfg_rd8(pci_bdf_t bdf, uint_t offset, uint8_t *val);`, `pci_device_cfg_rd16(pci_bdf_t bdf, uint_t offset, uint16_t *val);`, `pci_device_cfg_rd32(pci_bdf_t bdf, uint_t offset, uint32_t *val);` (also `rd64`). Takes `pci_bdf_t` (attachment not required), **only valid for device-specific config space offsets `>= 0x40`** (`0x40..0xFF` PCI, `0x40..0xFFF` PCIe) with natural alignment; offsets `< 0x40` return `PCI_ERR_EINVAL` (use `pci_device_read_vid/did/cmd/status/...` for `< 0x40`). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_device_cfg_rd.html
- **`pci_device_cfg_wr8/16/32` ownership & handle**: Listed in the 8.0 API Reference TOC as `pci_device_cfg_wr*()` ("Write to the device-specific PCI configuration space registers"); 8.0 `pci_device_attach()` and *PCI Server Overview* state that attaching (`pci_devhdl_t`) with ownership (`pci_attachFlags_e_OWNER` / `pci_attachFlags_EXCLUSIVE_OWNER`) is required for config-space writes because all writes are mediated by `pci-server` (compare `pci_device_write_cmd(pci_devhdl_t hdl, pci_cmd_t cmd, pci_cmd_t *cmd_p)`). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_device_attach.html
- **`pci_device_cfg_wr8/16/32` exact full C parameter list**: Exact synopsis on `pci_device_cfg_wr.html` (specifically whether a 4th optional readback pointer `uint8_t *val_p` / `uint16_t *val_p` exists like `pci_device_write_cmd`, or only 3 parameters `(pci_devhdl_t hdl, uint_t offset, uintN_t val)`) is not indexed in web search; tried targeted `site:www.qnx.com/developers/docs/8.0`, `7.1`, and global web/GitHub/OpenQNX code searches for `pci_device_cfg_wr8`/`wr16`/`wr32` and `pci_device_cfg_wr.html`. Check `<pci/pci.h>` in SDP 8.0 sysroot before compiling. — NOT FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_server_overview.html
- **`pci_strerror` & `PCI_ERR_OK`**: `const char * const pci_strerror(pci_err_t err);` (never returns `NULL`); `PCI_ERR_OK` indicates success. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_strerror.html
- **`PCI_BDF_NONE`, `PCI_CCODE_ANY`, `PCI_BUS`/`PCI_DEV`/`PCI_FUNC`**: `PCI_BDF_NONE` is the invalid/not-found `pci_bdf_t` sentinel; `PCI_CCODE_ANY` matches any class/subclass/reg-if; `PCI_BUS(_bdf_)`, `PCI_DEV(_bdf_)` (0 for ARI), and `PCI_FUNC(_bdf_)` extract B/D/F fields from `pci_bdf_t` in `<pci/pci.h>`. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_bdf.html
- **Types `pci_vid_t`, `pci_did_t`, `pci_irq_t`, `int_t`**: `pci_vid_t` (16-bit vendor ID), `pci_did_t` (16-bit device ID), `pci_irq_t` (IRQ vector/line), and `int_t` (signed integer count/index type) are exposed via `<pci/pci.h>` (`<pci/pci_types.h>`). Exact underlying `#define` numeric literals for `PCI_ERR_OK`/`PCI_BDF_NONE` are not printed in the HTML prose (searched 8.0 data-type pages). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_device_read_irq.html

## 2. MSI-X

- **Capability discovery & loading (`<pci/pci.h>`, `<pci/cap_msix.h>`)**:
  - `int_t pci_device_find_capid(pci_bdf_t bdf, pci_capid_t capid);` (returns 0-based capability index for `CAPID_MSIX` / `0x11`, or `-1` if absent).
  - `pci_err_t pci_device_read_cap(pci_bdf_t bdf, pci_cap_t *cap, uint_t idx);` (`*cap` **must** be initialized to `NULL` before the call; demand-loads the capability module).
  - `pci_err_t pci_device_cfg_cap_enable(pci_devhdl_t hdl, pci_reqType_t reqType, pci_cap_t cap);` (requires `OWNER` handle; automatically sets PCI Command Bus Master bit; fails with `PCI_ERR_MSI_ENABLED` if MSI `0x05` is enabled). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/cap_msix.html
- **MSI-X module configuration & unmasking (`<pci/cap_msix.h>`)**:
  - `uint_t cap_msix_get_nirq(pci_cap_t cap);`
  - `pci_err_t cap_msix_set_nirq(pci_devhdl_t hdl, pci_cap_t cap, uint_t nirq);`
  - `pci_err_t cap_msix_set_irq_entry(pci_devhdl_t hdl, pci_cap_t cap, uint_t irq_entry, int_t disposition);`
  - `pci_err_t cap_msix_unmask_irq_entry(pci_devhdl_t hdl, pci_cap_t cap, uint_t irq_entry);` and `pci_err_t cap_msix_unmask_irq_all(pci_devhdl_t hdl, pci_cap_t cap);` (MSI-X vectors start masked; do **not** use `*_isr()` variants in 8.0, as ISRs are unsupported and they return `PCI_ERR_CFG_ACCESS`). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/cap_msix.html
- **IRQ vector numbering after enable**: Call `pci_device_read_irq(hdl, &nirq, irq)` **after** `pci_device_cfg_cap_enable()`; the returned `irq[]` array is strictly ordered to match each MSI-X table entry `0 .. n-1` not marked unused via `cap_msix_set_irq_entry()`. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/cap_msix.html
- **Capability `.so` module on `x86_64`**: MSI-X support lives in `/lib/dll/pci/pci_cap-0x11.so` (override path with `PCI_CAP_MODULE_DIR`); it is **demand-loaded automatically** when `pci_device_read_cap()` is called—no special command-line flag to `pci-server` is required, provided `/lib/dll/pci/pci_cap-0x11.so` is present in the target image. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_device_read_cap.html
- **`InterruptAttachThread` (preferred in 8.0)**: `#include <sys/neutrino.h>`; `int InterruptAttachThread(int intr, unsigned flags);` (and `InterruptAttachThread_r`). Turns calling thread into an IST that blocks in `int InterruptWait(int flags, const uint64_t *timeout);` (e.g. `_NTO_INTR_WAIT_FLAGS_FAST | _NTO_INTR_WAIT_FLAGS_UNMASK`). Flags: `_NTO_INTR_FLAGS_NO_UNMASK`, `_NTO_INTR_FLAGS_END`, `_NTO_INTR_FLAGS_EXCLUSIVE`, `_NTO_INTR_FLAGS_CPU_LOCAL`. Requires **`PROCMGR_AID_INTERRUPT`**. Detach with `InterruptDetach(id)`. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/i/interruptattachthread.html
- **`InterruptAttachEvent` in 8.0**: `#include <sys/neutrino.h>`; `int InterruptAttachEvent(int intr, const struct sigevent *event, unsigned flags);` (also `_r` and `InterruptAttachEventPriority(int const intr, struct sigevent * const event, unsigned const prio, unsigned const flags)`). Flags: `_NTO_INTR_FLAGS_END`, `_NTO_INTR_FLAGS_NO_UNMASK`, `_NTO_INTR_FLAGS_PROCESS`, `_NTO_INTR_FLAGS_TRK_MSK`, `_NTO_INTR_FLAGS_EXCLUSIVE`, `_NTO_INTR_FLAGS_CPU_LOCAL`. Requires **`PROCMGR_AID_INTERRUPTEVENT`** or **`PROCMGR_AID_INTERRUPT`**. (Note: user-space ISR `InterruptAttach()` was removed in 8.0; `InterruptAttachThread` has lower latency than `InterruptAttachEvent`). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/i/interruptattachevent.html

## 3. Device memory

- **`mmap_device_memory` & `munmap_device_memory`**: `#include <stdint.h>` and `#include <sys/mman.h>` (`libc`):
  - `void *mmap_device_memory(void *addr, size_t len, int prot, int flags, uint64_t physical);` (returns `MAP_FAILED` on error, **not** `NULL`; 8.0 docs note it is a backwards-compatibility wrapper for `mmap()` with `MAP_PHYS | MAP_SHARED` and `NOFD`).
  - `int munmap_device_memory(void *addr, size_t len);`. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/m/mmap_device_memory.html
- **`PROT_NOCACHE`**: Or-ed into `prot` (`PROT_READ | PROT_WRITE | PROT_NOCACHE` in `<sys/mman.h>`) to disable CPU caching on MMIO registers or uncached shared memory. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/m/mmap.html
- **Is `ThreadCtl(_NTO_TCTL_IO, 0)` needed for MMIO?**: **No** for pure MMIO reads/writes once mapped via `mmap_device_memory()`/`mmap()`, which only require `PROCMGR_AID_MEM_PHYS`. `ThreadCtl` I/O privilege—where `_NTO_TCTL_IO_LEVEL` with `(void *)_NTO_IO_LEVEL_1` is now preferred over legacy `ThreadCtl(_NTO_TCTL_IO, 0)`—superlocks process memory and enables x86 I/O instructions (`in`/`out`/`cli`/`sti`). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/t/threadctl.html
- **Abilities needed by a non-root PCI MMIO + IRQ resource-manager driver**:
  - `PROCMGR_AID_MEM_PHYS` — `mmap_device_memory()` / `mmap(..., MAP_PHYS, ...)` (can be restricted to BAR physical address subranges).
  - `PROCMGR_AID_INTERRUPT` (for `InterruptAttachThread` / `InterruptAttachEvent`) or `PROCMGR_AID_INTERRUPTEVENT` (for `InterruptAttachEvent` only).
  - `PROCMGR_AID_PATHSPACE` — registering `/dev/...` via `resmgr_attach()`.
  - `PROCMGR_AID_IO` — **only** if calling `ThreadCtl(_NTO_TCTL_IO_LEVEL, ...)` / `ThreadCtl(_NTO_TCTL_IO, 0)` or `mmap_device_io()`.
  - `PROCMGR_AID_MEM_LOCK` — if calling `mlock()`/`mlockall()` directly without `_NTO_TCTL_IO*`. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.security.system/topic/manual/abilities_ref.html

## 4. `mkqnximage` (8.0)

- **Exact CLI options**:
  - `--type=vmware|vbox|qemu|qvm` (mandatory)
  - `--arch=x86_64|aarch64le` (default `x86_64`; `vmware`/`vbox` support `x86_64` only)
  - `--graphics[=yes|no]`, `--build`, `--clean`, `--wipe`, `--run[=options|-h]`, `--stop`, `--getip`
  - `--ssh-ident=path` (installs SSH public key for passwordless `root` login)
  - `--extra-dirs=none|directory_list`, `--config=file[:file]...`, `--repos=dir[:dir]...`, `--part-sizes=...`
  - `--policy=none|path`, `--pathtrust`, `--qtd`, `--secure-procfs`, `--hostname=hostname`, `--assumed-ip=ip-address`, `--qvm[=yes|no]`, `--options`, `--defaults[=option]`, `--help[=option|brief]`. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.utilities/topic/m/mkqnximage.html
- **Adding custom binaries/directories to the image**: Use `--extra-dirs=directory_list` and/or customize snippet files in the working directory's `local/snippets/` directory (e.g., `local/snippets/system_files.custom`, `boot_files.custom`, `data_files.custom`) before running `mkqnximage --build`. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.utilities/topic/m/mkqnximage.html
- **Supported host OSes**: Linux and Microsoft Windows. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.utilities/topic/m/mkqnximage.html
- **Files produced (`--type=qemu --arch=x86_64`)**: Under `output/`: `output/ifs.bin` (bootable IFS), `output/disk-qemu.vmdk` (virtual disk containing `/system` and `/data` partitions), `output/qemu.pid` (when running), and intermediate build scripts/buildfiles under `output/build/`. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.qnx_qsti.qemu/topic/qemu_specs.html
- **QEMU boot command (`x86_64`)**: Documented in QNX 8.0 *QSTI for QEMU (`qemu_specs.html`)*: `qemu-system-x86_64 --enable-kvm -drive file=output/disk-qemu.vmdk,if=ide,id=drv0 -netdev bridge,br=virbr0,id=net0 -device virtio-net-pci,netdev=net0,mac=... -pidfile output/qemu.pid -nographic -kernel output/ifs.bin -serial mon:stdio -object rng-random,filename=/dev/urandom,id=rng0 -device virtio-rng-pci,rng=rng0` (default QEMU PC machine as no `-machine` flag is passed; NIC is `virtio-net-pci`; disk uses `if=ide` on `disk-qemu.vmdk`; IFS is loaded directly via `-kernel output/ifs.bin`). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.qnx_qsti.qemu/topic/qemu_specs.html
- **PCI hardware module on `x86_64`**: `/lib/dll/pci/pci_hw-Intel_x86.so` (configured via `PCI_HW_MODULE=/lib/dll/pci/pci_hw-Intel_x86.so`). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_server_overview.html
- **Whether `pci-server` is started by default and `pci-tool` is included in `mkqnximage` QEMU `x86_64`**: Because the guest uses `virtio-net-pci` and `virtio-rng-pci`, `pci-server` is part of standard x86_64 target startup, but the `mkqnximage` and `qemu_specs` 8.0 doc pages do not explicitly list the default startup/package manifest confirming `pci-server` invocation flags or `pci-tool` pre-inclusion (searched `mkqnximage.html`, `qemu_specs.html`, and `github.com/qnx`). — NOT FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.utilities/topic/m/mkqnximage.html

## 5. Timers

- **Tickless kernel & default clock period in 8.0**: QNX OS 8.0 has a **tickless** microkernel with per-core hardware timers, while maintaining a logical tick size for standard software timer alignment; the default tick frequency is **1000 Hz (1 ms = 1,000,000 ns)**, viewable in `/proc/config` (`clock_freq:1000`). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.utilities/topic/p/procnto.html
- **Changing clock period (`ClockPeriod` / `ClockPeriod_r` vs `procnto -C`)**: `#include <sys/neutrino.h>`; `int ClockPeriod(clockid_t id, const struct _clockperiod *new, struct _clockperiod *old, int reserved);` (and `ClockPeriod_r`). **In 8.0, `ClockPeriod()` can no longer dynamically change the clock period at runtime** (query-only; `clock_getres()` is preferred). To change the base tick frequency, pass `-C tick_frequency[,clock_IST_priority]` to `procnto` in the buildfile at boot (e.g., `procnto-smp -C 10000`). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/c/clockperiod.html
- **High-resolution timers in 8.0**: Supported via per-timer **tolerance** using `timer_settime(timerid, TIMER_TOLERANCE, &tol_spec, NULL)` where `0 < tol_spec.it_value.tv_nsec < tick_period`, before arming the timer; requires **`PROCMGR_AID_HIGH_RESOLUTION_TIMER`**. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/t/timer_settime.html
- **1 kHz (1 ms) periodic loop idioms**:
  - **Event/dispatch loop**: `SIGEV_PULSE_INIT(&ev, coid, SIGEV_PULSE_PRIO_INHERIT, code, 0)` + `timer_create(CLOCK_MONOTONIC, &ev, &tid)` + `timer_settime(tid, TIMER_ABSTIME, &its, NULL)` (or relative `flags = 0` with `it_interval.tv_nsec = 1000000`; for sub-tick jitter tightness, set `TIMER_TOLERANCE` first).
  - **Dedicated periodic thread**: Loop incrementing an absolute `struct timespec next` by `1,000,000 ns` each cycle and calling `clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &next, NULL);` (`#include <time.h>`) to prevent cumulative drift. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/c/clock_nanosleep.html

## 6. `SCHED_SPORADIC`

- **`struct sched_param` sporadic fields (`<sched.h>`)**: Alongside `int32_t sched_priority` (normal/foreground priority) and `int32_t sched_curpriority`:
  - `int32_t sched_ss_low_priority` (`__ss_un.__ss.__ss_low_priority`) — background low priority
  - `int32_t sched_ss_max_repl` (`__ss_un.__ss.__ss_max_repl`) — max pending replenishments
  - `struct timespec sched_ss_repl_period` (`__ss_un.__ss.__ss_repl_period`) — replenishment period
  - `struct timespec sched_ss_init_budget` (`__ss_un.__ss.__ss_init_budget`) — initial execution budget. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/s/sched_param.html
- **Constraints**: `sched_priority > sched_ss_low_priority`; `sched_ss_init_budget < sched_ss_repl_period`; `sched_ss_max_repl` in `1 .. SS_REPL_MAX` (out-of-range fails with `EINVAL`). Requires `PROCMGR_AID_SCHEDULE` to raise priority into privileged range. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/p/pthread_attr_setschedparam.html
- **Setting `SCHED_SPORADIC`**:
  - Thread creation (`<pthread.h>`, `<sched.h>`): call `pthread_attr_setinheritsched(&attr, PTHREAD_EXPLICIT_SCHED)`, `int pthread_attr_setschedpolicy(pthread_attr_t *attr, int policy)` with `SCHED_SPORADIC`, and `int pthread_attr_setschedparam(pthread_attr_t *attr, const struct sched_param *param)`.
  - Process/running thread: `int sched_setscheduler(pid_t pid, int policy, const struct sched_param *param);` (or `pthread_setschedparam(pthread_t thread, int policy, const struct sched_param *param)`). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/s/sched_setscheduler.html
- **Per-thread CPU-time clocks in 8.0**:
  - POSIX (`#include <pthread.h>`, `<time.h>`): `int pthread_getcpuclockid(pthread_t id, clockid_t *clock_id);` (pass `*clock_id` to `clock_gettime()` or `timer_create()`).
  - QNX kernel call (`#include <sys/neutrino.h>`, `<inttypes.h>`): `int ClockId(pid_t pid, int tid);` and `int ClockId_r(pid_t pid, int tid);` (returns `clockid_t` for any `pid`/`tid`, `pid = 0` for calling process). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/p/pthread_getcpuclockid.html

## 7. HAM in 8.0

- **Shipped status, header & library**: **Yes**, HAM (`ham`, `hamctrl`, `libham`) is still shipped and documented in SDP 8.0 (updated for 8.0 with QNET `_nd` variants removed). Header: `#include <ha/ham.h>`; link library: `-lham` (`libham`). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.ham/topic/ham_connect.html
- **`ham_connect` / `ham_disconnect`**: `int ham_connect(unsigned flags);` and `int ham_disconnect(unsigned flags);` (`flags = 0`; reference-counted per process; note `ham_attach*`/`ham_detach*` open temporary connections automatically if not connected). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.ham/topic/ham_connect.html
- **`ham_attach` & `ham_attach_self`**:
  - `ham_entity_t *ham_attach(const char *ename, int reserved, pid_t pid, const char *line, unsigned flags);` (note: parameter 2 changed from 7.1 `int nd` to `int reserved` in 8.0; pass `0`).
  - `ham_entity_t *ham_attach_self(const char *ename, uint64_t hp, int hpdl, int hpdh, unsigned flags);` (`hp` = heartbeat period in ns, `hpdl` = low-severity missed count, `hpdh` = high-severity missed count). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.ham/topic/ham_attach_self.html
- **`ham_condition` & condition types**: `ham_condition_t *ham_condition(ham_entity_t *ehdl, int type, const char *cname, unsigned flags);`. Condition types include `CONDDEATH` (any termination), `CONDABNORMALDEATH` (core-generating signal death), `CONDHBEATMISSEDLOW` (missed `hpdl` heartbeats), `CONDHBEATMISSEDHIGH` (missed `hpdh` heartbeats), `CONDRESTART`, `CONDDETACH`, `CONDATTACH`, `CONDSTATE`, `CONDANY`. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.ham/topic/ham_condition.html
- **`ham_action_restart`, `ham_heartbeat`, `ham_detach`**:
  - `ham_action_t *ham_action_restart(ham_condition_t *chdl, const char *aname, const char *path, unsigned flags);`
  - `int ham_heartbeat(void);`
  - `int ham_detach(ham_entity_t *ehdl, unsigned flags);` (also `ham_detach_self(ham_entity_t *ehdl, unsigned flags)` and `ham_detach_name(...)`). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.ham/topic/ham_action_restart.html
- **`ham` & `hamctrl` utilities**:
  - `ham [-?dh] [-f file] [-s secure_launcher] [-t none|relative|absolute|shortabs] [-V level] [-v[v...]]` (exposes `/proc/ham`).
  - `hamctrl` (root only): `-stop`, `+heartbeat` / `-heartbeat` / `=heartbeat`, `+verbose` / `-verbose` / `=verbose`. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.utilities/topic/h/ham.html

## 8. `procmgr_ability()`

- **Signatures (`<sys/procmgr.h>`, `libc`)**:
  - `int procmgr_ability(pid_t pid, unsigned ability, ...);` (`pid = 0` for calling process; variadic list terminated by `PROCMGR_AID_EOL`).
  - `int procmgr_ability_create(const char *name, unsigned flags);` and `int procmgr_ability_lookup(const char *name);` (require `PROCMGR_AID_ABLE_CREATE` to create custom resource-manager abilities). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/p/procmgr_ability.html
- **Domain (`PROCMGR_ADN_*`) & operation (`PROCMGR_AOP_*`) flags**:
  - Domains: `PROCMGR_ADN_ROOT` (applies when `euid == 0`), `PROCMGR_ADN_NONROOT` (applies when `euid != 0`).
  - Operations: `PROCMGR_AOP_ALLOW`, `PROCMGR_AOP_DENY`, `PROCMGR_AOP_SUBRANGE` (followed by `uint64_t min, uint64_t max` arguments), `PROCMGR_AOP_LOCK` (irreversible), `PROCMGR_AOP_INHERIT_YES`, `PROCMGR_AOP_INHERIT_NO`. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/p/procmgr_ability.html
- **Key `PROCMGR_AID_*` names**: `PROCMGR_AID_EOL`, `PROCMGR_AID_MEM_PHYS`, `PROCMGR_AID_IO`, `PROCMGR_AID_INTERRUPT`, `PROCMGR_AID_INTERRUPTEVENT`, `PROCMGR_AID_PATHSPACE`, `PROCMGR_AID_HIGH_RESOLUTION_TIMER`, `PROCMGR_AID_SCHEDULE`, `PROCMGR_AID_MEM_LOCK`, `PROCMGR_AID_SETUID`, `PROCMGR_AID_SETGID`, `PROCMGR_AID_SPAWN_SETUID`, `PROCMGR_AID_ABLE_CREATE`, `PROCMGR_AID_ABLE_PRIV`, `PROCMGR_AID_FORK`. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.security.system/topic/manual/abilities_ref.html
- **Idiom to drop all abilities after init**: Allow/lock only the needed runtime abilities in `PROCMGR_ADN_NONROOT` (and `SETUID`/`SETGID` temporarily if switching UID), then OR `PROCMGR_ADN_ROOT | PROCMGR_ADN_NONROOT | PROCMGR_AOP_DENY | PROCMGR_AOP_LOCK` onto the terminating **`PROCMGR_AID_EOL`** entry (flags on `PROCMGR_AID_EOL` apply to **all remaining unspecified abilities**), and drop `gid`/`uid` via `setgid()`/`setuid()`:
  `procmgr_ability(0, PROCMGR_ADN_NONROOT | PROCMGR_AOP_ALLOW | PROCMGR_AOP_LOCK | PROCMGR_AID_INTERRUPT, PROCMGR_ADN_ROOT | PROCMGR_ADN_NONROOT | PROCMGR_AOP_DENY | PROCMGR_AOP_LOCK | PROCMGR_AID_EOL);` — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/p/procmgr_ability.html

## 9. Resource managers

- **`resmgr_attach`**: `#include <sys/iofunc.h>`, `<sys/resmgr.h>`, `<sys/dispatch.h>`; `int resmgr_attach(dispatch_t *dpp, resmgr_attr_t *attr, const char *path, enum _file_type file_type, unsigned flags, const resmgr_connect_funcs_t *connect_funcs, const resmgr_io_funcs_t *io_funcs, RESMGR_HANDLE_T *handle);` (use `_FTYPE_ANY`, returns link ID or `-1`). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/r/resmgr_attach.html
- **`iofunc_attr_init` & node `mode`/`uid`/`gid`**: `#include <sys/iofunc.h>`; `void iofunc_attr_init(iofunc_attr_t *attr, mode_t mode, iofunc_attr_t *dattr, struct _client_info *info);` (macro over `iofunc_attr_init_sized`). Set `mode` (e.g. `S_IFCHR | 0660` or `S_IFNAM | 0660`), then set `attr.uid = uid; attr.gid = gid;` explicitly if `info == NULL`. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/i/iofunc_attr_init.html
- **`iofunc_func_init`**: `void iofunc_func_init(int nconnect, resmgr_connect_funcs_t *connect_funcs, int nio, resmgr_io_funcs_t *io_funcs);` called with `_RESMGR_CONNECT_NFUNCS` and `_RESMGR_IO_NFUNCS`. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/i/iofunc_func_init.html
- **`iofunc_open_default` & permission check**: `int iofunc_open_default(resmgr_context_t *ctp, io_open_t *msg, iofunc_attr_t *attr, void *extra);`. Calls `iofunc_client_info_ext()` and `iofunc_open()` -> `iofunc_check_access(ctp, attr, checkmode, info)` to enforce POSIX `r`/`w` mode bits against `attr->mode`, `attr->uid`, and `attr->gid` before allocating the OCB. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/i/iofunc_open_default.html
- **Custom `io_devctl` handler with `iofunc_devctl_default`**: Handler signature `int my_devctl(resmgr_context_t *ctp, io_devctl_t *msg, RESMGR_OCB_T *ocb)`. First call `int status = iofunc_devctl_default(ctp, msg, ocb); if (status != _RESMGR_DEFAULT) return status;`. Verify payload buffer bounds against `ctp->msg_max_size` / `msg->i.nbytes`, access payload via `_IO_INPUT_PAYLOAD(msg)` / `_IO_OUTPUT_PAYLOAD(msg)` (or legacy `_DEVCTL_DATA(msg->i)`), switch on `msg->i.dcmd`, zero `memset(&msg->o, 0, sizeof(msg->o))`, set `msg->o.nbytes = out_len`, and return `_RESMGR_PTR(ctp, &msg->o, sizeof(msg->o) + out_len)` (or return `ENOSYS`/`EINVAL` on error). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/i/iofunc_devctl_default.html
- **`<devctl.h>` macros & `_DCMD_MISC`**:
  - `#include <devctl.h>`: `__DION(class, cmd)` (no data), `__DIOT(class, cmd, type)` (client -> driver), `__DIOF(class, cmd, type)` (driver -> client), `__DIOTF(class, cmd, type)` (bidirectional).
  - `#include <sys/dcmd_misc.h>`: defines `_DCMD_MISC` (`0x05`, command range `0x500..0x5ff`). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/d/devctl.html
- **Dispatch loop (`<sys/dispatch.h>`)**: `dispatch_t *dispatch_create(void);` (or `dispatch_create_channel(int chid, unsigned flags)`), `dispatch_context_t *dispatch_context_alloc(dispatch_t *dpp);`, `dispatch_context_t *dispatch_block(dispatch_context_t *ctp);`, and `int dispatch_handler(dispatch_context_t *ctp);` remain standard in 8.0 (and allow attaching pulses via `pulse_attach()` alongside `resmgr_attach()`). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/d/dispatch_create.html

## 10. `slog2` (8.0)

- **Header & library**: `#include <sys/slog2.h>`; link with `libslog2` via `-lslog2` (`-l slog2`). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/s/slog2_register.html
- **`slog2_buffer_config_t` & `slog2_buffer_set_config_t` fields**:
  - `typedef struct { const char *buffer_name; int num_pages; } slog2_buffer_config_t;` (`num_pages` in 4 KB pages).
  - `typedef struct { int num_buffers; const char *buffer_set_name; uint8_t verbosity_level; slog2_buffer_config_t buffer_config[SLOG2_MAX_BUFFERS]; uint32_t max_retries; } slog2_buffer_set_config_t;`. — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/s/slog2_register.html
- **`slog2_register`, `slog2f`, `slog2c`**:
  - `int slog2_register(slog2_buffer_set_config_t *config, slog2_buffer_t *handles, uint32_t flags);` (returns `0` on success, `-1` on error; `flags` e.g. `0`, `SLOG2_ALLOC_TYPE_SHMEM`, `SLOG2_TRY_REUSE_BUFFER_SET`).
  - `int slog2f(slog2_buffer_t buffer, uint16_t code, uint8_t severity, const char *format, ...);` (severities: `SLOG2_SHUTDOWN`, `SLOG2_CRITICAL`, `SLOG2_ERROR`, `SLOG2_WARNING`, `SLOG2_NOTICE`, `SLOG2_INFO`, `SLOG2_DEBUG1`, `SLOG2_DEBUG2`).
  - `int slog2c(slog2_buffer_t buffer, uint16_t code, uint8_t severity, const char *data);` (fast constant-string log without `printf` formatting). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/s/slog2f.html

## 11. Kernel event tracing

- **`trace_logf` signature & headers**: `#include <sys/neutrino.h>` and `#include <sys/trace.h>` (`libc`); `int trace_logf(int code, const char *fmt, ...);` where `code` is in `_NTO_TRACE_USERFIRST .. _NTO_TRACE_USERLAST` (`0..1023`). **Caveat**: floating-point format specifiers (`%f`, etc.) are **not** supported directly in `trace_logf` (pre-format floats with `snprintf` and log via `%s`). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/t/trace_logf.html
- **Appearance in `tracelogger`, `traceprinter`, and System Profiler**: `trace_logf()` emits a `_NTO_TRACE_USER` string event (`_NTO_TRACE_INSERTUSRSTREVENT`) into the kernel trace stream; `tracelogger` records it into `/dev/shmem/tracebuffer.kev` (unless `-F6` filters out user class `6`), `traceprinter` prints it as `USREVENT:EVENT:<code> STR:"..."`, and System Profiler (Momentics IDE / QNX Toolkit for VS Code) renders it on the Timeline and Event Log views (with optional custom naming/columns via user-event formatting XML). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.utilities/topic/t/tracelogger.html

## 12. `qcc` on SDP 8.0

- **`x86_64` target string**: `-Vgcc_ntox86_64` (for C++ with GNU libstdc++ instead of default LLVM libc++, `-Vgcc_ntox86_64_gpp`). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.utilities/topic/q/qcc.html
- **`aarch64le` target string**: `-Vgcc_ntoaarch64le` (or `-Vgcc_ntoaarch64le_gpp` for GNU libstdc++). — FOUND — https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.utilities/topic/q/qcc.html

## 13. `github.com/qnx/codelabs`

- **Metadata header fields (`markdown/markdown-template.md` / `README.md`)**: Codelab frontmatter keys documented for `markdown/markdown-template.md` are:
  - `summary` (brief description used by `claat`)
  - `id` (required; matches `.md` filename, becomes `docs/<id>/`)
  - `categories` (required; 1–2 topic display labels, e.g. `AI & ML`)
  - `tags` (required; difficulty level: `beginner`, `intermediate`, or `advanced`)
  - `platforms` (optional; target hardware/host, e.g. `QEMU`, `Raspberry Pi 5`)
  - `published` (required; `YYYY-MM-DD`, set once on initial publication)
  - `featured` (optional; `true`/`false`, default `false`, max 3)
  - `status` (required; `published`, `draft`, or `hidden`).
  *(Note: raw body of `markdown/markdown-template.md` itself is not indexed line-by-line by search engines, so exact ordering/optional `authors`/`Feedback Link` lines inside `markdown-template.md` beyond the `README.md` metadata spec were checked via `README.md`.)* — FOUND — https://github.com/qnx/codelabs/blob/main/README.md
- **Contribution process**: No root `CONTRIBUTING.md` exists; `README.md` directs contributors to the *Create Your Own Codelab and Contribute to QNX* guide (`https://qnx.github.io/codelabs/#create-your-own-codelab-and-contribute-to-qnx`) and specifies:
  1. Author `./markdown/<folder>/<file>.md` from `markdown/markdown-template.md`.
  2. Export HTML: `claat export -f html -o docs ./markdown/<folder>/<file>.md`.
  3. Rebuild index: `node generate-codelabs.js` (updates `docs/codelabs-list.js`).
  4. Run validation tests: `node --test 'test/*.test.js'`.
  5. Submit a Pull Request to `github.com/qnx/codelabs`. — FOUND — https://github.com/qnx/codelabs/blob/main/README.md

## `pci-probe.c` mismatches

| `pci-probe.c` / Planned Usage | Status vs. SDP 8.0 | Issue & Correct 8.0 Form | Official 8.0 URL |
| :--- | :--- | :--- | :--- |
| `pci_device_cfg_rd16(bdf, 0x06, &u16)` | **MISMATCH (runtime `PCI_ERR_EINVAL`)** | `pci_device_cfg_rd*()` only accepts device-specific offsets **`>= 0x40` (64)**. Offset `0x06` is the standard PCI Status register; use `pci_stat_t st; pci_device_read_status(bdf, &st);`. | https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_device_cfg_rd.html |
| `pci_device_cfg_rd8(bdf, 0x34, &u8)` | **MISMATCH (runtime `PCI_ERR_EINVAL`)** | Offset `0x34` (Capabilities Pointer) is `< 0x40` and fails with `PCI_ERR_EINVAL`. Enumerate capabilities with `pci_device_read_capid(bdf, &capid, idx)` or `pci_device_find_capid(bdf, capid)`. | https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_device_find_capid.html |
| `void *p = mmap_device_memory(...)` | **CHECK RETURN VALUE + WRAPPER NOTE** | Signature matches (include `<stdint.h>` too), **but** check `if (p == MAP_FAILED)` (not `p == NULL`), verify `ba[i].type == pci_asType_e_MEM` before mapping `ba[i].addr`, and ensure `PROCMGR_AID_MEM_PHYS`. QNX 8.0 also recommends `mmap(NULL, len, PROT_READ \| PROT_NOCACHE, MAP_SHARED \| MAP_PHYS, NOFD, ba[i].addr)` directly. | https://www.qnx.com/developers/docs/8.0/com.qnx.doc.neutrino.lib_ref/topic/m/mmap_device_memory.html |
| `pci_device_attach(bdf, pci_attachFlags_DEFAULT, &err)` | **VALID FOR PROBE, NOT EXCLUSIVE DRIVER** | `pci_attachFlags_DEFAULT` exists (`pci_attachFlags_e_SHARED \| pci_attachFlags_e_OWNER`), valid for `pci-probe.c`; for the real watchdog/ivshmem drivers use `pci_attachFlags_EXCLUSIVE_OWNER`. | https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_device_attach.html |
| `pci_ba_t ba[6]; int_t nba = 6;` | **MINOR BOUNDARY NOTE** | All 5 fields (`bar_num`, `addr`, `size`, `type`, `attr`) and `pci_reqType_e_UNSPECIFIED` match 8.0. Note a device with Expansion ROM can report up to `7` entries (`pci_asAttr_e_EXPANSION_ROM`). | https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_device_read_ba.html |
| `pci_device_find`, `PCI_BDF_NONE`, `PCI_CCODE_ANY`, `PCI_BUS`/`DEV`/`FUNC`, `pci_strerror`, `PCI_ERR_OK`, `pci_device_read_irq`, `pci_device_detach`, `-lpci`, `qcc -Vgcc_ntox86_64` | **MATCH** | Exact names, parameter order, and types match QNX SDP 8.0 docs. | https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_device_find.html |
| **Planned:** `pci_device_cfg_wr8(?, 0x68, v)` and `pci_device_cfg_wr16(?, 0x60, v)` | **FIRST ARG = `hdl` (`pci_devhdl_t`); VERIFY ARITY IN `<pci/pci.h>`** | Offsets `0x60` and `0x68` are `>= 0x40` and aligned. Per 8.0 docs, all config writes require an attached **`pci_devhdl_t hdl`** with ownership (`pci_attachFlags_EXCLUSIVE_OWNER`), **not** `pci_bdf_t`. Verify in local `<pci/pci.h>` whether `pci_device_cfg_wr8/16` take a 4th optional `uint8_t *val_p` / `uint16_t *val_p` readback pointer (like `pci_device_write_cmd(hdl, cmd, &old_cmd)`). | https://www.qnx.com/developers/docs/8.0/com.qnx.doc.pci_server/topic/pci_device_write_cmd.html |
