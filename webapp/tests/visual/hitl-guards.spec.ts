/**
 * Pointer/keyboard parity for irreversible HITL gates (plan #plan-11, T9/T10).
 *
 * A click is as deliberate as a Y press, so neither may send an irreversible
 * decision on the first gesture. The session-wide grant is wider still and
 * needs its own confirmation that says what it does.
 */

import { expect, test, type Page } from "@playwright/test";

import { WAIT_ID, stubApi } from "./support/api";

const HITL_URL = `/#/s/${WAIT_ID}/transcript`;

/** Approve POST bodies sent by the SPA, captured before the stub answers. */
function watchApprovals(page: Page): unknown[] {
  const approvals: unknown[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && new URL(request.url()).pathname.endsWith("/approve")) {
      approvals.push(request.postDataJSON());
    }
  });
  return approvals;
}

test.beforeEach(async ({ page }) => {
  await page.clock.setFixedTime(new Date("2026-10-23T12:00:00Z"));
});

test("an irreversible approve needs a second pointer click", async ({ page }) => {
  const { unhandled } = await stubApi(page, { effectApproval: true });
  const approvals = watchApprovals(page);

  await page.goto(HITL_URL);
  const card = page.locator(".tx-hitl");
  await card.waitFor();
  const approve = card.locator(".tx-btn-primary");
  await expect(approve).toHaveAttribute("data-arming", "true");

  await approve.click();
  await expect(approve, "first click arms, it does not send").toHaveAttribute("data-armed", "true");
  await expect(approve).toContainText("Подтвердить");
  await expect(card.locator(".tx-hitl-keys")).toContainText("Y ещё раз");
  expect(approvals, "first click must not approve").toEqual([]);

  await approve.click();
  await expect.poll(() => approvals.length).toBe(1);
  expect(approvals[0]).toMatchObject({ type: "effect_approval", content: {} });
  expect(unhandled, "every API call must be stubbed").toEqual([]);
});

test("the keyboard Y still arms and confirms an irreversible gate", async ({ page }) => {
  await stubApi(page, { effectApproval: true });
  const approvals = watchApprovals(page);

  await page.goto(HITL_URL);
  const approve = page.locator(".tx-hitl .tx-btn-primary");
  await page.locator(".tx-hitl").waitFor();
  await page.keyboard.press("y");
  await expect(approve).toHaveAttribute("data-armed", "true");
  expect(approvals, "one press must not approve").toEqual([]);

  await page.keyboard.press("y");
  await expect.poll(() => approvals.length).toBe(1);
});

test("the session-wide grant needs a dialog that explains the consequences", async ({ page }) => {
  const { unhandled } = await stubApi(page, { effectApproval: true });
  const approvals = watchApprovals(page);

  await page.goto(HITL_URL);
  const card = page.locator(".tx-hitl");
  await card.waitFor();
  const sessionButton = card.getByRole("button", { name: "На сессию" });
  await expect(sessionButton).toHaveAttribute("aria-haspopup", "dialog");

  await sessionButton.click();
  const dialog = page.getByRole("alertdialog");
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText("до конца сессии");
  expect(approvals, "opening the dialog grants nothing").toEqual([]);
  for (let step = 1; step <= 4; step += 1) {
    await page.keyboard.press("Tab");
    expect(
      await dialog.evaluate((element) => element.contains(document.activeElement)),
      `Tab ${step} stays in the confirmation`,
    ).toBe(true);
  }

  await dialog.getByRole("button", { name: "Отмена" }).click();
  await expect(page.getByRole("alertdialog")).toHaveCount(0);
  expect(approvals, "cancelling grants nothing").toEqual([]);

  await sessionButton.click();
  await page
    .getByRole("alertdialog")
    .getByRole("button", { name: /Подтвердить/ })
    .click();
  await expect.poll(() => approvals.length).toBe(1);
  expect(approvals[0]).toMatchObject({ type: "effect_approval", content: { grant: "session" } });
  expect(unhandled, "every API call must be stubbed").toEqual([]);
});

test("a reversible gate is still approved with one pointer click", async ({ page }) => {
  await stubApi(page);
  const approvals = watchApprovals(page);

  await page.goto(HITL_URL);
  const card = page.locator(".tx-hitl");
  await card.waitFor();
  const approve = card.locator(".tx-btn-primary");
  await expect(approve).not.toHaveAttribute("data-arming", "true");
  await expect(card.locator(".tx-hitl-keys")).not.toContainText("2 нажатия");

  await approve.click();
  await expect.poll(() => approvals.length).toBe(1);
  expect(approvals[0]).toMatchObject({ type: "manual_review", content: {} });
});

test("rejecting still opens the comment step on one click", async ({ page }) => {
  await stubApi(page);
  const rejections: unknown[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && new URL(request.url()).pathname.endsWith("/reject")) {
      rejections.push(request.postDataJSON());
    }
  });

  await page.goto(HITL_URL);
  const card = page.locator(".tx-hitl");
  await card.waitFor();
  await card.getByRole("button", { name: /Отклонить/ }).click();
  await expect(card.locator(".tx-hitl-comment")).toBeVisible();
  expect(rejections, "opening the comment does not reject").toEqual([]);
});
