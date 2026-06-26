#!/usr/bin/env node
/**
 * Layout-overflow detector for the AEUF design_app.
 *
 * Walks every element on every page at multiple viewport widths and reports
 * anything that looks like a layout bug:
 *
 *   1. h-overflow   — element.scrollWidth > clientWidth (content doesn't fit
 *                     in its own box, regardless of the overflow CSS rule)
 *   2. v-overflow   — element.scrollHeight > clientHeight on a height-bounded
 *                     element (max-height < natural height)
 *   3. child-past-parent — a child's bounding-rect right edge extends beyond
 *                     the parent's right edge by >2 px, AND the parent doesn't
 *                     clip its content (i.e. content is leaking out visually)
 *   4. text-ellipsis-cut — element with text-overflow:ellipsis whose
 *                     scrollWidth > clientWidth (text is actually clipped)
 *
 * Severity:
 *   - error  : parent has overflow:visible — content is leaking out
 *   - warn   : parent has overflow:auto/scroll — produces unexpected scrollbars
 *   - info   : parent has overflow:hidden / text-overflow:ellipsis — clipping
 *              is intentional but the user can't see the full content
 *
 * Usage: node scripts/detect_overflow.mjs [base-url] [output-md]
 */
import { chromium } from '@playwright/test';
import { writeFileSync } from 'node:fs';

const BASE = process.argv[2] || process.env.AEUF_BASE_URL || 'http://localhost:3420';
const OUT  = process.argv[3] || 'docs/overflow_report.md';

const PAGES = [
  { name: 'enterprise',     path: '/' },
  { name: 'users',          path: '/users.html' },
  { name: 'business_units', path: '/practices.html' },
  { name: 'forecaster',     path: '/forecaster.html' },
  { name: 'upload',         path: '/upload.html' },
  { name: 'admin',          path: '/admin.html' },
];

const VIEWPORTS = [
  { w: 1440, h: 900,  label: 'desktop' },
  { w: 1200, h: 900,  label: 'narrow-desktop' },  // catches the 1180-breakpoint edge
  { w: 900,  h: 1200, label: 'tablet' },
  { w: 600,  h: 1200, label: 'phone' },
];

async function scan(page) {
  return page.evaluate(() => {
    // Skip these tags + any descendant of a Plotly chart (their internal SVG
    // layout isn't ours to police).
    const IGNORE_TAGS = new Set([
      'HTML', 'BODY', 'SVG', 'PATH', 'POLYGON', 'POLYLINE', 'CIRCLE', 'LINE',
      'RECT', 'DEFS', 'LINEARGRADIENT', 'STOP', 'G', 'TEXT', 'TSPAN', 'FOREIGNOBJECT',
    ]);
    function passes(el) {
      if (IGNORE_TAGS.has(el.tagName)) return false;
      // Plotly subtree
      let n = el;
      while (n) {
        if (n.classList && (n.classList.contains('plotly') || n.classList.contains('js-plotly-plot'))) return false;
        n = n.parentElement;
      }
      return true;
    }
    const findings = [];
    const seenTextCut = new Set();

    function cssPath(el) {
      const parts = [];
      let n = el;
      while (n && n.nodeType === 1 && parts.length < 4) {
        let s = n.tagName.toLowerCase();
        if (n.id) s += '#' + n.id;
        if (n.classList?.length) s += '.' + Array.from(n.classList).slice(0, 3).join('.');
        parts.unshift(s);
        n = n.parentElement;
      }
      return parts.join(' > ');
    }

    function severityFor(parentOverflow) {
      if (parentOverflow === 'visible') return 'error';
      if (parentOverflow === 'auto' || parentOverflow === 'scroll') return 'warn';
      return 'info';   // hidden, clip
    }

    const all = document.querySelectorAll('*');
    for (const el of all) {
      if (!passes(el)) continue;
      const cs = getComputedStyle(el);
      if (cs.display === 'none' || cs.visibility === 'hidden') continue;
      const sw = el.scrollWidth;
      const cw = el.clientWidth;
      const sh = el.scrollHeight;
      const ch = el.clientHeight;

      // 1. Horizontal overflow within the element itself
      if (cw > 0 && sw > cw + 1) {
        findings.push({
          kind: 'h-overflow',
          severity: severityFor(cs.overflowX === 'visible' ? cs.overflow : cs.overflowX),
          el: cssPath(el),
          scrollWidth: sw,
          clientWidth: cw,
          delta: sw - cw,
          text: (el.textContent || '').trim().slice(0, 60),
          overflow: cs.overflow + '/' + cs.overflowX,
        });
      }

      // 2. Vertical overflow on a height-bounded element
      if (ch > 0 && sh > ch + 1 && cs.maxHeight !== 'none' && cs.overflowY !== 'visible') {
        findings.push({
          kind: 'v-overflow',
          severity: cs.overflowY === 'auto' || cs.overflowY === 'scroll' ? 'info' : 'warn',
          el: cssPath(el),
          scrollHeight: sh,
          clientHeight: ch,
          delta: sh - ch,
          text: (el.textContent || '').trim().slice(0, 60),
          overflow: cs.overflow + '/' + cs.overflowY,
        });
      }

      // 3. Child extending past parent's right edge — only when parent
      //    doesn't clip (overflow:visible). Skip body/html.
      if (el.parentElement && el.parentElement.tagName !== 'BODY' && el.parentElement.tagName !== 'HTML') {
        const pcs = getComputedStyle(el.parentElement);
        if (pcs.overflowX === 'visible' && pcs.overflow !== 'hidden') {
          const pr = el.parentElement.getBoundingClientRect();
          const cr = el.getBoundingClientRect();
          // Right-edge bleed
          if (cr.right > pr.right + 2 && cr.width < window.innerWidth) {
            const key = cssPath(el) + ':' + Math.round(cr.right - pr.right);
            if (!seenTextCut.has(key)) {
              seenTextCut.add(key);
              findings.push({
                kind: 'child-past-parent',
                severity: 'error',
                el: cssPath(el),
                parent: cssPath(el.parentElement),
                bleedPx: Math.round(cr.right - pr.right),
                text: (el.textContent || '').trim().slice(0, 60),
                parentOverflow: pcs.overflow,
              });
            }
          }
        }
      }

      // 4. text-overflow:ellipsis with actual clipping
      if (cs.textOverflow === 'ellipsis' && (cs.overflow === 'hidden' || cs.overflowX === 'hidden')) {
        if (sw > cw + 1) {
          findings.push({
            kind: 'text-ellipsis-cut',
            severity: 'info',
            el: cssPath(el),
            scrollWidth: sw,
            clientWidth: cw,
            text: (el.textContent || '').trim().slice(0, 60),
          });
        }
      }
    }

    // Dedupe by (kind, selector, text) — multiple identical findings often
    // mean the same template repeated in a list. Keep first 3 of each group.
    const groups = new Map();
    for (const f of findings) {
      const key = `${f.kind}::${f.el}::${(f.text||'').slice(0,30)}`;
      const arr = groups.get(key) || [];
      arr.push(f);
      groups.set(key, arr);
    }
    const deduped = [];
    for (const arr of groups.values()) {
      deduped.push({ ...arr[0], occurrences: arr.length });
    }
    return deduped;
  });
}

