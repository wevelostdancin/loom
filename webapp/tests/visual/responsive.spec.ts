/**
 * Responsive invariants — no pixel baselines, just geometry.
 *
 * The visual suite only covers 1440×900; these checks prove the drawer, the
 * mobile navigation and the composer stay inside the viewport at the widths
 * where the old shell used to leak a 50px strip or collide with the tabs.
 */

import AxeBuilder from "@axe-core/playwright";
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
    // A loaded transcript starts pinned to the end; bring the brief back into
    // view so the geometry check does not race the auto-scroll settle.
    await brief.scrollIntoViewIfNeeded();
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

// #plan-8 / #plan-12 — geometry regressions from the mobile audit. No baselines:
// every assertion is a measurement, so the checks run unchanged on any platform.
test.describe("mobile audit fixes (#plan-8/#plan-12)", () => {
  async function axeViolations(page: Page): Promise<string[]> {
    const results = await new AxeBuilder({ page })
      .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"])
      .analyze();
    return results.violations.map(
      (item) => `${item.id}: ${item.nodes.map((n) => n.target.join(" ")).join(", ")}`,
    );
  }

  for (const width of [320, 390, 430]) {
    test(`#plan-8 ${width}px: inspector toggle clears mobile-nav and is a 44px target`, async ({
      page,
    }) => {
      await page.setViewportSize({ width, height: 844 });
      await open(page, `#/s/${DONE_ID}/transcript`);
      const toggle = page.locator("#inspector-toggle");
      await expect(toggle).toBeVisible();
      await expect(page.locator(".mobile-nav")).toBeVisible();

      const m = await page.evaluate(() => {
        const t = document.querySelector<HTMLElement>("#inspector-toggle")!;
        const n = document.querySelector<HTMLElement>(".mobile-nav")!;
        const tb = t.getBoundingClientRect();
        const nb = n.getBoundingClientRect();
        const hit = document.elementFromPoint(tb.left + tb.width / 2, tb.top + tb.height / 2);
        return {
          width: tb.width,
          height: tb.height,
          gap: nb.top - tb.bottom,
          zToggle: Number(getComputedStyle(t).zIndex),
          zNav: Number(getComputedStyle(n).zIndex),
          hitInside: hit ? t.contains(hit) : false,
          hit: hit?.className ?? null,
        };
      });
      expect(m.width, "toggle width >= 44").toBeGreaterThanOrEqual(44);
      expect(m.height, "toggle height >= 44").toBeGreaterThanOrEqual(44);
      expect(m.gap, "toggle sits above the nav with clearance").toBeGreaterThanOrEqual(8);
      expect(m.zToggle, "toggle paints above the nav").toBeGreaterThan(m.zNav);
      expect(m.hitInside, `toggle is clickable, hit ${m.hit}`).toBe(true);
    });
  }

  test("#plan-8 320px: axe target-size is clean on transcript", async ({ page }) => {
    await page.setViewportSize({ width: 320, height: 568 });
    await open(page, `#/s/${DONE_ID}/transcript`);
    const violations = await axeViolations(page);
    expect(
      violations.filter((item) => item.startsWith("target-size:")),
      "no target-size violations",
    ).toEqual([]);
  });

  test("#plan-12 390px: pipeline registry fits without a horizontal scroll", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await open(page);
    await page.locator(".mobile-nav").getByRole("button", { name: "Пайплайны" }).click();
    const table = page.locator(".pv-table table");
    await expect(table).toBeVisible();
    const scroll = await page.locator(".pv-table .ui-table-scroll").evaluate((el) => ({
      scrollWidth: el.scrollWidth,
      clientWidth: el.clientWidth,
    }));
    expect(scroll.scrollWidth, "registry table fits its container").toBeLessThanOrEqual(
      scroll.clientWidth + 1,
    );
    await expect(table.getByText("rnaseq-de", { exact: false }).first()).toBeVisible();
    await expectNoPageOverflow(page);
  });

  test("#plan-12 390px: cost table fits without a horizontal scroll", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await open(page, `#/s/${DONE_ID}/cost`);
    const table = page.locator(".cost-table table");
    await expect(table).toBeVisible();
    const scroll = await page.locator(".cost-table .ui-table-scroll").evaluate((el) => ({
      scrollWidth: el.scrollWidth,
      clientWidth: el.clientWidth,
    }));
    expect(scroll.scrollWidth, "cost table fits its container").toBeLessThanOrEqual(
      scroll.clientWidth + 1,
    );
    await expect(table.getByText("deepseek", { exact: false }).first()).toBeVisible();
    await expectNoPageOverflow(page);
  });

  for (const width of [320, 390]) {
    test(`#plan-12 ${width}px: report table is readable without a hidden scroll region`, async ({
      page,
    }) => {
      await page.setViewportSize({ width, height: 844 });
      await open(page, `#/s/${DONE_ID}/report`);
      const wrap = page.locator(".report-table-wrap").first();
      await expect(wrap).toBeVisible();
      const scroll = await wrap.evaluate((el) => ({
        scrollWidth: el.scrollWidth,
        clientWidth: el.clientWidth,
      }));
      expect(scroll.scrollWidth, "report table fits its container").toBeLessThanOrEqual(
        scroll.clientWidth + 1,
      );
      await expect(wrap.getByText("Значимых генов")).toBeVisible();
      const violations = await axeViolations(page);
      expect(
        violations.filter((item) => item.startsWith("scrollable-region-focusable:")),
        "no keyboard-inaccessible scroll region",
      ).toEqual([]);
      await expectNoPageOverflow(page);
    });
  }

  for (const width of [320, 390, 430]) {
    test(`#plan-12 ${width}px: composer tools wrap instead of widening the page`, async ({
      page,
    }) => {
      await page.setViewportSize({ width, height: 844 });
      await open(page);
      const tools = page.locator(".composer-tools").first();
      await expect(tools).toBeVisible();
      const m = await page.evaluate(() => {
        const body = document.querySelector<HTMLElement>(".main-body")!;
        const group = document.querySelector<HTMLElement>(".composer-tools-left")!;
        const bar = document.querySelector<HTMLElement>(".composer-tools")!;
        const send = document.querySelector<HTMLElement>(".composer-send")!;
        const textarea = document.querySelector<HTMLElement>(".composer textarea")!;
        return {
          bodyOverflow: body.scrollWidth - body.clientWidth,
          toolsOverflow: bar.scrollWidth - bar.clientWidth,
          groupWidth: group.getBoundingClientRect().width,
          barWidth: bar.getBoundingClientRect().width,
          sendRight: send.getBoundingClientRect().right,
          textareaHeight: textarea.getBoundingClientRect().height,
        };
      });
      expect(m.bodyOverflow, "main-body has no horizontal overflow").toBeLessThanOrEqual(1);
      expect(m.toolsOverflow, "tools bar has no horizontal overflow").toBeLessThanOrEqual(1);
      expect(m.groupWidth, "tool group stays inside the bar").toBeLessThanOrEqual(m.barWidth + 1);
      expect(m.sendRight, "send button stays inside the viewport").toBeLessThanOrEqual(width + 1);
      expect(m.textareaHeight, "input has a visible box").toBeGreaterThanOrEqual(30);
      await expectInsideViewport(page, ".composer");
    });
  }

  for (const hash of ["", `#/s/${DONE_ID}/transcript`]) {
    test(`#plan-12 844x390 landscape: composer and send reachable (${hash || "welcome"})`, async ({
      page,
    }) => {
      await page.setViewportSize({ width: 844, height: 390 });
      await open(page, hash);
      const send = page.locator(".composer-send").first();
      await expect(send).toBeVisible();
      const m = await page.evaluate(() => {
        const send = document.querySelector<HTMLElement>(".composer-send")!;
        const composer = document.querySelector<HTMLElement>(".composer")!;
        const body = document.querySelector<HTMLElement>(".workbench-main .main-body, .main-body")!;
        return {
          sendBottom: send.getBoundingClientRect().bottom,
          composerBottom: composer.getBoundingClientRect().bottom,
          composerTop: composer.getBoundingClientRect().top,
          bodyBottom: body.getBoundingClientRect().bottom,
        };
      });
      expect(m.sendBottom, "send button is on screen").toBeLessThanOrEqual(391);
      expect(m.composerBottom, "composer is on screen").toBeLessThanOrEqual(391);
      // The transcript composer is a sibling after main-body, in flow: it must
      // never sit on top of the reading area. Welcome's composer lives inside
      // main-body, so the check only applies to the session route.
      if (hash)
        expect(m.composerTop, "main-body is not covered").toBeGreaterThanOrEqual(m.bodyBottom - 1);
      await expectNoPageOverflow(page);
    });
  }
});
