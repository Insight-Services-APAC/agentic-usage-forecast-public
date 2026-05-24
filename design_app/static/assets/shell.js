/* AEUF — common app shell: nav, practice scope (persisted), theme toggle, tweaks panel.
   Each page should call AEUFShell.mount({page: "enterprise" | ... }) and provide
   <header id="app-nav"></header> at the top of <body>. */
(function () {
  const PAGES = [
    { key: "enterprise", label: "Overview",  href: "enterprise.html" },
    { key: "users",      label: "Users",     href: "users.html" },
    { key: "practices",  label: "Business Units", href: "practices.html" },
    { key: "forecaster", label: "Forecaster", href: "forecaster.html" },
    { key: "comparison", label: "Compare",   href: "comparison.html" },
    { key: "upload",     label: "Upload",    href: "upload.html" },
    { key: "admin",      label: "Admin",     href: "admin.html" },
  ];

  function getPeriodFromUrl() {
    return new URLSearchParams(location.search).get("period") || "all";
  }
  function setPeriod(v) {
    const url = new URL(location.href);
    if (v && v !== "all") url.searchParams.set("period", v);
    else url.searchParams.delete("period");
    // Period drives server-side aggregation, so a full reload is the right move.
    // Mark that the user made an explicit period choice so the default-anchor
    // redirect (below) doesn't fire again and override their pick.
    try { sessionStorage.setItem("aeuf.period.picked", "1"); } catch (_) {}
    location.href = url.toString();
  }

  // First-load anchor: when the bootstrap exposes a `last_complete` period
  // (most recent month for which the Copilot CSV is complete — Copilot
  // exports exclude the current calendar month), default the dashboard to
  // that month rather than "all periods". A one-shot sessionStorage flag
  // prevents repeated redirects once the user has interacted with the
  // period dropdown — picking "All periods" must remain sticky for the tab.
  function anchorPeriodIfDefault() {
    try {
      const hasParam = new URLSearchParams(location.search).has("period");
      if (hasParam) {
        // User (or a prior redirect) chose a period explicitly. Mark the tab
        // so the anchor doesn't fire on subsequent in-tab navigation to
        // pages without the param — silently overriding their pick was a
        // cross-page UX surprise (R1 F2).
        try { sessionStorage.setItem("aeuf.period.picked", "1"); } catch (_) {}
        return;
      }
      if (sessionStorage.getItem("aeuf.period.picked") === "1") return;
      const last = window.AEUF_BOOT && window.AEUF_BOOT.period && window.AEUF_BOOT.period.last_complete;
      if (!last) return;
      sessionStorage.setItem("aeuf.period.picked", "1");
      const url = new URL(location.href);
      url.searchParams.set("period", last);
      location.replace(url.toString());
    } catch (_) { /* sessionStorage can throw in private mode — fail open */ }
  }

  const LS_PRACTICE = "aeuf.practice";
  const LS_THEME    = "aeuf.theme";
  const LS_TWEAKS   = "aeuf.tweaks";

  function getPractice() { return localStorage.getItem(LS_PRACTICE) || "all"; }
  function setPractice(v) {
    localStorage.setItem(LS_PRACTICE, v);
    window.dispatchEvent(new CustomEvent("aeuf:practice", { detail: v }));
  }
  function getTheme() {
    return localStorage.getItem(LS_THEME) || "light";
  }
  function setTheme(v) {
    localStorage.setItem(LS_THEME, v);
    document.documentElement.setAttribute("data-theme", v);
    const btn = document.querySelector(".theme-toggle");
    if (btn) btn.innerHTML = themeIcon(v);
    window.dispatchEvent(new CustomEvent("aeuf:theme", { detail: v }));
  }
  function getTweaks() {
    try { return JSON.parse(localStorage.getItem(LS_TWEAKS) || "{}"); }
    catch (_) { return {}; }
  }
  function setTweaks(t) {
    localStorage.setItem(LS_TWEAKS, JSON.stringify(t));
    window.dispatchEvent(new CustomEvent("aeuf:tweaks", { detail: t }));
  }

  function prismLogo() {
    return `<svg class="prism" viewBox="0 0 32 32" aria-hidden="true">
      <defs>
        <linearGradient id="pg1" x1="0" y1="0" x2="1" y2="1">
          <stop offset="0%" stop-color="#d30c55"/><stop offset="60%" stop-color="#d40e8c"/><stop offset="100%" stop-color="#582873"/>
        </linearGradient>
      </defs>
      <polygon points="16,3 29,12 24,28 8,28 3,12" fill="url(#pg1)" fill-opacity="0.86"/>
      <polygon points="16,3 24,28 16,18" fill="#582873" fill-opacity="0.6"/>
      <polygon points="3,12 16,18 8,28" fill="#5990f0" fill-opacity="0.65"/>
      <polygon points="29,12 16,18 24,28" fill="#ed1944" fill-opacity="0.4"/>
    </svg>`;
  }

  function themeIcon(t) {
    return t === "dark"
      ? `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>`
      : `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>`;
  }

  function renderNav(activePage) {
    const practice = getPractice();
    // Style the practice scope chip with a coloured background when filtered
    // (anything other than "all") so a stuck filter is visually obvious.
    // Previously a scoped filter looked identical to "all" and led to "why
    // is the dashboard empty?" confusion.
    const practiceScoped = practice && practice !== "all";
    const practiceLabel = practiceScoped
      ? (window.AEUF.PRACTICES.find(p => p.id === practice)?.name || practice)
      : "All practices";
    const opts = [`<option value="all">All practices</option>`]
      .concat(window.AEUF.PRACTICES.map(p => `<option value="${p.id}">${p.name}</option>`)).join("");
    // Period picker — populated from AEUF_BOOT.period.options
    const periodMeta = (window.AEUF_BOOT && window.AEUF_BOOT.period) || { current: "all", options: [] };
    const currentPeriod = periodMeta.current || "all";
    const periodOpts = [`<option value="all">All periods</option>`]
      .concat((periodMeta.options || []).map(p =>
        `<option value="${p.period}">${p.period}</option>`
      )).join("");
    const links = PAGES.map(p =>
      `<a href="${p.href}" data-page="${p.key}" class="${p.key === activePage ? 'active' : ''}">${p.label}</a>`).join("");
    return `
      <div class="brand">
        ${prismLogo()}
        <div>
          AEUF
          <small>Cost Forecaster</small>
        </div>
      </div>
      <nav class="nav-links">${links}</nav>
      <div class="nav-right">
        <label class="scope-select" title="Billing period (whole dashboard)" style="background: var(--harmony-sheer); border-color: var(--harmony);">
          <span class="dot" style="background: var(--harmony);"></span>
          <select id="period-scope">${periodOpts}</select>
        </label>
        <label class="scope-select" title="Practice scope (applies across all pages)">
          <span class="dot"></span>
          <select id="practice-scope">${opts}</select>
        </label>
        <button class="theme-toggle" aria-label="Toggle theme">${themeIcon(getTheme())}</button>
        <button class="theme-toggle" id="tweaks-btn" aria-label="Tweaks" title="Tweaks">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1A2 2 0 1 1 4.3 17l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1A2 2 0 1 1 7 4.3l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1A2 2 0 1 1 19.7 7l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/></svg>
        </button>
      </div>
    `;
  }

  // ─── Tweaks panel ───
  function renderTweaksPanel() {
    const t = Object.assign({
      density: "comfortable",      // comfortable | compact
      accent: "magenta",           // magenta | purple | blue
      cardStyle: "glass",          // glass | solid
      severityStripes: true,
      showSparklines: true,
    }, getTweaks());

    const panel = document.createElement("div");
    panel.className = "tweaks-panel";
    panel.innerHTML = `
      <div class="tp-head">
        <div class="tp-title"><span class="pill magenta"><span class="dot"></span>Tweaks</span></div>
        <button class="tp-close" aria-label="Close">×</button>
      </div>
      <div class="tp-body">
        <div class="tp-section">
          <div class="tp-label">Theme</div>
          <div class="seg" data-key="theme">
            <button data-v="light" class="${getTheme()==='light'?'active':''}">Light</button>
            <button data-v="dark" class="${getTheme()==='dark'?'active':''}">Dark</button>
          </div>
        </div>
        <div class="tp-section">
          <div class="tp-label">Density</div>
          <div class="seg" data-key="density">
            <button data-v="comfortable" class="${t.density==='comfortable'?'active':''}">Comfortable</button>
            <button data-v="compact" class="${t.density==='compact'?'active':''}">Compact</button>
          </div>
        </div>
        <div class="tp-section">
          <div class="tp-label">Card style</div>
          <div class="seg" data-key="cardStyle">
            <button data-v="glass" class="${t.cardStyle==='glass'?'active':''}">Glass</button>
            <button data-v="solid" class="${t.cardStyle==='solid'?'active':''}">Solid</button>
          </div>
        </div>
        <div class="tp-section">
          <div class="tp-label">Accent</div>
          <div class="seg" data-key="accent">
            <button data-v="magenta" class="${t.accent==='magenta'?'active':''}">Magenta</button>
            <button data-v="purple"  class="${t.accent==='purple'?'active':''}">Purple</button>
            <button data-v="blue"    class="${t.accent==='blue'?'active':''}">Blue</button>
          </div>
        </div>
        <div class="tp-section">
          <label class="switch">
            <input type="checkbox" data-key="severityStripes" ${t.severityStripes?'checked':''}>
            <span class="track"></span>
            <span class="lbl">Diagnostic severity stripes</span>
          </label>
        </div>
        <div class="tp-section">
          <label class="switch">
            <input type="checkbox" data-key="showSparklines" ${t.showSparklines?'checked':''}>
            <span class="track"></span>
            <span class="lbl">Inline sparklines in tables</span>
          </label>
        </div>
        <div class="tp-foot">
          <span class="text-xs text-muted">Changes save automatically.</span>
        </div>
      </div>`;
    panel.querySelectorAll(".seg button").forEach(btn => {
      btn.addEventListener("click", () => {
        const key = btn.parentElement.dataset.key;
        const val = btn.dataset.v;
        btn.parentElement.querySelectorAll("button").forEach(b => b.classList.remove("active"));
        btn.classList.add("active");
        if (key === "theme") { setTheme(val); }
        else { const cur = getTweaks(); cur[key] = val; setTweaks(cur); applyTweaks(); }
      });
    });
    panel.querySelectorAll('input[type="checkbox"]').forEach(cb => {
      cb.addEventListener("change", () => {
        const cur = getTweaks(); cur[cb.dataset.key] = cb.checked; setTweaks(cur); applyTweaks();
      });
    });
    panel.querySelector(".tp-close").addEventListener("click", () => panel.classList.remove("open"));
    document.body.appendChild(panel);

    // styles (one-time inject)
    if (!document.getElementById("tweaks-css")) {
      const s = document.createElement("style"); s.id = "tweaks-css";
      s.textContent = `
        .tweaks-panel { position: fixed; right: 24px; bottom: 24px; z-index: 80;
          width: 320px; background: var(--s-card-solid); border: 1px solid var(--b-medium);
          border-radius: 16px; box-shadow: var(--sh-deep); transform: translateY(20px); opacity: 0;
          pointer-events: none; transition: opacity .2s, transform .2s; backdrop-filter: blur(14px); }
        .tweaks-panel.open { opacity: 1; transform: none; pointer-events: auto; }
        .tp-head { display: flex; justify-content: space-between; align-items: center;
          padding: 16px 20px; border-bottom: 1px solid var(--b-light); }
        .tp-close { background: transparent; border: none; font-size: 20px; color: var(--t-muted); cursor: pointer; }
        .tp-body { padding: 14px 20px 18px; display: flex; flex-direction: column; gap: 16px; }
        .tp-section { display: flex; flex-direction: column; gap: 8px; }
        .tp-label { font-size: 0.7rem; font-weight: 600; letter-spacing: 0.1em; text-transform: uppercase; color: var(--t-muted); }
        .tp-foot { color: var(--t-muted); padding-top: 4px; border-top: 1px dashed var(--b-light); margin-top: 4px; padding-top: 12px; }
      `;
      document.head.appendChild(s);
    }
    return panel;
  }

  function applyTweaks() {
    const t = Object.assign({
      density: "comfortable", accent: "magenta", cardStyle: "glass",
      severityStripes: true, showSparklines: true,
    }, getTweaks());
    document.body.dataset.density = t.density;
    document.body.dataset.cardStyle = t.cardStyle;
    document.body.dataset.accent = t.accent;
    document.body.dataset.stripes = t.severityStripes ? "on" : "off";
    document.body.dataset.sparks = t.showSparklines ? "on" : "off";

    // Per-tweak side effects
    const root = document.documentElement;
    if (t.accent === "purple") {
      root.style.setProperty("--harmony", "#7b3fa0");
      root.style.setProperty("--harmony-sheer", "rgba(123,63,160,0.10)");
      root.style.setProperty("--grad-brand", "linear-gradient(90deg, #582873, #7b3fa0, #d40e8c)");
      root.style.setProperty("--grad-brand-135", "linear-gradient(135deg, #582873, #7b3fa0)");
    } else if (t.accent === "blue") {
      root.style.setProperty("--harmony", "#5990f0");
      root.style.setProperty("--harmony-sheer", "rgba(89,144,240,0.10)");
      root.style.setProperty("--grad-brand", "linear-gradient(90deg, #4179d8, #5990f0, #4ec7ea)");
      root.style.setProperty("--grad-brand-135", "linear-gradient(135deg, #4179d8, #5990f0)");
    } else {
      root.style.removeProperty("--harmony");
      root.style.removeProperty("--harmony-sheer");
      root.style.removeProperty("--grad-brand");
      root.style.removeProperty("--grad-brand-135");
    }

    if (t.cardStyle === "solid") {
      root.style.setProperty("--s-card-glass", "var(--s-card-solid)");
    } else {
      root.style.removeProperty("--s-card-glass");
    }
  }

  // Density styles
  function injectDensityCSS() {
    if (document.getElementById("density-css")) return;
    const s = document.createElement("style"); s.id = "density-css";
    s.textContent = `
      body[data-density="compact"] .card { padding: 16px 18px; }
      body[data-density="compact"] .metric .value { font-size: 1.7rem; }
      body[data-density="compact"] .page { padding-top: 24px; }
      body[data-density="compact"] h1 { font-size: 1.7rem; }
      body[data-stripes="off"] .diag { border-left-width: 1px; border-left-color: var(--b-light); }
    `;
    document.head.appendChild(s);
  }

  function mount(opts) {
    const { page } = opts;
    // Period anchor must run before nav-paint — it can `location.replace()`,
    // and there's no point rendering nav state we're about to discard.
    anchorPeriodIfDefault();
    // Set theme on root before paint
    document.documentElement.setAttribute("data-theme", getTheme());
    injectDensityCSS();
    applyTweaks();

    const nav = document.getElementById("app-nav");
    if (nav) {
      nav.className = "app-nav";
      nav.innerHTML = renderNav(page);
      // wire up
      const sel = nav.querySelector("#practice-scope");
      sel.value = getPractice();
      sel.addEventListener("change", () => setPractice(sel.value));
      // Period picker — changing it reloads the page with ?period=YYYY-MM
      const pSel = nav.querySelector("#period-scope");
      if (pSel) {
        pSel.value = getPeriodFromUrl();
        pSel.addEventListener("change", () => setPeriod(pSel.value));
      }
      nav.querySelector(".theme-toggle").addEventListener("click", () => {
        setTheme(getTheme() === "dark" ? "light" : "dark");
      });
      // Tweaks button
      let panel;
      nav.querySelector("#tweaks-btn").addEventListener("click", () => {
        if (!panel) panel = renderTweaksPanel();
        panel.classList.toggle("open");
      });
      // Data freshness — paint a global provenance line under the nav so every
      // page inherits it (Copilot CSV lags ~a week, Claude is user-driven, so
      // operators always want to know which vendor is behind regardless of
      // which page they landed on). Boot field is `data_freshness: {vendor: ISO}`.
      const fresh = (window.AEUF_BOOT && window.AEUF_BOOT.data_freshness) || {};
      const freshParts = [];
      if (fresh.copilot)        freshParts.push(`Copilot data through <strong>${fresh.copilot}</strong>`);
      if (fresh["claude-code"]) freshParts.push(`Claude Code through <strong>${fresh["claude-code"]}</strong>`);
      // Guard against duplicate insertion if mount() runs more than once
      // (defensive re-mount on theme change, hot-reload, future SPA wrapper).
      if (freshParts.length && !document.getElementById("data-freshness-bar")) {
        const bar = document.createElement("div");
        bar.id = "data-freshness-bar";
        bar.className = "text-xs text-muted";
        bar.style.cssText = "padding:4px 24px 0;letter-spacing:0.02em;";
        bar.innerHTML = `Data freshness: ${freshParts.join(" · ")}`;
        nav.insertAdjacentElement("afterend", bar);
      }
    }
  }

  window.AEUFShell = {
    mount, getPractice, setPractice, getTheme, setTheme,
    getTweaks, setTweaks, applyTweaks, getPeriodFromUrl, setPeriod,
  };
})();
