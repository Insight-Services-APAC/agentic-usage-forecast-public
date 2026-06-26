#!/usr/bin/env node
// One-off: open the Forecaster, switch to Single-user mode, screenshot.
import { chromium } from '@playwright/test';

const BASE = process.env.AEUF_BASE_URL || 'http://localhost:3420';

const browser = await chromium.launch({ headless: true });
const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
const page = await ctx.newPage();
await page.goto(`${BASE}/Forecaster`, { waitUntil: 'domcontentloaded' });
await page.waitForSelector('.block-container', { timeout: 20000 });
await page.waitForTimeout(3000);

// Click the "Single user" radio in the sidebar
await page.getByText('Single user', { exact: true }).first().click();
await page.waitForTimeout(3000);

// Now resize viewport to capture full content
const innerHeight = await page.evaluate(() => {
  const el = document.querySelector('div[data-testid="stMainBlockContainer"]') || document.querySelector('.block-container');
  return el ? Math.ceil(el.scrollHeight) + 80 : 900;
});
await page.setViewportSize({ width: 1440, height: Math.min(Math.max(innerHeight, 900), 12000) });
await page.waitForTimeout(800);
await page.evaluate(async () => {
  const step = 800;
  const h = document.documentElement.scrollHeight;
  for (let y = 0; y < h; y += step) {
    window.scrollTo(0, y);
    await new Promise(r => setTimeout(r, 200));
  }
  window.scrollTo(0, 0);
});
await page.waitForTimeout(1200);

await page.screenshot({ path: 'docs/screenshots/pass6_user_forecast__forecaster_single_user.png', fullPage: true });
console.log('saved docs/screenshots/pass6_user_forecast__forecaster_single_user.png');
await browser.close();
