// Copyright 2026 The TETHER authors. SPDX-License-Identifier: Apache-2.0
"use strict";

(() => {
  const TRACE_WINDOW_NS = 10_000_000_000; // 10.0 s
  const MAX_FEED_EVENTS = 50;
  const MAX_GUEST_EVENTS = 20;
  const MAX_MARKER_EVENTS = 256;
  // Use 30.0 ms (not 33.33 ms) so 60 Hz requestAnimationFrame (~16.67 ms ticks)
  // reliably hits 30 fps on every 2nd vblank instead of beating down to 20 fps.
  const FRAME_BUDGET_MS = 30.0;

  const urlParams = new URLSearchParams(window.location.search);
  const isCompactLayout = urlParams.get("layout") === "compact";
  if (isCompactLayout) {
    document.documentElement.classList.add("layout-compact");
    document.body.classList.add("layout-compact");
  }

  const HIST_BIN_LABELS = [
    "<800",
    "800-900",
    "900-950",
    "950-1000",
    "1000-1050",
    "1050-1100",
    "1100-1200",
    "1200-1500",
    "1500-2k",
    "2k-5k",
    ">5000",
  ];

  const MODE_FILL = {
    DISARMED: "rgba(100, 116, 139, 0.10)",
    GUEST: "rgba(16, 185, 129, 0.11)",
    SAFE: "rgba(245, 158, 11, 0.19)",
    LANDED: "rgba(59, 130, 246, 0.14)",
  };

  const MODE_LABEL_COLOR = {
    DISARMED: "#cbd5e1",
    GUEST: "#6ee7b7",
    SAFE: "#fde68a",
    LANDED: "#93c5fd",
  };

  const MOTOR_COLORS = ["#4ade80", "#60a5fa", "#c084fc", "#f472b6"];

  const state = {
    sseConnected: false,
      status: {
      bridge: "waiting",
      frames_seen: 0,
      frames_published: 0,
      sampled_pct: 0.0,
      state_read_failures: 0,
      cmd_read_failures: 0,
      log: "waiting",
      malformed_lines: 0,
    },
    derived: {
      mode: "DISARMED",
      mode_since_sim_s: 0.0,
      sim_time_ns: 0,
      sim_time_s: 0.0,
      safe_phase: "IDLE",
      label: "MuJoCo sim on host",
      last_fault: null,
      last_reset: null,
      blackbox: null,
      mode_history: [],
    },
    lastStats: null,
    // Each sample: [sim_time_ns, x, y, z, vz, tilt_deg, m0, m1, m2, m3, cmd_age, guest_seq_changed]
    trace: [],
    // 10 Hz ESC-applied motor history: [sim_time_ns, mean_u]
    appliedTrace: [],
    feedEvents: [],   // newest first, non-STATS, capped at 50
    guestEvents: [],  // newest last (matching server), via=evring, capped at 20
    markerEvents: [], // chronological WATCHDOG / TOUCHDOWN / UNSAFE_CMD
    dirtyDom: true,
    dirtyScope: true,
    dirtyHist: true,
    eventSource: null,
  };

  const el = {
    modePill: document.getElementById("mode-pill"),
    modeSince: document.getElementById("mode-since"),
    simTime: document.getElementById("sim-time"),
    statsLabel: document.getElementById("stats-label"),
    aiChip: document.getElementById("ai-chip"),
    connSse: document.getElementById("conn-sse"),
    connShm: document.getElementById("conn-shm"),
    connLog: document.getElementById("conn-log"),

    resetBanner: document.getElementById("reset-banner"),
    resetTitle: document.getElementById("reset-title"),
    resetMeta: document.getElementById("reset-meta"),
    resetEmuBadge: document.getElementById("reset-emulation-badge"),
    resetExtra: document.getElementById("reset-extra"),

    scopeCanvas: document.getElementById("scope-canvas"),

    tileMissed: document.getElementById("tile-missed"),
    cntMissed: document.getElementById("cnt-missed"),
    cntStaleSub: document.getElementById("cnt-stale-sub"),
    tileUnsafe: document.getElementById("tile-unsafe"),
    cntUnsafe: document.getElementById("cnt-unsafe"),
    tileSafe: document.getElementById("tile-safe"),
    cntSafe: document.getElementById("cnt-safe"),
    cntPhaseSub: document.getElementById("cnt-phase-sub"),
    cntRearms: document.getElementById("cnt-rearms"),
    tileOverruns: document.getElementById("tile-overruns"),
    cntOverruns: document.getElementById("cnt-overruns"),
    cntAge: document.getElementById("cnt-age"),
    cntSampled: document.getElementById("cnt-sampled"),
    cntSampledSub: document.getElementById("cnt-sampled-sub"),
    cntFresh: document.getElementById("cnt-fresh"),
    cntMotorsSub: document.getElementById("cnt-motors-sub"),

    histCanvas: document.getElementById("hist-canvas"),
    histTotal: document.getElementById("hist-total"),

    faultSub: document.getElementById("fault-sub"),
    faultTierBadge: document.getElementById("fault-tier-badge"),
    fltSrc: document.getElementById("flt-src"),
    fltDet: document.getElementById("flt-det"),
    fltTd: document.getElementById("flt-td"),
    fltLanded: document.getElementById("flt-landed"),
    fltRearm: document.getElementById("flt-rearm"),
    fltVz: document.getElementById("flt-vz"),
    fltTilt: document.getElementById("flt-tilt"),
    fltCrashed: document.getElementById("flt-crashed"),

    bbPanel: document.getElementById("blackbox-panel"),
    bbSub: document.getElementById("bb-sub"),
    bbVerdictBadge: document.getElementById("bb-verdict-badge"),
    bbCulprit: document.getElementById("bb-culprit"),
    bbEvidence: document.getElementById("bb-evidence"),

    feedMeta: document.getElementById("feed-meta"),
    feedTbody: document.getElementById("feed-tbody"),
    guestEventsMeta: document.getElementById("guest-events-meta"),
    guestEventsList: document.getElementById("guest-events-list"),
    footerLabel: document.getElementById("footer-label"),
  };

  function latestSimTimeNs() {
    let t = Number(state.derived.sim_time_ns || 0);
    if (state.trace.length > 0) {
      const tt = Number(state.trace[state.trace.length - 1][0] || 0);
      if (tt > t) t = tt;
    }
    if (state.lastStats && state.lastStats.sim_time_ns != null) {
      const ts = Number(state.lastStats.sim_time_ns);
      if (ts > t) t = ts;
    }
    return t;
  }

  function recordAppliedPoint(simNs, meanU) {
    if (!Number.isFinite(simNs) || !Number.isFinite(meanU)) return;
    const pts = state.appliedTrace;
    if (pts.length > 0) {
      const prevNs = Number(pts[pts.length - 1][0]);
      if (simNs < prevNs - 500_000_000) {
        pts.length = 0;
      } else if (simNs === prevNs) {
        pts[pts.length - 1][1] = meanU;
        return;
      } else if (simNs < prevNs) {
        return;
      }
    }
    pts.push([simNs, Math.max(0, Math.min(1, meanU))]);
    const cutoff = simNs - TRACE_WINDOW_NS - 1_000_000_000;
    let drop = 0;
    while (drop < pts.length && Number(pts[drop][0]) < cutoff) {
      drop += 1;
    }
    if (drop > 0) {
      pts.splice(0, drop);
    }
  }

  function appendSamples(samples) {
    if (!Array.isArray(samples) || samples.length === 0) return;
    for (let i = 0; i < samples.length; i += 1) {
      const s = samples[i];
      if (!Array.isArray(s) || s.length < 12) continue;
      const tNs = Number(s[0]);
      if (state.trace.length > 0) {
        const prevNs = Number(state.trace[state.trace.length - 1][0]);
        if (tNs < prevNs - 500_000_000) {
          // Simulation restarted with fresh clock.
          state.trace = [];
          state.appliedTrace = [];
          state.markerEvents = [];
        } else if (tNs <= prevNs) {
          continue;
        }
      }
      state.trace.push(s);
    }
    if (state.trace.length > 0) {
      const cutoff = Number(state.trace[state.trace.length - 1][0]) - TRACE_WINDOW_NS;
      let drop = 0;
      while (drop < state.trace.length && Number(state.trace[drop][0]) < cutoff) {
        drop += 1;
      }
      if (drop > 0) {
        state.trace.splice(0, drop);
      }
    }
    state.dirtyScope = true;
    state.dirtyDom = true;
  }

  function recordMarkerIfNeeded(ev) {
    const name = ev && ev.event;
    if (name !== "WATCHDOG" && name !== "TOUCHDOWN" && name !== "UNSAFE_CMD") {
      return;
    }
    let tNs = ev.sim_time_ns != null ? Number(ev.sim_time_ns) : null;
    if (tNs == null && ev.sim_time_s != null) {
      tNs = Math.round(Number(ev.sim_time_s) * 1e9);
    }
    if (tNs == null) return;
    state.markerEvents.push({ sim_time_ns: tNs, event: name, src: ev.src || "" });
    if (state.markerEvents.length > MAX_MARKER_EVENTS) {
      state.markerEvents.splice(0, state.markerEvents.length - MAX_MARKER_EVENTS);
    }
    state.dirtyScope = true;
  }

  function applyIncomingEvent(ev) {
    if (!ev || typeof ev !== "object") return;
    const evName = String(ev.event || "");
    const src = String(ev.src || "");

    if (ev.sim_time_ns != null) {
      const tNs = Number(ev.sim_time_ns);
      if (tNs > (state.derived.sim_time_ns || 0)) {
        state.derived.sim_time_ns = tNs;
        state.derived.sim_time_s = tNs / 1e9;
      }
    }

    if (ev.via === "evring") {
      state.guestEvents.push(ev);
      if (state.guestEvents.length > MAX_GUEST_EVENTS) {
        state.guestEvents.splice(0, state.guestEvents.length - MAX_GUEST_EVENTS);
      }
      state.dirtyDom = true;
    }

    if (evName === "STATS") {
      state.lastStats = ev;
      if (ev.label) state.derived.label = String(ev.label);
      if (ev.safe_phase) state.derived.safe_phase = String(ev.safe_phase);
      if (ev.mode && ev.mode !== state.derived.mode) {
        state.derived.mode = String(ev.mode);
      }
      if (
        ev.sim_time_ns != null &&
        Array.isArray(ev.motors_applied) &&
        ev.motors_applied.length === 4
      ) {
        const m = ev.motors_applied;
        const meanU =
          (Number(m[0]) + Number(m[1]) + Number(m[2]) + Number(m[3])) / 4.0;
        recordAppliedPoint(Number(ev.sim_time_ns), meanU);
        state.dirtyScope = true;
      }
      state.dirtyHist = true;
      state.dirtyDom = true;
      return;
    }

    if (src === "esc" && evName === "MODE") {
      const toMode = String(ev.to || state.derived.mode);
      const fromMode = String(ev.from || state.derived.mode);
      state.derived.mode = toMode;
      if (ev.sim_time_ns != null) {
        const simNs = Number(ev.sim_time_ns);
        state.derived.mode_since_sim_s = simNs / 1e9;
        const hist = state.derived.mode_history;
        if (hist.length === 0 || Number(hist[hist.length - 1].sim_time_ns) <= simNs) {
          hist.push({
            sim_time_ns: simNs,
            from: fromMode,
            to: toMode,
            tier: ev.tier,
            reason: ev.reason,
          });
        }
        if (toMode === "LANDED" || toMode === "DISARMED") {
          recordAppliedPoint(simNs, 0.0);
        }
      }
      if (toMode !== "SAFE") {
        state.derived.safe_phase = "IDLE";
      }
      state.dirtyScope = true;
    }

    if (evName === "WATCHDOG") {
      const isEmu = src === "fake-wdt" || Boolean(ev.emulation) ||
        String(ev.label || "").toLowerCase().includes("emulation");
      const simNs = ev.sim_time_ns != null ? Number(ev.sim_time_ns) : null;
      state.derived.last_reset = {
        kind: "WATCHDOG",
        src,
        host_emulation: isEmu,
        sim_time_ns: simNs,
        sim_time_s: simNs == null ? null : simNs / 1e9,
        tier: ev.tier != null ? ev.tier : 3,
        fault_id: ev.fault_id != null ? ev.fault_id : null,
        data: ev.data || null,
      };
    } else if (evName === "BOOT_CAUSE") {
      const simNs = ev.sim_time_ns != null ? Number(ev.sim_time_ns) : null;
      const copy = {};
      for (const [k, v] of Object.entries(ev)) {
        if (k !== "t_mono_ns" && k !== "sim_time_ns" && k !== "src" && k !== "event") {
          copy[k] = v;
        }
      }
      state.derived.last_reset = {
        kind: "BOOT_CAUSE",
        src: src || "guest",
        host_emulation: false,
        sim_time_ns: simNs,
        sim_time_s: simNs == null ? null : simNs / 1e9,
        tier: ev.tier != null ? ev.tier : null,
        fault_id: ev.fault_id != null ? ev.fault_id : null,
        data: copy,
      };
    } else if (
      evName === "HOST_BLACKBOX_AUTOPSY" ||
      evName === "WATCHDOG_AUTOPSY" ||
      evName === "PAUSE_AUTOPSY"
    ) {
      const simNs = ev.sim_time_ns != null ? Number(ev.sim_time_ns) : null;
      state.derived.blackbox = {
        event: evName,
        source: evName === "HOST_BLACKBOX_AUTOPSY" ? "host-qmp" : "qnx-guest",
        verdict: String(ev.verdict || "UNKNOWN"),
        bank: ev.bank,
        culprit: String(ev.culprit || "none"),
        culprit_pid: ev.culprit_pid,
        culprit_prio: ev.culprit_prio,
        hog_pm: ev.hog_pm,
        victim: String(ev.victim || "none"),
        starved_ms: ev.starved_ms,
        kill_to_bite_ms: ev.kill_to_bite_ms,
        respawns: ev.respawns,
        max_gap_ms: ev.max_gap_ms,
        events_in_gap: ev.events_in_gap,
        scan_us: ev.scan_us,
        extract_ms_host: ev.extract_ms_host,
        buffers: ev.buffers,
        events: ev.events,
        kev_file: ev.kev_file,
        sim_time_s: simNs == null ? null : simNs / 1e9,
      };
    }

    recordMarkerIfNeeded(ev);
    state.feedEvents.unshift(ev);
    if (state.feedEvents.length > MAX_FEED_EVENTS) {
      state.feedEvents.length = MAX_FEED_EVENTS;
    }
    state.dirtyDom = true;
  }

  function applySnapshot(snap) {
    if (!snap || typeof snap !== "object") return;
    if (snap.status) {
      state.status = { ...state.status, ...snap.status };
    }
    if (snap.derived) {
      state.derived = {
        ...state.derived,
        ...snap.derived,
        mode_history: Array.isArray(snap.derived.mode_history)
          ? snap.derived.mode_history.slice()
          : [],
      };
    }
    if (snap.last_stats) {
      state.lastStats = snap.last_stats;
    }
    state.trace = [];
    state.appliedTrace = [];
    state.markerEvents = [];
    if (Array.isArray(snap.trace)) {
      appendSamples(snap.trace);
    }
    if (Array.isArray(snap.applied_trace)) {
      for (let i = 0; i < snap.applied_trace.length; i += 1) {
        const ap = snap.applied_trace[i];
        if (Array.isArray(ap) && ap.length >= 2) {
          recordAppliedPoint(Number(ap[0]), Number(ap[1]));
        }
      }
    } else if (
      snap.last_stats &&
      snap.last_stats.sim_time_ns != null &&
      Array.isArray(snap.last_stats.motors_applied) &&
      snap.last_stats.motors_applied.length === 4
    ) {
      const m = snap.last_stats.motors_applied;
      recordAppliedPoint(
        Number(snap.last_stats.sim_time_ns),
        (Number(m[0]) + Number(m[1]) + Number(m[2]) + Number(m[3])) / 4.0
      );
    }
    if (Array.isArray(snap.events)) {
      for (const ev of snap.events) {
        recordMarkerIfNeeded(ev);
      }
      // Snapshot events are oldest -> newest; feed displays newest first, last 50.
      state.feedEvents = snap.events
        .filter((e) => e && e.event !== "STATS")
        .slice(-MAX_FEED_EVENTS)
        .reverse();
    }
    if (Array.isArray(snap.guest_events)) {
      state.guestEvents = snap.guest_events.slice(-MAX_GUEST_EVENTS);
    } else if (snap.derived && Array.isArray(snap.derived.guest_events)) {
      state.guestEvents = snap.derived.guest_events.slice(-MAX_GUEST_EVENTS);
    } else {
      state.guestEvents = [];
    }
    state.dirtyDom = true;
    state.dirtyScope = true;
    state.dirtyHist = true;
  }

  function formatEventDetail(ev) {
    const name = String(ev.event || "");
    if (name === "MODE") {
      const r = ev.reason ? ` (${ev.reason})` : "";
      return `${ev.from || "?"} -> ${ev.to || "?"}${r}`;
    }
    if (name === "WATCHDOG") {
      const parts = [];
      if (ev.timeout_ms != null) parts.push(`timeout=${ev.timeout_ms}ms`);
      if (ev.data && ev.data.action) parts.push(`action=${ev.data.action}`);
      if (ev.src === "fake-wdt" || String(ev.label || "").includes("emulation")) {
        parts.push("host emulation");
      }
      return parts.join(" · ") || "watchdog fired";
    }
    if (name === "TOUCHDOWN") {
      const vz = ev.vz_mps != null ? `|vz|=${Number(ev.vz_mps).toFixed(2)}m/s` : "";
      const tilt = ev.tilt_deg != null ? `tilt=${Number(ev.tilt_deg).toFixed(1)}°` : "";
      const cr = ev.crashed ? "CRASHED" : "nominal";
      return [vz, tilt, cr].filter(Boolean).join(" · ");
    }
    if (name === "UNSAFE_CMD") {
      const m = Array.isArray(ev.motors)
        ? ev.motors.map((v) => Number(v).toFixed(2)).join(",")
        : "";
      return m ? `motors=[${m}]` : "rejected out-of-range/NaN";
    }
    if (name === "TRIGGER_IGNORED") {
      return `in ${ev.mode || "?"} (${ev.reason || "trigger"})`;
    }
    if (name === "HOST_BLACKBOX_AUTOPSY" || name === "WATCHDOG_AUTOPSY" || name === "PAUSE_AUTOPSY") {
      const v = ev.verdict || "AUTOPSY";
      const c = ev.culprit && ev.culprit !== "none" ? `culprit=${ev.culprit}` : "";
      const e = ev.events != null ? `${ev.events} evs` : "";
      return [v, c, e].filter(Boolean).join(" · ");
    }
    if (name === "HOST_LAG") {
      return ev.lag_ms != null ? `lag=${Number(ev.lag_ms).toFixed(1)}ms` : "host pacing overrun";
    }
    const extra = [];
    for (const [k, v] of Object.entries(ev)) {
      if (
        k === "t_mono_ns" || k === "sim_time_ns" || k === "src" ||
        k === "event" || k === "tier" || k === "fault_id" || k === "last_fresh_sim_ns"
      ) {
        continue;
      }
      extra.push(`${k}=${typeof v === "object" ? JSON.stringify(v) : v}`);
      if (extra.length >= 3) break;
    }
    return extra.join(" ");
  }

  function setChip(node, text, kind) {
    node.textContent = text;
    node.className = `status-chip ${kind}`;
  }

  function renderDom() {
    const d = state.derived;
    const st = state.lastStats;
    const simS = latestSimTimeNs() / 1e9;

    // 1. Top bar: ESC mode pill, sim time, label, connection chips
    const mode = String(d.mode || "DISARMED");
    const safePhase = String((st && st.safe_phase) || d.safe_phase || "IDLE");
    el.modePill.className = "mode-pill";
    if (mode === "GUEST") {
      el.modePill.classList.add("mode-guest");
      el.modePill.textContent = "GUEST";
    } else if (mode === "SAFE") {
      el.modePill.classList.add("mode-safe");
      el.modePill.textContent = `SAFE DESCENT · ${safePhase}`;
    } else if (mode === "LANDED") {
      el.modePill.classList.add("mode-landed");
      el.modePill.textContent = "LANDED";
    } else {
      el.modePill.classList.add("mode-disarmed");
      el.modePill.textContent = "DISARMED";
    }
    el.modeSince.textContent = `since ${Number(d.mode_since_sim_s || 0).toFixed(2)} s`;
    el.simTime.textContent = `${simS.toFixed(3)} s`;

    const ai = d.ai;
    el.aiChip.classList.toggle("hidden", !ai);
    if (ai) {
      const head = ai.warn ? "AI: DEADLINE WARNING" : "AI: QUIET";
      el.aiChip.textContent = `${head} · ${ai.warnings} so far · advisory`;
      el.aiChip.className = `status-chip ${ai.warn ? "chip-warn" : "chip-ok"}`;
    }

    const label = String((st && st.label) || d.label || "MuJoCo sim on host");
    el.statsLabel.textContent = label;
    el.footerLabel.textContent = `All timings: ${label}`;

    setChip(
      el.connSse,
      state.sseConnected ? "SSE: LIVE" : "SSE: RECONNECTING",
      state.sseConnected ? "chip-ok" : "chip-warn"
    );
    setChip(
      el.connShm,
      state.status.bridge === "ok" ? "SHM: OK" : "SHM: WAITING",
      state.status.bridge === "ok" ? "chip-ok" : "chip-wait"
    );
    setChip(
      el.connLog,
      state.status.log === "ok" ? "LOG: OK" : "LOG: WAITING",
      state.status.log === "ok" ? "chip-ok" : "chip-wait"
    );

    // 2. Red LAST RESET banner
    const rst = d.last_reset;
    // a normal boot reports its cause too; only a watchdog reset is worth the red banner
    const cause = rst && rst.kind === "BOOT_CAUSE" ? String((rst.data && rst.data.cause) || "UNKNOWN") : "WATCHDOG";
    if (rst && cause !== "NORMAL") {
      el.resetBanner.classList.remove("hidden");
      el.resetTitle.textContent = `LAST RESET: ${cause}`;
      const tPart = rst.sim_time_s != null ? `${Number(rst.sim_time_s).toFixed(3)} s` : "—";
      el.resetMeta.textContent = `src: ${rst.src || "unknown"} · sim t = ${tPart}`;
      if (rst.host_emulation || rst.src === "fake-wdt") {
        el.resetEmuBadge.classList.remove("hidden");
      } else {
        el.resetEmuBadge.classList.add("hidden");
      }
      if (rst.kind === "BOOT_CAUSE" && rst.data) {
        const raw = rst.data.raw != null ? ` · register 0x0c = 0x${Number(rst.data.raw).toString(16)}` : "";
        el.resetExtra.textContent = `read back by the guest after reboot${raw}`;
      } else if (rst.data && rst.data.action) {
        el.resetExtra.textContent = `action=${rst.data.action}`;
      } else {
        el.resetExtra.textContent = "";
      }
    } else {
      el.resetBanner.classList.add("hidden");
    }

    // 3. Counters strip
    const missed = st ? Number(st.missed_frames || 0) : 0;
    const unsafe = st ? Number(st.unsafe_cmds || 0) : 0;
    const safeEntries = st ? Number(st.safe_entries || 0) : 0;
    const rearms = st ? Number(st.rearms || 0) : 0;
    const overruns = st ? Number(st.host_overruns || 0) : 0;
    const fresh = st ? Number(st.fresh_cmds || 0) : 0;
    const maxStale = st && st.max_stale_ms != null ? Number(st.max_stale_ms) : 0.0;

    el.cntMissed.textContent = String(missed);
    el.cntStaleSub.textContent = `max stale: ${maxStale.toFixed(1)} ms`;
    el.tileMissed.classList.toggle("tile-alert-amber", missed > 0);

    el.cntUnsafe.textContent = String(unsafe);
    el.tileUnsafe.classList.toggle("tile-alert-red", unsafe > 0);

    el.cntSafe.textContent = String(safeEntries);
    el.cntPhaseSub.textContent = `phase: ${safePhase}`;
    el.tileSafe.classList.toggle("tile-alert-amber", mode === "SAFE");

    el.cntRearms.textContent = String(rearms);
    el.cntOverruns.textContent = String(overruns);
    el.tileOverruns.classList.toggle("tile-alert-amber", overruns > 10);

    const age = st && st.cmd_age_frames ? st.cmd_age_frames : null;
    if (age && age.p50 != null) {
      el.cntAge.textContent = `${age.p50} / ${age.p99} / ${age.max}`;
    } else {
      el.cntAge.textContent = "— / — / —";
    }

    el.cntSampled.textContent = `${Number(state.status.sampled_pct || 0).toFixed(1)}%`;
    el.cntSampledSub.textContent =
      `${state.status.frames_seen || 0} / ${state.status.frames_published || 0} frames`;

    el.cntFresh.textContent = String(fresh);
    if (st && Array.isArray(st.motors_applied) && st.motors_applied.length === 4) {
      el.cntMotorsSub.textContent =
        `plant u: ${st.motors_applied.map((u) => Number(u).toFixed(2)).join(" ")}`;
    }

    // 5. Last fault card
    const flt = d.last_fault;
    if (flt) {
      const tier = flt.tier;
      el.faultTierBadge.className = "tier-pill";
      if (tier === 3) {
        el.faultTierBadge.classList.add("tier-3");
        el.faultTierBadge.textContent = "TIER 3";
      } else if (tier === 2) {
        el.faultTierBadge.classList.add("tier-2");
        el.faultTierBadge.textContent = "TIER 2";
      } else if (tier === 1) {
        el.faultTierBadge.classList.add("tier-1");
        el.faultTierBadge.textContent = "TIER 1";
      } else {
        el.faultTierBadge.classList.add("tier-none");
        el.faultTierBadge.textContent = tier != null ? `TIER ${tier}` : "SAFE";
      }

      const fidTxt = flt.fault_id != null ? ` · id=${flt.fault_id}` : "";
      el.faultSub.textContent =
        `triggered @ ${Number(flt.trigger_sim_time_s || 0).toFixed(3)} s${fidTxt}`;
      el.fltSrc.textContent = String(flt.trigger_src || "—");
      el.fltDet.textContent =
        flt.detection_latency_ms != null ? `${Number(flt.detection_latency_ms).toFixed(1)} ms` : "—";
      el.fltTd.textContent =
        flt.time_to_touchdown_s != null ? `${Number(flt.time_to_touchdown_s).toFixed(2)} s` : "…";
      el.fltLanded.textContent =
        flt.time_to_landed_s != null ? `${Number(flt.time_to_landed_s).toFixed(2)} s` : "…";
      el.fltRearm.textContent =
        flt.time_to_rearm_s != null ? `${Number(flt.time_to_rearm_s).toFixed(2)} s` : "—";
      el.fltVz.textContent =
        flt.touchdown_vz_mps != null ? `${Number(flt.touchdown_vz_mps).toFixed(2)} m/s` : "—";
      el.fltTilt.textContent =
        flt.touchdown_tilt_deg != null ? `${Number(flt.touchdown_tilt_deg).toFixed(1)}°` : "—";

      el.fltCrashed.className = "fault-v";
      if (flt.crashed === true) {
        el.fltCrashed.textContent = "YES";
        el.fltCrashed.classList.add("val-bad");
      } else if (flt.crashed === false) {
        el.fltCrashed.textContent = "NO";
        el.fltCrashed.classList.add("val-ok");
      } else {
        el.fltCrashed.textContent = "—";
      }
    } else {
      el.faultTierBadge.className = "tier-pill tier-none";
      el.faultTierBadge.textContent = "NO FAULT";
      el.faultSub.textContent = "awaiting fault / safe takeover";
      el.fltSrc.textContent = "—";
      el.fltDet.textContent = "—";
      el.fltTd.textContent = "—";
      el.fltLanded.textContent = "—";
      el.fltRearm.textContent = "—";
      el.fltVz.textContent = "—";
      el.fltTilt.textContent = "—";
      el.fltCrashed.className = "fault-v";
      el.fltCrashed.textContent = "—";
    }

    // 5b. Ring-0 BlackBox autopsy card (shown only when devp-ivshmem -T produces an autopsy)
    if (el.bbPanel) {
      const bb = d.blackbox;
      el.bbPanel.classList.toggle("hidden", !bb);
      if (bb) {
        const bankLbl = bb.bank === 1 ? "BANK B" : "BANK A";
        const srcLbl = bb.source === "host-qmp"
          ? `host QMP (${bb.extract_ms_host != null ? `${Number(bb.extract_ms_host).toFixed(2)} ms` : "<5 ms"})`
          : "QNX guest";
        el.bbSub.textContent = `${srcLbl} · ${bankLbl}`;
        el.bbVerdictBadge.textContent = String(bb.verdict || "AUTOPSY");
        el.bbVerdictBadge.className = `tier-pill ${bb.event === "PAUSE_AUTOPSY" ? "tier-2" : "tier-3"}`;

        if (bb.verdict === "HYPERVISOR_VCPU_STEAL") {
          el.bbCulprit.textContent = `0 guest events across ${Number(bb.max_gap_ms || 0).toFixed(2)} ms`;
        } else if (bb.culprit && bb.culprit !== "none") {
          const prioTxt = bb.culprit_prio ? ` prio=${bb.culprit_prio}` : "";
          const pidTxt = bb.culprit_pid ? ` pid=${bb.culprit_pid}` : "";
          el.bbCulprit.textContent = `${bb.culprit} (${(pidTxt + prioTxt).trim()})`;
        } else {
          el.bbCulprit.textContent = String(bb.verdict || "—");
        }

        const evParts = [];
        if (Array.isArray(bb.hog_pm) && (bb.hog_pm[0] > 0 || bb.hog_pm[1] > 0)) {
          evParts.push(`hog ${bb.hog_pm[0]}/${bb.hog_pm[1]}‰`);
        }
        if (bb.starved_ms != null && Number(bb.starved_ms) > 0) {
          evParts.push(`${bb.victim || "kicker"} starved ${Number(bb.starved_ms).toFixed(0)}ms`);
        }
        if (bb.kill_to_bite_ms != null && Number(bb.kill_to_bite_ms) > 0) {
          evParts.push(`kill->bite ${Number(bb.kill_to_bite_ms).toFixed(0)}ms`);
        }
        if (bb.respawns != null && Number(bb.respawns) > 0) {
          evParts.push(`${bb.respawns} respawns`);
        }
        if (bb.events != null) {
          evParts.push(`${bb.events} Ring-0 evs`);
        } else if (bb.scan_us != null) {
          evParts.push(`scan ${Number(bb.scan_us).toFixed(1)} µs`);
        }
        el.bbEvidence.textContent = evParts.join(" · ") || "Ring-0 BAR2 trace";
      }
    }

    // 6. Event feed table (newest first, last 50, STATS excluded)
    el.feedMeta.textContent =
      `${state.feedEvents.length} shown · ${state.status.malformed_lines || 0} malformed`;
    const tbody = el.feedTbody;
    tbody.replaceChildren();
    if (state.feedEvents.length === 0) {
      const tr = document.createElement("tr");
      tr.className = "feed-empty-row";
      const td = document.createElement("td");
      td.colSpan = 6;
      td.textContent = "Waiting for events…";
      tr.appendChild(td);
      tbody.appendChild(tr);
    } else {
      const frag = document.createDocumentFragment();
      for (let i = 0; i < state.feedEvents.length; i += 1) {
        const ev = state.feedEvents[i];
        const tr = document.createElement("tr");
        const tier = ev.tier;
        if (tier === 3) tr.className = "row-tier-3";
        else if (tier === 2) tr.className = "row-tier-2";
        else if (tier === 1) tr.className = "row-tier-1";
        else if (ev.event === "UNSAFE_CMD") tr.className = "row-unsafe";
        else if (ev.event === "MODE" && ev.to === "GUEST") tr.className = "row-good";
        else tr.className = "row-tier-none";

        const simTxt = ev.sim_time_ns != null
          ? `${(Number(ev.sim_time_ns) / 1e9).toFixed(3)}s`
          : (ev.sim_time_s != null ? `${Number(ev.sim_time_s).toFixed(3)}s` : "—");
        const cells = [
          simTxt,
          String(ev.src || "—"),
          String(ev.event || "—"),
          tier != null ? `T${tier}` : "—",
          ev.fault_id != null ? String(ev.fault_id) : "—",
          formatEventDetail(ev),
        ];
        for (let c = 0; c < cells.length; c += 1) {
          const td = document.createElement("td");
          td.textContent = cells[c];
          if (c === 5) td.title = cells[c];
          tr.appendChild(td);
        }
        frag.appendChild(tr);
      }
      tbody.appendChild(frag);
    }

    // 7. Guest events (QNX, via event ring) — default layout only
    if (el.guestEventsList) {
      if (el.guestEventsMeta) {
        el.guestEventsMeta.textContent = `${state.guestEvents.length} events`;
      }
      el.guestEventsList.replaceChildren();
      if (state.guestEvents.length === 0) {
        const li = document.createElement("li");
        li.className = "guest-events-empty";
        li.textContent = "none yet";
        el.guestEventsList.appendChild(li);
      } else {
        const frag = document.createDocumentFragment();
        for (let i = state.guestEvents.length - 1; i >= 0; i -= 1) {
          const ev = state.guestEvents[i];
          const li = document.createElement("li");
          li.className = "guest-event-item";
          const simTxt = ev.sim_time_ns != null
            ? `${(Number(ev.sim_time_ns) / 1e9).toFixed(3)}s`
            : (ev.sim_time_s != null ? `${Number(ev.sim_time_s).toFixed(3)}s` : "—");
          const parts = [
            simTxt,
            String(ev.src || "guest"),
            String(ev.event || "—"),
          ];
          if (ev.fault_id != null) {
            parts.push(`fault_id=${ev.fault_id}`);
          }
          li.textContent = parts.join(" · ");
          frag.appendChild(li);
        }
        el.guestEventsList.appendChild(frag);
      }
    }
  }

  function syncCanvasSize(canvas) {
    const rect = canvas.getBoundingClientRect();
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const w = Math.max(10, Math.floor(rect.width * dpr));
    const h = Math.max(10, Math.floor(rect.height * dpr));
    if (canvas.width !== w || canvas.height !== h) {
      canvas.width = w;
      canvas.height = h;
    }
    return { w: rect.width, h: rect.height, dpr };
  }

  function buildModeSegments(tMinNs, tMaxNs) {
    const hist = state.derived.mode_history || [];
    if (hist.length === 0) {
      return [{ startNs: tMinNs, endNs: tMaxNs, mode: state.derived.mode || "DISARMED" }];
    }
    let curMode = String(hist[0].from || "DISARMED");
    for (let i = 0; i < hist.length; i += 1) {
      if (Number(hist[i].sim_time_ns) <= tMinNs) {
        curMode = String(hist[i].to || curMode);
      } else {
        break;
      }
    }
    const segs = [];
    let cursor = tMinNs;
    for (let i = 0; i < hist.length; i += 1) {
      const t = Number(hist[i].sim_time_ns);
      if (t <= tMinNs) continue;
      if (t >= tMaxNs) break;
      if (t > cursor) {
        segs.push({ startNs: cursor, endNs: t, mode: curMode });
      }
      curMode = String(hist[i].to || curMode);
      cursor = t;
    }
    if (cursor < tMaxNs) {
      segs.push({ startNs: cursor, endNs: tMaxNs, mode: curMode });
    }
    return segs;
  }

  function drawScope() {
    const canvas = el.scopeCanvas;
    const { w, h, dpr } = syncCanvasSize(canvas);
    if (w < 40 || h < 40) return;

    const ctx = canvas.getContext("2d");
    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = "#080d16";
    ctx.fillRect(0, 0, w, h);

    const padL = 50;
    const padR = 48;
    const padT = 14;
    const padB = 24;
    const gapMid = 16;
    const plotW = Math.max(20, w - padL - padR);
    const usableH = Math.max(40, h - padT - padB - gapMid);
    const topH = Math.floor(usableH * 0.63);
    const botH = usableH - topH;
    const topY0 = padT;
    const topY1 = topY0 + topH;
    const botY0 = topY1 + gapMid;
    const botY1 = botY0 + botH;

    const samples = state.trace;
    const endNs = samples.length > 0
      ? Math.max(TRACE_WINDOW_NS, Number(samples[samples.length - 1][0]))
      : Math.max(TRACE_WINDOW_NS, latestSimTimeNs());
    const startNs = endNs - TRACE_WINDOW_NS;

    const xOfNs = (ns) => padL + ((ns - startNs) / TRACE_WINDOW_NS) * plotW;

    // 1. Background ESC mode shading across both scope panes
    const segs = buildModeSegments(startNs, endNs);
    for (let i = 0; i < segs.length; i += 1) {
      const seg = segs[i];
      const x0 = Math.max(padL, xOfNs(seg.startNs));
      const x1 = Math.min(padL + plotW, xOfNs(seg.endNs));
      if (x1 <= x0) continue;
      ctx.fillStyle = MODE_FILL[seg.mode] || MODE_FILL.DISARMED;
      ctx.fillRect(x0, topY0, x1 - x0, topH);
      ctx.fillRect(x0, botY0, x1 - x0, botH);
    }

    // Compute dynamic Y bounds for altitude and tilt
    let zMax = 1.35;
    let tiltMax = 35.0;
    for (let i = 0; i < samples.length; i += 1) {
      const z = Number(samples[i][3]);
      const tilt = Number(samples[i][5]);
      if (z * 1.12 > zMax) zMax = Math.ceil(z * 1.12 * 2) / 2;
      if (tilt * 1.12 > tiltMax) tiltMax = Math.min(180, Math.ceil((tilt * 1.12) / 15) * 15);
    }

    const motorPad = 6;
    const motorPlotH = Math.max(12, botH - 2 * motorPad);
    const yOfZ = (z) => topY1 - Math.max(0, Math.min(1, z / zMax)) * topH;
    const yOfTilt = (deg) => topY1 - Math.max(0, Math.min(1, deg / tiltMax)) * topH;
    const yOfMotor = (u) => (botY1 - motorPad) - Math.max(0, Math.min(1, u)) * motorPlotH;

    // 2. Vertical 1 s time graticule + X-axis labels
    const firstSec = Math.ceil(startNs / 1_000_000_000);
    const lastSec = Math.floor(endNs / 1_000_000_000);
    ctx.strokeStyle = "rgba(53, 74, 110, 0.36)";
    ctx.lineWidth = 1;
    ctx.font = "600 11px ui-monospace, Consolas, monospace";
    ctx.fillStyle = "#8fa3bf";
    ctx.textAlign = "center";
    for (let sec = firstSec; sec <= lastSec; sec += 1) {
      const x = Math.round(xOfNs(sec * 1_000_000_000)) + 0.5;
      ctx.beginPath();
      ctx.moveTo(x, topY0);
      ctx.lineTo(x, topY1);
      ctx.moveTo(x, botY0);
      ctx.lineTo(x, botY1);
      ctx.stroke();
      ctx.fillText(`${sec}s`, x, h - 7);
    }

    // 3. Horizontal graticules & axis labels (Top: z left, tilt right; Bottom: motors 0..1)
    const topSteps = 4;
    for (let i = 0; i <= topSteps; i += 1) {
      const frac = i / topSteps;
      const y = Math.round(topY1 - frac * topH) + 0.5;
      ctx.strokeStyle = "rgba(53, 74, 110, 0.34)";
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(padL + plotW, y);
      ctx.stroke();

      ctx.fillStyle = "#38bdf8";
      ctx.textAlign = "right";
      ctx.fillText(`${(frac * zMax).toFixed(1)}m`, padL - 6, y + 3);

      ctx.fillStyle = "#fb923c";
      ctx.textAlign = "left";
      ctx.fillText(`${Math.round(frac * tiltMax)}°`, padL + plotW + 6, y + 3);
    }

    for (const uTick of [0.0, 0.5, 1.0]) {
      const y = Math.round(yOfMotor(uTick)) + 0.5;
      ctx.strokeStyle = "rgba(53, 74, 110, 0.34)";
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(padL + plotW, y);
      ctx.stroke();

      ctx.fillStyle = "#8fa3bf";
      ctx.textAlign = "right";
      ctx.fillText(uTick.toFixed(1), padL - 6, y + 3);
    }
    ctx.fillStyle = "rgba(143, 163, 191, 0.72)";
    ctx.textAlign = "left";
    ctx.font = "700 10px ui-monospace, Consolas, monospace";
    ctx.fillText("MOTORS [0..1]", padL + 6, botY0 + 12);

    // 4. 1.0 m altitude reference dashed line
    const yRef = Math.round(yOfZ(1.0)) + 0.5;
    ctx.save();
    ctx.strokeStyle = "rgba(226, 232, 240, 0.65)";
    ctx.setLineDash([6, 5]);
    ctx.lineWidth = 1.3;
    ctx.beginPath();
    ctx.moveTo(padL, yRef);
    ctx.lineTo(padL + plotW, yRef);
    ctx.stroke();
    ctx.fillStyle = "rgba(226, 232, 240, 0.8)";
    ctx.font = "700 10px ui-monospace, Consolas, monospace";
    ctx.textAlign = "right";
    ctx.fillText("1.0 m REF", padL + plotW - 6, yRef - 4);
    ctx.restore();

    // 5. Trace curves (decimated to <= 1 point per horizontal pixel when dense)
    if (samples.length > 0) {
      const stride = Math.max(1, Math.floor(samples.length / Math.max(300, plotW * 2)));

      // Tilt curve (right axis, orange)
      ctx.strokeStyle = "#fb923c";
      ctx.lineWidth = 1.6;
      ctx.beginPath();
      for (let i = 0; i < samples.length; i += stride) {
        const s = samples[i];
        const x = xOfNs(Number(s[0]));
        const y = yOfTilt(Number(s[5]));
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      if ((samples.length - 1) % stride !== 0) {
        const s = samples[samples.length - 1];
        ctx.lineTo(xOfNs(Number(s[0])), yOfTilt(Number(s[5])));
      }
      ctx.stroke();

      // Altitude z curve (left axis, bright cyan)
      ctx.strokeStyle = "#38bdf8";
      ctx.lineWidth = 2.3;
      ctx.beginPath();
      for (let i = 0; i < samples.length; i += stride) {
        const s = samples[i];
        const x = xOfNs(Number(s[0]));
        const y = yOfZ(Number(s[3]));
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      if ((samples.length - 1) % stride !== 0) {
        const s = samples[samples.length - 1];
        ctx.lineTo(xOfNs(Number(s[0])), yOfZ(Number(s[3])));
      }
      ctx.stroke();

      // Helper to stroke the 4 guest motor command lines inside the active clip region.
      // Breaks paths cleanly on null readings (never draws a segment through null or as 0).
      const strokeGuestMotors = (alpha, lineDash, lineWidth) => {
        ctx.globalAlpha = alpha;
        ctx.setLineDash(lineDash);
        ctx.lineWidth = lineWidth;
        const lastIdx = samples.length - 1;
        for (let m = 0; m < 4; m += 1) {
          const col = 6 + m;
          ctx.strokeStyle = MOTOR_COLORS[m];
          ctx.beginPath();
          let penDown = false;
          let prevI = 0;
          for (let i = 0; i < samples.length; i += stride) {
            if (penDown) {
              for (let k = prevI + 1; k < i; k += 1) {
                if (samples[k][col] == null) {
                  penDown = false;
                  break;
                }
              }
            }
            const raw = samples[i][col];
            if (raw == null || typeof raw !== "number" || !Number.isFinite(raw)) {
              penDown = false;
              prevI = i;
              continue;
            }
            const x = xOfNs(Number(samples[i][0]));
            const y = yOfMotor(raw);
            if (!penDown) {
              ctx.moveTo(x, y);
              penDown = true;
            } else {
              ctx.lineTo(x, y);
            }
            prevI = i;
          }
          if (lastIdx >= 0 && lastIdx % stride !== 0) {
            if (penDown) {
              for (let k = prevI + 1; k < lastIdx; k += 1) {
                if (samples[k][col] == null) {
                  penDown = false;
                  break;
                }
              }
            }
            const rawLast = samples[lastIdx][col];
            if (
              rawLast != null &&
              typeof rawLast === "number" &&
              Number.isFinite(rawLast)
            ) {
              const x = xOfNs(Number(samples[lastIdx][0]));
              const y = yOfMotor(rawLast);
              if (!penDown) ctx.moveTo(x, y);
              else ctx.lineTo(x, y);
            }
          }
          ctx.stroke();
        }
      };

      // Pass A: GUEST segments -> full opacity, solid
      let hasGuestSeg = false;
      ctx.save();
      ctx.beginPath();
      for (let i = 0; i < segs.length; i += 1) {
        if (segs[i].mode !== "GUEST") continue;
        const x0 = Math.max(padL, xOfNs(segs[i].startNs));
        const x1 = Math.min(padL + plotW, xOfNs(segs[i].endNs));
        if (x1 > x0) {
          ctx.rect(x0, botY0, x1 - x0, botH);
          hasGuestSeg = true;
        }
      }
      if (hasGuestSeg) {
        ctx.clip();
        strokeGuestMotors(1.0, [], 1.4);
      }
      ctx.restore();

      // Pass B: non-GUEST segments (DISARMED, SAFE, LANDED) -> dimmed 35% opacity, dashed
      let hasNonGuestSeg = false;
      ctx.save();
      ctx.beginPath();
      for (let i = 0; i < segs.length; i += 1) {
        if (segs[i].mode === "GUEST") continue;
        const x0 = Math.max(padL, xOfNs(segs[i].startNs));
        const x1 = Math.min(padL + plotW, xOfNs(segs[i].endNs));
        if (x1 > x0) {
          ctx.rect(x0, botY0, x1 - x0, botH);
          hasNonGuestSeg = true;
        }
      }
      if (hasNonGuestSeg) {
        ctx.clip();
        strokeGuestMotors(0.35, [5, 4], 1.3);
      }
      ctx.restore();
    } else {
      ctx.fillStyle = "#8fa3bf";
      ctx.font = "600 13px ui-monospace, Consolas, monospace";
      ctx.textAlign = "center";
      ctx.fillText("Waiting for shared-memory trace frames…", padL + plotW / 2, topY0 + topH / 2);
    }

    // 5b. Bold 10 Hz "applied (ESC output)" step line drawn ON TOP of guest cmd lines
    const applied = state.appliedTrace;
    if (applied.length > 0) {
      ctx.save();
      ctx.beginPath();
      ctx.rect(padL, botY0, plotW, botH);
      ctx.clip();

      // Find initial value at or before startNs
      let priorIdx = -1;
      for (let i = 0; i < applied.length; i += 1) {
        if (Number(applied[i][0]) <= startNs) priorIdx = i;
        else break;
      }

      const stepPath = new Path2D();
      let curX = padL;
      let curY = yOfMotor(0.0);
      let started = false;
      let startLoop = 0;

      if (priorIdx >= 0) {
        curX = padL;
        curY = yOfMotor(Number(applied[priorIdx][1]));
        stepPath.moveTo(curX, curY);
        started = true;
        startLoop = priorIdx + 1;
      } else if (segs.length > 0 && (segs[0].mode === "DISARMED" || segs[0].mode === "LANDED")) {
        curX = padL;
        curY = yOfMotor(0.0);
        stepPath.moveTo(curX, curY);
        started = true;
        startLoop = 0;
      }

      let lastPtNs = startNs;
      for (let i = startLoop; i < applied.length; i += 1) {
        const tNs = Number(applied[i][0]);
        if (tNs > endNs) break;
        const x = xOfNs(tNs);
        const y = yOfMotor(Number(applied[i][1]));
        if (!started) {
          stepPath.moveTo(x, y);
          started = true;
        } else {
          stepPath.lineTo(x, curY);
          stepPath.lineTo(x, y);
        }
        curX = x;
        curY = y;
        lastPtNs = tNs;
      }

      if (started) {
        const traceHeadNs = samples.length > 0 ? Number(samples[samples.length - 1][0]) : lastPtNs;
        const holdEndNs = Math.min(endNs, Math.max(lastPtNs, Math.min(traceHeadNs, lastPtNs + 150_000_000)));
        const endX = xOfNs(holdEndNs);
        if (endX > curX) {
          stepPath.lineTo(endX, curY);
        }

        // Dark contrast halo underneath, then bold crisp white step line on top
        ctx.lineJoin = "miter";
        ctx.strokeStyle = "rgba(6, 9, 15, 0.88)";
        ctx.lineWidth = 4.4;
        ctx.stroke(stepPath);

        ctx.strokeStyle = "#ffffff";
        ctx.lineWidth = 2.5;
        ctx.stroke(stepPath);
      }
      ctx.restore();
    }

    // 5c. Mode-band labels at the bottom-left of each band in the altitude pane (no overlap with top markers)
    ctx.save();
    ctx.font = "700 10px ui-monospace, Consolas, monospace";
    ctx.textAlign = "left";
    for (let i = 0; i < segs.length; i += 1) {
      const seg = segs[i];
      const x0 = Math.max(padL, xOfNs(seg.startNs));
      const x1 = Math.min(padL + plotW, xOfNs(seg.endNs));
      const bandW = x1 - x0;
      if (bandW <= 48) continue;
      const labelW = ctx.measureText(seg.mode).width + 10;
      if (labelW + 8 > bandW) continue;

      const pillX = x0 + 5;
      const pillY = topY1 - 18;
      ctx.fillStyle = "rgba(8, 13, 22, 0.82)";
      ctx.fillRect(pillX, pillY, labelW, 14);
      ctx.fillStyle = MODE_LABEL_COLOR[seg.mode] || "#cbd5e1";
      ctx.fillText(seg.mode, pillX + 5, topY1 - 7);
    }
    ctx.restore();

    // 6. Vertical markers for WATCHDOG, TOUCHDOWN, UNSAFE_CMD (tags kept at top of altitude pane)
    const lastByKind = {};
    const placedTagBoxes = [];
    for (let i = 0; i < state.markerEvents.length; i += 1) {
      const mk = state.markerEvents[i];
      if (mk.sim_time_ns < startNs || mk.sim_time_ns > endNs) continue;
      if (lastByKind[mk.event] != null && mk.sim_time_ns - lastByKind[mk.event] < 50_000_000) {
        continue;
      }
      lastByKind[mk.event] = mk.sim_time_ns;
      const x = Math.round(xOfNs(mk.sim_time_ns)) + 0.5;
      let color = "#ef4444";
      let tag = "WDT";
      if (mk.event === "TOUCHDOWN") {
        color = "#fbbf24";
        tag = "TD";
      } else if (mk.event === "UNSAFE_CMD") {
        color = "#f43f5e";
        tag = "UNSAFE";
      }

      ctx.save();
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.5;
      ctx.setLineDash([4, 3]);
      ctx.beginPath();
      ctx.moveTo(x, topY0);
      ctx.lineTo(x, botY1);
      ctx.stroke();
      ctx.setLineDash([]);

      ctx.font = "800 10px ui-monospace, Consolas, monospace";
      const tw = ctx.measureText(tag).width + 8;
      const bx = Math.min(padL + plotW - tw, Math.max(padL, x - tw / 2));
      let row = 0;
      while (
        placedTagBoxes.some(
          (b) => b.row === row && bx < b.x1 + 3 && bx + tw > b.x0 - 3
        ) &&
        row < 3
      ) {
        row += 1;
      }
      placedTagBoxes.push({ x0: bx, x1: bx + tw, row });
      const by = topY0 + 3 + row * 16;

      ctx.fillStyle = color;
      ctx.fillRect(bx, by, tw, 14);
      ctx.fillStyle = "#080d16";
      ctx.textAlign = "center";
      ctx.fillText(tag, bx + tw / 2, by + 10);
      ctx.restore();
    }

    // Frame borders around both sub-plots
    ctx.strokeStyle = "#24334d";
    ctx.lineWidth = 1;
    ctx.strokeRect(padL, topY0, plotW, topH);
    ctx.strokeRect(padL, botY0, plotW, botH);
    ctx.restore();
  }

  function drawHistogram() {
    const canvas = el.histCanvas;
    const { w, h, dpr } = syncCanvasSize(canvas);
    if (w < 40 || h < 40) return;

    const ctx = canvas.getContext("2d");
    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = "#080d16";
    ctx.fillRect(0, 0, w, h);

    const hist = state.lastStats && state.lastStats.interarrival_hist;
    const counts = hist && Array.isArray(hist.counts) ? hist.counts : new Array(11).fill(0);
    const total = counts.reduce((acc, v) => acc + Number(v || 0), 0);
    el.histTotal.textContent = `${total} intervals`;

    const padL = 18;
    const padR = 16;
    const padT = 22;
    const padB = 34;
    const plotW = Math.max(20, w - padL - padR);
    const plotH = Math.max(20, h - padT - padB);
    const nBins = 11;
    const slotW = plotW / nBins;
    const barW = Math.max(8, slotW * 0.72);
    const maxCount = Math.max(1, ...counts.map((c) => Number(c || 0)));

    // Baseline
    ctx.strokeStyle = "#24334d";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(padL, padT + plotH + 0.5);
    ctx.lineTo(padL + plotW, padT + plotH + 0.5);
    ctx.stroke();

    for (let i = 0; i < nBins; i += 1) {
      const c = Number(counts[i] || 0);
      const xCenter = padL + (i + 0.5) * slotW;
      const x0 = xCenter - barW / 2;
      const barH = c > 0 ? Math.max(5, (c / maxCount) * plotH) : 0;
      const y0 = padT + plotH - barH;

      let fill = "#38bdf8";
      if (i === 3 || i === 4) fill = "#10b981";         // 950..1050 us nominal 1 kHz
      else if (i === 10) fill = "#ef4444";               // > 5000 us stall / miss
      else if (i >= 7) fill = "#f59e0b";                 // 1200..5000 us late tail

      if (barH > 0) {
        ctx.fillStyle = fill;
        ctx.fillRect(x0, y0, barW, barH);

        ctx.fillStyle = "#e2e8f0";
        ctx.font = "700 11px ui-monospace, Consolas, monospace";
        ctx.textAlign = "center";
        ctx.fillText(String(c), xCenter, Math.max(12, y0 - 5));
      }

      ctx.fillStyle = "#8fa3bf";
      ctx.font = "600 10px ui-monospace, Consolas, monospace";
      ctx.textAlign = "center";
      ctx.fillText(HIST_BIN_LABELS[i] || String(i), xCenter, padT + plotH + 15);
    }

    ctx.fillStyle = "rgba(143, 163, 191, 0.75)";
    ctx.font = "600 10px ui-monospace, Consolas, monospace";
    ctx.textAlign = "right";
    ctx.fillText("inter-arrival Δ (µs)", padL + plotW, padT + plotH + 29);
    ctx.restore();
  }

  function connectStream(cursors) {
    if (state.eventSource) {
      state.eventSource.close();
    }
    let url = "/stream";
    if (cursors && cursors.sample_id != null && cursors.event_id != null) {
      url = `/stream?after_sample=${encodeURIComponent(cursors.sample_id)}&after_event=${encodeURIComponent(cursors.event_id)}`;
    }
    const es = new EventSource(url);
    state.eventSource = es;

    es.onopen = () => {
      state.sseConnected = true;
      state.dirtyDom = true;
    };

    es.onerror = () => {
      state.sseConnected = false;
      state.dirtyDom = true;
      // Browser EventSource automatically reconnects.
    };

    es.addEventListener("trace", (msg) => {
      try {
        const data = JSON.parse(msg.data);
        if (data && Array.isArray(data.samples)) {
          appendSamples(data.samples);
        }
      } catch (_err) {
        // Ignore malformed SSE payload.
      }
    });

    es.addEventListener("event", (msg) => {
      try {
        const ev = JSON.parse(msg.data);
        applyIncomingEvent(ev);
      } catch (_err) {
        // Ignore malformed SSE payload.
      }
    });

    es.addEventListener("status", (msg) => {
      try {
        const st = JSON.parse(msg.data);
        if (!st || typeof st !== "object") return;
        state.status = {
          bridge: st.bridge || "waiting",
          frames_seen: st.frames_seen || 0,
          frames_published: st.frames_published || 0,
          sampled_pct: st.sampled_pct || 0.0,
          state_read_failures: st.state_read_failures || 0,
          cmd_read_failures: st.cmd_read_failures || 0,
          log: st.log || "waiting",
          malformed_lines: st.malformed_lines || 0,
        };
        if (st.derived) {
          state.derived = {
            ...state.derived,
            ...st.derived,
            mode_history: Array.isArray(st.derived.mode_history)
              ? st.derived.mode_history
              : state.derived.mode_history,
          };
        }
        if (Array.isArray(st.guest_events)) {
          state.guestEvents = st.guest_events.slice(-MAX_GUEST_EVENTS);
        } else if (st.derived && Array.isArray(st.derived.guest_events)) {
          state.guestEvents = st.derived.guest_events.slice(-MAX_GUEST_EVENTS);
        }
        state.dirtyDom = true;
        state.dirtyScope = true;
      } catch (_err) {
        // Ignore malformed status payload.
      }
    });
  }

  async function init() {
    let cursors = null;
    try {
      const resp = await fetch("/api/snapshot", { cache: "no-store" });
      if (resp.ok) {
        const snap = await resp.json();
        applySnapshot(snap);
        cursors = snap.cursors || null;
      }
    } catch (_err) {
      // Server may still be starting; EventSource will connect and recover.
    }
    connectStream(cursors);
  }

  window.addEventListener("resize", () => {
    state.dirtyScope = true;
    state.dirtyHist = true;
  });

  let lastFrameMs = 0;
  function animationLoop(nowMs) {
    if (nowMs - lastFrameMs >= FRAME_BUDGET_MS) {
      if (state.dirtyDom) {
        renderDom();
        state.dirtyDom = false;
      }
      if (state.dirtyScope) {
        drawScope();
        state.dirtyScope = false;
      }
      if (state.dirtyHist && !isCompactLayout) {
        drawHistogram();
        state.dirtyHist = false;
      }
      lastFrameMs = nowMs;
    }
    window.requestAnimationFrame(animationLoop);
  }

  window.requestAnimationFrame(animationLoop);
  init();
})();
