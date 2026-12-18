import { useEffect, useMemo, useState, type ReactNode } from "react";

import { ApiError, api } from "../api/client";
import { PipelineRequestDialog } from "../components/PipelineRequestDialog";
import type { PipelineEstimate, PipelineListResponse, PipelineSummary } from "../api/types";
import { Icon } from "../components/Icons";
import { formatDuration, plural } from "../lib/format";
import { Badge } from "../ui/Badge";
import { Button } from "../ui/Button";
import { DataTable, type DataTableColumn } from "../ui/DataTable";
import { EmptyState } from "../ui/EmptyState";
import { IconButton } from "../ui/IconButton";
import { PageHeader } from "../ui/PageHeader";
import { Toolbar } from "../ui/Toolbar";

import "./PipelinesView.css";

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function keyOf(entry: PipelineSummary): string {
  return `${entry.name}@${entry.version}`;
}

function chips(values: readonly string[], emptyLabel: string): ReactNode {
  if (values.length === 0) return <span className="pv-muted">{emptyLabel}</span>;
  return (
    <span className="pv-chips">
      {values.map((value) => (
        <Badge key={value}>{value}</Badge>
      ))}
    </span>
  );
}

const COLUMNS: readonly DataTableColumn<PipelineSummary>[] = [
  {
    id: "name",
    header: "Пайплайн",
    headerClassName: "pv-name-cell",
    className: "pv-name-cell",
    cell: (entry) => (
      <span className="mono pv-name" title={entry.name}>
        {entry.name}
      </span>
    ),
    sortValue: (entry) => entry.name,
  },
  {
    id: "tier",
    header: "Уровень",
    headerClassName: "pv-col-tier",
    cell: (entry) =>
      entry.tier === "core" ? <Badge tone="ok">core</Badge> : <Badge>optional</Badge>,
    sortValue: (entry) => entry.tier,
  },
  {
    id: "status",
    header: "Статус",
    headerClassName: "pv-col-status",
    cell: (entry) =>
      entry.status === "approved" ? (
        <Badge tone="ok">утверждён</Badge>
      ) : (
        <Badge tone="wait">черновик</Badge>
      ),
    sortValue: (entry) => entry.status,
  },
  {
    id: "version",
    header: "Версия",
    headerClassName: "pv-col-version",
    className: "pv-version mono",
    cell: (entry) => `v${entry.version}`,
    sortValue: (entry) => entry.version,
  },
  {
    id: "analysis_type",
    header: "Тип анализа",
    headerClassName: "pv-col-type",
    className: "pv-type-cell",
    cell: (entry) => (
      <span className="pv-type mono" title={entry.analysis_type}>
        {entry.analysis_type}
      </span>
    ),
    sortValue: (entry) => entry.analysis_type,
  },
  {
    id: "inputs",
    header: "Входные данные",
    headerClassName: "pv-col-inputs",
    className: "pv-chips-cell",
    cell: (entry) => chips(entry.input_types, "—"),
  },
  {
    id: "organisms",
    header: "Организмы",
    headerClassName: "pv-col-organisms",
    className: "pv-chips-cell",
    cell: (entry) => chips(entry.organism_scope, "не ограничен"),
  },
  {
    id: "reference",
    header: "Референс",
    headerClassName: "pv-col-reference",
    cell: (entry) =>
      entry.reference_required ? (
        <Badge tone="wait">нужен референс</Badge>
      ) : (
        <Badge>без референса</Badge>
      ),
  },
];

