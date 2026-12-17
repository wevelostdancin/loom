/**
 * #plan-15: one button recipe in the runtime, not three parallel ones.
 *
 * The compact 28/32px box must stay intact (that is what keeps the toolbar and
 * the report header dense), while the invisible ::after target grows to
 * --loom-touch (44px). Keyboard focus and :active are checked on real rendered
 * controls, so a CSS rule that only exists on paper cannot pass.
 */

import { expect, type Locator, test } from "@playwright/test";

import { DONE_ID, stubApi } from "./support/api";

const REPORT_HASH = `/#/s/${DONE_ID}/report`;
const TRANSCRIPT_HASH = `/#/s/${DONE_ID}/transcript`;

test.beforeEach(async ({ page }) => {
  await stubApi(page);
});

/** Geometry of the invisible hit zone and of the visible box. */
async function hitZone(element: Locator) {
  await expect(element).toBeVisible();
  return element.evaluate((target) => {
    const after = getComputedStyle(target, "::after");
    const box = target.getBoundingClientRect();
    return {
      content: after.content,
      position: after.position,
      width: Number.parseFloat(after.width),
      height: Number.parseFloat(after.height),
      visualHeight: box.height,
      className: target.className,
    };
  });
}

test("#plan-15 Button keeps its compact box and grows a 44px hit zone", async ({ page }) => {
  await page.goto(REPORT_HASH);
  const target = await hitZone(page.locator("button.ui-btn").first());

  expect(target.content).toBe('""');
  expect(target.position).toBe("absolute");
  expect(target.width).toBeGreaterThanOrEqual(44);
  expect(target.height).toBeGreaterThanOrEqual(44);
  expect(target.visualHeight, "visual size is unchanged").toBeLessThan(44);
});

test("#plan-15 header chrome uses IconButton with the same hit zone", async ({ page }) => {
  await page.goto(TRANSCRIPT_HASH);
  const palette = await hitZone(page.getByRole("button", { name: "Команды" }));
  const refresh = await hitZone(page.getByRole("button", { name: "Обновить" }).first());

  for (const target of [palette, refresh]) {
    expect(target.className).toContain("ui-icon-btn");
    expect(target.content).toBe('""');
    expect(target.width).toBeGreaterThanOrEqual(44);
    expect(target.height).toBeGreaterThanOrEqual(44);
    expect(target.visualHeight).toBeLessThan(44);
  }
});

test("#plan-15 migrated Sidebar actions use the shared button recipe", async ({ page }) => {
  await page.goto(TRANSCRIPT_HASH);
  const newAnalysis = await hitZone(page.getByRole("button", { name: "Новый анализ" }));

  expect(newAnalysis.className).toContain("ui-btn-primary");
  expect(newAnalysis.height).toBeGreaterThanOrEqual(44);
});

test("#plan-15 kit controls show a visible focus ring on keyboard focus", async ({ page }) => {
  await page.goto(REPORT_HASH);
  await page.locator(".report-md").waitFor();

  for (let step = 0; step < 40; step += 1) {
    await page.keyboard.press("Tab");
    const probe = await page.evaluate(() => {
      const element = document.activeElement as HTMLElement | null;
      if (!element) return null;
      const style = getComputedStyle(element);
      return {
        className: element.className,
        focusVisible: element.matches(":focus-visible"),
        outlineStyle: style.outlineStyle,
        outlineWidth: Number.parseFloat(style.outlineWidth),
        outlineOffset: style.outlineOffset,
      };
    });
    if (!probe) continue;
    if (!probe.className.includes("ui-btn") && !probe.className.includes("ui-icon-btn")) continue;

    expect(probe.focusVisible, `${probe.className} is keyboard-focused`).toBe(true);
    expect(probe.outlineStyle).toBe("solid");
    expect(probe.outlineWidth).toBeGreaterThanOrEqual(2);
    expect(probe.outlineOffset).toBe("2px");
    return;
  }

  throw new Error("no kit control was reachable by Tab");
});

test("#plan-15 kit buttons have a pressed state", async ({ page }) => {
  await page.goto(REPORT_HASH);
  const button = page.locator("button.ui-btn", { hasText: "Обновить" }).first();
  await expect(button).toBeVisible();
  const box = await button.boundingBox();
  expect(box).not.toBeNull();

  await page.mouse.move(box!.x + box!.width / 2, box!.y + box!.height / 2);
  await page.mouse.down();
  const transform = await button.evaluate((element) => getComputedStyle(element).transform);
  await page.mouse.up();

  expect(transform, "the pressed control is nudged").not.toBe("none");
});
