import { defineConfig, devices } from "@playwright/test";

/**
 * Visual + accessibility suite for the SPA (`npm run test:visual`).
 *
 * No Loom server is needed: every API request is answered by fixtures in
 * `tests/visual/support/api.ts`, and the dev server below only serves the SPA.
 * The port is deliberately not 5173 so a running `npm run dev` is not disturbed.
 *
 * Baselines are platform-specific (font rasterisation), so they are committed
 * per platform by Playwright's default snapshot template.
 */
const PORT = 4318;

export default defineConfig({
  testDir: "./tests/visual",
  forbidOnly: Boolean(process.env.CI),
  retries: 0,
  workers: 1,
  reporter: [["list"], ["html", { open: "never" }]],
  use: {
    ...devices["Desktop Chrome"],
    baseURL: `http://127.0.0.1:${PORT}`,
    viewport: { width: 1440, height: 900 },
    deviceScaleFactor: 1,
    colorScheme: "dark",
    // The token sheet zeroes every transition under reduced motion. Axe scans
    // and screenshots then see the settled state, never a mid-transition one.
    reducedMotion: "reduce",
    // Pinning the zone keeps `formatClock` stable for the committed baselines.
    timezoneId: "Europe/Moscow",
    trace: "retain-on-failure",
  },
  expect: {
    toHaveScreenshot: {
      animations: "disabled",
      caret: "hide",
      // Exact: with the clock frozen and animations off, a tolerance would only
      // hide real regressions (a 0.1% budget swallows a missing status dot).
      maxDiffPixels: 0,
    },
  },
  projects: [{ name: "chromium", use: { browserName: "chromium" } }],
  webServer: {
    // `--host 127.0.0.1`: without it Vite listens on [::1] only and the
    // IPv4 health check below never succeeds.
    command: `npm run dev -- --port ${PORT} --strictPort --host 127.0.0.1`,
    url: `http://127.0.0.1:${PORT}`,
    reuseExistingServer: !process.env.CI,
    timeout: 60_000,
  },
});
