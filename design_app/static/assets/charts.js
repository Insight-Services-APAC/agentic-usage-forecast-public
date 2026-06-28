/* Plotly chart helpers themed to AEUF brand.
   All functions render into a host <div id="..."></div> and return the Plotly chart.
   Re-render on theme/tweaks change by listening for the aeuf:theme event. */
(function () {
  const V = () => ({
    text:  cssVar("--t-body") || "#4a4252",
    title: cssVar("--t-primary") || "#1a1520",
    muted: cssVar("--t-muted") || "#8a8292",
    grid:  cssVar("--b-light") || "rgba(232,218,255,0.6)",
    bg:    "rgba(0,0,0,0)",
    copilot: cssVar("--v-copilot") || "#5990f0",
    cc:      cssVar("--v-cc") || "#d40e8c",
    harmony: cssVar("--harmony") || "#d40e8c",
    heart:   cssVar("--heart") || "#582873",
    vision:  cssVar("--vision") || "#5990f0",
    zeal:    cssVar("--zeal") || "#4ec7ea",
    success: cssVar("--success") || "#22c55e",
    warning: cssVar("--warning") || "#f59e0b",
    error:   cssVar("--error") || "#ef4444",
  });
  function cssVar(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }
  const FONT = { family: "Inter, sans-serif", size: 12, color: cssVar("--t-body") || "#4a4252" };
  const CFG = { displayModeBar: false, responsive: true };

  const VCOLORS = () => ({
    copilot: V().copilot, "claude-code": V().cc,
  });

  function baseLayout(extra = {}) {
    return Object.assign({
      paper_bgcolor: "rgba(0,0,0,0)",
      plot_bgcolor: "rgba(0,0,0,0)",
      font: { family: "Inter, sans-serif", size: 12, color: V().text },
      margin: { t: 16, b: 28, l: 48, r: 16 },
      hoverlabel: { bgcolor: V().title, font: { color: "white", family: "Inter" }, bordercolor: "transparent" },
      showlegend: false,
    }, extra);
  }

  // ─── Donut ───
  function donut(host, data, opts = {}) {
    const { value = "spend", label, colors, valueLabel = (d) => "$" + d[value].toLocaleString("en-US", { maximumFractionDigits: 0 }) } = opts;
    const labels = data.map(d => label ? label(d) : (d.vendor || d.plan || d.label));
    const values = data.map(d => d[value]);
    const cMap = colors || VCOLORS();
    const cArr = data.map(d => cMap[d.vendor || d.plan || d.label] || V().harmony);
    Plotly.newPlot(host, [{
      type: "pie", hole: 0.62,
      labels, values, marker: { colors: cArr, line: { color: "transparent", width: 0 } },
      textinfo: "none",
      hovertemplate: "<b>%{label}</b><br>%{value:$,.0f} · %{percent}<extra></extra>",
      sort: false,
    }], baseLayout({ margin: { t: 8, b: 8, l: 8, r: 8 }, height: opts.height || 240 }), CFG);
  }

  // ─── Horizontal bar (categorical) ───
  function hbar(host, data, opts = {}) {
    // data: array of {label, value, color}
    const sorted = [...data].sort((a, b) => a.value - b.value);
    Plotly.newPlot(host, [{
      type: "bar",
      orientation: "h",
      x: sorted.map(d => d.value),
      y: sorted.map(d => d.label),
      marker: { color: sorted.map(d => d.color || V().harmony) },
      text: sorted.map(d => "$" + Math.round(d.value).toLocaleString("en-US")),
      textposition: "outside",
      textfont: { color: V().muted, size: 11 },
      hovertemplate: "<b>%{y}</b><br>$%{x:,.0f}<extra></extra>",
      cliponaxis: false,
    }], baseLayout({
      height: opts.height || Math.max(220, 32 * sorted.length + 40),
      margin: { t: 12, b: 28, l: opts.leftMargin || 180, r: 80 },
      xaxis: { showgrid: true, gridcolor: V().grid, zerolinecolor: V().grid, tickprefix: "$", tickformat: ",.0f", color: V().muted },
      yaxis: { showgrid: false, color: V().text, tickfont: { size: 12 } },
    }), CFG);
  }

  // ─── Stacked horizontal bar by vendor (top models view) ───
  function modelBar(host, models, opts = {}) {
    // models: [{model, vendor, spend}]
    const sorted = [...models].sort((a, b) => a.spend - b.spend);
    const colors = VCOLORS();
    Plotly.newPlot(host, [{
      type: "bar", orientation: "h",
      x: sorted.map(d => d.spend),
      y: sorted.map(d => d.model.length > 38 ? d.model.slice(0, 36) + "…" : d.model),
      marker: { color: sorted.map(d => colors[d.vendor] || V().harmony) },
      hovertemplate: "<b>%{y}</b><br>$%{x:,.0f}<extra></extra>",
      cliponaxis: false,
    }], baseLayout({
      height: opts.height || Math.max(280, 30 * sorted.length + 40),
      margin: { t: 12, b: 28, l: 220, r: 24 },
      xaxis: { showgrid: true, gridcolor: V().grid, tickprefix: "$", tickformat: ",.0f", color: V().muted },
      yaxis: { showgrid: false, color: V().text, tickfont: { size: 11 } },
    }), CFG);
  }

  // ─── Weekly trend (lines) ───
  function weeklyTrend(host, weeks, opts = {}) {
    const cp = weeks.map(w => w.copilot);
    const cc = weeks.map(w => w["claude-code"]);
    const x  = weeks.map(w => w.week);
    // Only draw the Claude Code series when there's actual Claude usage —
    // a Copilot-only deployment (no ccusage uploaded) shouldn't show a flat
    // zero Claude line or an irrelevant vendor legend.
    const hasCC = cc.some(v => (v || 0) > 0);
    const traces = [
      { type: "scatter", mode: "lines+markers", x, y: cp, name: "Copilot",
        line: { color: V().copilot, width: 2.5, shape: "spline", smoothing: 0.8 },
        marker: { size: 5, color: V().copilot, line: { color: "white", width: 1 } },
        hovertemplate: "<b>Copilot</b><br>%{x|%-d %b}<br>$%{y:,.0f}<extra></extra>" },
    ];
    if (hasCC) {
      traces.push(
        { type: "scatter", mode: "lines+markers", x, y: cc, name: "Claude Code",
          line: { color: V().cc, width: 2.5, shape: "spline", smoothing: 0.8 },
          marker: { size: 5, color: V().cc, line: { color: "white", width: 1 } },
          hovertemplate: "<b>Claude Code</b><br>%{x|%-d %b}<br>$%{y:,.0f}<extra></extra>" });
    }
    Plotly.newPlot(host, traces, baseLayout({
      height: opts.height || 280,
      margin: { t: 24, b: 36, l: 56, r: 16 },
      showlegend: hasCC,
      legend: { orientation: "h", y: 1.12, x: 0, xanchor: "left", font: { size: 11 } },
      xaxis: { showgrid: false, color: V().muted, tickformat: "%-d %b" },
      yaxis: { showgrid: true, gridcolor: V().grid, tickprefix: "$", tickformat: ",.0f", color: V().muted },
    }), CFG);
  }

  // ─── Daily stacked area ───
  function dailyArea(host, daily, opts = {}) {
    const x = daily.map(d => d.date);
    Plotly.newPlot(host, [
      { type: "scatter", mode: "lines", stackgroup: "one",
        x, y: daily.map(d => d.copilot), name: "Copilot",
        line: { color: V().copilot, width: 0.5 },
        fillcolor: hexA(V().copilot, 0.45),
        hovertemplate: "<b>Copilot</b><br>%{x|%-d %b}<br>$%{y:,.2f}<extra></extra>" },
      { type: "scatter", mode: "lines", stackgroup: "one",
        x, y: daily.map(d => d.cc), name: "Claude Code",
        line: { color: V().cc, width: 0.5 },
        fillcolor: hexA(V().cc, 0.5),
        hovertemplate: "<b>Claude Code</b><br>%{x|%-d %b}<br>$%{y:,.2f}<extra></extra>" },
    ], baseLayout({
      height: opts.height || 240,
      margin: { t: 16, b: 30, l: 50, r: 12 },
      showlegend: true,
      legend: { orientation: "h", y: 1.12, x: 0, xanchor: "left", font: { size: 11 } },
      xaxis: { showgrid: false, color: V().muted, tickformat: "%-d %b" },
      yaxis: { showgrid: true, gridcolor: V().grid, tickprefix: "$", tickformat: ",.0f", color: V().muted },
    }), CFG);
  }

  // ─── Projection (historical actuals + dashed forecast) ───
  function projection(host, historyWeeks, scenarioWeekly, horizonDays, opts = {}) {
    const x = historyWeeks.map(w => w.week);
    const total = historyWeeks.map(w => w.copilot + w["claude-code"]);
    const lastDate = new Date(x[x.length - 1]);
    const weeks = Math.max(1, Math.floor(horizonDays / 7));
    const fx = []; for (let i = 1; i <= weeks; i++) { const d = new Date(lastDate); d.setDate(d.getDate() + i * 7); fx.push(d.toISOString().slice(0, 10)); }
    const baselineWeekly = total.slice(-4).reduce((s, v) => s + v, 0) / 4;
    const baseFut = Array(weeks).fill(baselineWeekly);
    const scenFut = Array(weeks).fill(scenarioWeekly);

    Plotly.newPlot(host, [
      { type: "scatter", mode: "lines+markers", x, y: total, name: "Historical",
        line: { color: V().heart, width: 2.5, shape: "spline", smoothing: 0.7 },
        marker: { size: 5, color: V().heart },
        fill: "tozeroy", fillcolor: hexA(V().heart, 0.05),
        hovertemplate: "<b>Historical</b><br>%{x|%-d %b}<br>$%{y:,.0f}<extra></extra>" },
      { type: "scatter", mode: "lines", x: [x[x.length - 1], ...fx], y: [total[total.length - 1], ...baseFut], name: "Baseline forecast",
        line: { color: V().muted, width: 2, dash: "dot" },
        hovertemplate: "Baseline %{x|%-d %b}<br>$%{y:,.0f}<extra></extra>" },
      { type: "scatter", mode: "lines+markers", x: [x[x.length - 1], ...fx], y: [total[total.length - 1], ...scenFut], name: "Scenario forecast",
        line: { color: V().harmony, width: 2.5, dash: "dash" },
        marker: { size: 5, color: V().harmony },
        fill: "tonexty", fillcolor: hexA(V().success, 0.08),
        hovertemplate: "<b>Scenario</b> %{x|%-d %b}<br>$%{y:,.0f}<extra></extra>" },
    ], baseLayout({
      height: opts.height || 300,
      margin: { t: 24, b: 36, l: 60, r: 16 },
      showlegend: true,
      legend: { orientation: "h", y: 1.12, x: 0, xanchor: "left", font: { size: 11 } },
      xaxis: { showgrid: false, color: V().muted, tickformat: "%-d %b" },
      yaxis: { showgrid: true, gridcolor: V().grid, tickprefix: "$", tickformat: ",.0f", color: V().muted },
      shapes: [{
        type: "line", xref: "x", yref: "paper",
        x0: x[x.length - 1], x1: x[x.length - 1], y0: 0, y1: 1,
        line: { color: V().muted, dash: "dot", width: 1 },
      }],
      annotations: [{
        xref: "x", yref: "paper", x: x[x.length - 1], y: 1.02,
        showarrow: false, text: "today",
        font: { color: V().muted, size: 10 }, xanchor: "left",
      }],
    }), CFG);
  }

  // ─── Savings waterfall ───
  function waterfall(host, baseline, savedSegments, finalAmount, opts = {}) {
    // savedSegments: [{ code, label, saved }]
    const labels = ["Baseline"].concat(savedSegments.map(s => `${s.code}`)).concat(["Scenario"]);
    const values = [baseline].concat(savedSegments.map(s => -s.saved)).concat([finalAmount]);
    const measure = ["absolute"].concat(savedSegments.map(_ => "relative")).concat(["total"]);
    Plotly.newPlot(host, [{
      type: "waterfall",
      orientation: "v",
      measure, x: labels, y: values, text: values.map((v, i) =>
        i === 0 || i === values.length - 1
          ? "$" + Math.round(v).toLocaleString("en-US")
          : "−$" + Math.round(-v).toLocaleString("en-US")),
      textposition: "outside",
      textfont: { color: V().muted, size: 11 },
      connector: { line: { color: V().grid, width: 1, dash: "dot" } },
      increasing: { marker: { color: V().error } },
      decreasing: { marker: { color: V().success } },
      totals:     { marker: { color: V().heart } },
      hovertemplate: "<b>%{x}</b><br>$%{y:,.0f}<extra></extra>",
    }], baseLayout({
      height: opts.height || 280,
      margin: { t: 30, b: 36, l: 60, r: 16 },
      xaxis: { showgrid: false, color: V().text, tickfont: { size: 11 } },
      yaxis: { showgrid: true, gridcolor: V().grid, tickprefix: "$", tickformat: ",.0f", color: V().muted },
    }), CFG);
  }

  // ─── Vendor comparison (baseline vs scenario, animated) ───
  function vendorDiff(host, baselineCp, baselineCc, scenarioCp, scenarioCc) {
    const colors = VCOLORS();
    Plotly.newPlot(host, [{
      type: "bar", orientation: "h",
      x: [baselineCp, baselineCc],
      y: ["Copilot", "Claude Code"],
      marker: { color: [colors.copilot, colors["claude-code"]], opacity: 0.35 },
      name: "Baseline",
      hovertemplate: "<b>%{y} · Baseline</b><br>$%{x:,.0f}<extra></extra>",
      cliponaxis: false,
    }, {
      type: "bar", orientation: "h",
      x: [scenarioCp, scenarioCc],
      y: ["Copilot", "Claude Code"],
      marker: { color: [colors.copilot, colors["claude-code"]] },
      name: "Scenario",
      text: [`$${Math.round(scenarioCp).toLocaleString()}`, `$${Math.round(scenarioCc).toLocaleString()}`],
      textposition: "outside",
      textfont: { color: V().title, size: 11, family: "Inter" },
      hovertemplate: "<b>%{y} · Scenario</b><br>$%{x:,.0f}<extra></extra>",
      cliponaxis: false,
    }], baseLayout({
      height: 180,
      barmode: "overlay",
      margin: { t: 24, b: 30, l: 120, r: 100 },
      showlegend: true,
      legend: { orientation: "h", y: 1.18, x: 0, xanchor: "left", font: { size: 11 } },
      xaxis: { showgrid: true, gridcolor: V().grid, tickprefix: "$", tickformat: ",.0f", color: V().muted },
      yaxis: { showgrid: false, color: V().text, tickfont: { size: 12 } },
    }), CFG);
  }
  function vendorDiffUpdate(host, cp, cc) {
    Plotly.animate(host, {
      data: [{}, { x: [cp, cc], text: [`$${Math.round(cp).toLocaleString()}`, `$${Math.round(cc).toLocaleString()}`] }],
      traces: [0, 1],
    }, { transition: { duration: 400, easing: "cubic-out" }, frame: { duration: 400, redraw: false } });
  }

  // ─── Sparkline (inline tables) ───
  function sparkline(host, points, color = "#d40e8c") {
    const x = points.map((_, i) => i);
    Plotly.newPlot(host, [{
      type: "scatter", mode: "lines",
      x, y: points,
      line: { color, width: 1.6, shape: "spline" },
      fill: "tozeroy", fillcolor: hexA(color, 0.18),
      hoverinfo: "skip",
    }], {
      width: 80, height: 24,
      margin: { t: 2, b: 2, l: 2, r: 2 },
      paper_bgcolor: "rgba(0,0,0,0)", plot_bgcolor: "rgba(0,0,0,0)",
      xaxis: { visible: false }, yaxis: { visible: false },
      showlegend: false,
    }, { displayModeBar: false, staticPlot: true });
  }

  function hexA(hex, a) {
    if (hex.startsWith("rgb")) return hex.replace(")", `,${a})`).replace("rgb(", "rgba(");
    const h = hex.replace("#", "");
    const r = parseInt(h.slice(0,2),16), g = parseInt(h.slice(2,4),16), b = parseInt(h.slice(4,6),16);
    return `rgba(${r},${g},${b},${a})`;
  }

  // ─── Cumulative AIC chart (GitHub-tool parity) ───
  // Splits the cumulative-spend line into a green segment (within the
  // included pool) and a red segment (additional spend above the pool),
  // with a dashed blue horizontal line at the pool threshold. Mirrors
  // GitHub's premium-request billing preview "Cumulative AIC gross
  // cost: included vs additional" chart.
  function cumulativeAIC(host, daily, poolUsd, opts = {}) {
    if (!daily || !daily.length) {
      Plotly.purge(host);
      host.innerHTML = `<div class="text-xs text-muted" style="padding:24px;text-align:center;">No AIC data for this period.</div>`;
      return;
    }
    const x = daily.map(d => d.date);
    // Build two y-series: one ends at the pool threshold, one starts there.
    // For each day, if cumulative ≤ pool → green carries the value, red = null.
    // If cumulative > pool → green stops at pool (last in-pool value), red carries actual.
    const green = [];
    const red   = [];
    let crossedAt = null;
    for (let i = 0; i < daily.length; i++) {
      const c = Number(daily[i].cumulative_usd || 0);
      if (c <= poolUsd) {
        green.push(c);
        red.push(null);
      } else {
        // First crossing — anchor both lines at the pool threshold so they
        // visually meet without a gap. Subsequent rows: green = null, red = c.
        if (crossedAt === null) {
          crossedAt = i;
          // Backfill: replace last green point with the threshold so the
          // green line ends cleanly at the pool boundary.
          if (i > 0) green[i - 1] = poolUsd;
          green.push(null);
          red.push(poolUsd);  // anchor red at the threshold
          red[red.length - 2] = poolUsd; // (and the previous slot for line continuity)
        }
        green.push(null);
        red.push(c);
      }
    }
    const traces = [
      { type: "scatter", mode: "lines+markers", x, y: green, name: "Within included",
        line: { color: V().success || "#22c55e", width: 2.5 },
        marker: { size: 5, color: V().success || "#22c55e" },
        hovertemplate: "<b>Within pool</b><br>%{x|%-d %b}<br>$%{y:,.2f}<extra></extra>" },
      { type: "scatter", mode: "lines+markers", x, y: red, name: "Additional spend",
        line: { color: V().danger || "#cf222e", width: 2.5 },
        marker: { size: 5, color: V().danger || "#cf222e" },
        hovertemplate: "<b>Additional</b><br>%{x|%-d %b}<br>$%{y:,.2f}<extra></extra>" },
    ];
    const layout = baseLayout({
      height: opts.height || 280,
      margin: { t: 24, b: 36, l: 60, r: 16 },
      showlegend: true,
      legend: { orientation: "h", y: 1.12, x: 0, xanchor: "left", font: { size: 11 } },
      xaxis: { showgrid: false, color: V().muted, tickformat: "%-d %b" },
      yaxis: { showgrid: true, gridcolor: V().grid, tickprefix: "$", tickformat: ",.0f", color: V().muted },
      shapes: poolUsd > 0 ? [{
        type: "line", xref: "paper", yref: "y",
        x0: 0, x1: 1, y0: poolUsd, y1: poolUsd,
        line: { color: V().harmony || "#3b82f6", dash: "dot", width: 1.5 },
      }] : [],
      annotations: poolUsd > 0 ? [{
        xref: "paper", yref: "y", x: 0.01, y: poolUsd,
        showarrow: false,
        text: `Included pool: $${Math.round(poolUsd).toLocaleString()}`,
        font: { color: V().harmony || "#3b82f6", size: 10 },
        xanchor: "left", yanchor: "bottom",
        bgcolor: "rgba(255,255,255,0.7)",
      }] : [],
    });
    Plotly.newPlot(host, traces, layout, CFG);
  }

  window.AEUFCharts = {
    donut, hbar, modelBar, weeklyTrend, dailyArea, projection,
    waterfall, vendorDiff, vendorDiffUpdate, sparkline,
    cumulativeAIC,
    V, VCOLORS, hexA,
  };
})();
