/**
 * Responsive invariants — no pixel baselines, just geometry.
 *
 * The visual suite only covers 1440×900; these checks prove the drawer, the
 * mobile navigation and the composer stay inside the viewport at the widths
 * where the old shell used to leak a 50px strip or collide with the tabs.
 */

import { expect, test, type Page } from "@playwright/test";

import { DONE_ID, WAIT_ID, stubApi } from "./support/api";

const FROZEN_NOW = new Date("2026-10-23T12:00:00Z");

async function open(page: Page, hash = ""): Promise<void> {
  await page.clock.setFixedTime(FROZEN_NOW);
  await stubApi(page);
  await page.goto(`/${hash}`);
  await page.locator(".main-head").waitFor();
  await page.evaluate(() => document.fonts.ready);
}

async function expectNoPageOverflow(page: Page): Promise<void> {
  const { scrollWidth, clientWidth } = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    clientWidth: document.documentElement.clientWidth,
  }));
  expect(scrollWidth, "page must not scroll horizontally").toBeLessThanOrEqual(clientWidth + 1);
}

async function expectInsideViewport(page: Page, selector: string): Promise<void> {
  const box = await page.locator(selector).first().boundingBox();
  expect(box, `${selector} has a box`).not.toBeNull();
  if (!box) return;
  const viewport = page.viewportSize();
  expect(box.x, `${selector} starts inside`).toBeGreaterThanOrEqual(-1);
  expect(box.x + box.width, `${selector} ends inside`).toBeLessThanOrEqual(
    (viewport?.width ?? 0) + 1,
  );
}

