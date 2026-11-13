/**
 * Keyboard and pointer interactions that screenshots cannot prove: the
 * command palette, the shortcuts sheet, and the tabs a conversation may open.
 */

import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";

import { CHAT_ID, DONE_ID, EXPLORE_ID, EXPLORE_NO_TOPIC_ID, WAIT_ID, stubApi } from "./support/api";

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
  await input.fill("скиллы");
  await expect(page.getByRole("option", { name: /Скиллы/ })).toBeVisible();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("dialog", { name: "Команды" })).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Скиллы" })).toBeVisible();
});

test("? opens the shortcut sheet and Escape closes it", async ({ page }) => {
  await page.goto(HASH);
  await page.locator(".tx").waitFor();
  await page.keyboard.type("?");
  const dialog = page.getByRole("dialog", { name: "Горячие клавиши" });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByText("Скиллы")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
});

test("a conversation keeps the tokens view and drops the report command", async ({ page }) => {
  await stubApi(page, { conversation: true });
  await page.goto(`/#/s/${CHAT_ID}/transcript`);

  // Tokens are real for a chat (the strip shows them), the report is not.
  await expect(page.getByRole("tab", { name: "Токены" })).toBeVisible();
  await expect(page.getByRole("tab", { name: "Отчёт" })).toHaveCount(0);

  // The palette must not offer a dead end, but must keep the tokens page.
  await page.getByRole("button", { name: "Команды" }).click();
  await expect(page.getByRole("option", { name: /Токены/ })).toBeVisible();
  await expect(page.getByRole("option", { name: /Отчёт/ })).toHaveCount(0);

  await page.getByRole("option", { name: /Токены/ }).click();
  await expect(page.getByRole("heading", { name: "Расход токенов" })).toBeVisible();
});

test("g b sequence navigates to batches", async ({ page }) => {
  await page.goto(HASH);
  await page.locator(".tx").waitFor();
  await page.keyboard.press("g");
  await page.keyboard.press("b");
  await expect(page.getByText("batch-7f21", { exact: false }).first()).toBeVisible();
});

