/**
 * Keyboard and pointer interactions that screenshots cannot prove: the
 * command palette, the shortcuts sheet, graph selection/deep link, and the
 * density preference surviving a reload.
 */

import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";

import { DONE_ID, WAIT_ID, stubApi } from "./support/api";

const HASH = `/#/s/${DONE_ID}/transcript`;

test.beforeEach(async ({ page }) => {
  await page.clock.setFixedTime(new Date("2026-10-23T12:00:00Z"));
  await stubApi(page);
});

test("command palette filters and navigates", async ({ page }) => {
  await page.goto(HASH);
  await page.getByRole("button", { name: "Команды" }).click();
  const input = page.getByRole("combobox", { name: "Поиск команд" });
  await expect(input).toBeFocused();
  await input.fill("граф");
  await expect(page.getByRole("option", { name: /Граф/ })).toBeVisible();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("dialog", { name: "Команды" })).toHaveCount(0);
  await expect(page.locator(".graph-view")).toBeVisible();
  expect(await page.evaluate(() => location.hash)).toContain("/graph");
});

test("? opens the shortcut sheet and Escape closes it", async ({ page }) => {
  await page.goto(HASH);
  await page.locator(".tx").waitFor();
  await page.keyboard.type("?");
  const dialog = page.getByRole("dialog", { name: "Горячие клавиши" });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByText("Сбросить масштаб")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
});

test("graph selection opens the inspector and deep-links, Escape clears", async ({ page }) => {
  await page.goto(`/#/s/${DONE_ID}/graph`);
  await page.locator(".graph-view").waitFor();
  const node = page.locator('[role="treeitem"]').filter({ hasText: "Параметры" }).first();
  await node.click();
  const inspector = page.locator(".graph-inspector");
  await expect(inspector).toBeVisible();
  await expect(inspector.getByText("Параметры").first()).toBeVisible();
  expect(await page.evaluate(() => location.hash)).toContain("node=");

  await page.keyboard.press("Escape");
  await expect(inspector).toHaveCount(0);
  expect(await page.evaluate(() => location.hash)).not.toContain("node=");
});

test("compact density applies and survives a reload", async ({ page }) => {
  await page.goto(HASH);
  await page.getByRole("button", { name: "Настройки" }).click();
  await page.getByRole("button", { name: "Компакт" }).click();
  await expect(page.locator("html")).toHaveAttribute("data-density", "compact");

  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-density", "compact");
});

test("g b sequence navigates to batches", async ({ page }) => {
  await page.goto(HASH);
  await page.locator(".tx").waitFor();
  await page.keyboard.press("g");
  await page.keyboard.press("b");
  await expect(page.getByText("batch-7f21", { exact: false }).first()).toBeVisible();
});

test("skip link focuses main without rewriting the session hash", async ({ page }) => {
  await page.goto(`/#/s/${DONE_ID}/graph`);
  await page.locator(".graph-view").waitFor();
  const before = await page.evaluate(() => location.hash);
  await page.locator(".skip-link").focus();
  await page.keyboard.press("Enter");
  await expect(page.locator("#main-content")).toBeFocused();
  expect(await page.evaluate(() => location.hash)).toBe(before);
});

test("shortcut sheet keeps Tab inside the dialog", async ({ page }) => {
  await page.goto(HASH);
  await page.locator(".tx").waitFor();
  await page.keyboard.type("?");
  const dialog = page.getByRole("dialog", { name: "Горячие клавиши" });
  await expect(dialog).toBeVisible();
  await page.keyboard.press("Tab");
  expect(await dialog.evaluate((element) => element.contains(document.activeElement))).toBe(true);
  await page.keyboard.press("Shift+Tab");
  expect(await dialog.evaluate((element) => element.contains(document.activeElement))).toBe(true);
});

