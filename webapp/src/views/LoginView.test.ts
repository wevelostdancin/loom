import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { LoginView, loginPayload, loginValidationError } from "./LoginView";

const submit = async () => true;
const noop = () => {};

function render(props: { openMode?: boolean; error?: string | null } = {}): string {
  return renderToStaticMarkup(
    createElement(LoginView, {
      openMode: props.openMode ?? false,
      error: props.error ?? null,
      onSubmit: submit,
      onContinue: noop,
    }),
  );
}

describe("loginValidationError", () => {
  it("asks for the user name first when the form is empty", () => {
    expect(loginValidationError({ username: "", password: "" })).toBe("Введите имя пользователя.");
  });

  it("treats a whitespace-only user name as empty", () => {
    expect(loginValidationError({ username: "   ", password: "s3cret" })).toBe(
      "Введите имя пользователя.",
    );
  });

  it("asks for the password when only the user name is filled", () => {
    expect(loginValidationError({ username: "alice", password: "" })).toBe("Введите пароль.");
  });

  it("accepts a filled form", () => {
    expect(loginValidationError({ username: "alice", password: "s3cret" })).toBeNull();
  });
});

describe("loginPayload", () => {
  it("sends username, password and remember, trimming only the user name", () => {
    expect(loginPayload({ username: "  alice ", password: " s3cret ", remember: true })).toEqual({
      username: "alice",
      password: " s3cret ",
      remember: true,
    });
  });
});

describe("LoginView", () => {
  it("asks for a user name and a password, with a remember-me checkbox", () => {
    const html = render();
    expect(html).toContain("Имя пользователя");
    expect(html).toContain("Пароль");
    expect(html).toContain("Запомнить меня");
    expect(html).toContain("Войти");
    expect(html).toContain('type="checkbox"');
    expect(html).toContain('type="password"');
    expect(html).toContain('autoComplete="username"');
    expect(html).toContain('autoComplete="current-password"');
  });

  it("never mentions a token", () => {
    const html = render().toLowerCase();
    expect(html).not.toContain("токен");
    expect(html).not.toContain("token");
  });

  it("shows a rejected sign-in inline, without saying which field was wrong", () => {
    const html = render({ error: "Неверные имя пользователя или пароль" });
    expect(html).toContain('role="alert"');
    expect(html).toContain("Неверные имя пользователя или пароль");
    expect(html.toLowerCase()).not.toContain("пользователь не найден");
    expect(html.toLowerCase()).not.toContain("пароль неверен");
  });

  it("keeps the open-mode card with the access-open copy", () => {
    const html = render({ openMode: true });
    expect(html).toContain("доступ открыт, вход не требуется");
    expect(html).toContain("Продолжить");
    expect(html).not.toContain("<form");
    expect(html).not.toContain('type="password"');
    expect(html.toLowerCase()).not.toContain("токен");
  });
});