test("skip link focuses main without rewriting the session hash", async ({ page }) => {
  await page.goto(HASH);
  await page.locator(".tx").waitFor();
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
          return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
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
  // The mission strip is the single status surface (the footer duplicated it).
  const strip = page.locator(".main-head .main-sub");
  await expect(strip).toContainText("готово");
  await expect(strip).not.toContainText("loom");
  await expect(strip).not.toContainText("dark");
  await expect(strip).not.toContainText("seq ");
  // The trust chip speaks trust, never the pipeline mode (spec §3.3).
  await expect(strip).toContainText("Без вердикта");
  await expect(strip).not.toContainText("Explore");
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

test("a link shaped like a legacy .btn does not underline on hover", async ({ page }) => {
  await page.goto(HASH);
  await page.locator(".tx").waitFor();

  // `.btn` is the older recipe; an anchor using it must read as a button, not
  // as a link with a second affordance under the cursor.
  const link = page.locator("#probe-btn-link");
  await page.evaluate(() => {
    const anchor = document.createElement("a");
    anchor.id = "probe-btn-link";
    anchor.className = "btn btn-ghost btn-sm";
    anchor.href = "#";
    anchor.textContent = "Экспорт";
    Object.assign(anchor.style, { position: "fixed", top: "8px", left: "8px", zIndex: "9999" });
    document.body.append(anchor);
  });
  await link.hover();

  expect(await link.evaluate((element) => getComputedStyle(element).textDecorationLine)).toBe(
    "none",
  );
});

test("HITL heading does not render as a text field", async ({ page }) => {
  await page.goto(`/#/s/${WAIT_ID}/transcript`);
  const title = page.locator(".tx-hitl-title");
  await expect(title).toBeFocused();
  expect(await title.evaluate((element) => getComputedStyle(element).outlineStyle)).toBe("none");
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
  // The first facts list is the server one; "Обновление" adds its own below.
  await expect(dialog.locator("dl.settings-facts").first()).toBeVisible();
});

test("settings explain an updater that is not configured", async ({ page }) => {
  await page.goto(HASH);
  await page.locator(".tx").waitFor();
  await page.getByRole("button", { name: "Настройки" }).click();
  const dialog = page.getByRole("dialog", { name: "Настройки" });
  const section = dialog.locator("section", { hasText: "Обновление" });

  // The running build is read on open; the fixtures report a docker deployment.
  await expect(section.getByText("Развёртывание")).toBeVisible();
  await expect(section.getByText("Docker-контейнер")).toBeVisible();

  await section.getByRole("button", { name: "Проверить обновления" }).click();
  await expect(section.getByText("Обновление не настроено на сервере.")).toBeVisible();
  // An unsupported server explains the manual path instead of offering a button.
  await expect(section.getByRole("button", { name: "Обновить" })).toHaveCount(0);
});

test("the settings dialog keeps the provider save action in view", async ({ page }) => {
  await page.goto(HASH);
  await page.locator(".tx").waitFor();
  await page.getByRole("button", { name: "Настройки" }).click();
  const dialog = page.getByRole("dialog", { name: "Настройки" });

  // The dialog is taller than its scrollport: the provider's save row sticks
  // to the bottom while its section is being read, and a quiet inset edge says
  // there is more below.
  await dialog.getByLabel("Base URL").scrollIntoViewIfNeeded();
  const save = dialog.getByRole("button", { name: "Сохранить" });
  await expect(save).toBeVisible();
  const geometry = await dialog.evaluate((element) => {
    const button = Array.from(element.querySelectorAll("button")).find(
      (item) => item.textContent?.trim() === "Сохранить",
    );
    const box = element.getBoundingClientRect();
    const buttonBox = button?.getBoundingClientRect();
    return {
      inside: buttonBox ? buttonBox.bottom <= box.bottom + 1 : false,
      shadow: getComputedStyle(element).boxShadow,
    };
  });
  expect(geometry.inside, "save row is inside the dialog").toBe(true);
  expect(geometry.shadow, "scroll shadow marks more content").toContain("inset");
});

test("the welcome status dot follows the data-roots warning", async ({ page }) => {
  // The pilot status is the source of the root count (App.tsx), and the stub
  // reports none: the warning must come from that answer, not from a 404.
  await stubApi(page, { dataRoots: 0 });
  await page.goto("/");
  const status = page.locator(".welcome-status");
  await expect(status).toContainText("каталоги данных не заданы");
  await expect(status.locator(".status-dot")).toHaveAttribute("data-tone", "wait");
});

test("the welcome status dot turns green once a data root is configured", async ({ page }) => {
  // The other half of the same branch: a ready system with a root must not
  // show the warning, and the dot must say the same thing as the sentence.
  await stubApi(page, { dataRoots: 1 });
  await page.goto("/");
  const status = page.locator(".welcome-status");
  await expect(status).toContainText("Система готова: можно начинать");
  await expect(status).not.toContainText("каталоги данных не заданы");
  await expect(status.locator(".status-dot")).toHaveAttribute("data-tone", "run");
  await expect(status.getByText("данные доступны")).toBeVisible();
});

test("the inspector lists the session uploads from the API", async ({ page }) => {
  // `GET /uploads` used to escape the stub (it was not in API_PATH) and 404 on
  // the dev server: the files tab rendered an error and the screenshot froze
  // that state. The fixtures are the contract now.
  await page.goto(HASH);
  await page.locator(".tx").waitFor();
  const files = page.locator("ul.files-list");
  await expect(files.getByText("counts.csv")).toBeVisible();
  await expect(files.getByText("variants.vcf")).toBeVisible();
});

test("the axe gate is not vacuous: an injected violation is reported", async ({ page }) => {
  // The suite asserts "no violations" inline; if the axe wiring silently broke
  // (wrong tags, a stubbed analyze), every screen would pass. One element that
  // is certainly below AA keeps the gate honest.
  await page.goto("/");
  await page.locator(".main-head").waitFor();
  await page.evaluate(() => {
    // A self-contained probe: #777 on #888 is ~1.2:1, far below AA, and it does
    // not depend on the app's own markup or palette.
    const probe = document.createElement("p");
    probe.textContent = "low-contrast probe";
    probe.style.cssText =
      "color:#777777;background:#888888;font-size:16px;position:fixed;top:0;left:0;z-index:9999";
    document.body.appendChild(probe);
  });
  const results = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"])
    .analyze();
  expect(results.violations.map((item) => item.id)).toContain("color-contrast");
});

test("welcome explains the outcome without pipeline jargon", async ({ page }) => {
  await page.goto("/");
  const sub = page.locator(".welcome-sub");
  await expect(sub).toBeVisible();
  await expect(sub).not.toContainText("Nextflow");
  await expect(sub).not.toContainText("пайплайн");
});

test("an unstubbed session leaf is recorded and answered with 404", async ({ page }) => {
  // The stub contract ("every API call must be stubbed"): an unknown leaf is
  // a fixture gap — it must fail loudly, not answer 200 with silent junk.
  const { unhandled } = await stubApi(page);
  await page.goto(HASH);

  const status = await page.evaluate(
    (id) => fetch(`/sessions/${id}/nonleaf`).then((response) => response.status),
    DONE_ID,
  );

  expect(status).toBe(404);
  expect(unhandled).toEqual([`GET /sessions/${DONE_ID}/nonleaf`]);
});

test("flow controls of a running drive queue a steer inline", async ({ page }) => {
  const { unhandled } = await stubApi(page, { status: "running" });
  await page.goto(`/#/s/${DONE_ID}/transcript`);

  // The controls exist only while the drive runs (spec §1.2).
  const composer = page.locator(".composer textarea");
  await composer.waitFor();
  await expect(page.getByRole("button", { name: "Пауза" })).toBeVisible();
  const rewind = page.getByRole("button", { name: "Вернуться к сообщению" });
  await expect(rewind).toBeVisible();

  await composer.fill("считай только образец S1");
  await page.getByRole("button", { name: "Отправить в очередь" }).click();

  // Inline feedback at the point of action: the quiet counter, never a toast.
  await expect(page.locator(".composer-hint", { hasText: "1 в очереди" })).toBeVisible();
  await expect(page.locator(".toasts")).toHaveCount(0);

  await page.getByRole("button", { name: "Пауза" }).click();
  await expect(page.locator(".toasts")).toHaveCount(0);

  // Rewind confirms inline with a second click (no modal).
  await rewind.click();
  await page.getByRole("button", { name: "Подтвердите возврат" }).click();
  await expect(page.locator(".toasts")).toHaveCount(0);

  expect(unhandled, "every API call must be stubbed").toEqual([]);
});

test("a paused drive resumes from the composer", async ({ page }) => {
  const { unhandled } = await stubApi(page, { status: "paused" });
  await page.goto(`/#/s/${DONE_ID}/transcript`);

  await page.locator(".composer").getByRole("button", { name: "Продолжить" }).click();

  // The local status flips at once; the next step reopens the steer channel.
  await expect(page.getByRole("button", { name: "Отправить в очередь" })).toBeVisible();
  await expect(page.locator(".toasts")).toHaveCount(0);
  expect(unhandled, "every API call must be stubbed").toEqual([]);
});

test("password login sends the form and opens the shell", async ({ page }) => {
  const { unhandled } = await stubApi(page, { authenticated: false });
  let posted: unknown = null;
  await page.route("**/auth/login", async (route) => {
    posted = route.request().postDataJSON();
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ ok: true, open_mode: false }),
    });
  });

  await page.goto("/");
  await page.getByLabel("Имя пользователя").fill("operator");
  await page.getByLabel("Пароль").fill("s3cret");
  await page.getByLabel("Запомнить меня").check();
  await page.getByRole("button", { name: "Войти" }).click();

  await expect(page.locator(".welcome")).toBeVisible();
  expect(posted).toEqual({ username: "operator", password: "s3cret", remember: true });
  expect(unhandled, "every API call must be stubbed").toEqual([]);
});

