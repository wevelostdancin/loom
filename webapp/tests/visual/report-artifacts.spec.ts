/**
 * #plan-14 regression scenes for the artifacts drawer (audit 05: A1/A3/A4/A20/A21/A22).
 *
 * The reader must get its 68ch measure back on a 1440px screen: artifacts are
 * no longer a permanent 300px column but a focus-aware overlay opened from the
 * report and the tokens view (the inspector keeps its inline panel). The list
 * must stay usable with 120 files — human labels, search, sorting, a bounded
 * number of tab stops — and must not break the mobile shell.
 */

import AxeBuilder from "@axe-core/playwright";
import { expect, type Page, test } from "@playwright/test";

import { DONE_ID, stubApi } from "./support/api";

const REPORT_HASH = `/#/s/${DONE_ID}/report`;
const COST_HASH = `/#/s/${DONE_ID}/cost`;

test.beforeEach(async ({ page }) => {
  await page.clock.setFixedTime(new Date("2026-10-23T12:00:00Z"));
  await stubApi(page);
});

async function openReport(page: Page): Promise<void> {
  await page.goto(REPORT_HASH);
  await expect(page.locator(".report-md")).toBeVisible();
}

test("reader keeps the 68ch measure without a permanent artifacts column", async ({ page }) => {
  await openReport(page);

  // A1/A3: no 300px aside stealing width from the report at 1440px.
  await expect(page.locator(".main-body .split")).toHaveCount(0);
  await expect(page.locator(".main-body .artifacts-panel")).toHaveCount(0);

  const width = await page
    .locator(".report-md")
    .evaluate((element) => element.getBoundingClientRect().width);
  // 68ch of Newsreader 17px is ~643px on macOS and ~578px with the Linux
  // fallback fonts; the old split squeezed it to ~480px.
  expect(width).toBeGreaterThan(540);
  expect(width).toBeLessThan(720);
});

test("a trigger in the report opens the drawer and Escape restores focus", async ({ page }) => {
  await openReport(page);
  const trigger = page.getByRole("button", { name: /Артефакты/ });
  await expect(trigger).toBeVisible();
  await trigger.click();

  const drawer = page.getByRole("dialog", { name: "Артефакты" });
  await expect(drawer).toBeVisible();
  expect(await drawer.evaluate((element) => element.contains(document.activeElement))).toBe(true);

  await page.keyboard.press("Escape");
  await expect(drawer).toHaveCount(0);
  expect(await trigger.evaluate((element) => element === document.activeElement)).toBe(true);
});

test("backdrop click closes the drawer", async ({ page }) => {
  await openReport(page);
  await page.getByRole("button", { name: /Артефакты/ }).click();
  const drawer = page.getByRole("dialog", { name: "Артефакты" });
  await expect(drawer).toBeVisible();

  await page.mouse.click(12, 12);
  await expect(drawer).toHaveCount(0);
});

test("the command palette cannot open over the drawer and one Escape closes only the drawer", async ({
  page,
}) => {
  await openReport(page);
  await page.getByRole("button", { name: /Артефакты/ }).click();
  const drawer = page.getByRole("dialog", { name: "Артефакты" });
  await expect(drawer).toBeVisible();

  await page.keyboard.press("Control+k");
  await expect(page.getByRole("dialog", { name: "Команды" })).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(drawer).toHaveCount(0);
});

test("drawer labels verdict and metrics in human words and searches the list", async ({ page }) => {
  await openReport(page);
  await page.getByRole("button", { name: /Артефакты/ }).click();
  const drawer = page.getByRole("dialog", { name: "Артефакты" });

  // A20: the raw `verdict` / `metrics` kinds must not leak into the list.
  await expect(drawer.getByText("Вердикт", { exact: true })).toBeVisible();
  await expect(drawer.getByText("Метрики", { exact: true })).toBeVisible();
  await expect(drawer.getByText("verdict", { exact: true })).toHaveCount(0);

  const search = drawer.getByRole("searchbox", { name: "Поиск артефактов" });
  await search.fill("metrics.json");
  await expect(drawer.locator(".artifact-drawer-item")).toHaveCount(1);
  await expect(drawer.getByText("Метрики", { exact: true })).toBeVisible();
});

