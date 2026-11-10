import { useEffect, useState } from "react";

import { useMediaQuery } from "../lib/useMediaQuery";
import { MODE_LABEL, modeOf } from "../lib/mode";

import type { SessionEvent, VerdictMetric } from "../api/types";
import type { FoldResult } from "../lib/events";
import type { AppState } from "../store/appStore";
import { ArtifactsPanel } from "../views/ArtifactsPanel";
import { Icon } from "./Icons";

import "./inspectorPanel.css";

type InspectorTab = "plan" | "files" | "metrics" | "report";

const TABS: { key: InspectorTab; label: string }[] = [
  { key: "plan", label: "План" },
  { key: "files", label: "Файлы" },
  { key: "metrics", label: "Метрики" },
  { key: "report", label: "Отчёт" },
];

interface StepRow {
  seq: number;
  label: string;
  tone: string;
}

/** The last journal steps, newest last: the plan as it actually ran. */
function recentSteps(events: readonly SessionEvent[]): StepRow[] {
  const rows: StepRow[] = [];
  for (const event of events) {
    if (event.kind !== "agent_step" && event.kind !== "stage") continue;
    const payload = event.payload ?? {};
    const tool = typeof payload.tool === "string" ? payload.tool : "";
    const node = typeof payload.node === "string" ? payload.node : "";
    const outcome = typeof payload.outcome === "string" ? payload.outcome : "";
    rows.push({
      seq: event.seq,
      label: tool || node || event.kind,
      tone: outcome === "error" ? "err" : outcome === "ok" ? "ok" : "run",
    });
  }
  return rows.slice(-14);
}

/** The status a screen reader must hear: the dot alone carries no meaning. */
const PLAN_STATUS_WORD: Record<string, string> = {
  done: "готово",
  error: "ошибка",
  running: "идёт",
  skipped: "пропущен",
  idle: "не запускался",
};

/** Node status of a compiled plan step -> the tone the dot understands. */
function planTone(status: string): string {
  if (status === "done") return "ok";
  if (status === "error") return "err";
  if (status === "running") return "run";
  // A skipped step is not "never started": it gets its own muted tone.
  if (status === "skipped") return "skip";
  return "idle";
}