test("Escape clears a deep-linked graph node without focusing the canvas", async ({ page }) => {
  await page.goto(`/#/s/${DONE_ID}/graph?node=approve_params`);
  await expect(page.locator(".graph-inspector")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.locator(".graph-inspector")).toHaveCount(0);
  expect(await page.evaluate(() => location.hash)).not.toContain("node=");
});

test("IME composition Escape does not close the palette", async ({ page }) => {
  await page.goto(HASH);
  await page.getByRole("button", { name: "Команды" }).click();
  const input = page.getByRole("combobox", { name: "Поиск команд" });
  await input.focus();
  await page.evaluate(() => {
    document.activeElement?.dispatchEvent(
      new KeyboardEvent("keydown", { key: "Escape", bubbles: true, isComposing: true }),
    );
  });
  await expect(page.getByRole("dialog", { name: "Команды" })).toBeVisible();
});

test("malformed launch token does not hang the boot screen", async ({ page }) => {
  await page.goto("/#token=%");
  await expect(page.locator(".welcome, .login-card").first()).toBeVisible();
});

test("malformed node deep link keeps the app authenticated", async ({ page }) => {
  await page.goto(`/#/s/${DONE_ID}/graph?node=%`);
  await expect(page.locator(".graph-view")).toBeVisible();
  await expect(page.locator(".login-card")).toHaveCount(0);
});

test("mid-session hash change keeps the graph node and hash", async ({ page }) => {
  await page.goto(HASH);
  await page.locator(".tx").waitFor();
  await page.evaluate((id) => {
    window.location.hash = `#/s/${id}/graph?node=approve_params`;
  }, DONE_ID);
  await expect(page.locator(".graph-inspector")).toBeVisible();
  expect(await page.evaluate(() => location.hash)).toContain("node=approve_params");
});

test("report 401 expires the session", async ({ page }) => {
  await page.route("**/sessions/*/report", (route) =>
    route.fulfill({ status: 401, contentType: "application/json", body: "{}" }),
  );
  await page.goto(`/#/s/${DONE_ID}/report`);
  await expect(page.locator(".login-card")).toBeVisible();
});

test("now chip reaches a virtualized active stage", async ({ page }) => {
  await stubApi(page, { status: "running" });
  const events = Array.from({ length: 400 }, (_, index) => ({
    seq: index + 1,
    kind: "stage" as const,
    payload: { node: index % 2 === 0 ? "prepare_params" : "run_pipeline" },
    created_at: `2026-10-20T09:${String(index % 60).padStart(2, "0")}:00Z`,
  }));
  await page.route("**/sessions/*/journal*", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ events, last_seq: events.length, has_more: false }),
    }),
  );
  await page.goto(HASH);
  await page.locator(".tx").waitFor();
  const scroller = page.locator(".main-body");
  await scroller.evaluate((element) => {
    element.scrollTop = 0;
  });
  await page.locator(".tx-now").click();
  await expect
    .poll(() => scroller.evaluate((element) => element.scrollTop), { message: "chip scrolls" })
    .toBeGreaterThan(0);
});

test("stop asks for confirmation before cancelling", async ({ page }) => {
  await page.goto(`/#/s/${WAIT_ID}/transcript`);
  await page.locator(".tx-hitl").waitFor();
  await page.getByRole("button", { name: "Остановить" }).click();
  const dialog = page.getByRole("alertdialog", { name: "Остановить запуск?" });
  await expect(dialog).toBeVisible();
  const axe = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag22aa"]).analyze();
  expect(axe.violations).toEqual([]);
  await dialog.getByRole("button", { name: "Отмена" }).click();
  await expect(dialog).toHaveCount(0);
  await expect(page.locator(".tx-hitl")).toBeVisible();

  await page.getByRole("button", { name: "Остановить" }).click();
  const again = page.getByRole("alertdialog", { name: "Остановить запуск?" });
  await again.getByRole("button", { name: "Остановить" }).click();
  await expect(again).toHaveCount(0);
});
