/**
 * Node inspector. A dock on wide screens, a bottom sheet on narrow ones —
 * the placement is CSS, the component only owns the content.
 *
 * Duration and attempts are not part of the fold yet, so they render as an
 * em dash instead of inventing numbers.
 */

import { NODE_STATUS_LABEL, nodeDetail, type GraphNode } from "../../lib/events";
import { Icon } from "../Icons";

export interface NodeInspectorProps {
  node: GraphNode;
  onClose(): void;
  /** "Найти в отчёте" — the report view owns the actual search. */
  onFindInReport?: (nodeId: string) => void;
}

const KIND_LABEL: Record<GraphNode["kind"], string> = {
  stage: "Этап пайплайна",
  gate: "Точка утверждения",
  subprocess: "Процесс Nextflow",
};

export function NodeInspector({ node, onClose, onFindInReport }: NodeInspectorProps) {
  const detail = nodeDetail(node);
  return (
    <aside className="graph-inspector" aria-label="Инспектор этапа">
      <header className="graph-inspector-head">
        <div className="graph-inspector-heading">
          <p className="graph-inspector-kind">{KIND_LABEL[node.kind]}</p>
          <h3 className="graph-inspector-title">{node.label}</h3>
        </div>
        <button
          type="button"
          className="graph-icon-btn"
          aria-label="Закрыть инспектор"
          title="Закрыть (Esc)"
          onClick={onClose}
        >
          <Icon name="close" size={14} />
        </button>
      </header>

      <p className="graph-inspector-status" data-status={node.status}>
        <span className="graph-inspector-dot" aria-hidden="true" />
        {NODE_STATUS_LABEL[node.status]}
      </p>

      <dl className="graph-inspector-facts">
        <div className="graph-fact">
          <dt>Длительность</dt>
          <dd>—</dd>
        </div>
        <div className="graph-fact">
          <dt>Тег</dt>
          <dd>{detail ?? "—"}</dd>
        </div>
        <div className="graph-fact">
          <dt>Попытки</dt>
          <dd>—</dd>
        </div>
        <div className="graph-fact">
          <dt>Слой</dt>
          <dd>{node.layer}</dd>
        </div>
      </dl>

      <div className="graph-inspector-detail">
        <p className="graph-inspector-label">Детали</p>
        <code className="graph-inspector-raw">{detail ?? "Нет дополнительных данных"}</code>
      </div>

      {onFindInReport ? (
        <div className="graph-inspector-actions">
          <button
            type="button"
            className="graph-action-primary"
            onClick={() => onFindInReport(node.id)}
          >
            Найти в отчёте
          </button>
        </div>
      ) : null}
    </aside>
  );
}
