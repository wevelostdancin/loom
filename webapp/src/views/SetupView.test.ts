import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { SetupView, setupPayload, setupValidationError } from "./SetupView";

function render(): string {
  return renderToStaticMarkup(createElement(SetupView, { onSubmit: async () => null }));
}

describe("setupPayload", () => {
  it("sends the trimmed user name and the password as typed", () => {
    expect(setupPayload({ username: "  alice ", password: " s3cret-pass " })).toEqual({
      username: "alice",
      password: " s3cret-pass ",
    });
  });
});

describe("setupValidationError", () => {
  const repeat = "s3cret-pass";

  it("asks for the user name first when the form is empty", () => {
    expect(setupValidationError({ username: "", password: "", repeat: "" })).toBe(
      "Введите имя пользователя.",
    );
  });

  it("treats a whitespace-only user name as empty", () => {
    expect(setupValidationError({ username: "   ", password: "s3cret-pass", repeat })).toBe(
      "Введите имя пользователя.",
    );
  });

  it("asks for a password when only the user name is filled", () => {
    expect(setupValidationError({ username: "alice", password: "", repeat: "" })).toBe(
      "Введите пароль.",
    );
  });

  it("enforces the 8-character rule before the round trip", () => {
    expect(
      setupValidationError({ username: "alice", password: "1234567", repeat: "1234567" }),
    ).toBe("Пароль должен быть не короче 8 символов.");
  });

  it("reports a repeat that differs from the password", () => {
    expect(
      setupValidationError({ username: "alice", password: "s3cret-pass", repeat: "s3cret-pas" }),
    ).toBe("Пароли не совпадают.");
  });

  it("accepts a complete form", () => {
    expect(setupValidationError({ username: "alice", password: "s3cret-pass", repeat })).toBeNull();
  });
});

describe("SetupView", () => {
  it("renders the first-run card instead of the sign-in card", () => {
    const html = render();
    expect(html).toContain("Создать аккаунт");
    expect(html).toContain("Имя пользователя");
    expect(html).toContain("Повторите пароль");
    expect(html).toContain("<form");
  });

  it("asks for the password twice and explains the 8-character floor", () => {
    const html = render();
    expect(html.match(/type="password"/g)?.length).toBe(2);
    expect(html.match(/autoComplete="new-password"/g)?.length).toBe(2);
    expect(html).toContain("Не короче 8 символов.");
    expect(html).toContain('autoComplete="username"');
  });

  it("never mentions a token: the account is created in the browser", () => {
    const html = render().toLowerCase();
    expect(html).not.toContain("токен");
    expect(html).not.toContain("token");
    expect(html).not.toContain("set-password");
  });

  it("starts without an inline error", () => {
    expect(render()).not.toContain('role="alert"');
  });
});