export function PipelinesView() {
  const [data, setData] = useState<PipelineListResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [reloadKey, setReloadKey] = useState(0);
  const [query, setQuery] = useState("");
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const [estimate, setEstimate] = useState<PipelineEstimate | null>(null);
  const [estimateLoading, setEstimateLoading] = useState(false);
  const [requestOpen, setRequestOpen] = useState(false);
  const [actionBusy, setActionBusy] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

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

  const selected = useMemo(
    () => filtered.find((entry) => keyOf(entry) === selectedKey) ?? null,
    [filtered, selectedKey],
  );

  useEffect(() => {
    if (!selected) {
      setEstimate(null);
      return;
    }
    let active = true;
    setEstimateLoading(true);
    void api
      .estimate(selected.name)
      .then((value) => {
        if (active) setEstimate(value);
      })
      .catch(() => {
        if (active) setEstimate(null);
      })
      .finally(() => {
        if (active) setEstimateLoading(false);
      });
    return () => {
      active = false;
    };
  }, [selected]);

  const hasQuery = query.trim() !== "";
  const countLabel = loading
    ? "Загружаю реестр…"
    : hasQuery
      ? `Найдено ${filtered.length} из ${entries.length}`
      : `${entries.length} ${plural(entries.length, "пайплайн", "пайплайна", "пайплайнов")}`;
  const retry = () => setReloadKey((key) => key + 1);

  const mutate = async (name: string, action: "approve" | "promote") => {
    setActionBusy(true);
    setActionError(null);
    try {
      if (action === "approve") await api.approvePipeline(name);
      else {
        try {
          await api.promotePipeline(name);
        } catch (cause) {
          // A 409 means the manifest is not production-ready (no calibrated
          // thresholds / placeholder outputs). The operator may still accept
          // the risk, but only by saying so: core is what the selector uses.
          if (!(cause instanceof ApiError) || cause.status !== 409) throw cause;
          const confirmed = window.confirm(
            `${name}: ${cause.message}\n\nВсё равно добавить в Core? Пайплайн станет кандидатом селектора, вердикт по нему считаться не будет.`,
          );
          if (!confirmed) return;
          await api.promotePipeline(name, true);
        }
      }
      setReloadKey((key) => key + 1);
    } catch (cause) {
      setActionError(errorMessage(cause));
    } finally {
      setActionBusy(false);
    }
  };

  return (
    <div className="content-wide pv">
      <PageHeader
        title="Реестр пайплайнов"
        description={
          <>
            Курируемый реестр Loom. Селектор видит только <strong>core</strong> +
            <strong> approved</strong>; остальные пайплайны запускаются только явно из
            <code> analysis.yaml</code>. Черновики не запускаются до утверждения.
          </>
        }
        actions={
          <div className="pv-actions">
            <Button size="sm" variant="primary" onClick={() => setRequestOpen(true)}>
              <Icon name="plus" size={14} />
              Запросить пайплайн
            </Button>
            <IconButton
              label="Обновить реестр"
              size="sm"
              spinning={loading}
              onClick={retry}
              disabled={loading}
            >
              <Icon name="refresh" size={15} />
            </IconButton>
          </div>
        }
      />

      <Toolbar
        end={
          <span className="pv-count" aria-live="polite">
            {countLabel}
          </span>
        }
      >
        <label className="search pv-search">
          <Icon name="search" size={14} />
          <span className="ui-sr-only">Поиск по пайплайнам</span>
          <input
            type="search"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="Название, описание или тип анализа"
            autoComplete="off"
          />
        </label>
      </Toolbar>

      {error ? (
        <section className="panel">
          <EmptyState
            tone="error"
            icon={<Icon name="alert" size={20} />}
            title="Не удалось загрузить реестр"
            description={error}
            action={
              <Button size="sm" onClick={retry}>
                Повторить
              </Button>
            }
          />
        </section>
      ) : null}

      {loaderErrors.length > 0 ? (
        <section className="panel" aria-labelledby="pv-loader-errors-title">
          <EmptyState
            tone="warning"
            icon={<Icon name="alert" size={20} />}
            title={<span id="pv-loader-errors-title">Файлы реестра с ошибками</span>}
            description="Эти манифесты пропущены при загрузке реестра. Исправьте файл и обновите список."
            action={
              <Button size="sm" onClick={retry} disabled={loading}>
                Обновить список
              </Button>
            }
          >
            <ul className="pv-error-list">
              {loaderErrors.map((item, index) => (
                <li className="pv-error" key={`${item.path}-${index}`}>
                  <code className="mono pv-error-path">{item.path}</code>
                  <span className="pv-error-text">{item.error}</span>
                </li>
              ))}
            </ul>
          </EmptyState>
        </section>
      ) : null}

      {loading && data === null ? (
        <section className="panel pv-panel">
          <DataTable
            label="Реестр пайплайнов"
            columns={COLUMNS}
            rows={entries}
            rowKey={(entry) => keyOf(entry)}
            loading
            loadingRows={5}
            loadingLabel="Загружаю реестр пайплайнов…"
            containerClassName="pv-table"
          />
        </section>
      ) : null}

      {!loading && data !== null && entries.length === 0 && !error ? (
        <section className="panel">
          <EmptyState
            icon={<Icon name="pipelines" size={20} />}
            title="Реестр пуст"
            description={
              <>
                Добавьте манифест <code>pipeline.yaml</code> в каталог <code>pipelines/</code> — он
                появится здесь после обновления.
              </>
            }
            action={
              <Button size="sm" onClick={retry}>
                Обновить реестр
              </Button>
            }
          />
        </section>
      ) : null}

      {!loading && entries.length > 0 && filtered.length === 0 ? (
        <section className="panel">
          <EmptyState
            title="Ничего не найдено"
            description="Поиск идёт по названию, описанию и типу анализа. Попробуйте другой запрос."
            action={
              <Button size="sm" onClick={() => setQuery("")}>
                Сбросить поиск
              </Button>
            }
          />
        </section>
      ) : null}

      {filtered.length > 0 ? (
        <>
          <section className="panel pv-panel">
            <DataTable
              label="Реестр пайплайнов"
              columns={COLUMNS}
              rows={filtered}
              rowKey={(entry) => keyOf(entry)}
              busy={loading}
              onRowActivate={(entry) =>
                setSelectedKey((previous) => (previous === keyOf(entry) ? null : keyOf(entry)))
              }
              isRowActive={(entry) => keyOf(entry) === selectedKey}
              containerClassName="pv-table"
            />
          </section>

          {selected ? (
            <section className="panel pv-detail" aria-labelledby="pv-detail-title">
              <div className="panel-head pv-detail-head">
                <h2 className="pv-detail-title" id="pv-detail-title">
                  {selected.name}
                </h2>
                <Badge>v{selected.version}</Badge>
                <span className="pv-spacer" />
                <IconButton label="Закрыть детали" size="sm" onClick={() => setSelectedKey(null)}>
                  <Icon name="close" size={14} />
                </IconButton>
              </div>
              <div className="panel-body pv-detail-body">
                <p className="pv-detail-description">
                  {selected.description.trim() ? selected.description : "Описание не указано."}
                </p>
                <dl className="pv-facts">
                  <div className="pv-fact">
                    <dt>Тип анализа</dt>
                    <dd>
                      <span className="mono pv-type">{selected.analysis_type}</span>
                    </dd>
                  </div>
                  <div className="pv-fact">
                    <dt>Входные данные</dt>
                    <dd>{chips(selected.input_types, "—")}</dd>
                  </div>
                  <div className="pv-fact">
                    <dt>Организмы</dt>
                    <dd>{chips(selected.organism_scope, "не ограничен")}</dd>
                  </div>
                  <div className="pv-fact">
                    <dt>Уровень</dt>
                    <dd>
                      {selected.tier === "core" ? (
                        <Badge tone="ok">core · виден селектору</Badge>
                      ) : (
                        <Badge>optional · только явный запуск</Badge>
                      )}
                    </dd>
                  </div>
                  <div className="pv-fact">
                    <dt>Статус</dt>
                    <dd>
                      {selected.status === "approved" ? (
                        <Badge tone="ok">утверждён</Badge>
                      ) : (
                        <Badge tone="wait">черновик · запуск заблокирован</Badge>
                      )}
                    </dd>
                  </div>
                  <div className="pv-fact">
                    <dt>Запуск</dt>
                    <dd>
                      {selected.status === "draft"
                        ? "заблокирован: черновик"
                        : selected.reference_required
                          ? "нужен запиненный референс; иначе pre-flight остановит"
                          : "готов к явному запуску"}
                    </dd>
                  </div>
                  <div className="pv-fact">
                    <dt>Референс</dt>
                    <dd>
                      {selected.reference_required ? (
                        <Badge tone="wait">нужен референс</Badge>
                      ) : (
                        <Badge>без референса</Badge>
                      )}
                    </dd>
                  </div>
                  <div className="pv-fact">
                    <dt>Параметры</dt>
                    <dd>
                      {selected.parameter_count === 0
                        ? "не заданы — запуск с дефолтами"
                        : `${selected.parameter_count} объявлено`}
                      {selected.passthrough_params ? " · passthrough" : ""}
                    </dd>
                  </div>
                  <div className="pv-fact">
                    <dt>Пороги вердикта</dt>
                    <dd>
                      {selected.analysis_type === "data_retrieval"
                        ? "не применимы — загрузка данных"
                        : selected.verdict_capable
                          ? "настроены"
                          : "не настроены — verdict не будет рассчитан"}
                    </dd>
                  </div>
                  <div className="pv-fact">
                    <dt>Время прошлых запусков</dt>
                    <dd aria-live="polite">
                      {estimateLoading
                        ? "Считаю по истории…"
                        : estimate?.available
                          ? formatDuration(estimate.seconds_min) +
                            " – " +
                            formatDuration(estimate.seconds_max) +
                            " (" +
                            estimate.samples +
                            " " +
                            plural(estimate.samples, "запуск", "запуска", "запусков") +
                            ")"
                          : "Нет истории — первый запуск, оценка недоступна"}
                    </dd>
                  </div>
                  <div className="pv-fact">
                    <dt>Ресурсы манифеста</dt>
                    <dd>
                      {estimate?.resources
                        ? estimate.resources.cpus +
                          " CPU · " +
                          estimate.resources.memory_gb +
                          " ГБ RAM"
                        : "не указаны"}
                    </dd>
                  </div>
                </dl>
                {actionError ? (
                  <p className="form-error" role="alert">
                    {actionError}
                  </p>
                ) : null}
                <div className="pv-detail-actions">
                  {selected.status === "draft" ? (
                    <>
                      <Button
                        variant="primary"
                        size="sm"
                        disabled={actionBusy}
                        onClick={() => void mutate(selected.name, "approve")}
                      >
                        {actionBusy ? "Утверждаю…" : "Утвердить"}
                      </Button>
                      <span className="pv-muted">
                        Проверьте parameters, thresholds и expected_outputs в pipeline.yaml.
                      </span>
                    </>
                  ) : selected.tier === "optional" ? (
                    <>
                      <Button
                        variant="primary"
                        size="sm"
                        disabled={actionBusy}
                        onClick={() => void mutate(selected.name, "promote")}
                      >
                        {actionBusy ? "Добавляю…" : "Добавить в Core"}
                      </Button>
                      <span className="pv-muted">
                        После этого пайплайн станет доступен селектору.
                      </span>
                    </>
                  ) : (
                    <span className="pv-muted">Доступен селектору в составе Core.</span>
                  )}
                </div>
              </div>
            </section>
          ) : null}
        </>
      ) : null}

      {requestOpen ? (
        <PipelineRequestDialog
          onClose={() => setRequestOpen(false)}
          onCreated={() => setReloadKey((key) => key + 1)}
        />
      ) : null}
    </div>
  );
}
