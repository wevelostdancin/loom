import AxeBuilder from "@axe-core/playwright";

/** Every reachable screen in the light theme must also be axe-clean. */
import { expect, test } from "@playwright/test";
import { DONE_ID, WAIT_ID, stubApi } from "./support/api";

const cases = [
  { name: "welcome", hash: "", wait: "Что проанализируем?" },
  { name: "transcript", hash: `#/s/${DONE_ID}/transcript`, wait: ".tx" },
  { name: "hitl", hash: `#/s/${WAIT_ID}/transcript`, wait: ".tx-hitl" },
  { name: "graph", hash: `#/s/${DONE_ID}/graph`, wait: "2 процесса" },
  { name: "report", hash: `#/s/${DONE_ID}/report`, wait: "Значимых генов" },
  { name: "cost", hash: `#/s/${DONE_ID}/cost`, wait: "deepseek" },
  { name: "history", hash: "", nav: "История", wait: "salt_vs_control" },
  { name: "batch", hash: "", nav: "Партии", wait: "batch-7f21" },
  { name: "pipelines", hash: "", nav: "Пайплайны", wait: "rnaseq-de" },
];

for (const item of cases) {
  test(`light ${item.name}`, async ({ page }) => {
    await page.clock.setFixedTime(new Date("2026-10-23T12:00:00Z"));
    await stubApi(page);
    await page.addInitScript(() => window.localStorage.setItem("loom-theme", "light"));
    await page.goto(`/${item.hash}`);
    await page.locator(".main-head").waitFor();
    if (item.nav) {
      await page.locator("nav.rail").waitFor();
      await page
        .getByRole("navigation", { name: "Основная навигация" })
        .getByRole("button", { name: item.nav })
        .click();
    }
    const ready = item.wait.startsWith(".")
      ? page.locator(item.wait)
      : page.getByText(item.wait, { exact: false });
    await ready.first().waitFor();
    await page.evaluate(() => document.fonts.ready);
    const results = await new AxeBuilder({ page })
      .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"])
      .analyze();
    expect(results.violations).toEqual([]);
  });
}
