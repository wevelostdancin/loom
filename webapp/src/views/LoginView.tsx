import { useState } from "react";

import type { LoginInput } from "../api/types";
import { Icon } from "../components/Icons";

/** Normalize the form into the `POST /auth/login` body (only the name is trimmed). */
export function loginPayload(form: {
  username: string;
  password: string;
  remember: boolean;
}): LoginInput {
  return { username: form.username.trim(), password: form.password, remember: form.remember };
}

/** Message for an empty required field; `null` when the form can be sent. */
export function loginValidationError(
  input: Pick<LoginInput, "username" | "password">,
): string | null {
  if (!input.username.trim()) return "Введите имя пользователя.";
  if (!input.password) return "Введите пароль.";
  return null;
}

export function LoginView({
  openMode,
  error,
  onSubmit,
  onContinue,
}: {
  openMode: boolean;
  error: string | null;
  onSubmit: (input: LoginInput) => Promise<boolean>;
  /** Open mode only: the server needs no password, so the card just opens the shell. */
  onContinue: () => void;
}) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [remember, setRemember] = useState(false);
  const [busy, setBusy] = useState(false);
  const [localError, setLocalError] = useState<string | null>(null);

  if (openMode) {
    return (
      <div className="login">
        <div className="login-card">
          <div className="login-brand">
            <Icon name="logo" size={32} />
            <h1 className="login-title">Loom</h1>
          </div>
          <p className="login-hint">
            Pilot single-user режим: доступ открыт, вход не требуется. Пароль нужен только при
            доступе с другого компьютера — его задаёт оператор командой{" "}
            <code>loom set-password</code>. Коллегам передавайте экспортированный пакет или ссылку с
            сроком действия.
          </p>
          <button type="button" className="btn btn-primary" onClick={onContinue}>
            Продолжить
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="login">
      <form
        className="login-card"
        onSubmit={async (event) => {
          event.preventDefault();
          const input = loginPayload({ username, password, remember });
          const invalid = loginValidationError(input);
          if (invalid) {
            setLocalError(invalid);
            return;
          }
          setLocalError(null);
          setBusy(true);
          await onSubmit(input);
          setBusy(false);
        }}
      >
        <div className="login-brand">
          <Icon name="logo" size={32} />
          <h1 className="login-title">Loom</h1>
        </div>
        <p className="login-hint">
          Pilot single-user режим: один доверенный пользователь, без ролей и RBAC. Пароль задаёт
          оператор развёртывания командой <code>loom set-password</code>.
        </p>
        <div className="field">
          <label htmlFor="username">Имя пользователя</label>
          <input
            id="username"
            name="username"
            type="text"
            autoComplete="username"
            autoFocus
            value={username}
            onChange={(event) => {
              setUsername(event.target.value);
              if (localError) setLocalError(null);
            }}
            placeholder="operator"
          />
        </div>
        <div className="field">
          <label htmlFor="password">Пароль</label>
          <input
            id="password"
            name="password"
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(event) => {
              setPassword(event.target.value);
              if (localError) setLocalError(null);
            }}
            placeholder="••••••••"
          />
        </div>
        <label className="login-remember">
          <input
            type="checkbox"
            checked={remember}
            onChange={(event) => setRemember(event.target.checked)}
          />
          Запомнить меня
        </label>
        {(error ?? localError) ? (
          <p className="form-error" role="alert">
            {error ?? localError}
          </p>
        ) : null}
        <button type="submit" className="btn btn-primary" disabled={busy}>
          {busy ? "Проверяю…" : "Войти"}
        </button>
        <p className="login-hint login-foot">
          Первый запуск: <code>make init</code>, затем <code>make up</code>.
        </p>
      </form>
    </div>
  );
}