test("an empty login form reports the first missing field inline", async ({ page }) => {
  await stubApi(page, { authenticated: false });
  await page.goto("/");
  await page.getByRole("button", { name: "Войти" }).click();
  await expect(page.locator('[role="alert"]')).toHaveText("Введите имя пользователя.");
});

test("the sign-in controls are finger-sized", async ({ page }) => {
  await stubApi(page, { authenticated: false });
  await page.goto("/");
  await expect(page.locator(".login-card")).toBeVisible();

  for (const label of ["Имя пользователя", "Пароль"]) {
    const box = await page.getByLabel(label).boundingBox();
    expect(box?.height ?? 0, `${label} is a 44px touch target`).toBeGreaterThanOrEqual(44);
  }
  const remember = await page.locator(".login-remember").boundingBox();
  expect(remember?.height ?? 0, "remember-me row is 44px").toBeGreaterThanOrEqual(44);
  const submit = await page.getByRole("button", { name: "Войти" }).boundingBox();
  expect(submit?.height ?? 0, "sign-in button is 44px").toBeGreaterThanOrEqual(44);
});

test("loopback open mode enters the shell without a password", async ({ page }) => {
  const { unhandled } = await stubApi(page, { authenticated: false, openMode: true });
  let probes = 0;
  page.on("request", (request) => {
    if (new URL(request.url()).pathname === "/auth/me") probes += 1;
  });
  await page.goto("/");
  await expect(page.locator(".login-card")).toContainText("доступ открыт, вход не требуется");
  await expect(page.locator('.login-card input[type="password"]')).toHaveCount(0);

  const beforeContinue = probes;
  await page.getByRole("button", { name: "Продолжить" }).click();

  // A reload would re-ask `/auth/me` and land on this same card forever.
  await expect(page.locator(".welcome")).toBeVisible();
  expect(probes, "continuing must not re-probe /auth/me").toBe(beforeContinue);
  expect(unhandled, "every API call must be stubbed").toEqual([]);
});

