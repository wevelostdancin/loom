import { useEffect, useState } from "react";

import { api } from "../api/client";
import type { DecisionRow, ObservationsResponse } from "../api/types";
import { PageHeader } from "../ui/PageHeader";

import "./ObservationsView.css";

const OUTCOME_LABEL: Record<string, string> = {
  ok: "готово",
  error: "ошибка",
  cache_hit: "из кэша",
  skipped: "пропущено",
};

function Metric({ label, value }: { label: string; value: string }) {
  return (
    <div className="obs-metric">
      <span className="obs-metric-value">{value}</span>
      <span className="obs-metric-label">{label}</span>
    </div>
  );
}

/**
 * Session observations (docs/agent-auto.md §8): aggregates over the journal
 * plus the journal rows themselves — "where the model works and where it does
 * not" is a number here, not a feeling.
 */
export function ObservationsView({
  sessionId,
  refreshKey,
}: {
  sessionId: string | null;
  /** Changes whenever the transcript gains an event: refetch in step with it. */
  refreshKey: number;
}) {
  const [data, setData] = useState<ObservationsResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  // Start in the loading state when there is a session: the first paint must
  // not claim "the journal is empty" before the request has even started.
  const [loading, setLoading] = useState(sessionId != null);

  useEffect(() => {
    if (!sessionId) {
      setData(null);
      return;
    }
    let cancelled = false;
    setLoading(true);
    api
      .observations(sessionId)
      .then((response) => {
        if (cancelled) return;
        setData(response);
        setError(null);
      })
      .catch((exc: unknown) => {
        if (cancelled) return;
        setError(exc instanceof Error ? exc.message : String(exc));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId, refreshKey]);

  const aggregates = data?.aggregates;
  const decisions: DecisionRow[] = data?.decisions ?? [];

  return (
    <section className="obs-view" aria-busy={loading}>
      <PageHeader
        title="Наблюдения"
        description="Что агент делал, что получилось и во сколько это обошлось"
      />
      {error ? (
        <p className="obs-error" role="alert">
          Не удалось загрузить наблюдения: {error}
        </p>
      ) : null}
      {aggregates ? (
        <div className="obs-metrics">
          <Metric label="шагов" value={String(aggregates.steps)} />
          <Metric label="вызовов инструментов" value={String(aggregates.tool_calls)} />
          <Metric label="из кэша" value={String(aggregates.cache_hits)} />
          <Metric label="ошибок" value={String(aggregates.errors)} />
          <Metric label="стоимость" value={`$${aggregates.cost_usd.toFixed(2)}`} />
        </div>
      ) : null}
      {decisions.length === 0 && !loading ? (
        <p className="obs-empty">Журнал пуст: агент ещё не сделал ни одного шага.</p>
      ) : null}
      {decisions.length > 0 ? (
        <table className="obs-table">
          <thead>
            <tr>
              <th scope="col">#</th>
              <th scope="col">Шаг</th>
              <th scope="col">Инструмент</th>
              <th scope="col">Результат</th>
              <th scope="col">Стоимость</th>
            </tr>
          </thead>
          <tbody>
            {decisions.map((row) => (
              <tr key={row.seq}>
                <td className="obs-num">{row.seq}</td>
                <td>
                  <span className="obs-action">{row.action}</span>
                  {row.rationale ? <span className="obs-rationale">{row.rationale}</span> : null}
                </td>
                <td>{row.skill ? `${row.tool ?? "—"} · ${row.skill}` : (row.tool ?? "—")}</td>
                <td>{OUTCOME_LABEL[row.outcome] ?? row.outcome}</td>
                <td className="obs-num">{row.cost_usd ? `$${row.cost_usd.toFixed(2)}` : "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : null}
    </section>
  );
}