test("drawer copies an artifact path", async ({ page, context }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await openReport(page);
  await page.getByRole("button", { name: /Артефакты/ }).click();
  const drawer = page.getByRole("dialog", { name: "Артефакты" });

  const row = drawer.locator(".artifact-drawer-item").filter({ hasText: "nextflow.log" });
  await row.locator("summary").click();
  await row.getByRole("button", { name: /Скопировать путь/ }).click();
  const copied = await page.evaluate(() => navigator.clipboard.readText());
  expect(copied).toContain("nextflow.log");
});

test("opening a preview does not reset the drawer search or close the preview", async ({
  page,
}) => {
  await openReport(page);
  await page.getByRole("button", { name: /Артефакты/ }).click();
  const drawer = page.getByRole("dialog", { name: "Артефакты" });
  const search = drawer.getByRole("searchbox", { name: "Поиск артефактов" });
  await search.fill("nextflow.log");

  const row = drawer.locator(".artifact-drawer-item").filter({ hasText: "nextflow.log" });
  await row.locator("summary").click();
  await row.getByRole("button", { name: /Открыть/ }).click();

  await expect(page.getByRole("dialog", { name: /Предпросмотр/ })).toBeVisible();
  await expect(search).toHaveValue("nextflow.log");
});

test("tokens view opens the same drawer", async ({ page }) => {
  await page.goto(COST_HASH);
  await expect(page.locator(".cost-view")).toBeVisible();
  await page.getByRole("button", { name: /Артефакты/ }).click();
  await expect(page.getByRole("dialog", { name: "Артефакты" })).toBeVisible();
});

test("120 artifacts render bounded rows with few tab stops", async ({ page }) => {
  // The store reads artifacts from the session detail; override just that
  // response so the scene stays inside the fixture stub contract.
  const artifacts = Array.from({ length: 120 }, (_, index) => ({
    kind: "workspace",
    key: `runs/${DONE_ID}/files/sample-${String(index).padStart(3, "0")}.tsv`,
    exists: true,
    size: 1024 + index,
  }));
  await page.route(/\/sessions\/demo-done-0001$/, (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        session: {
          session_id: DONE_ID,
          status: "done",
          source: "web",
          batch_id: null,
          task_text: "Дифференциальная экспрессия риса",
          created_at: "2026-10-20T09:12:00Z",
          updated_at: "2026-10-20T09:41:00Z",
          pending_type: null,
          has_report: true,
          mode: "explore",
          hitl_profile: "smart",
        },
        analysis_yaml: null,
        pending: null,
        verdict: null,
        cost: null,
        artifacts,
        event_count: 0,
        last_seq: 0,
      }),
    }),
  );

  await openReport(page);
  await page.getByRole("button", { name: /Артефакты/ }).click();
  const drawer = page.getByRole("dialog", { name: "Артефакты" });

  // A4: never 120 expanded rows / 240 buttons in the DOM at once.
  await expect(drawer.locator(".artifact-drawer-item")).toHaveCount(30);
  // Count real tab stops: actions inside collapsed <details> are in the DOM
  // but are not reachable until the row is opened.
  const focusables = await drawer.evaluate((element) => {
    const selector =
      'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), summary, [tabindex]:not([tabindex="-1"])';
    return (
      Array.from(element.querySelectorAll<HTMLElement>(selector))
        .filter((item) => item.offsetParent !== null)
        // Closed <details> children keep an offsetParent in Chromium, so ask the
        // browser whether they are actually rendered before counting tab stops.
        .filter((item) => item.checkVisibility()).length
    );
  });
  expect(focusables).toBeLessThan(60);
  await expect(drawer.getByRole("button", { name: /Показать ещё/ })).toBeVisible();
});

test("drawer is accessible and fits a 390px viewport", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await openReport(page);
  await page.getByRole("button", { name: /Артефакты/ }).click();
  const drawer = page.getByRole("dialog", { name: "Артефакты" });
  await expect(drawer).toBeVisible();
  await expect(drawer.getByRole("button", { name: "Закрыть артефакты" })).toBeVisible();

  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(1);
  // The drawer is the subject here; the background TOC copy button has its own
  // (pre-existing, audit A26) target-size finding outside this task's scope.
  const axe = await new AxeBuilder({ page })
    .include(".artifacts-drawer")
    .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"])
    .analyze();
  expect(axe.violations).toEqual([]);
});
