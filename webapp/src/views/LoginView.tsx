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
          if (!token.trim()) {
            setLocalError("Введите токен доступа.");
            return;
          }
          setLocalError(null);
          setBusy(true);
          await onSubmit(token.trim());
          setBusy(false);
        }}
      >
        <div className="login-brand">
          <Icon name="logo" size={32} />
          <h1 className="login-title">Loom</h1>
        </div>
        <p className="login-hint">
          Токен доступа выдаёт администратор сервера (<code>LOOM_API_TOKEN</code>). Он обменивается
          на защищённую сессию и не остаётся в адресной строке.
        </p>
        <div className="field">
          <label htmlFor="token">Токен доступа</label>
          <input
            id="token"
            type="password"
            autoComplete="current-password"
            autoFocus
            value={token}
            onChange={(event) => {
              setToken(event.target.value);
              if (localError) setLocalError(null);
            }}
            placeholder="••••••••"
          />
        </div>
        {(error ?? localError) ? (
          <p className="form-error" role="alert">
            {error ?? localError}
          </p>
        ) : null}
        <button type="submit" className="btn btn-primary" disabled={busy}>
          {busy ? "Проверяю…" : "Войти"}
        </button>
        <p className="login-hint login-foot">
          Локальная работа без токена: запустите <code>loom serve</code> без{" "}
          <code>LOOM_API_TOKEN</code> или откройте ссылку с <code>#token=…</code> из консоли — этот
          фрагмент не попадает в логи сервера.
        </p>
      </form>
    </div>
  );
}