function PlanTab({ fold, events }: { fold: FoldResult; events: readonly SessionEvent[] }) {
  const steps = recentSteps(events);
  const percent = fold.chain?.percent ?? fold.progress ?? null;
  return (
    <div className="inspector-section">
      {fold.chain ? (
        <div className="inspector-plan">
          <div className="inspector-plan-head">
            <span className="inspector-plan-label">План</span>
            <span className="inspector-plan-meta mono">
              {fold.chain.completed ?? 0}/{fold.chain.total ?? "?"}
            </span>
          </div>
          <div
            className="inspector-plan-bar"
            role="progressbar"
            aria-label="Прогресс плана"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={percent ?? undefined}
            aria-valuetext={percent == null ? "прогресс неизвестен" : `${percent}%`}
          >
            <span style={{ width: percent == null ? "100%" : `${percent}%` }} />
          </div>
          {fold.chain.step ? <p className="inspector-plan-step">{fold.chain.step}</p> : null}
        </div>
      ) : null}
      {fold.plan && fold.plan.length > 0 ? (
        <div className="inspector-plan-macro">
          <p className="inspector-plan-label">План · {fold.plan.length} шагов</p>
          <ul className="inspector-steps">
            {fold.plan.map((step) => (
              <li
                className="inspector-step"
                key={step.id}
                data-tone={planTone(step.status)}
                // The dependency list is the one field a row cannot show:
                // it is what explains why a step is still idle.
                title={step.needs.length > 0 ? `зависит от: ${step.needs.join(", ")}` : undefined}
              >
                <span className="status-dot" aria-hidden="true" />
                <span className="inspector-step-label">{step.pipeline || step.id}</span>
                <span className="sr-only">{PLAN_STATUS_WORD[step.status] ?? step.status}</span>
                <span className="inspector-step-meta mono">{step.id}</span>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
      {steps.length === 0 ? (
        fold.plan && fold.plan.length > 0 ? null : (
          <p className="inspector-empty">Шагов пока нет.</p>
        )
      ) : (
        <>
          {fold.plan && fold.plan.length > 0 ? (
            <p className="inspector-plan-label">Агент · последние шаги</p>
          ) : null}
          <ul className="inspector-steps">
            {steps.map((step) => (
              <li className="inspector-step" key={step.seq} data-tone={step.tone}>
                <span className="status-dot" aria-hidden="true" />
                <span className="inspector-step-label">{step.label}</span>
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}

/**
 * Three significant digits, shared by the value and its threshold.
 *
 * A duplication rate of 0.0004 against a 0.001 threshold is a real finding,
 * and toFixed(3) rendered both as "0": the pair must be formatted together.
 */
function formatMetric(value: number): string {
  if (value === 0) return "0";
  if (Math.abs(value) >= 0.01) {
    return value.toFixed(3).replace(/0+$/, "").replace(/\.$/, "");
  }
  return value.toPrecision(3);
}

/**
 * One metric as a bullet chart: the value against its threshold.
 *
 * A bioinformatician reads "log2FC correlation 0.94, threshold 0.85" in one
 * glance only when the number is drawn against the bar it must clear. The
 * word always accompanies the colour, so the meaning never rides on hue
 * alone, and a metric that could not be computed is neutral, never red.
 */
function MetricRow({ metric }: { metric: VerdictMetric }) {
  const value = metric.value;
  const threshold = metric.threshold;
  // Scale to the data, not to 1: a rate of 0.02 against a 0.05 threshold is
  // invisible on a 0..1 axis. The 10% headroom keeps the tick inside the bar.
  const scale = Math.max(value ?? 0, threshold ?? 0) * 1.1 || 1;
  const fill = value === null ? 0 : Math.max(0, Math.min(100, (value / scale) * 100));
  // A missing threshold draws no tick: an invented one would claim a
  // requirement the run never declared.
  const mark = threshold === null ? null : Math.max(0, Math.min(100, (threshold / scale) * 100));
  const shown = value === null ? "—" : formatMetric(value);
  const thresholdLabel = threshold === null ? "—" : formatMetric(threshold);
  const state = value === null ? "na" : metric.passed ? "pass" : "fail";
  const word = state === "na" ? "нет данных" : state === "pass" ? "PASS" : "FAIL";
  return (
    <li className="inspector-metric">
      <div className="inspector-metric-head">
        <span className="inspector-metric-name">{metric.name}</span>
        <span className="inspector-metric-word" data-state={state}>
          {word}
        </span>
      </div>
      <div
        className="inspector-metric-track"
        role="img"
        aria-label={`${metric.name}: ${shown}, порог ${thresholdLabel}`}
      >
        <span className="inspector-metric-fill" data-state={state} style={{ width: `${fill}%` }} />
        {mark === null ? null : (
          <span className="inspector-metric-threshold" style={{ left: `${mark}%` }} />
        )}
      </div>
      <div className="inspector-metric-foot mono">
        <span>{shown}</span>
        <span>порог {thresholdLabel}</span>
      </div>
    </li>
  );
}

/**
 * Calibration evidence of the latest verdict.
 *
 * The report holds the prose; this panel holds the numbers, so a researcher
 * can tell a genuine reproduction from a near miss without opening the
 * Markdown. A run without calibration says so instead of drawing an empty
 * chart that would read as "passed".
 */
function MetricsTab({
  verdict,
}: {
  verdict: {
    verdict: string;
    metrics?: VerdictMetric[] | null;
    interventions_count?: number;
  } | null;
}) {
  // The API decodes whatever the cell holds: a row written before v4 has
  // NULL and a corrupt cell is not an array. Neither may take the panel down.
  const metrics = Array.isArray(verdict?.metrics) ? verdict.metrics : [];
  if (!verdict) {
    return <p className="inspector-empty">Вердикт ещё не посчитан.</p>;
  }
  return (
    <div className="inspector-section">
      <p className="inspector-kv">
        <span>Вердикт</span>
        <b>{verdict.verdict}</b>
      </p>
      {metrics.length === 0 ? (
        <p className="inspector-empty">
          Метрик в этом вердикте нет: прогон не сравнивался с эталоном либо вердикт записан до того,
          как платформа начала хранить метрики.
        </p>
      ) : (
        <ul className="inspector-metrics">
          {metrics.map((metric) => (
            <MetricRow key={metric.name} metric={metric} />
          ))}
        </ul>
      )}
      {verdict.interventions_count != null ? (
        <p className="inspector-kv">
          <span>Интервенции</span>
          <b>{verdict.interventions_count}</b>
        </p>
      ) : null}
    </div>
  );
}

function ReportTab({ state, onOpenReport }: { state: AppState; onOpenReport: () => void }) {
  const session = state.current?.session ?? null;
  const verdict = state.current?.verdict ?? null;
  return (
    <div className="inspector-section">
      <p className="inspector-kv">
        <span>Вердикт</span>
        <b>{verdict?.verdict ?? "ещё нет"}</b>
      </p>
      <p className="inspector-kv">
        <span>Режим</span>
        <b>{MODE_LABEL[modeOf(session?.mode)]}</b>
      </p>
      <p className="inspector-kv">
        <span>Пайплайн</span>
        <b className="mono">{session?.pipeline_name ?? "—"}</b>
      </p>
      <button
        type="button"
        className="btn btn-ghost btn-sm"
        onClick={onOpenReport}
        disabled={!session?.has_report}
        title={session?.has_report ? "Открыть отчёт" : "Отчёт ещё не готов"}
      >
        <Icon name="report" size={14} /> Открыть отчёт
      </button>
    </div>
  );
}

/**
 * The session inspector: the plan, the artifacts, the metrics and the report
 * one click away, next to the transcript rather than replacing it.
 */
export function InspectorPanel({
  state,
  fold,
  onOpenReport,
}: {
  state: AppState;
  fold: FoldResult;
  onOpenReport: () => void;
}) {
  const [tab, setTab] = useState<InspectorTab>("plan");
  // Below 1100px the inspector used to be display:none, which silently took
  // the artifacts (RO-Crate, trace, report) away from the researcher. It is a
  // drawer there instead: reachable, closable, and never a dead end.
  const overlay = useMediaQuery("(max-width: 1099.98px)");
  const [open, setOpen] = useState(false);

  useEffect(() => {
    if (!overlay) {
      setOpen(false);
      return;
    }
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.stopPropagation();
        setOpen(false);
        document.getElementById("inspector-toggle")?.focus();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [overlay, open]);
  // A conversation has no report: the tab would be a dead end (the header
  // drops the same tab for the same reason).
  const tabs = fold.analysis === false ? TABS.filter((item) => item.key !== "report") : TABS;
  const activeTab = tabs.some((item) => item.key === tab) ? tab : "plan";

  // The drawer covers the page: the keyboard must move into it, or Tab walks
  // the content hidden behind the backdrop.
  useEffect(() => {
    if (!overlay || !open) return;
    window.requestAnimationFrame(() =>
      document.getElementById(`inspector-tab-${activeTab}`)?.focus(),
    );
  }, [overlay, open, activeTab]);

  const focusTab = (index: number) => {
    const next = tabs[(index + tabs.length) % tabs.length];
    if (!next) return;
    setTab(next.key);
    window.requestAnimationFrame(() =>
      document.getElementById(`inspector-tab-${next.key}`)?.focus(),
    );
  };
  return (
    <>
      <button
        type="button"
        id="inspector-toggle"
        className="inspector-toggle"
        aria-expanded={open}
        aria-controls="inspector-shell"
        onClick={() => setOpen((value) => !value)}
      >
        <Icon name="list" size={16} />
        Инспектор
      </button>
      {overlay && open ? (
        <div className="inspector-backdrop" aria-hidden="true" onClick={() => setOpen(false)} />
      ) : null}
      <aside
        className="inspector"
        id="inspector-shell"
        aria-label="Инспектор сессии"
        data-open={open}
        {...(overlay && !open ? { inert: "" } : {})}
      >
        <div
          className="inspector-tabs"
          role="tablist"
          aria-label="Инспектор"
          onKeyDown={(event) => {
            const index = tabs.findIndex((item) => item.key === activeTab);
            if (event.key === "ArrowRight") {
              event.preventDefault();
              focusTab(index + 1);
            } else if (event.key === "ArrowLeft") {
              event.preventDefault();
              focusTab(index - 1);
            } else if (event.key === "Home") {
              event.preventDefault();
              focusTab(0);
            } else if (event.key === "End") {
              event.preventDefault();
              focusTab(tabs.length - 1);
            }
          }}
        >
          {tabs.map((item) => (
            <button
              key={item.key}
              type="button"
              role="tab"
              id={`inspector-tab-${item.key}`}
              tabIndex={activeTab === item.key ? 0 : -1}
              aria-selected={activeTab === item.key}
              aria-controls="inspector-panel"
              className="inspector-tab"
              onClick={() => setTab(item.key)}
            >
              {item.label}
            </button>
          ))}
        </div>
        <div
          className="inspector-body"
          role="tabpanel"
          id="inspector-panel"
          aria-labelledby={`inspector-tab-${activeTab}`}
        >
          {activeTab === "plan" ? <PlanTab fold={fold} events={state.events} /> : null}
          {activeTab === "files" ? (
            <ArtifactsPanel sessionId={state.currentId} artifacts={state.artifacts} />
          ) : null}
          {activeTab === "metrics" ? <MetricsTab verdict={state.current?.verdict ?? null} /> : null}
          {activeTab === "report" ? <ReportTab state={state} onOpenReport={onOpenReport} /> : null}
        </div>
      </aside>
    </>
  );
}
