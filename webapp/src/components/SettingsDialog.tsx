import { useEffect, useRef, useState } from "react";

import { api } from "../api/client";
import type { LlmSettingsView, RetentionManifest } from "../api/types";
import type { AppState, Density } from "../store/appStore";
import { actions } from "../store/appStore";
import { Icon } from "./Icons";
import { SchedulesSection } from "./SchedulesSection";

export function SettingsDialog({
  state,
  theme,
  onTheme,
  density,
  onDensity,
  onShortcuts,
  onClose,
}: {
  state: AppState;
  theme: "dark" | "light";
  onTheme: (theme: "dark" | "light") => void;
  density: Density;
  onDensity: (density: Density) => void;
  onShortcuts: () => void;
  onClose: () => void;
}) {
  const [batching, setBatching] = useState(false);
  const [batchStatus, setBatchStatus] = useState<string | null>(null);
  const [version, setVersion] = useState<string | null>(null);
  const [retention, setRetention] = useState<RetentionManifest | null>(null);
  const [retentionBusy, setRetentionBusy] = useState(false);
  const [retentionError, setRetentionError] = useState<string | null>(null);
  const [confirmApply, setConfirmApply] = useState(false);
  // Provider override (docs/agent-auto.md §4): saved server-side, applied to
  // the next run without a restart. The key is write-only.
  const [llm, setLlm] = useState<LlmSettingsView | null>(null);
  const [source, setSource] = useState("");
  const [model, setModel] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [llmAction, setLlmAction] = useState<"save" | "test" | null>(null);
  const llmBusy = llmAction !== null;
  const [llmError, setLlmError] = useState<string | null>(null);
  const [llmSaved, setLlmSaved] = useState<string | null>(null);
  const [llmTest, setLlmTest] = useState<{ ok: boolean; detail: string } | null>(null);
  const panelRef = useRef<HTMLDivElement | null>(null);
  const closeRef = useRef(onClose);
  closeRef.current = onClose;

  useEffect(() => {
    let alive = true;
    void (async () => {
      try {
        const view = await api.llmSettings();
        if (!alive) return;
        setLlm(view);
        setSource(view.source);
        setModel(view.model);
        setBaseUrl(view.base_url);
      } catch (error) {
        if (alive) setLlmError(error instanceof Error ? error.message : String(error));
      }
    })();
    return () => {
      alive = false;
    };
  }, []);

  const saveLlm = async () => {
    setLlmAction("save");
    setLlmError(null);
    setLlmSaved(null);
    setLlmTest(null);
    try {
      const view = await api.saveLlmSettings({
        source,
        model,
        base_url: baseUrl,
        api_key: apiKey.trim() || undefined,
      });
      setLlm(view);
      setSource(view.source);
      setModel(view.model);
      setBaseUrl(view.base_url);
      setApiKey("");
      setLlmSaved("Сохранено — применится к следующему запуску");
    } catch (error) {
      setLlmError(error instanceof Error ? error.message : String(error));
    } finally {
      setLlmAction(null);
    }
  };

  const testLlm = async () => {
    setLlmAction("test");
    setLlmTest(null);
    try {
      setLlmTest(
        await api.testLlmSettings({
          source,
          model,
          base_url: baseUrl,
          api_key: apiKey.trim() || undefined,
        }),
      );
    } catch (error) {
      setLlmTest({
        ok: false,
        detail: error instanceof Error ? error.message : String(error),
      });
    } finally {
      setLlmAction(null);
    }
  };

  useEffect(() => {
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    panelRef.current?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing) return;
      if (event.key === "Escape") {
        event.stopPropagation();
        closeRef.current();
        return;
      }
      if (event.key !== "Tab" || !panelRef.current) return;
      const focusable = panelRef.current.querySelectorAll<HTMLElement>(
        'button:not([disabled]), [href], input:not([disabled]), select, textarea, [tabindex]:not([tabindex="-1"])',
      );
      if (focusable.length === 0) return;
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (!first || !last) return;
      if (
        event.shiftKey &&
        (document.activeElement === first || document.activeElement === panelRef.current)
      ) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      previous?.focus();
    };
  }, []);

  return (
    <div
      className="dialog-backdrop"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        ref={panelRef}
        className="dialog"
        role="dialog"
        aria-modal="true"
        aria-label="Настройки"
        tabIndex={-1}
      >
        <div className="dialog-head">
          Настройки
          <button type="button" className="icon-btn ml-auto" onClick={onClose} aria-label="Закрыть">
            <Icon name="close" />
          </button>
        </div>
        <div className="dialog-body">
          <section className="settings-section">
            <div className="settings-label">Внешний вид</div>
            <p className="settings-help">Тема и плотность интерфейса.</p>
            <div className="settings-row">
              <div className="segmented" role="group" aria-label="Тема">
                <button
                  type="button"
                  data-active={theme === "dark"}
                  aria-pressed={theme === "dark"}
                  onClick={() => onTheme("dark")}
                >
                  Тёмная
                </button>
                <button
                  type="button"
                  data-active={theme === "light"}
                  aria-pressed={theme === "light"}
                  onClick={() => onTheme("light")}
                >
                  Светлая
                </button>
              </div>
            </div>
            <div className="settings-row">
              <div className="segmented" role="group" aria-label="Плотность">
                <button
                  type="button"
                  data-active={density === "comfortable"}
                  aria-pressed={density === "comfortable"}
                  onClick={() => onDensity("comfortable")}
                >
                  Комфорт
                </button>
                <button
                  type="button"
                  data-active={density === "compact"}
                  aria-pressed={density === "compact"}
                  onClick={() => onDensity("compact")}
                >
                  Компакт
                </button>
              </div>
            </div>
          </section>

          <section className="settings-section">
            <div className="settings-label">Сервер</div>
            <p className="settings-help">Подключение и объём локальных данных.</p>
            <dl className="settings-facts">
              <div>
                <dt>Доступ</dt>
                <dd>{state.auth?.open_mode ? "без токена" : "по токену"}</dd>
              </div>
              <div>
                <dt>Режим</dt>
                <dd>pilot single-user</dd>
              </div>
              <div>
                <dt>Актор аудита</dt>
                <dd className="mono">{state.pilot?.actor ?? state.auth?.actor ?? "—"}</dd>
              </div>
              <div>
                <dt>Каталогов данных</dt>
                <dd>{state.pilot?.data_roots.length ?? 0}</dd>
              </div>
              <div>
                <dt>Sandbox кода</dt>
                <dd>
                  {state.pilot?.sandbox.enabled
                    ? state.pilot.sandbox.allow_shell
                      ? "включён · shell разрешён"
                      : "включён · shell запрещён"
                    : "выключен (небезопасно)"}
                </dd>
              </div>
              <div>
                <dt>Pre-flight QC</dt>
                <dd>{state.pilot?.preflight_qc ? "включён" : "выключен"}</dd>
              </div>
              <div>
                <dt>Анализов</dt>
                <dd>{state.sessionsTotal}</dd>
              </div>
              {version ? (
                <div>
                  <dt>Версия</dt>
                  <dd>{version}</dd>
                </div>
              ) : null}
            </dl>
            <div className="settings-row">
              <button
                type="button"
                className="btn btn-sm"
                onClick={async () => {
                  try {
                    const response = await fetch("/health");
                    const body = (await response.json()) as { version?: string };
                    setVersion(body.version ?? "—");
                  } catch {
                    setVersion("недоступен");
                  }
                }}
              >
                Проверить подключение
              </button>
            </div>
          </section>

          <section className="settings-section">
            <div className="settings-label">Провайдер LLM</div>
            <p className="settings-help">
              Модель, адрес OpenAI-совместимого API и ключ. Настройки хранятся на сервере рядом с
              базой и применяются к следующему запуску — перезапуск не нужен.
            </p>
            <div className="field">
              <label htmlFor="llm-source">Источник</label>
              <select
                id="llm-source"
                value={source}
                disabled={!llm}
                onChange={(event) => setSource(event.target.value)}
              >
                <option value="">по умолчанию (из окружения)</option>
                {(llm?.providers ?? []).map((item) => (
                  <option key={item} value={item}>
                    {item}
                  </option>
                ))}
              </select>
            </div>
            <div className="field">
              <label htmlFor="llm-model">Модель</label>
              <input
                id="llm-model"
                value={model}
                disabled={!llm}
                autoComplete="off"
                spellCheck={false}
                placeholder="например deepseek/deepseek-v4.1-flash"
                onChange={(event) => setModel(event.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor="llm-base-url">Base URL</label>
              <input
                id="llm-base-url"
                value={baseUrl}
                disabled={!llm}
                inputMode="url"
                autoComplete="off"
                spellCheck={false}
                placeholder="https://api.example.com/v1"
                onChange={(event) => setBaseUrl(event.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor="llm-api-key">API-ключ</label>
              <input
                id="llm-api-key"
                type="password"
                value={apiKey}
                disabled={!llm}
                autoComplete="off"
                placeholder={
                  llm?.api_key_set
                    ? `сохранён ${llm.api_key_hint} — оставьте пустым, чтобы не менять`
                    : "ключ провайдера"
                }
                onChange={(event) => setApiKey(event.target.value)}
              />
            </div>
            <div className="settings-row">
              <button
                type="button"
                className="btn btn-sm"
                disabled={llmBusy || !llm}
                onClick={() => void saveLlm()}
              >
                {llmAction === "save" ? "Сохраняю…" : "Сохранить"}
              </button>
              <button
                type="button"
                className="btn btn-ghost btn-sm"
                disabled={llmBusy || !llm}
                onClick={() => void testLlm()}
              >
                {llmAction === "test" ? "Проверяю…" : "Проверить"}
              </button>
            </div>
            {llmError ? (
              <p className="form-error" role="alert">
                {llmError}
              </p>
            ) : null}
            {llmSaved ? <div className="settings-text">{llmSaved}</div> : null}
            {llmTest ? (
              <div className="settings-text" role="status">
                {llmTest.ok ? "Ответ модели получен: " : "Ошибка: "}
                {llmTest.detail}
              </div>
            ) : null}
          </section>

          <section className="settings-section">
            <div className="settings-label">Партии</div>
            <p className="settings-help">Служебная сводка о последней партии.</p>
            <div className="settings-row">
              <button
                type="button"
                className="btn btn-sm"
                disabled={batching}
                onClick={async () => {
                  setBatching(true);
                  try {
                    const batches = await api.batches(1);
                    setBatchStatus(
                      batches.items[0]
                        ? `Последняя партия: ${batches.items[0].batch_id}`
                        : "Партий нет",
                    );
                  } catch (error) {
                    setBatchStatus(error instanceof Error ? error.message : String(error));
                  } finally {
                    setBatching(false);
                  }
                }}
              >
                {batching ? "Проверяю…" : "Показать последнюю партию"}
              </button>
              <button type="button" className="btn btn-ghost btn-sm" onClick={onShortcuts}>
                <Icon name="keyboard" size={14} /> Клавиши
              </button>
            </div>
            {batchStatus ? <div className="settings-text">{batchStatus}</div> : null}
          </section>

          <section className="settings-section">
            <div className="settings-label">Хранение</div>
            <p className="settings-help">
              Политика: {state.pilot?.retention_days ?? 30} дней. Сначала dry-run manifest; запуски
              с активной ссылкой или legal hold не удаляются.
            </p>
            <div className="settings-row">
              <button
                type="button"
                className="btn btn-sm"
                disabled={retentionBusy}
                onClick={async () => {
                  setRetentionBusy(true);
                  setRetentionError(null);
                  setConfirmApply(false);
                  try {
                    setRetention(await api.retention());
                  } catch (error) {
                    setRetentionError(error instanceof Error ? error.message : String(error));
                  } finally {
                    setRetentionBusy(false);
                  }
                }}
              >
                <Icon name="archive" size={14} />
                {retentionBusy ? "Считаю…" : "Показать dry-run"}
              </button>
              {retention && retention.items.some((item) => !item.protected) ? (
                <button
                  type="button"
                  className="btn btn-danger btn-sm"
                  onClick={async () => {
                    if (!confirmApply) {
                      setConfirmApply(true);
                      return;
                    }
                    setRetentionBusy(true);
                    try {
                      const result = await api.retentionSweep({
                        dry_run: false,
                        confirm: true,
                      });
                      setRetention(result);
                      setConfirmApply(false);
                      actions.toast(
                        "Удалено по политике: " + (result.deleted?.length ?? 0),
                        "info",
                      );
                      await actions.refreshSessions();
                    } catch (error) {
                      setRetentionError(error instanceof Error ? error.message : String(error));
                    } finally {
                      setRetentionBusy(false);
                    }
                  }}
                  disabled={retentionBusy}
                >
                  {confirmApply ? "Точно удалить?" : "Применить политику"}
                </button>
              ) : null}
            </div>
            {retentionError ? (
              <p className="form-error" role="alert">
                {retentionError}
              </p>
            ) : null}
            {retention ? (
              <div className="retention-result">
                <dl className="settings-facts">
                  <div>
                    <dt>Кандидатов</dt>
                    <dd>{retention.total}</dd>
                  </div>
                  <div>
                    <dt>Под защитой</dt>
                    <dd>{retention.protected}</dd>
                  </div>
                  <div>
                    <dt>Освободится</dt>
                    <dd>{(retention.reclaimable_bytes / 1024 / 1024).toFixed(1)} МБ</dd>
                  </div>
                </dl>
                {retention.items.filter((item) => item.protected).length > 0 ? (
                  <ul className="retention-list">
                    {retention.items
                      .filter((item) => item.protected)
                      .slice(0, 5)
                      .map((item) => (
                        <li key={item.session_id}>
                          <span className="mono">{item.session_id.slice(0, 8)}</span>
                          <span>
                            {item.reasons.includes("legal_hold") ? "legal hold" : "активная ссылка"}
                          </span>
                        </li>
                      ))}
                  </ul>
                ) : null}
              </div>
            ) : null}
          </section>

          <SchedulesSection />

          <section className="settings-section settings-section-danger">
            <div className="settings-label">Сессия</div>
            <p className="settings-help">Выйти из Loom на этом устройстве.</p>
            <div className="settings-row">
              <button
                type="button"
                className="btn btn-danger"
                onClick={() => void actions.logout()}
              >
                Выйти из сессии
              </button>
            </div>
          </section>
        </div>
      </div>
    </div>
  );
}
