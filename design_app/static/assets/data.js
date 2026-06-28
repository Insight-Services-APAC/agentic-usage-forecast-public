/* AEUF data layer — consumes window.AEUF_BOOT (server-injected from real
   DuckDB-backed Python) and exposes window.AEUF with helpers the bundle uses. */
(function () {
  const boot = window.AEUF_BOOT || {};
  const PRACTICES = boot.practices || [];
  const USERS     = boot.users || [];
  // Per-vendor cells may be `null` (vendor had no data this week — e.g. the
  // Copilot CSV hasn't been exported for the in-flight month yet). Preserve
  // null so Plotly renders a gap; coercing to 0 produced a misleading cliff.
  const _nullsafe = (v) => (v === null || v === undefined ? null : Number(v));
  const WEEKS     = (boot.weeks || []).map(w => ({
    week: w.week,
    copilot:       _nullsafe(w["copilot"]),
    "claude-code": _nullsafe(w["claude-code"]),
  }));
  const PRACTICE_ROLLUP = boot.practice_rollup || [];
  const MODELS    = boot.models || [];
  // Capability catalog: per-model SWE-bench scores, tier, and pre-computed
  // best-swap suggestions. Used by R1 to produce concrete substitution
  // advice instead of generic "use Sonnet" messages.
  const CAPABILITIES = boot.capabilities || [];
  const totals    = boot.totals || {};
  const VENDOR_SPLIT = boot.vendor_split || [];
  const BILLING   = boot.billing || {};
  const FRESHNESS = boot.data_freshness || {};
  const PERIOD    = boot.period || {};
  // GitHub-tool parity fields. Each set is computed server-side and ready
  // to render — the UI just maps them to the appropriate chart/table.
  const CUMULATIVE_AIC    = boot.cumulative_aic || [];
  const POOL_THRESHOLD    = Number(boot.pool_threshold_usd || 0);
  const SPEND_INSIGHTS    = boot.spend_insights || { concentration: [], top_drivers: [], segments: [] };
  const ORGANIZATIONS     = boot.organizations || [];

  const VENDORS = {
    "copilot":     { label: "GitHub Copilot",  short: "Copilot",     color: "#5990f0" },
    "claude-code": { label: "Claude Code",     short: "Claude Code", color: "#d40e8c" },
  };
  const PLANS = {
    pro:        { label: "Pro",        price: 20,  color: "#b0a8b8" },
    max:        { label: "Max",        price: 100, color: "#f59e0b" },
    max20:      { label: "Max 20",     price: 200, color: "#22c55e" },
    api:        { label: "API",        price: null, color: "#4ec7ea" },
    enterprise: { label: "Enterprise", price: 39,  color: "#5990f0" },
  };

  const OPTIMISATIONS = (boot.optimisations || []).map(o => ({
    code:    o.code,
    label:   o.label,
    short:   o.short,
    default: Number(o.default),
    applies: o.applies,
    practice_group: o.practice_group || null,
    icon:    o.icon || "leaf",
    detail:  o.detail || "",
  }));

  // Detection findings — empirical evidence the Forecaster renders beside
  // the R1–R6 toggles. Shape: { id, name, group, severity, related_codes,
  // headline, evidence }. Produced server-side by aeuf.core.patterns.
  const DETECTIONS = boot.detections || [];

  // Severities the server may emit on a detection. Derived from the
  // Python Severity Literal so the JS whitelist never drifts. The
  // Forecaster builds ALLOWED_SEVERITIES from this and warns when a
  // payload arrives with an unknown value. Fallback covers the
  // emergency path where the server failed to emit the field at all.
  const SEVERITIES = Array.isArray(boot.severities) && boot.severities.length
    ? boot.severities
    : ["low", "medium"];

  const fmtUsd = (v, decimals = 0) => {
    if (v == null || isNaN(v)) return "—";
    const a = Math.abs(v);
    if (a >= 1_000_000) return "$" + (v/1_000_000).toFixed(decimals === 0 ? 2 : decimals) + "M";
    if (a >= 1000) return "$" + v.toLocaleString("en-US", { maximumFractionDigits: 0 });
    if (a >= 10)   return "$" + v.toFixed(decimals);
    return "$" + v.toFixed(2);
  };
  const fmtInt = v => v == null ? "—" : Number(v).toLocaleString("en-US");
  const fmtPct = (v, d=1) => (v*100).toFixed(d) + "%";
  const fmtTokens = v => {
    if (v == null) return "—";
    if (v >= 1e9) return (v/1e9).toFixed(2) + "B";
    if (v >= 1e6) return (v/1e6).toFixed(2) + "M";
    if (v >= 1e3) return (v/1e3).toFixed(1) + "K";
    return String(v);
  };

  // ── Australian date formatting ──────────────────────────────────────────
  // Dashboard reads like "13 Mar 2026" instead of US-style "Mar 13, 2026".
  // Operators are in en-AU; the format change applies globally (charts via
  // Plotly's tickformat, text via these helpers).
  const _auDayMonth = new Intl.DateTimeFormat("en-AU", { day: "numeric", month: "short" });
  const _auFull     = new Intl.DateTimeFormat("en-AU", { day: "numeric", month: "short", year: "numeric" });
  const fmtDateAU = isoOrDate => {
    if (!isoOrDate) return "—";
    const d = isoOrDate instanceof Date ? isoOrDate : new Date(isoOrDate);
    if (isNaN(d.getTime())) return String(isoOrDate);
    return _auFull.format(d);          // "13 Mar 2026"
  };
  // Period range formatter — collapses same-year pairs:
  //   "2026-03-13 → 2026-05-24" → "13 Mar → 24 May 2026"
  //   "2025-12-15 → 2026-01-14" → "15 Dec 2025 → 14 Jan 2026"
  const fmtPeriodRange = raw => {
    if (!raw) return "";
    const m = String(raw).match(/(\d{4}-\d{2}-\d{2})\s*[→\->]+\s*(\d{4}-\d{2}-\d{2})/);
    if (!m) return raw;
    const d0 = new Date(m[1]);
    const d1 = new Date(m[2]);
    if (isNaN(d0.getTime()) || isNaN(d1.getTime())) return raw;
    if (d0.getFullYear() === d1.getFullYear()) {
      return `${_auDayMonth.format(d0)} → ${_auFull.format(d1)}`;
    }
    return `${_auFull.format(d0)} → ${_auFull.format(d1)}`;
  };
  // Month-and-year label: "2026-05" or a Date → "May 2026". Used for period
  // dropdown labels, donut/period captions, overage month tags. A "YYYY-MM"
  // string is anchored to the 1st in local time (matches the prior inline
  // `new Date(Number(y), Number(m) - 1, 1)` reconstruction); a Date passes
  // straight through. Falls back to the raw input if it can't be parsed.
  const _auMonthYear = new Intl.DateTimeFormat("en-AU", { month: "long", year: "numeric" });
  const fmtMonth = periodOrDate => {
    if (!periodOrDate) return "";
    let d;
    if (periodOrDate instanceof Date) {
      d = periodOrDate;
    } else {
      const m = String(periodOrDate).match(/^(\d{4})-(\d{2})/);
      if (m) {
        d = new Date(Number(m[1]), Number(m[2]) - 1, 1);
      } else {
        d = new Date(periodOrDate);
      }
    }
    if (isNaN(d.getTime())) return String(periodOrDate);
    return _auMonthYear.format(d);
  };

  const practiceById = id => PRACTICES.find(p => p.id === id);
  const userById = key => USERS.find(u => u.user_key === key);

  function userVendorSplit(u) {
    // Aggregate events per vendor from the real agent_split (one row per
    // (vendor, agent_kind) — sum events). Falls back to a proportional
    // estimate only when no per-user agent data is present.
    const byVendor = {};
    (u.agent_split || []).forEach(a => {
      const v = byVendor[a.vendor] = byVendor[a.vendor] || { vendor: a.vendor, spend: 0, events: 0 };
      v.spend  += a.spend  || 0;
      v.events += a.events || 0;
    });
    const out = Object.values(byVendor);
    if (out.length === 0) {
      // No event-level data → safe fallback so the donut still renders something
      if (u.spend_copilot > 0) out.push({ vendor: "copilot",     spend: u.spend_copilot, events: 0 });
      if (u.spend_cc > 0)      out.push({ vendor: "claude-code", spend: u.spend_cc,      events: 0 });
    }
    return out;
  }

  function userModelSplit(u) {
    // Real per-user, per-model split from the events table — populated by
    // the bootstrap. Each row already carries vendor + spend + events.
    return (u.model_split || [])
      .filter(r => (r.spend || 0) > 0)
      .map(r => ({ model: r.model, vendor: r.vendor, spend: r.spend, events: r.events }));
  }

  // Per-user agent-kind split (Copilot's "where did this come from" signal:
  // interactive vs coding-agent vs code-review vs auto-routed).
  function userAgentSplit(u) {
    return (u.agent_split || []).filter(r => (r.spend || 0) > 0);
  }

  function makeDaily(n, baseCp, baseCc) {
    const out = []; const today = new Date();
    for (let i = n-1; i >= 0; i--) {
      const d = new Date(today); d.setDate(d.getDate() - i);
      const dow = d.getDay();
      const work = dow === 0 || dow === 6 ? 0.25 : 1;
      const burst = Math.random() > 0.92 ? 2.2 : 1;
      out.push({
        date: d.toISOString().slice(0, 10),
        copilot: Math.round(baseCp * work * burst * (0.7 + Math.random()*0.7)),
        cc:      Math.round(baseCc * work * burst * (0.6 + Math.random()*0.9)),
      });
    }
    return out;
  }
  function userDaily(u) {
    return makeDaily(60, (u.spend_copilot||0)/60, (u.spend_cc||0)/60);
  }

  function practiceWeekly(_practiceId) {
    return WEEKS;
  }

  // Resolve a CSV model string to a capability catalog entry. Mirrors the
  // server-side resolver in capabilities.py: tries canonical name + aliases,
  // case-insensitive, with one-step "Auto: " prefix fallback.
  function capabilityFor(modelStr) {
    if (!modelStr) return null;
    const s = String(modelStr).trim().toLowerCase();
    for (const c of CAPABILITIES) {
      if ((c.canonical_name || "").toLowerCase() === s) return c;
      if ((c.aliases || []).some(a => (a || "").toLowerCase() === s)) return c;
    }
    if (s.startsWith("auto: ")) return capabilityFor(modelStr.trim().slice(6));
    return null;
  }

  // Heaviest catalog'd frontier-tier model in the user's model_split that
  // ALSO has a suggested_swap (server pre-computed). Drives R1's concrete
  // swap advice. Returns {model, vendor, spend, events, capability} or null.
  function dominantSwappableFrontier(u) {
    if (!u || !u.model_split || !u.model_split.length) return null;
    let best = null;
    for (const m of u.model_split) {
      const cap = capabilityFor(m.model);
      if (cap && cap.tier === "frontier" && cap.suggested_swap) {
        if (!best || (m.spend || 0) > (best.spend || 0)) {
          best = { ...m, capability: cap };
        }
      }
    }
    return best;
  }

  function diagnose(u) {
    const out = [];
    // R1 (Model mix) fires regardless of token-level data — opus_share is
    // computed cross-vendor from row-level cost, so Copilot-only users who
    // route through Claude Opus also trigger it. Placed outside the
    // totalTokens gate that wraps R2/R3/R4 (those genuinely need tokens).
    const opusShare = u.opus_share || 0;
    if (opusShare > 0.5 && (u.spend_total || 0) > 500) {
      const dominant = dominantSwappableFrontier(u);
      const swap = dominant && dominant.capability.suggested_swap;
      const level = opusShare > 0.7 ? "alert" : "warn";
      const headline = opusShare > 0.7 ? "Heavy Opus skew" : "Opus-leaning";
      const advice = swap
        ? swap.rationale
        : (opusShare > 0.7
            ? "Route 40–60% of routine work to Sonnet — biggest single lever."
            : "Default to Sonnet for non-architectural work.");
      out.push({ level, code: "R1", name: "Model mix",
        metric: fmtPct(opusShare, 0), headline,
        verdict: `Opus is ${fmtPct(opusShare, 0)} of total spend.`,
        advice });
    } else if ((u.spend_total || 0) > 0) {
      out.push({ level: "ok", code: "R1", name: "Model mix",
        metric: fmtPct(opusShare, 0), headline: "Balanced",
        verdict: `Opus is ${fmtPct(opusShare, 0)} of total spend.`,
        advice: "Mix looks healthy." });
    }

    const totalTokens = (u.input_tokens || 0) + (u.output_tokens || 0) + (u.cache_read || 0) + (u.cache_creation || 0);
    if (totalTokens > 0) {
      const cacheDenom = (u.input_tokens || 0) + (u.cache_read || 0);
      const cacheHit = cacheDenom > 0 ? (u.cache_read || 0) / cacheDenom : null;
      if (cacheHit != null) {
        let level = "info", headline = "Typical";
        if (cacheHit >= 0.95)      { level = "ok";    headline = "Excellent"; }
        else if (cacheHit >= 0.74) { level = "ok";    headline = "Well tuned"; }
        else if (cacheHit >= 0.60) { level = "info";  headline = "Typical"; }
        else if (cacheHit >= 0.50) { level = "warn";  headline = "Borderline"; }
        else                       { level = "alert"; headline = "Cache not paying off"; }
        out.push({ level, code: "R2", name: "Cache hit ratio",
          metric: fmtPct(cacheHit, 1), headline,
          verdict: `Cache reuse is ${fmtPct(cacheHit, 1)} of total prompt+cache traffic.`,
          advice: cacheHit < 0.6 ? "Stabilise the prompt prefix; investigate cache invalidation." : "Caching is amortising well." });
      }
      const cacheRWRatio = (u.cache_read || 0) > 0 ? (u.cache_creation || 0) / (u.cache_read || 1) : null;
      if (cacheRWRatio != null) {
        let level = "ok", headline = "Healthy";
        if (cacheRWRatio >= 0.5)      { level = "alert"; headline = "Cache may be broken"; }
        else if (cacheRWRatio >= 0.2) { level = "warn";  headline = "Writes barely amortising"; }
        out.push({ level, code: "R3", name: "Cache write/read balance",
          metric: cacheRWRatio.toFixed(3), headline,
          verdict: "Cache_creation / cache_read = " + cacheRWRatio.toFixed(3),
          advice: cacheRWRatio >= 0.2 ? "Tighten session cadence to keep cache warm." : "Sessions are amortising writes nicely." });
      }
      // R1 (model mix) is now above the totalTokens gate so it fires for
      // Copilot-only users routed through Claude Opus too. See above.
      if (u.variance_cv > 1.0) {
        out.push({ level: "warn", code: "R6", name: "Daily spend variance",
          metric: "CV " + u.variance_cv.toFixed(2), headline: "spiky usage",
          verdict: "Daily spend swings widely — possibly tasks bleeding into each other without /clear.",
          advice: "Reset context between unrelated tasks." });
      }
      const outShare = totalTokens ? u.output_tokens / totalTokens : 0;
      if (outShare > 0.12) {
        out.push({ level: "warn", code: "R4", name: "Output token share",
          metric: fmtPct(outShare, 1), headline: "verbose outputs",
          verdict: "Output tokens above the 12% range — tool outputs are likely being dumped in full.",
          advice: "Cap BASH_MAX_OUTPUT_LENGTH, pre-grep logs, and tighten MCP output." });
      } else {
        out.push({ level: "ok", code: "R4", name: "Output token share",
          metric: fmtPct(outShare, 1), headline: "tight",
          verdict: "Output share is within healthy bounds.",
          advice: "Maintain current output hygiene." });
      }
    }
    return out;
  }
  function recommendedCodes(u) {
    return new Set(diagnose(u).filter(s => s.level === "warn" || s.level === "alert").map(s => s.code));
  }

  // HTML-escape for safe interpolation of DB-stored / ingested strings
  // (display names, user keys, practice/model/org names) into innerHTML
  // template literals. Element-text + quoted-attribute safe. Do NOT use on
  // values headed into Plotly trace text/labels (Plotly escapes its own) or
  // values used as JS object keys / compared with ===. Numbers never need it.
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, c => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
    ));
  }
  window.esc = esc;

  // Vendor swatch dot + label helpers. Standardise the inline
  // `<span class="vsw vsw-${v==='copilot'?'copilot':'cc'}"></span>` + label
  // duplicated across the dashboards. CSS classes (.vsw / .vsw-copilot /
  // .vsw-cc) live in styles.css. The two real vendors are "copilot" and
  // "claude-code"; vendorSwatch keys off "claude-code" → cc, everything else
  // → copilot (identical output to the prior `==='copilot'?...:'cc'` form for
  // both live vendors).
  function vendorSwatch(vendor) {
    return `<span class="vsw vsw-${vendor === "claude-code" ? "cc" : "copilot"}"></span>`;
  }
  function vendorLabel(vendor, { short } = {}) {
    return VENDORS[vendor]?.[short ? "short" : "label"] ?? vendor;
  }

  // Whether this deployment has any Claude-Code usage in scope. Copilot-only
  // deployments (no ccusage uploaded) use this to hide Claude-specific UI.
  const HAS_CLAUDE =
    (VENDOR_SPLIT || []).some(v => v.vendor === "claude-code" && ((v.spend || 0) > 0 || (v.users || 0) > 0))
    || (totals && ((totals.spend_cc || 0) > 0 || (totals.cc_users || 0) > 0));
  window.AEUF = {
    esc, hasClaude: HAS_CLAUDE,
    PRACTICES, VENDORS, PLANS, MODELS, CAPABILITIES, USERS, WEEKS, PRACTICE_ROLLUP,
    OPTIMISATIONS, DETECTIONS, SEVERITIES, VENDOR_SPLIT, BILLING,
    forecast_baseline: boot.forecast_baseline || null,
    capabilityFor, dominantSwappableFrontier,
    CUMULATIVE_AIC, POOL_THRESHOLD, SPEND_INSIGHTS, ORGANIZATIONS,
    BOOT: { data_freshness: FRESHNESS, period: PERIOD },
    totals,
    fmtUsd, fmtInt, fmtPct, fmtTokens, fmtDateAU, fmtPeriodRange, fmtMonth,
    vendorSwatch, vendorLabel,
    practiceById, userById, userModelSplit, userAgentSplit, userVendorSplit, userDaily,
    practiceWeekly, diagnose, recommendedCodes,
  };
})();