async function runOne(browser, vp, pg) {
  const ctx = await browser.newContext({ viewport: { width: vp.w, height: vp.h } });
  const page = await ctx.newPage();
  await page.goto(BASE + pg.path, { waitUntil: 'networkidle', timeout: 30000 });
  await page.waitForSelector('main.page', { timeout: 15000 });
  await page.waitForTimeout(2500);
  const findings = await scan(page);
  await ctx.close();
  return findings;
}

const browser = await chromium.launch();
const results = [];
const ERROR_LEVEL = { info: 0, warn: 1, error: 2 };
let worstSeverity = 'info';

for (const vp of VIEWPORTS) {
  for (const pg of PAGES) {
    process.stdout.write(`▸ ${pg.name} @ ${vp.w}px… `);
    let findings;
    try { findings = await runOne(browser, vp, pg); }
    catch (e) { console.log(`ERROR: ${e.message}`); continue; }
    const errs = findings.filter(f => f.severity === 'error').length;
    const warns = findings.filter(f => f.severity === 'warn').length;
    const info = findings.filter(f => f.severity === 'info').length;
    console.log(`${errs} error, ${warns} warn, ${info} info`);
    for (const f of findings) {
      if (ERROR_LEVEL[f.severity] > ERROR_LEVEL[worstSeverity]) worstSeverity = f.severity;
    }
    results.push({ page: pg.name, viewport: vp, findings });
  }
}
await browser.close();

// Render markdown report
const lines = [];
lines.push(`# Overflow detector report\n`);
lines.push(`Run against ${BASE} at ${new Date().toISOString()}\n`);
lines.push(`Pages × viewports scanned: ${PAGES.length} × ${VIEWPORTS.length} = ${PAGES.length * VIEWPORTS.length}\n`);
lines.push(`Worst severity seen: **${worstSeverity}**\n`);
lines.push(`\n## Summary\n`);
lines.push(`| Page | Viewport | Errors | Warns | Info |`);
lines.push(`|---|---|---|---|---|`);
for (const r of results) {
  const e = r.findings.filter(f => f.severity === 'error').length;
  const w = r.findings.filter(f => f.severity === 'warn').length;
  const i = r.findings.filter(f => f.severity === 'info').length;
  lines.push(`| ${r.page} | ${r.viewport.w}px | ${e} | ${w} | ${i} |`);
}
for (const sev of ['error', 'warn', 'info']) {
  const hits = results.flatMap(r =>
    r.findings.filter(f => f.severity === sev)
      .map(f => ({ ...f, page: r.page, vp: r.viewport.w }))
  );
  if (!hits.length) continue;
  lines.push(`\n## ${sev.toUpperCase()} — ${hits.length} finding${hits.length === 1 ? '' : 's'}\n`);
  for (const h of hits.slice(0, 60)) {
    const numbers = [];
    if (h.scrollWidth) numbers.push(`sw=${h.scrollWidth}/cw=${h.clientWidth} (+${h.delta}px)`);
    if (h.scrollHeight) numbers.push(`sh=${h.scrollHeight}/ch=${h.clientHeight} (+${h.delta}px)`);
    if (h.bleedPx) numbers.push(`child past parent by ${h.bleedPx}px`);
    if (h.occurrences > 1) numbers.push(`×${h.occurrences}`);
    lines.push(`- **${h.kind}** [${h.page} @ ${h.vp}px] \`${h.el}\``);
    if (h.parent) lines.push(`  parent: \`${h.parent}\``);
    lines.push(`  ${numbers.join(' · ')}`);
    if (h.text) lines.push(`  text: _${h.text.replace(/[\r\n]+/g,' ').slice(0,80)}_`);
  }
}

writeFileSync(OUT, lines.join('\n'));
console.log(`\nWrote ${OUT}`);
process.exit(worstSeverity === 'error' ? 1 : 0);
