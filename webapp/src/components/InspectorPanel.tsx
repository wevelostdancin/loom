import { useState } from "react";

import type { SessionEvent } from "../api/types";
import type { FoldResult } from "../lib/events";
import type { AppState } from "../store/appStore";
import { ArtifactsPanel } from "../views/ArtifactsPanel";
import { CostView } from "../views/CostView";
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
      {steps.length === 0 ? (
        <p className="inspector-empty">Шагов пока нет.</p>
      ) : (
        <ul className="inspector-steps">
          {steps.map((step) => (
            <li className="inspector-step" key={step.seq} data-tone={step.tone}>
              <span className="status-dot" aria-hidden="true" />
              <span className="inspector-step-label">{step.label}</span>
            </li>
          ))}
        </ul>
      )}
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
        <b>{session?.mode === "reproduce" ? "Reproduce" : "Explore"}</b>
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
  // A conversation has no report: the tab would be a dead end (the header
  // drops the same tab for the same reason).
  const tabs = fold.analysis === false ? TABS.filter((item) => item.key !== "report") : TABS;
  const activeTab = tabs.some((item) => item.key === tab) ? tab : "plan";
  const focusTab = (index: number) => {
    const next = tabs[(index + tabs.length) % tabs.length];
    if (!next) return;
    setTab(next.key);
    window.requestAnimationFrame(() =>
      document.getElementById(`inspector-tab-${next.key}`)?.focus(),
    );
  };
  return (
    <aside className="inspector" aria-label="Инспектор сессии">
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
        {activeTab === "metrics" ? <CostView cost={state.cost} /> : null}
        {activeTab === "report" ? <ReportTab state={state} onOpenReport={onOpenReport} /> : null}
      </div>
    </aside>
  );
}
