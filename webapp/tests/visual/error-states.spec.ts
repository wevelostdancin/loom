/**
 * #plan-9 / #plan-10 / #plan-13 regression scenes.
 *
 * A failing backend must never be rendered as "empty" or "ready", the URL must
 * survive reload/back-forward, and the welcome examples must fill the composer
 * without sending it. Every request is still answered by `support/api.ts`; the
 * scenes below only override one route to fail or to drop the SSE stream.
 */

import { expect, test, type Route } from "@playwright/test";

import { stubApi } from "./support/api";

const fiveHundred =
  (detail = "Internal Server Error") =>
  (route: Route): Promise<void> =>
    route.fulfill({
      status: 500,
      contentType: "application/json",
      body: JSON.stringify({ detail }),
    });

test("sessions list 500 shows an honest error and retry recovers", async ({ page }) => {
  const { unhandled } = await stubApi(page);
  // Background refreshes also hit /sessions; keep failing until the operator
  // presses retry, otherwise a later successful refresh clears the error.
  let recover = false;
  await page.route(/\/sessions\?/, (route) => {
    if (!recover) return fiveHundred()(route);
    return route.fallback();
  });
  await page.goto("/");
  const sidebar = page.locator(".sidebar");
  await expect(sidebar.getByText("Не удалось загрузить анализы")).toBeVisible();
  await expect(sidebar.getByText("Пока нет анализов")).toHaveCount(0);

  recover = true;
  await sidebar.getByRole("button", { name: "Повторить" }).click();
  await expect(sidebar.getByText("Не удалось загрузить анализы")).toHaveCount(0);
  await expect(sidebar.getByRole("button", { name: /дифференциальная/i }).first()).toBeVisible();
  expect(unhandled, "every API call must be stubbed").toEqual([]);
});

test("session detail 500 shows an error screen with retry and back", async ({ page }) => {
  await stubApi(page);
  await page.route(/\/sessions\/demo-done-0001$/, fiveHundred());
  await page.goto("/#/s/demo-done-0001/transcript");

  await expect(page.getByText("Не удалось загрузить сессию")).toBeVisible();
  await expect(page.getByText("Пока нет событий")).toHaveCount(0);
  await page.getByRole("button", { name: "Назад" }).click();
  await expect(page.getByText("Что проанализируем?")).toBeVisible();
  expect(new URL(page.url()).hash).toBe("");
});

test("report 500 shows an error and is distinct from a missing report", async ({ page }) => {
  await stubApi(page);
  await page.route(/\/sessions\/demo-done-0001\/report$/, fiveHundred());
  await page.goto("/#/s/demo-done-0001/report");

  await expect(page.getByText("Не удалось загрузить отчёт")).toBeVisible();
  await expect(page.getByText("Отчёт ещё не готов")).toHaveCount(0);
});

test("ready and pilot 500 show their errors, not a false green state", async ({ page }) => {
  await stubApi(page);
  await page.route(/\/ready$/, fiveHundred());
  await page.route(/\/pilot$/, fiveHundred());
  await page.goto("/");

  await expect(page.getByText(/не удалось проверить систему/i)).toBeVisible();
  await expect(page.getByText("Не удалось прочитать каталоги")).toBeVisible();
  await expect(page.getByText("каталоги данных не заданы")).toHaveCount(0);
  await expect(page.getByText("Система готова", { exact: false })).toHaveCount(0);
});

test("SSE break shows a reconnect banner and a manual retry restores it", async ({ page }) => {
  const { unhandled } = await stubApi(page, { status: "running" });
  let drop = true;
  let eventsRequests = 0;
  await page.route(/\/sessions\/demo-done-0001\/events/, (route) => {
    eventsRequests += 1;
    if (drop) return route.abort("failed");
    return route.fallback();
  });
  await page.goto("/#/s/demo-done-0001/transcript");

  const banner = page.locator(".conn-banner");
  await expect(banner).toBeVisible();
  await expect(banner).toContainText("Связь потеряна");
  await expect(banner).toContainText("Данные могут быть неактуальны");

  const dropped = eventsRequests;
  drop = false;
  await banner.getByRole("button", { name: "Повторить сейчас" }).click();
  // The fixture stream is a single keep-alive frame that closes, so a fresh
  // reconnect is expected; what matters is a NEW request and a reset counter.
  await expect.poll(() => eventsRequests).toBeGreaterThan(dropped);
  await expect(banner).toContainText("повтор 1");
  expect(unhandled, "every API call must be stubbed").toEqual([]);
});

test("rail routes and session tabs survive reload and back-forward", async ({ page }) => {
  await stubApi(page);
  await page.goto("/");
  const rail = page.getByRole("navigation", { name: "Основная навигация" });
  await rail.getByRole("button", { name: "Партии" }).click();
  await expect(page).toHaveURL(/#\/batch$/);
  await page.reload();
  await expect(page.getByText("batch-7f21")).toBeVisible();

  await page.goto("/#/s/demo-done-0001/transcript");
  await page.locator("#tab-report").click();
  await expect(page).toHaveURL(/#\/s\/demo-done-0001\/report$/);
  await page.goBack();
  await expect(page).toHaveURL(/#\/s\/demo-done-0001\/transcript$/);
  await expect(page.locator("#tab-transcript")).toHaveAttribute("aria-selected", "true");
});

test("welcome examples fill the composer, focus it and never auto-send", async ({ page }) => {
  await stubApi(page);
  await page.goto("/");
  const examples = page.locator(".welcome-examples button");
  await expect(examples).toHaveCount(3);
  const first = examples.first();
  const text = (await first.innerText()).trim();
  await first.click();
  const composer = page.locator(".welcome textarea");
  await expect(composer).toHaveValue(text);
  await expect(composer).toBeFocused();
  await expect(page.getByText("Что проанализируем?")).toBeVisible();
  expect(new URL(page.url()).hash).toBe("");

  const second = examples.nth(1);
  await second.focus();
  await page.keyboard.press("Enter");
  await expect(composer).toHaveValue((await second.innerText()).trim());
  await expect(composer).toBeFocused();
});

test("welcome examples do not overflow at 390px", async ({ page }) => {
  await stubApi(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/");
  const box = await page.locator(".welcome-examples").evaluate((element) => ({
    scroll: element.scrollWidth,
    client: element.clientWidth,
  }));
  expect(box.scroll).toBeLessThanOrEqual(box.client + 1);
});
