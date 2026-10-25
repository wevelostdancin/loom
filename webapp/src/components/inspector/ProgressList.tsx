/**
 * Compact stage progress for the transcript inspector (Graph 2.0, T1.5).
 *
 * Replaces the old 8–9px mini-graph: one 32px row per stage, the current stage
 * pinned to the top while the list scrolls, and a single "Открыть граф" action
 * that deep-links into the canvas.
 */

import { useId, useMemo } from "react";

import { NODE_STATUS_LABEL, type FoldResult, type GraphNode } from "../../lib/events";
import { plural } from "../../lib/format";
import "./ProgressList.css";

export interface ProgressListProps {
  fold: FoldResult | null;
  /** Called with the stage to reveal in the graph tab. */
  onOpenGraph: (nodeId: string) => void;
}

function currentStage(stages: readonly GraphNode[]): GraphNode | null {
  return (
    stages.find((node) => node.status === "waiting_hitl") ??
    stages.find((node) => node.status === "running") ??
    [...stages].reverse().find((node) => node.status !== "idle") ??
    stages[0] ??
    null
  );
}

function StageMark({ node }: { node: GraphNode }) {
  if (node.kind === "gate") {
    return (
      <span
        className="progress-mark progress-mark-gate"
        data-status={node.status}
        aria-hidden="true"
      />
    );
  }
  return <span className="progress-mark" data-status={node.status} aria-hidden="true" />;
}

export function ProgressList({ fold, onOpenGraph }: ProgressListProps) {
  const titleId = useId();
  const stages = useMemo(
    () =>
      (fold?.graph.nodes ?? [])
        .filter((node) => node.kind !== "subprocess")
        .sort((left, right) => left.layer - right.layer),
    [fold],
  );
  const processCount = useMemo(
    () => (fold?.graph.nodes ?? []).filter((node) => node.kind === "subprocess").length,
    [fold],
  );
  const current = currentStage(stages);
  const others = current ? stages.filter((node) => node.id !== current.id) : stages;

  return (
    <section className="progress-list" aria-labelledby={titleId}>
      <header className="progress-head">
        <div className="progress-heading">
          <h2 className="progress-title" id={titleId}>
            Ход выполнения
          </h2>
          <p className="progress-sub">
            {stages.length} {plural(stages.length, "этап", "этапа", "этапов")}
            {processCount > 0
              ? ` · ${processCount} ${plural(processCount, "процесс", "процесса", "процессов")}`
              : ""}
          </p>
        </div>
        <button
          type="button"
          className="progress-open"
          disabled={!current}
          onClick={() => {
            if (current) onOpenGraph(current.id);
          }}
        >
          Открыть граф
        </button>
      </header>

      {stages.length === 0 ? (
        <p className="progress-empty">Этапы появятся после первого события сессии.</p>
      ) : (
        <>
          {current ? (
            <div className="progress-current" aria-current="step">
              <StageMark node={current} />
              <span className="progress-name">{current.label}</span>
              <span className="progress-meta">
                Сейчас · {NODE_STATUS_LABEL[current.status]}
                {current.detail ? ` · ${current.detail}` : ""}
              </span>
            </div>
          ) : null}
          {others.length > 0 ? (
            <ol className="progress-track" aria-label="Этапы выполнения">
              {others.map((node) => (
                <li
                  key={node.id}
                  className="progress-row"
                  data-status={node.status}
                  data-gate={node.kind === "gate" ? "true" : undefined}
                >
                  <StageMark node={node} />
                  <span className="progress-name">{node.label}</span>
                  <span className="progress-meta">
                    {NODE_STATUS_LABEL[node.status]}
                    {node.detail ? ` · ${node.detail}` : ""}
                  </span>
                </li>
              ))}
            </ol>
          ) : null}
        </>
      )}
    </section>
  );
}
