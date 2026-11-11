import { describe, expect, it } from "vitest";

import { MIN_PASSWORD_LENGTH, passwordLengthError, passwordMismatchError } from "./password";

describe("passwordLengthError", () => {
  it("rejects a password below the server's floor and names the floor", () => {
    expect(passwordLengthError("short")).toBe(
      `Пароль должен быть не короче ${MIN_PASSWORD_LENGTH} символов.`,
    );
    expect(passwordLengthError("1234567")).toBe("Пароль должен быть не короче 8 символов.");
  });

  it("accepts exactly the minimum length", () => {
    expect(passwordLengthError("12345678")).toBeNull();
  });

  it("counts characters, not UTF-16 units, like the server", () => {
    // Four code points are eight UTF-16 units: Python's len() would reject it.
    expect(passwordLengthError("🙂🙂🙂🙂")).not.toBeNull();
  });

  it("treats an empty password as too short", () => {
    expect(passwordLengthError("")).not.toBeNull();
  });
});

describe("passwordMismatchError", () => {
  it("accepts an identical repeat", () => {
    expect(passwordMismatchError("s3cret-pass", "s3cret-pass")).toBeNull();
  });

  it("reports a differing repeat", () => {
    expect(passwordMismatchError("s3cret-pass", "s3cret-pas")).toBe("Пароли не совпадают.");
  });
});
