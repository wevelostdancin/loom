/**
 * Visual and accessibility baseline for the SPA.
 *
 * Every reachable screen is rendered against fixture data (`support/api.ts`) and
 * checked three times: the DOM proves the screen rendered its own data, an axe
 * scan covers every WCAG 2.x A/AA violation axe can find, and the full-page
 * screenshot is compared pixel-exactly with the committed baseline.
 *
 * Time is frozen before the app loads: relative labels ("3 дн") come from
 * `Date.now()` and would otherwise rotate the baselines on their own.
 *
 * Axe results are a baseline too — known violations are debt this suite keeps
 * visible, and any new rule, node count or target fails the run. After an
 * intended fix, `npm run test:visual:update` rewrites both baselines; review the
 * diff of the `a11y-*.txt` files in that change, not just the PNGs.
 */

import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";

import { DONE_ID, EXPLORE_ID, WAIT_ID, stubApi } from "./support/api";

interface Scene {
  name: string;
  scope: string; // pane that must render; assertions are made inside it
  marker: string; // text only that pane shows once its data loaded
  hash?: string; // session route, when the screen is driven by the URL hash
  nav?: string; // rail destination, clicked after the shell renders
  click?: string; // rail button (by aria-label) opened on top of the shell
  card?: string; // welcome chooser card opened before the screen is captured
  theme?: "dark" | "light";
  authenticated?: boolean;
  /** An update is waiting: the banner above the content is part of the screen. */
  update?: boolean;
  /** Adds the Explore session: its research panes are part of the screen. */
  explore?: boolean;
}

/** Matches the fixtures: they are dated three days before this instant. */
const FROZEN_NOW = new Date("2026-10-23T12:00:00Z");

const hash = (tab: string, id: string = DONE_ID): string => `#/s/${id}/${tab}`;
const scene = (name: string, scope: string, marker: string, extra: Partial<Scene> = {}): Scene => ({
  name,
  scope,
  marker,
  ...extra,
});
const TASK = "Дифференциальная экспрессия";

const SCENES: Scene[] = [
  scene("login", ".login-card", "Имя пользователя", { authenticated: false }),
  // The entry point is the mode chooser (spec §3.1); Auto opens the old start.
  scene("welcome", ".main .content", "С чего начнём?"),
  scene("welcome-auto", ".main .content", "Что проанализируем?", { card: "Auto" }),
  scene("transcript", ".tx", TASK, { hash: hash("transcript") }),
  scene("update", ".update-banner", "Доступно обновление", {
    hash: hash("transcript"),
    update: true,
  }),
  scene("transcript-hitl", ".tx-hitl", "Утвердить параметры", {
    hash: hash("transcript", WAIT_ID),
  }),
  scene("report", ".report", "Значимых генов", { hash: hash("report") }),
  scene("cost", ".cost-view", "deepseek", { hash: hash("cost") }),
  scene("batch", ".main-body", "batch-7f21", { nav: "Партии" }),
  scene("pipelines", ".main-body", "rnaseq-de", { nav: "Пайплайны" }),
  scene("skills", ".sv", "fastq-qc", { nav: "Скиллы" }),
  // The Explore ecosystem (spec §4): its home and the research panes.
  scene("explore-home", ".eh", "Какие гены отвечают за солевой стресс риса?", { nav: "Explore" }),
  scene("explore-corpus", ".esp", "PMID 37123456", {
    hash: hash("corpus", EXPLORE_ID),
    explore: true,
  }),
  scene("explore-report", ".esp-report", "Вопрос", {
    hash: hash("report", EXPLORE_ID),
    explore: true,
  }),
  scene("settings", '[role="dialog"]', "Внешний вид", {
    hash: hash("transcript"),
    click: "Настройки",
  }),
  scene("transcript-light", ".tx", TASK, { hash: hash("transcript"), theme: "light" }),
  // The default theme is light; this scene is the only dark-palette baseline.
  scene("transcript-dark", ".tx", TASK, { hash: hash("transcript"), theme: "dark" }),
];

async function audit(page: Page, name: string): Promise<string> {
  const results = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"])
    .analyze();
  await test.info().attach(`axe-${name}.json`, {
    body: JSON.stringify(results.violations, null, 2),
    contentType: "application/json",
  });
  // Every impact level is recorded, including `moderate` (most WCAG A/AA rules
  // that report it), and the first target so the baseline says where to look.
  return results.violations
    .map((item) => {
      const where = item.nodes[0]?.target.join(" ") ?? "";
      return `${item.id} (${item.impact}, ${item.nodes.length}) ${where}: ${item.help}`;
    })
    .join("\n");
}

for (const item of SCENES) {
  test(`screen: ${item.name}`, async ({ page }) => {
    // Freeze wall clock and drop localStorage state: baselines must not depend
    // on the day the suite runs.
    await page.clock.setFixedTime(FROZEN_NOW);
    const { unhandled } = await stubApi(page, {
      authenticated: item.authenticated ?? true,
      explore: item.explore,
      update: item.update
        ? { available: true, behindCount: 3, remoteDate: "2026-11-08", supported: true }
        : undefined,
    });
    if (item.theme) {
      await page.addInitScript(
        (theme) => window.localStorage.setItem("loom-theme", theme),
        item.theme,
      );
    }
    await page.goto(`/${item.hash ?? ""}`);

    if (item.card) {
      await page.locator(".welcome").waitFor();
      await page.getByRole("button", { name: item.card }).first().click();
    }

    if (item.nav || item.click) {
      await page.locator("nav.rail").waitFor();
      if (item.nav) {
        const rail = page.getByRole("navigation", { name: "Основная навигация" });
        await rail.getByRole("button", { name: item.nav }).click();
      }
      if (item.click) await page.getByRole("button", { name: item.click }).first().click();
    }

    const pane = page.locator(item.scope).first();
    await pane.waitFor();
    await page.evaluate(() => document.fonts.ready);

    expect(unhandled, "every API call must be stubbed").toEqual([]);
    await expect(pane.getByText(item.marker, { exact: false }).first()).toBeVisible();
    expect((await pane.innerText()).length, `${item.scope} rendered content`).toBeGreaterThan(60);
    expect(await page.locator(".toasts").count(), "no toasts on screen").toBe(0);
    expect(await audit(page, item.name)).toMatchSnapshot(`a11y-${item.name}.txt`);
    await expect(page).toHaveScreenshot(`${item.name}.png`, { fullPage: true });
  });
}
