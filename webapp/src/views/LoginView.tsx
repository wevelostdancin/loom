import { useState } from "react";

import { Icon } from "../components/Icons";

export function LoginView({
  openMode,
  error,
  onSubmit,
}: {
  openMode: boolean;
  error: string | null;
  onSubmit: (token: string) => Promise<boolean>;
}) {
  const [token, setToken] = useState("");
  const [busy, setBusy] = useState(false);

  if (openMode) {
    return (
      <div className="login">
        <div className="login-card">
          <div style={{ display: "flex", alignItems: "center", gap: 10, marginBottom: 14 }}>
            <Icon name="logo" size={32} />
            <h1 className="login-title">Loom</h1>
          </div>
          <p className="login-hint">
            Сервер работает без токена (<code>LOOM_API_TOKEN</code> не задан). Доступ открыт всем,
            кто видит порт, — так задумано для локальной разработки.
          </p>
          <button
            type="button"
            className="btn btn-primary"
            onClick={() => {
              void onSubmit("");
            }}
          >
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
          if (!token.trim()) return;
          setBusy(true);
          await onSubmit(token.trim());
          setBusy(false);
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 10, marginBottom: 14 }}>
          <Icon name="logo" size={32} />
          <h1 className="login-title">Loom</h1>
        </div>
        <p className="login-hint">
          Введите токен доступа — тот же <code>LOOM_API_TOKEN</code>, что передаётся CLI. Он будет
          обменян на HttpOnly-cookie; в адресной строке токен не остаётся.
        </p>
        <div className="field">
          <label htmlFor="token">Токен доступа</label>
          <input
            id="token"
            type="password"
            autoComplete="current-password"
            autoFocus
            value={token}
            onChange={(event) => setToken(event.target.value)}
            placeholder="••••••••"
          />
        </div>
        {error ? <p className="form-error">{error}</p> : null}
        <button type="submit" className="btn btn-primary" disabled={busy || !token.trim()}>
          {busy ? "Проверяю…" : "Войти"}
        </button>
        <p className="login-hint" style={{ marginTop: 16, marginBottom: 0, fontSize: 11 }}>
          Подсказка: запустите <code>loom serve</code> без токена для локальной работы или откройте
          <code> /#token=…</code> — фрагмент не попадает в логи сервера.
        </p>
      </form>
    </div>
  );
}