test("a loopback server that already trusts the request skips the card", async ({ page }) => {
  // Task 3 may answer `authenticated: true` in open mode as well; both shapes
  // must open the shell, so neither branch is dead.
  const { unhandled } = await stubApi(page, { authenticated: true, openMode: true });
  await page.goto("/");
  await expect(page.locator(".welcome")).toBeVisible();
  await expect(page.locator(".login-card")).toHaveCount(0);
  expect(unhandled, "every API call must be stubbed").toEqual([]);
});

test("the first-run card creates the account and opens the shell", async ({ page }) => {
  const { unhandled } = await stubApi(page, { authenticated: false, setupRequired: true });
  const posted: unknown[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && new URL(request.url()).pathname === "/auth/setup") {
      posted.push(request.postDataJSON());
    }
  });

  await page.goto("/");
  await expect(page.locator(".login-card")).toContainText("Создать аккаунт");
  await page.getByLabel("Имя пользователя").fill("operator");
  await page.getByLabel("Пароль", { exact: true }).fill("s3cret-pass");
  await page.getByLabel("Повторите пароль").fill("s3cret-pass");
  await page.getByRole("button", { name: "Создать аккаунт" }).click();

  // No reload: the store marks the session authenticated and loads the shell.
  await expect(page.locator(".welcome")).toBeVisible();
  expect(posted).toEqual([{ username: "operator", password: "s3cret-pass" }]);
  expect(unhandled, "every API call must be stubbed").toEqual([]);
});

test("the first-run card refuses a short or mismatched password locally", async ({ page }) => {
  const { unhandled } = await stubApi(page, { authenticated: false, setupRequired: true });
  let posts = 0;
  page.on("request", (request) => {
    if (request.method() === "POST" && new URL(request.url()).pathname === "/auth/setup")
      posts += 1;
  });

  await page.goto("/");
  await page.getByLabel("Имя пользователя").fill("operator");
  await page.getByLabel("Пароль", { exact: true }).fill("short");
  await page.getByLabel("Повторите пароль").fill("short");
  await page.getByRole("button", { name: "Создать аккаунт" }).click();
  await expect(page.locator('[role="alert"]')).toContainText("не короче 8 символов");

  await page.getByLabel("Пароль", { exact: true }).fill("s3cret-pass");
  await page.getByLabel("Повторите пароль").fill("s3cret-pas");
  await page.getByRole("button", { name: "Создать аккаунт" }).click();
  await expect(page.locator('[role="alert"]')).toContainText("Пароли не совпадают");

  // The form reports both before the round trip: nothing was created.
  expect(posts).toBe(0);
  expect(unhandled, "every API call must be stubbed").toEqual([]);
});

