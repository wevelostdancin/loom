/**
 * Command palette modal contract (audit A1/A3): focus containment, a
 * document-level Escape, and inert background that recovers on close.
 */

import { expect, test, type Locator, type Page } from "@playwright/test";

import { DONE_ID, stubApi } from "./support/api";

const HASH = `/#/s/${DONE_ID}/transcript`;
const PALETTE = "Команды";

type InertState = {
  rail: boolean | null;
  sidebar: boolean | null;
  main: boolean | null;
  mobileNav: boolean | null;
};

function inertState(page: Page): Promise<InertState> {
  return page.evaluate(() => {
    // Read the IDL property, not the attribute: React can leave
    // inert="false" on an element after a modal closes, which is semantically
    // not inert. The attribute check made the initial and restored states
    // depend on whether the first render had run yet.
    const flag = (selector: string) => {
      const element = document.querySelector(selector) as HTMLElement | null;
      return element ? element.inert : null;
    };
    return {
      rail: flag(".rail"),
      sidebar: flag(".sidebar"),
      main: flag(".main"),
      mobileNav: flag(".mobile-nav"),
    };
  });
}

function focusInside(dialog: Locator): Promise<boolean> {
  return dialog.evaluate((element) => element.contains(document.activeElement));
}

test.beforeEach(async ({ page }) => {
  await page.clock.setFixedTime(new Date("2026-10-23T12:00:00Z"));
  await stubApi(page);
});

test("palette keeps Tab and Shift+Tab inside the dialog", async ({ page }) => {
  await page.goto(HASH);
  await page.getByRole("button", { name: PALETTE }).click();
  const dialog = page.getByRole("dialog", { name: PALETTE });
  await expect(dialog).toBeVisible();
  expect(await focusInside(dialog), "focus starts inside the dialog").toBe(true);

  // Options are tabIndex=-1: a trap that counts them as tabbables lets Tab
  // walk out through the background (audit 08-04).
  for (let step = 1; step <= 6; step += 1) {
    await page.keyboard.press("Tab");
    expect(await focusInside(dialog), `Tab ${step} stays inside`).toBe(true);
  }
  for (let step = 1; step <= 6; step += 1) {
    await page.keyboard.press("Shift+Tab");
    expect(await focusInside(dialog), `Shift+Tab ${step} stays inside`).toBe(true);
  }
});

test("Escape closes the palette from a background element and restores focus", async ({ page }) => {
  await page.goto(HASH);
  const trigger = page.getByRole("button", { name: PALETTE });
  await trigger.click();
  const dialog = page.getByRole("dialog", { name: PALETTE });
  await expect(dialog).toBeVisible();

  // Bubbling from outside the dialog proves the listener lives on document,
  // not only on the dialog subtree (the global esc hotkey is disabled while
  // the palette is open).
  await page.evaluate(() => {
    document
      .querySelector(".rail")
      ?.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
  });
  await expect(dialog).toHaveCount(0);
  await expect(trigger).toBeFocused();
});

test("an IME-composing Escape does not close the palette", async ({ page }) => {
  await page.goto(HASH);
  await page.getByRole("button", { name: PALETTE }).click();
  const dialog = page.getByRole("dialog", { name: PALETTE });
  await expect(dialog).toBeVisible();
  await page.evaluate(() => {
    document.activeElement?.dispatchEvent(
      new KeyboardEvent("keydown", { key: "Escape", bubbles: true, isComposing: true }),
    );
  });
  await expect(dialog).toBeVisible();
});

test("background is inert while the palette is open and restored after Escape", async ({
  page,
}) => {
  await page.goto(HASH);
  // Wait for the shell to mount before snapshotting the baseline: otherwise a
  // slow first render records `null` for every landmark and the restore check
  // compares against the wrong state.
  await expect(page.locator(".rail")).toBeVisible();
  await expect(page.locator(".sidebar")).toBeVisible();
  await expect(page.locator(".main")).toBeVisible();
  const before = await inertState(page);
  await page.getByRole("button", { name: PALETTE }).click();
  const dialog = page.getByRole("dialog", { name: PALETTE });
  await expect(dialog).toBeVisible();
  expect(await inertState(page)).toEqual({
    rail: true,
    sidebar: true,
    main: true,
    mobileNav: null,
  });

  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
  expect(await inertState(page)).toEqual(before);
});

test("an open mobile sidebar keeps its modal inert state after the palette closes", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(HASH);
  await page.getByRole("button", { name: "Открыть список анализов" }).click();
  await expect(page.locator(".sidebar")).toBeVisible();
  const before = await inertState(page);
  expect(before).toEqual({ rail: true, sidebar: false, main: true, mobileNav: false });

  await page.keyboard.press("Control+k");
  const dialog = page.getByRole("dialog", { name: PALETTE });
  await expect(dialog).toBeVisible();
  expect(await inertState(page)).toEqual({
    rail: true,
    sidebar: true,
    main: true,
    mobileNav: true,
  });

  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
  expect(await inertState(page)).toEqual(before);
});
