#!/usr/bin/env node
// Capture full-page screenshots of every AEUF dashboard page.
// Usage: node scripts/screenshot.mjs [pass-label]
import { chromium } from '@playwright/test';
import { mkdir } from 'node:fs/promises';
import { join } from 'node:path';

const BASE = process.env.AEUF_BASE_URL || 'http://localhost:3420';
const OUT_DIR = process.env.AEUF_SCREENSHOTS || 'docs/screenshots';
const PASS_LABEL = process.argv[2] || 'pass1';

const PAGES = [
  { name: 'enterprise', path: '/' },
  { name: 'users',      path: '/users.html' },
  { name: 'business_units', path: '/practices.html' },
  { name: 'forecaster', path: '/forecaster.html' },
  { name: 'upload',     path: '/upload.html' },
  { name: 'admin',      path: '/admin.html' },
];

async function waitForStreamlit(page) {
  // First, accept either Streamlit (.block-container) or the FastAPI bundle (.page)
  await page.waitForSelector('.block-container, main.page', { timeout: 20000 });
  await page.waitForTimeout(3000);
  await page.waitForFunction(() => {
    const runner = document.querySelector('div[data-testid="stStatusWidget"]');
    return !runner || !runner.textContent?.includes('Running');
  }, { timeout: 15000 }).catch(() => {});
  // Streamlit nests scroll inside section[data-testid="stMain"]. fullPage: true
  // captures only the outer document height. We override the inner overflow so
  // the entire content stacks on the document, then scroll-tour for lazy charts.
  await page.addStyleTag({
    content: `
      html, body { overflow: visible !important; height: auto !important; }
      section[data-testid="stMain"], div[data-testid="stAppViewContainer"],
      div[data-testid="stMainBlockContainer"], main, .main {
        overflow: visible !important;
        height: auto !important;
        max-height: none !important;
      }
    `,
  });
  await page.waitForTimeout(800);
  await page.evaluate(async () => {
    const step = 800;
    const h = Math.max(
      document.body.scrollHeight,
      document.documentElement.scrollHeight,
      ...Array.from(document.querySelectorAll('section, main, div'))
        .map(el => el.scrollHeight),
    );
    for (let y = 0; y < h; y += step) {
      window.scrollTo(0, y);
      await new Promise(r => setTimeout(r, 250));
    }
    window.scrollTo(0, 0);
  });
  await page.waitForTimeout(1500);
}

async function shootOne(browser, name, urlPath, label) {
  const ctx = await browser.newContext({
    viewport: { width: 1440, height: 900 },
    deviceScaleFactor: 1,
  });
  const page = await ctx.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push(`pageerror: ${e.message}`));
  page.on('console', (msg) => {
    if (msg.type() === 'error' && !msg.text().includes('Failed to load resource')) {
      errors.push(`console: ${msg.text()}`);
    }
  });
  const url = BASE + urlPath;
  console.log(`==> ${name}  ${url}`);
  try {
    await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 });
    await waitForStreamlit(page);
  } catch (e) {
    console.error(`  load error: ${e.message}`);
    errors.push(`load: ${e.message}`);
  }
  // Streamlit nests scroll inside section[data-testid="stMain"]; resize the viewport
  // to the inner block-container's height so a normal screenshot captures everything.
  const innerHeight = await page.evaluate(() => {
    const el = document.querySelector('div[data-testid="stMainBlockContainer"]')
            || document.querySelector('.block-container')
            || document.querySelector('main.page')
            || document.body;
    return el ? Math.ceil(el.scrollHeight) + 80 : 900;
  });
  const targetHeight = Math.min(Math.max(innerHeight, 900), 12000);
  await page.setViewportSize({ width: 1440, height: targetHeight });
  await page.waitForTimeout(400);
  // Scroll-tour again now that viewport is tall, so any IntersectionObserver-gated
  // charts render fully before capture.
  await page.evaluate(async () => {
    const step = 800;
    const h = document.documentElement.scrollHeight;
    for (let y = 0; y < h; y += step) {
      window.scrollTo(0, y);
      await new Promise(r => setTimeout(r, 150));
    }
    window.scrollTo(0, 0);
  });
  await page.waitForTimeout(800);
  const target = join(OUT_DIR, `${label}__${name}.png`);
  await page.screenshot({ path: target, fullPage: true });
  console.log(`  saved ${target}  (viewport=${targetHeight})`);
  if (errors.length) {
    console.log(`  errors:`);
    for (const e of errors) console.log(`    - ${e}`);
  }
  await ctx.close();
  return { name, errors };
}

const browser = await chromium.launch({ headless: true });
await mkdir(OUT_DIR, { recursive: true });
const summaries = [];
for (const p of PAGES) {
  summaries.push(await shootOne(browser, p.name, p.path, PASS_LABEL));
}
await browser.close();
console.log('\n=== Summary ===');
let anyErr = false;
for (const s of summaries) {
  const status = s.errors.length ? `ERROR (${s.errors.length})` : 'ok';
  console.log(`  ${s.name.padEnd(12)} ${status}`);
  if (s.errors.length) anyErr = true;
}
process.exit(anyErr ? 1 : 0);
