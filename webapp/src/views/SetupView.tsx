import { useState } from "react";

import type { SetupInput } from "../api/types";
import { Icon } from "../components/Icons";
import { MIN_PASSWORD_LENGTH, passwordLengthError, passwordMismatchError } from "../lib/password";

/** Normalize the form into the `POST /auth/setup` body (only the name is trimmed). */
export function setupPayload(form: { username: string; password: string }): SetupInput {
  return { username: form.username.trim(), password: form.password };
}

/**
 * Message for the first invalid field; `null` when the form can be sent.
 *
 * The 8-character floor is repeated here so the card explains it before the
 * round trip; the server still decides.
 */
export function setupValidationError(input: SetupInput & { repeat: string }): string | null {
  if (!input.username.trim()) return "Введите имя пользователя.";
  if (!input.password) return "Введите пароль.";
  return passwordLengthError(input.password) ?? passwordMismatchError(input.password, input.repeat);
}

/**
 * First-run card: no account exists yet, so the user creates one in the
 * browser instead of reading a token out of the server log.
 *
 * It reuses the sign-in screen's structure and classes (`.login`, `.login-card`,
 * `.field`, `.form-error`) so the first screen of a fresh deployment looks
 * like the one it is replaced by.
 */
export function SetupView({
  onSubmit,
}: {
  /** Creates the account; resolves to an inline error message, or null on success. */
  onSubmit: (input: SetupInput) => Promise<string | null>;
}) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [repeat, setRepeat] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  return (
    <div className="login">
      <form
        className="login-card"
        onSubmit={async (event) => {
          event.preventDefault();
          const input = setupPayload({ username, password });
          const invalid = setupValidationError({ ...input, repeat });
          if (invalid) {
            setError(invalid);
            return;
          }
          setError(null);
          setBusy(true);
          // The action reports its own failure; on success the store marks the
          // session authenticated and this card unmounts.
          setError(await onSubmit(input));
          setBusy(false);
        }}
      >
        <div className="login-brand">
          <Icon name="logo" size={32} />
          <h1 className="login-title">Создать аккаунт</h1>
        </div>
        <p className="login-hint">
          Первый запуск Loom: имя и пароль хранятся на этом сервере. Пароль понадобится для входа с
          другого компьютера и меняется в настройках.
        </p>
        <div className="field">
          <label htmlFor="setup-username">Имя пользователя</label>
          <input
            id="setup-username"
            name="username"
            type="text"
            autoComplete="username"
            autoFocus
            value={username}
            onChange={(event) => {
              setUsername(event.target.value);
              if (error) setError(null);
            }}
            placeholder="operator"
          />
        </div>
        <div className="field">
          <label htmlFor="setup-password">Пароль</label>
          <input
            id="setup-password"
            name="new-password"
            type="password"
            autoComplete="new-password"
            aria-describedby="setup-password-hint"
            value={password}
            onChange={(event) => {
              setPassword(event.target.value);
              if (error) setError(null);
            }}
            placeholder={`не короче ${MIN_PASSWORD_LENGTH} символов`}
          />
          {/* The floor sits next to the field it constrains; the shared
              .settings-text caption keeps the login card free of new CSS. */}
          <span className="settings-text" id="setup-password-hint">
            Не короче {MIN_PASSWORD_LENGTH} символов.
          </span>
        </div>
        <div className="field">
          <label htmlFor="setup-repeat">Повторите пароль</label>
          <input
            id="setup-repeat"
            name="repeat-password"
            type="password"
            autoComplete="new-password"
            value={repeat}
            onChange={(event) => {
              setRepeat(event.target.value);
              if (error) setError(null);
            }}
            placeholder="••••••••"
          />
        </div>
        {error ? (
          <p className="form-error" role="alert">
            {error}
          </p>
        ) : null}
        <button type="submit" className="btn btn-primary" disabled={busy}>
          {busy ? "Создаю…" : "Создать аккаунт"}
        </button>
      </form>
    </div>
  );
}