test("open mode sets the first password from the settings dialog", async ({ page }) => {
  const { unhandled } = await stubApi(page, { authenticated: false, openMode: true });
  const posted: unknown[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && new URL(request.url()).pathname === "/auth/setup") {
      posted.push(request.postDataJSON());
    }
  });

  await page.goto("/");
  await page.getByRole("button", { name: "Продолжить" }).click();
  await expect(page.locator(".welcome")).toBeVisible();

  await page.getByRole("button", { name: "Настройки" }).click();
  const dialog = page.getByRole("dialog", { name: "Настройки" });
  await dialog.getByLabel("Имя пользователя").fill("operator");
  await dialog.getByLabel("Новый пароль", { exact: true }).fill("s3cret-pass");
  await dialog.getByLabel("Повторите новый пароль").fill("s3cret-pass");
  await dialog.getByRole("button", { name: "Задать пароль" }).click();

  await expect(dialog.getByText("Пароль задан", { exact: false })).toBeVisible();
  // The account exists now, so the same section becomes the change form (the
  // store re-probed /auth/me after the setup call).
  await expect(dialog.getByLabel("Текущий пароль")).toBeVisible();
  expect(posted).toEqual([{ username: "operator", password: "s3cret-pass" }]);
  expect(unhandled, "every API call must be stubbed").toEqual([]);
});

test("the data picker is a real modal: focus moves in, Tab stays, Escape restores", async ({
  page,
}) => {
  // The dialog declared aria-modal but never moved the focus: the keyboard
  // walked the background the screen reader had been told was inert.
  await stubApi(page, { dataRoots: 1 });
  await page.goto("/");
  const trigger = page.locator(".composer").getByRole("button", { name: "Данные", exact: true });
  await trigger.click();
  const dialog = page.getByRole("dialog", { name: "Выбор данных" });
  await dialog.waitFor();

  const inside = () =>
    page.evaluate(() => document.activeElement?.closest('[role="dialog"]') !== null);
  expect(await inside(), "focus moves into the dialog on open").toBe(true);

  for (let step = 1; step <= 10; step += 1) {
    await page.keyboard.press("Tab");
    expect(await inside(), `Tab ${step} stays inside the modal`).toBe(true);
  }

  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
  await expect(trigger).toBeFocused();
});

test("an irreversible gate needs a second Y press", async ({ page }) => {
  // One unmodified letter used to approve a tool that deletes run artifacts:
  // the first press now arms the decision, the second one sends it.
  const { unhandled } = await stubApi(page, { effectApproval: true });
  const approvals: unknown[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && new URL(request.url()).pathname.endsWith("/approve")) {
      approvals.push(request.postDataJSON());
    }
  });

  await page.goto(`/#/s/${WAIT_ID}/transcript`);
  const card = page.locator(".tx-hitl");
  await card.waitFor();
  await expect(card.getByText("Подтвердить действие инструмента")).toBeVisible();
  await expect(card.locator(".tx-hitl-keys")).toContainText("(2 нажатия)");

  await page.keyboard.press("y");
  await expect(card.locator(".tx-hitl-keys")).toContainText("Y ещё раз");
  expect(approvals, "one press must not approve").toEqual([]);

  await page.keyboard.press("y");
  await expect.poll(() => approvals.length).toBe(1);
  expect(unhandled, "every API call must be stubbed").toEqual([]);
});

test("a reversible gate still approves with one Y press", async ({ page }) => {
  // The confirmation is reserved for irreversible gates: a manual review must
  // not get slower for the operator.
  await stubApi(page);
  const approvals: unknown[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && new URL(request.url()).pathname.endsWith("/approve")) {
      approvals.push(request.postDataJSON());
    }
  });
  await page.goto(`/#/s/${WAIT_ID}/transcript`);
  const card = page.locator(".tx-hitl");
  await card.waitFor();
  await expect(card.locator(".tx-hitl-keys")).not.toContainText("2 нажатия");
  await page.keyboard.press("y");
  await expect.poll(() => approvals.length).toBe(1);
});

