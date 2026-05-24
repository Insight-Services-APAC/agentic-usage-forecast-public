/* AEUF — Forecast math, ported from src/aeuf/dashboard/lib/forecast.py.
   Compute baseline + scenario across two cost views (API-equivalent and Actual paid). */
(function () {
  const PLAN_PRICE = { pro: 20, max: 100, max20: 200, api: null, enterprise: 39 };
  const COPILOT_OVERAGE = 0.05;

  function compound(savings) {
    let m = 1;
    for (const s of savings) m *= 1 - Math.max(0, Math.min(s, 1));
    return 1 - m;
  }

  function actualPaid(cp30, cc30, planCounts, cpUsers, months, overage = COPILOT_OVERAGE) {
    const ccTotal = Math.max(Object.values(planCounts).reduce((s, v) => s + v, 0), 1);
    const ccSub = Object.entries(planCounts).reduce((s, [p, n]) => s + ((PLAN_PRICE[p] || 0) * n), 0);
    const apiUsers = planCounts.api || 0;
    const apiShare = apiUsers / ccTotal;
    const ccApi = cc30 * apiShare * months;
    const ccActual = ccSub * months + ccApi;
    const cpSeat = cpUsers * (PLAN_PRICE.enterprise) * months;
    const cpOver = cp30 * overage * months;
    return ccActual + cpSeat + cpOver;
  }

  // selected: [{ code, savings, applies }]
  function forecast({
    baselineCopilot30d, baselineCc30d, ccUserCount, ccPlanCounts,
    copilotUserCount, horizonDays, copilotShare, selected,
  }) {
    const months = horizonDays / 30;
    const baselineTotal30d = baselineCopilot30d + baselineCc30d;
    const baselineApi = baselineTotal30d * months;
    const baselineActual = actualPaid(baselineCopilot30d, baselineCc30d, ccPlanCounts, copilotUserCount, months);

    let scCp = baselineTotal30d * copilotShare;
    let scCc = baselineTotal30d * (1 - copilotShare);

    const cpOpts = selected.filter(o => o.applies === "copilot" || o.applies === "all").map(o => o.savings);
    const ccOpts = selected.filter(o => o.applies === "claude-code" || o.applies === "all").map(o => o.savings);
    const cpSavings = compound(cpOpts);
    const ccSavings = compound(ccOpts);

    const scCpAfter = scCp * (1 - cpSavings);
    const scCcAfter = scCc * (1 - ccSavings);

    const scenarioApi = (scCpAfter + scCcAfter) * months;
    const scenarioActual = actualPaid(scCpAfter, scCcAfter, ccPlanCounts, copilotUserCount, months);

    return {
      horizonDays, months,
      baselineCopilot30d, baselineCc30d,
      scenarioCopilot30d: scCpAfter, scenarioCc30d: scCcAfter,
      scenarioMixCopilot: scCp, scenarioMixCc: scCc, // post-mix, pre-optimisations
      baselineApi, baselineActual,
      scenarioApi, scenarioActual,
      cpSavings, ccSavings,
      copilotShare, ccPlanCounts, copilotUserCount,
    };
  }

  // Per-optimisation breakdown — dollar saved per R-code applied independently
  // against the post-mix Claude-Code baseline (since all R1–R6 apply to CC only).
  function perOptImpact(scenarioMixCc, optsApplied, horizonDays) {
    const months = horizonDays / 30;
    // Marginal savings (additive view): each saving fraction × CC base × months.
    // Note: actual combined savings compound, so the waterfall uses sequential.
    const out = [];
    let running = scenarioMixCc;
    for (const o of optsApplied) {
      const before = running;
      running = running * (1 - o.savings);
      out.push({ code: o.code, label: o.label, savings: o.savings, saved: (before - running) * months });
    }
    return out;
  }

  /* Bill forecast — projects the org's ACTUAL bill (subscription + usage-based
     models) given a baseline/scenario inference cost and the BILLING config
     emitted by the server.

     vendorInferenceMonthly: { [vendor_id]: monthly_inference_usd } — per-vendor
     so the mix slider can move dollars between vendors and the bill responds
     correctly (seats, pool, and overage all scale per vendor).

     Returns { current_total, usage_total, per_vendor: {...} } per scenario.

     Per-user / per-practice scope: bills are pooled at the org level, so we
     scale this scope's per-vendor inference vs the billing snapshot's per-
     vendor totals — the *delta* from baseline shows the bill impact of the
     scenario. */
  function billingForecast({ vendorInferenceMonthly, months, billing, userShare = 1.0 }) {
    // licence_total + overage_total = usage_total (the UBB headline). Surfaced
    // separately so the Forecaster can render the "$X seat fees + $Y overage"
    // decomposition without re-doing the per-vendor math client-side.
    const out = {
      current_total: 0, usage_total: 0,
      licence_total: 0, overage_total: 0,
      per_vendor: {},
    };
    if (!billing || !billing.vendors) return out;

    const billingMonths = billing.months || 1;
    const vMap = vendorInferenceMonthly || {};

    for (const v of Object.values(billing.vendors)) {
      // Per-vendor scaling: how much of this vendor's historical inference does
      // the scenario imply? Mix slider at 100% Claude → copilot vendorScale=0 →
      // 0 Copilot seats, 0 pool, 0 overage. Mix slider at 100% Copilot → Claude
      // vendorScale=0 → 0 Claude consumption cost (and 0 Claude seats, though
      // Claude is $0/seat so seats are moot).
      const monthlyInference = (vMap[v.vendor] || 0) * userShare;
      const billingVendorMonthly = (v.inference_cost_usd || 0) / billingMonths;
      const vendorScale = billingVendorMonthly > 0
        ? monthlyInference / billingVendorMonthly
        : 0;

      const monthlyAICs = monthlyInference / 0.01;
      // Pool entitlement and licence fees both scale with this vendor's share —
      // the mix slider scales SEATS too, so moving 100% off a vendor models
      // cancelling its licences.
      const monthlyIncluded = (v.aics_included / billingMonths) * vendorScale;
      const monthlyLicence = (v.licence_fee_usd / billingMonths) * vendorScale;
      const monthlyOverageAICs = Math.max(0, monthlyAICs - monthlyIncluded);
      const monthlyOverageCost = monthlyOverageAICs * 0.01;

      const current = monthlyLicence * months;
      const usage = (monthlyLicence + monthlyOverageCost) * months;
      const inference = monthlyInference * months;
      out.per_vendor[v.vendor] = {
        current, usage, inference,
        plan_label: v.plan_label, licence_count: v.licence_count,
        overage_cost_total: monthlyOverageCost * months,
      };
      out.current_total += current;
      out.usage_total   += usage;
      out.licence_total += monthlyLicence * months;
      out.overage_total += monthlyOverageCost * months;
    }
    return out;
  }

  window.AEUFForecast = { forecast, perOptImpact, billingForecast, PLAN_PRICE };
})();