test.describe("responsive shell", () => {
  test("1440: desktop grid, resizer, no overflow", async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await open(page, `#/s/${DONE_ID}/transcript`);
    await expect(page.locator(".tx")).toBeVisible();
    await expect(page.locator(".sidebar")).toBeVisible();
    await expect(page.locator(".sidebar-resizer")).toBeVisible();
    await expect(page.locator(".mobile-nav")).toHaveCount(0);
    await expect(page.locator(".rail")).toBeVisible();
    await expectNoPageOverflow(page);
    await expectInsideViewport(page, ".composer");
  });

  test("1024: drawer is fully offscreen, opens over a scrim, closes on Escape", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1024, height: 800 });
    await open(page, `#/s/${DONE_ID}/transcript`);
    const sidebar = page.locator(".sidebar");
    const closed = await sidebar.boundingBox();
    expect(closed, "drawer has a box").not.toBeNull();
    expect(
      (closed?.x ?? 0) + (closed?.width ?? 0),
      "closed drawer is fully left",
    ).toBeLessThanOrEqual(1);
    expect(await sidebar.evaluate((element) => (element as HTMLElement).inert)).toBe(true);

    await page.getByRole("button", { name: "Открыть список анализов" }).click();
    await expect(page.locator(".scrim")).toBeVisible();
    await expect
      .poll(async () => (await sidebar.boundingBox())?.x ?? -999, { message: "drawer slides in" })
      .toBeGreaterThanOrEqual(0);
    expect(await sidebar.evaluate((element) => (element as HTMLElement).inert)).toBe(false);

    for (let step = 0; step < 12; step += 1) {
      await page.keyboard.press("Tab");
      const inside = await sidebar.evaluate((element) => element.contains(document.activeElement));
      expect(inside, `Tab ${step + 1} stays inside the drawer`).toBe(true);
    }

    await page.keyboard.press("Escape");
    await expect(page.getByRole("button", { name: "Открыть список анализов" })).toBeFocused();
    await expect
      .poll(
        async () => {
          const box = await sidebar.boundingBox();
          return (box?.x ?? 0) + (box?.width ?? 0);
        },
        { message: "drawer slides out on Escape" },
      )
      .toBeLessThanOrEqual(1);
    expect(await sidebar.evaluate((element) => (element as HTMLElement).inert)).toBe(true);
    await expectNoPageOverflow(page);
  });

  test("768: no clipped filters, no page overflow", async ({ page }) => {
    await page.setViewportSize({ width: 768, height: 900 });
    await open(page);
    await page.getByRole("button", { name: "Открыть список анализов" }).click();
    await expect(page.locator(".scrim")).toBeVisible();
    const filters = page.locator(".filters");
    const box = await filters.boundingBox();
    const scroll = await filters.evaluate((element) => ({
      width: element.scrollWidth,
      client: element.clientWidth,
    }));
    expect(box, "filters box").not.toBeNull();
    expect(scroll.width, "chips wrap instead of scrolling away").toBeLessThanOrEqual(
      scroll.client + 1,
    );
    await expect(page.getByRole("button", { name: "Ошибки" })).toBeVisible();
    await expectNoPageOverflow(page);
  });

  test("390: bottom nav, readable header, composer inside", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await open(page, `#/s/${DONE_ID}/transcript`);
    await expect(page.locator(".rail")).toBeHidden();
    const nav = page.locator(".mobile-nav");
    await expect(nav).toBeVisible();
    // Six destinations plus the "Ещё" overflow button.
    await expect(nav.getByRole("button")).toHaveCount(7);
    // Seven columns at 390px: the bar itself must not overflow and no label
    // may wrap under its icon.
    const fit = await nav.evaluate((element) => ({
      overflow: element.scrollWidth - element.clientWidth,
      wrapped: Array.from(element.querySelectorAll("button > span")).filter(
        (label) => label.getBoundingClientRect().height > 15,
      ).length,
    }));
    expect(fit.overflow, "destinations fit the bar").toBeLessThanOrEqual(1);
    expect(fit.wrapped, "labels stay on one line").toBe(0);
    await expect(page.locator(".main-title")).toContainText("Дифференциальная экспрессия");
    await expectInsideViewport(page, ".main-head");
    await expectInsideViewport(page, ".composer");
    await expectNoPageOverflow(page);

    // The label is mode-dependent ("Запустить воспроизведение" / "…исследование").
    const send = await page.getByRole("button", { name: /^Запустить/ }).boundingBox();
    expect(send, "send button has a box").not.toBeNull();
    expect(send?.width, "send target width").toBeGreaterThanOrEqual(44);
    expect(send?.height, "send target height").toBeGreaterThanOrEqual(44);

    const composerBox = await page.locator(".composer").boundingBox();
    const navBox = await nav.boundingBox();
    expect(
      (navBox?.y ?? 0) - ((composerBox?.y ?? 0) + (composerBox?.height ?? 0)),
      "composer clears the nav",
    ).toBeGreaterThanOrEqual(8);

    await nav.getByRole("button", { name: "Партии" }).click();
    await expect(page.getByRole("heading", { level: 1, name: "Партии" })).toBeVisible();
    await expectNoPageOverflow(page);

    // Экспорт is a destination of its own, not a link hidden inside the inbox.
    await nav.getByRole("button", { name: "Экспорт" }).click();
    await expect(
      page.getByRole("heading", { level: 1, name: "Экспорт результатов" }),
    ).toBeVisible();
    await expectNoPageOverflow(page);
  });

  test("1200: the report header wraps inside the split column", async ({ page }) => {
    await page.setViewportSize({ width: 1200, height: 900 });
    await open(page, `#/s/${DONE_ID}/report`);
    const header = page.locator(".report-header");
    await header.waitFor();
    const metrics = await header.evaluate((element) => {
      const description = element.querySelector<HTMLElement>(".ui-page-description");
      const actions = element.querySelector<HTMLElement>(".report-actions");
      const rect = element.getBoundingClientRect();
      const lineHeight = description
        ? Number.parseFloat(getComputedStyle(description).lineHeight)
        : 0;
      return {
        overflow: element.scrollWidth - element.clientWidth,
        descriptionLines: description
          ? Math.round(description.getBoundingClientRect().height / lineHeight)
          : 0,
        actionsInside: actions ? actions.getBoundingClientRect().right <= rect.right + 1 : false,
      };
    });
    // The split layout narrows the report: the header wraps as a whole, the
    // status phrase never breaks per word, and the actions stay inside.
    expect(metrics.overflow, "header does not overflow").toBeLessThanOrEqual(1);
    expect(metrics.descriptionLines, "Markdown · готов on one line").toBe(1);
    expect(metrics.actionsInside, "actions stay inside the header").toBe(true);
    await expectNoPageOverflow(page);
  });

  test("390: the run brief is never covered by chrome", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await open(page, `#/s/${WAIT_ID}/transcript`);
    const brief = page.locator(".tx-brief");
    await expect(brief).toBeVisible();
    const hits = await brief.evaluate((element) => {
      const rect = element.getBoundingClientRect();
      const points: [number, number][] = [
        [rect.left + 12, rect.top + 12],
        [rect.left + rect.width / 2, rect.top + rect.height / 2],
        [rect.right - 12, rect.top + 12],
      ];
      return points.map(([x, y]) => {
        const hit = document.elementFromPoint(x, y) as HTMLElement | null;
        return { inside: hit ? element.contains(hit) : false, hit: hit?.className ?? null };
      });
    });
    for (const hit of hits) expect(hit, `overlapped by ${hit.hit}`).toMatchObject({ inside: true });
    await expectNoPageOverflow(page);
  });
});
