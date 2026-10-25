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

test("header status chip jumps to a virtualized active stage", async ({ page }) => {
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
  // The old overlay occluded the first transcript block; the jump now lives in
  // the header status chip instead of floating over the log.
  await expect(page.locator(".tx-now")).toHaveCount(0);
  const jump = page.getByRole("button", { name: /Перейти к текущему этапу/ });
  await expect(jump).toBeVisible();
  const scroller = page.locator(".main-body");
  await scroller.evaluate((element) => {
    element.scrollTop = 0;
  });
  await jump.click();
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

test("first paint already uses the stored light theme", async ({ page }) => {
  await page.addInitScript(() => {
    window.localStorage.setItem("loom-theme", "light");
    (window as unknown as { __firstTheme: string | null }).__firstTheme = null;
    requestAnimationFrame(() => {
      const store = window as unknown as { __firstTheme: string | null };
      store.__firstTheme ??= document.documentElement.dataset.theme ?? "unset";
    });
  });
  await page.goto(HASH);
  await page.locator(".tx").waitFor();
  await expect
    .poll(() =>
      page.evaluate(() => (window as unknown as { __firstTheme: string | null }).__firstTheme),
    )
    .toBe("light");
});

test("placeholders meet AA in both themes", async ({ page }) => {
  const measure = () =>
    page.evaluate(() => {
      const parse = (value: string) => {
        const match = /rgba?\(([^)]+)\)/.exec(value);
        if (!match) return null;
        const parts = (match[1] ?? "").split(",").map((item) => Number.parseFloat(item));
        return {
          r: parts[0] ?? 0,
          g: parts[1] ?? 0,
          b: parts[2] ?? 0,
          a: parts[3] ?? 1,
        };
      };
      const luminance = (color: { r: number; g: number; b: number }) => {
        const channel = (value: number) => {
          const v = value / 255;
          return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
        };
        return 0.2126 * channel(color.r) + 0.7152 * channel(color.g) + 0.0722 * channel(color.b);
      };
      const contrast = (
        a: { r: number; g: number; b: number },
        b: { r: number; g: number; b: number },
      ) => {
        const light = Math.max(luminance(a), luminance(b));
        const dark = Math.min(luminance(a), luminance(b));
        return Math.round(((light + 0.05) / (dark + 0.05)) * 100) / 100;
      };
      const background = (element: Element) => {
        let node: Element | null = element;
        while (node) {
          const color = parse(getComputedStyle(node).backgroundColor);
          if (color && color.a > 0.05) return color;
          node = node.parentElement;
        }
        return (
          parse(getComputedStyle(document.body).backgroundColor) ?? { r: 21, g: 21, b: 23, a: 1 }
        );
      };
      return Array.from(document.querySelectorAll("input[placeholder], textarea[placeholder]"))
        .filter((element) => {
          const rect = element.getBoundingClientRect();
          return rect.width > 0 && rect.height > 0;
        })
        .map((element) => {
          const placeholder = getComputedStyle(element, "::placeholder").color;
          const color = parse(placeholder);
          return {
            field: element.getAttribute("placeholder"),
            color: placeholder,
            contrast: color ? contrast(color, background(element)) : 0,
          };
        });
    });

  await page.goto(HASH);
  await page.locator(".composer textarea").waitFor();
  const dark = await measure();
  expect(dark.length, "composer + search placeholders").toBeGreaterThanOrEqual(2);
  for (const field of dark)
    expect(field.contrast, `dark: ${field.field}`).toBeGreaterThanOrEqual(4.5);

  await page.evaluate(() => window.localStorage.setItem("loom-theme", "light"));
  await page.reload();
  await page.locator(".composer textarea").waitFor();
  const light = await measure();
  for (const field of light)
    expect(field.contrast, `light: ${field.field}`).toBeGreaterThanOrEqual(4.5);
});

test("chrome speaks operator language", async ({ page }) => {
  await page.goto(HASH);
  await page.locator(".tx").waitFor();
  await expect(page.getByRole("tab", { name: "Токены" })).toBeVisible();
  const bar = page.locator(".statusbar");
  await expect(bar).toContainText("готово");
  await expect(bar).not.toContainText("loom");
  await expect(bar).not.toContainText("dark");
  await expect(bar).not.toContainText("seq ");
});

test("pipeline type identifier stays on one line", async ({ page }) => {
  await page.goto("/");
  await page.locator("nav.rail").waitFor();
  await page
    .getByRole("navigation", { name: "Основная навигация" })
    .getByRole("button", { name: "Пайплайны" })
    .click();
  const cell = page.locator("td", { hasText: "differential_expression" }).first();
  await expect(cell).toBeVisible();
  const metrics = await cell.locator(".pv-type").evaluate((element) => {
    const style = getComputedStyle(element);
    const rect = element.getBoundingClientRect();
    return {
      height: Math.round(rect.height),
      lineHeight: Number.parseFloat(style.lineHeight),
      title: element.getAttribute("title"),
      text: element.textContent,
    };
  });
  expect(metrics.height, "one line").toBeLessThanOrEqual(Math.ceil(metrics.lineHeight * 1.2));
  expect(metrics.title).toBe(metrics.text);
});

test("HITL heading does not render as a text field", async ({ page }) => {
  await page.goto(`/#/s/${WAIT_ID}/transcript`);
  const title = page.locator(".tx-hitl-title");
  await expect(title).toBeFocused();
  expect(await title.evaluate((element) => getComputedStyle(element).outlineStyle)).toBe("none");
});

test("graph opens at a legible scale with no card text collisions", async ({ page }) => {
  await page.goto(`/#/s/${DONE_ID}/graph`);
  await page.locator(".graph-stage").waitFor();
  const metrics = await page.evaluate(() => {
    const stage = document.querySelector<HTMLElement>(".graph-stage");
    const layer = document.querySelector<HTMLElement>(".graph-layer");
    if (!stage || !layer) return null;
    const stageRect = stage.getBoundingClientRect();
    const matrix = new DOMMatrixReadOnly(getComputedStyle(layer).transform);
    const nodes = [...layer.querySelectorAll<HTMLElement>(".gnode")].map((node) =>
      node.getBoundingClientRect(),
    );
    return {
      scale: matrix.a,
      stage: {
        top: stageRect.top,
        bottom: stageRect.bottom,
        left: stageRect.left,
        right: stageRect.right,
      },
      content: {
        top: Math.min(...nodes.map((rect) => rect.top)),
        bottom: Math.max(...nodes.map((rect) => rect.bottom)),
        left: Math.min(...nodes.map((rect) => rect.left)),
        right: Math.max(...nodes.map((rect) => rect.right)),
      },
    };
  });
  expect(metrics, "graph rendered").not.toBeNull();
  if (!metrics) throw new Error("graph rendered no nodes");
  expect(metrics.scale, "unrounded fit scale").toBeGreaterThanOrEqual(0.95);
  expect(metrics.content.top, "top node inside the stage").toBeGreaterThanOrEqual(
    metrics.stage.top,
  );
  expect(metrics.content.bottom, "bottom node inside the stage").toBeLessThanOrEqual(
    metrics.stage.bottom,
  );
  expect(metrics.content.left, "left node inside the stage").toBeGreaterThanOrEqual(
    metrics.stage.left,
  );
  expect(metrics.content.right, "right node inside the stage").toBeLessThanOrEqual(
    metrics.stage.right,
  );

  const badCards = await page.locator(".gnode").evaluateAll((nodes) =>
    nodes.flatMap((node) => {
      const title = node.querySelector<HTMLElement>(".gnode-title");
      const meta = node.querySelector<HTMLElement>(".gnode-meta");
      if (!title || !meta) return [];
      const range = document.createRange();
      range.selectNodeContents(title);
      const textRect = range.getBoundingClientRect();
      const metaRect = meta.getBoundingClientRect();
      const problems = [];
      if (textRect.bottom > metaRect.top + 0.5) problems.push("line overlaps status");
      if (title.scrollWidth > title.clientWidth + 1) problems.push("ellipsized");
      if (title.scrollHeight > title.clientHeight + 1) problems.push("vertically clipped");
      return problems.length ? [{ label: title.textContent, problems }] : [];
    }),
  );
  expect(badCards, "every graph title fits above its status line").toEqual([]);
});

test("completion translates the verdict and folds cost into details", async ({ page }) => {
  await page.goto(HASH);
  const done = page.locator(".tx-done").last();
  await expect(done).toBeVisible();
  await expect(done.getByText("подтверждено", { exact: false })).toBeVisible();
  await expect(page.locator(".tx").getByText("supported", { exact: false })).toHaveCount(0);
  await expect(done.locator(".tx-done-meta")).not.toContainText("ток.");
  await expect(done.locator(".tx-done-meta")).not.toContainText("CPU");
  const details = done.locator(".tx-done-details");
  await expect(details).toContainText("ток.");
  await details.locator("summary").click();
  await expect(details.locator(".tx-done-details-body")).toBeVisible();
});

test("settings describe connection state in operator language", async ({ page }) => {
  await page.goto(HASH);
  await page.locator(".tx").waitFor();
  await page.getByRole("button", { name: "Настройки" }).click();
  const dialog = page.getByRole("dialog", { name: "Настройки" });
  await expect(dialog.getByRole("button", { name: "Проверить подключение" })).toBeVisible();
  await expect(dialog.getByText("/health", { exact: false })).toHaveCount(0);
  await expect(dialog.locator("dl.settings-facts")).toBeVisible();
});

test("welcome explains the outcome without pipeline jargon", async ({ page }) => {
  await page.goto("/");
  const sub = page.locator(".welcome-sub");
  await expect(sub).toBeVisible();
  await expect(sub).not.toContainText("Nextflow");
  await expect(sub).not.toContainText("пайплайн");
});
