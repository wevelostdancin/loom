import { useEffect, useMemo, useState } from "react";

import { api } from "../api/client";
import type { PipelineListResponse, PipelineSummary } from "../api/types";
import { Icon } from "../components/Icons";

import "./PipelinesView.css";

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function plural(count: number, one: string, few: string, many: string): string {
  const mod10 = count % 10;
  const mod100 = count % 100;
  if (mod10 === 1 && mod100 !== 11) return one;
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return few;
  return many;
}

function PipelineCard({ entry }: { entry: PipelineSummary }) {
  return (
    <article className="panel pv-card">
      <div className="pv-card-head">
        <h3 className="pv-name mono" title={entry.name}>
          {entry.name}
        </h3>
        <span className="chip pv-version">v{entry.version}</span>
      </div>
      <p className="pv-description">
        {entry.description.trim() ? entry.description : "Описание не указано."}
      </p>
      <dl className="pv-facts">
        <div className="pv-fact">
          <dt>Тип анализа</dt>
          <dd>
            <span className="pv-type mono">{entry.analysis_type}</span>
          </dd>
        </div>
        <div className="pv-fact">
          <dt>Входные данные</dt>
          <dd>
            {entry.input_types.length > 0 ? (
              <span className="pv-chips">
                {entry.input_types.map((inputType) => (
                  <span className="chip" key={inputType}>
                    {inputType}
                  </span>
                ))}
              </span>
            ) : (
              <span className="pv-muted">—</span>
            )}
          </dd>
        </div>
        <div className="pv-fact">
          <dt>Организмы</dt>
          <dd>
            {entry.organism_scope.length > 0 ? (
              <span className="pv-chips">
                {entry.organism_scope.map((organism) => (
                  <span className="chip" key={organism}>
                    {organism}
                  </span>
                ))}
              </span>
            ) : (
              <span className="pv-muted">не ограничен</span>
            )}
          </dd>
        </div>
      </dl>
      <div className="pv-card-foot">
        {entry.reference_required ? (
          <span className="chip" data-tone="wait">
            нужен референс
          </span>
        ) : (
          <span className="chip">без референса</span>
        )}
      </div>
    </article>
  );
}

export function PipelinesView() {
  const [data, setData] = useState<PipelineListResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [reloadKey, setReloadKey] = useState(0);
  const [query, setQuery] = useState("");

  useEffect(() => {
    let active = true;
    setLoading(true);
    setError(null);
    void (async () => {
      try {
        const response = await api.pipelines();
        if (!active) return;
        setData(response);
      } catch (cause) {
        if (active) setError(errorMessage(cause));
      } finally {
        if (active) setLoading(false);
      }
    })();
    return () => {
      active = false;
    };
  }, [reloadKey]);

  const entries = data?.entries ?? [];
  const loaderErrors = data?.errors ?? [];
  const needle = query.trim().toLowerCase();
  const filtered = useMemo(() => {
    if (!needle) return entries;
    return entries.filter((entry) =>
      [entry.name, entry.description, entry.analysis_type].some((field) =>
        field.toLowerCase().includes(needle),
      ),
    );
  }, [entries, needle]);

  const hasQuery = query.trim() !== "";
  const countLabel = loading
    ? "Загружаю реестр…"
    : hasQuery
      ? `Найдено ${filtered.length} из ${entries.length}`
      : `${entries.length} ${plural(entries.length, "пайплайн", "пайплайна", "пайплайнов")}`;
  const retry = () => setReloadKey((key) => key + 1);

  return (
    <div className="content-wide pv">
      <header className="pv-head">
        <div>
          <h2 className="pv-title">Реестр пайплайнов</h2>
          <p className="pv-sub">
            Пайплайны из каталога <code>pipelines/</code>, доступные Loom. Пайплайн и параметры
            запуска утверждаются оператором до старта.
          </p>
        </div>
        <button
          type="button"
          className="icon-btn"
          aria-label="Обновить реестр"
          title="Обновить"
          onClick={retry}
          disabled={loading}
        >
          <Icon name="refresh" size={15} className={loading ? "pv-spin" : undefined} />
        </button>
      </header>

      <div className="pv-toolbar">
        <label className="search pv-search">
          <Icon name="search" size={14} />
          <span className="pv-sr-only">Поиск по пайплайнам</span>
          <input
            type="search"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="Название, описание или тип анализа"
            autoComplete="off"
          />
        </label>
        <span className="pv-count" aria-live="polite">
          {countLabel}
        </span>
      </div>

      {error ? (
        <section className="panel pv-warning" role="alert" aria-labelledby="pv-load-error-title">
          <div className="panel-head pv-warning-head">
            <Icon name="alert" size={15} />
            <span id="pv-load-error-title">Не удалось загрузить реестр</span>
          </div>
          <div className="panel-body pv-warning-body">
            <p className="pv-warning-text">{error}</p>
            <button type="button" className="btn btn-sm" onClick={retry}>
              Повторить
            </button>
          </div>
        </section>
      ) : null}

      {loaderErrors.length > 0 ? (
        <section className="panel pv-warning" aria-labelledby="pv-loader-errors-title">
          <div className="panel-head pv-warning-head">
            <Icon name="alert" size={15} />
            <span id="pv-loader-errors-title">Файлы реестра с ошибками</span>
            <span className="chip" data-tone="err">
              {loaderErrors.length}
            </span>
          </div>
          <div className="panel-body">
            <p className="pv-warning-text">
              Эти манифесты пропущены при загрузке реестра. Исправьте файл и обновите список.
            </p>
            <ul className="pv-error-list">
              {loaderErrors.map((item, index) => (
                <li className="pv-error" key={`${item.path}-${index}`}>
                  <code className="mono pv-error-path">{item.path}</code>
                  <span className="pv-error-text">{item.error}</span>
                </li>
              ))}
            </ul>
          </div>
        </section>
      ) : null}

      {loading && data === null ? (
        <>
          <div className="pv-sr-only" role="status">
            Загружаю реестр пайплайнов…
          </div>
          <div className="pv-grid" aria-hidden="true">
            {[0, 1, 2].map((index) => (
              <div className="panel pv-skeleton-card" key={index}>
                <div className="skeleton pv-skel pv-skel-title" />
                <div className="skeleton pv-skel" />
                <div className="skeleton pv-skel pv-skel-short" />
                <div className="skeleton pv-skel pv-skel-meta" />
                <div className="skeleton pv-skel pv-skel-meta" />
              </div>
            ))}
          </div>
        </>
      ) : null}

      {!loading && data !== null && entries.length === 0 && !error ? (
        <div className="panel">
          <div className="empty pv-empty">
            <div>
              <div className="empty-title">Реестр пуст</div>
              Добавьте манифест <code>pipeline.yaml</code> в каталог <code>pipelines/</code> — он
              появится здесь после обновления.
            </div>
          </div>
        </div>
      ) : null}

      {!loading && data !== null && entries.length > 0 && filtered.length === 0 ? (
        <div className="panel">
          <div className="empty pv-empty">
            <div>
              <div className="empty-title">Ничего не найдено</div>
              Попробуйте другой запрос — поиск идёт по названию, описанию и типу анализа.
              <div>
                <button type="button" className="btn btn-sm pv-reset" onClick={() => setQuery("")}>
                  Сбросить поиск
                </button>
              </div>
            </div>
          </div>
        </div>
      ) : null}

      {filtered.length > 0 ? (
        <div className="pv-grid">
          {filtered.map((entry) => (
            <PipelineCard entry={entry} key={`${entry.name}@${entry.version}`} />
          ))}
        </div>
      ) : null}
    </div>
  );
}