test("the hitl toggle patches the open session and stays a touch target", async ({ page }) => {
  const { unhandled } = await stubApi(page);
  const patched: unknown[] = [];
  page.on("request", (request) => {
    if (request.method() === "PATCH" && request.url().endsWith("/hitl")) {
      patched.push(request.postDataJSON());
    }
  });
  await page.goto(HASH);
  await page.locator(".composer textarea").waitFor();

  const group = page.getByRole("group", { name: "Подтверждение шагов" });
  await expect(group.getByRole("button", { name: "Сам" })).toHaveAttribute("aria-pressed", "true");
  await group.getByRole("button", { name: "По шагам" }).click();
  await expect(group.getByRole("button", { name: "По шагам" })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  await expect.poll(() => patched.length, { message: "one PATCH" }).toBe(1);
  expect(patched[0]).toEqual({ profile: "manual" });

  // The control keeps its compact size; the hit zone is --loom-touch tall.
  const box = await group.getByRole("button", { name: "По шагам" }).boundingBox();
  expect(box, "toggle has a box").not.toBeNull();
  if (!box) return;
  const hit = await page.evaluate(
    ({ x, y }) => document.elementFromPoint(x, y)?.closest(".hitl-toggle") !== null,
    { x: box.x + box.width / 2, y: box.y - 8 },
  );
  expect(hit, "9px above the control still hits the toggle").toBe(true);
  expect(box.height + 18, "44px touch target").toBeGreaterThanOrEqual(44);
  expect(unhandled, "every API call must be stubbed").toEqual([]);
});

test("the welcome composer starts in Auto", async ({ page }) => {
  const { unhandled } = await stubApi(page);
  await page.goto("/");
  await expect(page.getByRole("heading", { name: "Что проанализируем?" })).toBeVisible();

  // Typing works with zero extra clicks: the composer is already on screen.
  await expect(page.getByRole("textbox", { name: "Текст задачи" })).toBeVisible();
  const modes = page.getByRole("group", { name: "Режим запуска" });
  await expect(modes.getByRole("button", { name: "Auto" })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByRole("group", { name: "Подтверждение шагов" })).toBeVisible();

  expect(unhandled, "every API call must be stubbed").toEqual([]);
});

test("choosing Explore in the composer sends an explore session with its topic", async ({
  page,
}) => {
  const { unhandled } = await stubApi(page);
  const posted: { url: string; body: unknown }[] = [];
  page.on("request", (request) => {
    if (request.method() !== "POST") return;
    const url = new URL(request.url()).pathname;
    if (url === "/sessions" || url.endsWith("/topic")) {
      posted.push({ url, body: request.postDataJSON() });
    }
  });
  await page.goto("/");

  // The mode is chosen in the composer bar; Explore swaps the HITL toggle for
  // the topic select (spec §3.1, §4.1).
  const modes = page.getByRole("group", { name: "Режим запуска" });
  await modes.getByRole("button", { name: "Explore" }).click();
  await expect(page.getByRole("group", { name: "Подтверждение шагов" })).toHaveCount(0);
  await page.getByRole("combobox", { name: "Тема исследования" }).selectOption("topic-1");
  await page.getByRole("textbox", { name: "Текст задачи" }).fill("Найти статьи о солевом стрессе");
  await page.getByRole("button", { name: "Запустить" }).click();

  await expect.poll(() => posted.length, { message: "session + topic" }).toBe(2);
  expect(posted[0]?.body).toMatchObject({
    task_text: "Найти статьи о солевом стрессе",
    agent_mode: "explore",
  });
  expect(posted[1]).toEqual({ url: `/sessions/${DONE_ID}/topic`, body: { topic_id: "topic-1" } });
  expect(unhandled, "every API call must be stubbed").toEqual([]);
});

test("an explore session opens the research panes", async ({ page }) => {
  const { unhandled } = await stubApi(page, { explore: true });
  await page.goto(`/#/s/${EXPLORE_ID}/transcript`);
  await page.locator(".tx").waitFor();

  for (const name of ["Корпус", "Гипотезы", "Артефакты", "Журнал", "Отчёт"]) {
    await expect(page.getByRole("tab", { name })).toBeVisible();
  }
  // The run panes belong to an Auto session; the research report replaces them.
  await expect(page.getByRole("tab", { name: "Токены" })).toHaveCount(0);

  await page.getByRole("tab", { name: "Корпус" }).click();
  const pane = page.locator(".esp");
  await expect(pane).toContainText("PMID 37123456");
  await expect(pane).toContainText("section:Results#p2");
  await expect(pane).toContainText("runs/demo-explore-0006/scripts/deseq_salt.py");

  // Split research workbench (spec §4.2): the transcript and the composer stay
  // mounted on the left for every pane; the pane is the right column.
  await expect(page.locator(".workbench-research")).toBeVisible();
  await expect(page.locator(".workbench-main .tx")).toBeVisible();
  await expect(page.locator(".workbench-main .composer textarea")).toBeVisible();

  await page.getByRole("tab", { name: "Гипотезы" }).click();
  await expect(pane).toContainText("подтверждена");
  await expect(pane).toContainText("открыта");
  // The audit trail of a claim is on its card, and the critic badge comes from
  // the session fact (`critic_review.reviewed`).
  await expect(pane).toContainText("test=Welch t-test");
  await expect(pane).toContainText("padj=0.004");
  await expect(pane).toContainText("Конфаундеры: партия, время сбора");
  await expect(pane).toContainText("Негативный контроль");
  await expect(pane).toContainText("проверено критиком");
  await expect(pane).toContainText("c-claim-1");

  // The research cards and the split layout must be axe-clean, not just the
  // Auto screens the screenshot suite covers.
  const axe = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag22aa"]).analyze();
  expect(axe.violations).toEqual([]);

  // The journal speaks operator language, never the raw SSE kind.
  await page.getByRole("tab", { name: "Журнал" }).click();
  await expect(pane).toContainText("Инструмент · corpus_add");
  await expect(pane).not.toContainText("agent_step");

  await page.getByRole("tab", { name: "Отчёт" }).click();
  await expect(page.locator(".esp-report")).toContainText("Синтез");
  await expect(page.locator(".esp-report")).toContainText("PMID 37123456");
  expect(unhandled, "every API call must be stubbed").toEqual([]);
});

test("an explore session without a topic reads its own corpus", async ({ page }) => {
  const { unhandled } = await stubApi(page, { exploreNoTopic: true });
  await page.goto(`/#/s/${EXPLORE_NO_TOPIC_ID}/corpus`);
  const pane = page.locator(".esp");
  await expect(pane).toBeVisible();

  // No blocking "not linked to a topic" state: the session's own corpus is
  // shown with a quiet note (spec §4.2).
  await expect(pane).toContainText("Сессия без темы · показан корпус текущей сессии");
  await expect(pane).toContainText("Собственный корпус сессии без темы");
  await expect(pane).not.toContainText("не привязана к теме");
  await expect(page.locator(".workbench-main .tx")).toBeVisible();
  expect(unhandled, "every API call must be stubbed").toEqual([]);
});

test("an explore session opened on the tokens view shows the chat, not a blank panel", async ({
  page,
}) => {
  const { unhandled } = await stubApi(page, { explore: true });
  await page.goto(`/#/s/${EXPLORE_ID}/cost`);

  // The cost view is an Auto-session pane (spec §4.2): a deep link or a tab
  // carried over from an analysis must fall back to the transcript instead of
  // leaving the content column empty with no active chip.
  await expect(page.locator(".tx")).toBeVisible();
  await expect(page.getByRole("tab", { name: "Ход" })).toHaveAttribute("aria-selected", "true");
  await expect(page.getByRole("tab", { name: "Токены" })).toHaveCount(0);
  expect(unhandled, "every API call must be stubbed").toEqual([]);
});
