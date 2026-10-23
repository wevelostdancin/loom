import { useState } from "react";

import type { SessionStatus } from "../api/types";
import {
  NODE_STATUS_LABEL,
  nodeDetail,
  type FoldResult,
  type GraphNode,
  type NodeStatus,
} from "../lib/events";
import { STATUS_LABEL } from "../lib/format";
import "./GraphView.css";

/** Legend order — every status the fold can emit. */
const STATUS_ORDER: readonly NodeStatus[] = [
  "idle",
  "running",
  "done",
  "waiting_hitl",
  "error",
  "skipped",
];

/** Full-size geometry; the compact right-hand panel uses about 2/3 of it. */
const ROW = 38;
const NODE_H = 32;
const TOP = 16;
const SUB_ROW = 46;
const SUB_H = 38;

const ZOOMS = [1, 1.4, 1.9] as const;

interface Box {
  x: number;
  y: number;
  w: number;
  h: number;
  index: number;
}

/** Russian plural form for a count (process/processa/processov). */
function plural(count: number, one: string, few: string, many: string): string {
  const mod10 = count % 10;
  const mod100 = count % 100;
  if (mod10 === 1 && mod100 !== 11) return one;
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return few;
  return many;
}

export function GraphView({
  fold,
  status,
  compact = false,
}: {
  fold: FoldResult | null;
  status: SessionStatus | null;
  /** Smaller, denser rendering for the live panel next to the transcript. */
  compact?: boolean;
}) {
  const [showReturns, setShowReturns] = useState(false);
  const [zoomIndex, setZoomIndex] = useState(0);
  const [selected, setSelected] = useState<string | null>(null);
  const nodes = fold?.graph.nodes ?? [];
  const mainNodes = nodes
    .filter((node) => node.kind !== "subprocess")
    .sort((left, right) => left.layer - right.layer);
  const subprocesses = nodes.filter((node) => node.kind === "subprocess");

  if (!fold || nodes.every((node) => node.status === "idle")) {
    return (
      <div className="empty">
        <div>
          <div className="empty-title">Граф выполнения</div>
          Граф появится, когда сессия начнёт выполняться.
        </div>
      </div>
    );
  }

  const hasSubprocess = subprocesses.length > 0;
  const row = compact ? 26 : ROW;
  const nodeH = compact ? 21 : NODE_H;
  const top = compact ? 8 : TOP;
  const subRow = compact ? 32 : SUB_ROW;
  const subH = compact ? 24 : SUB_H;
  const mainX = hasSubprocess ? (compact ? 6 : 20) : compact ? 8 : 24;
  const mainW = hasSubprocess ? (compact ? 176 : 226) : compact ? 292 : 300;
  const subX = mainX + mainW + (compact ? 8 : 30);
  const subW = compact ? 118 : 176;
  const viewW = hasSubprocess ? subX + subW + 6 : mainX + mainW + 8;
  const runIndex = mainNodes.findIndex((node) => node.id === "run_pipeline");
  const mainBottom = top + Math.max(0, mainNodes.length - 1) * row + nodeH;
  const subTop = top + Math.max(0, runIndex) * row;
  const subBottom = subTop + Math.max(0, subprocesses.length - 1) * subRow + subH;
  const viewH = Math.max(mainBottom + 14, hasSubprocess ? subBottom + 10 : 0);

  const positions = new Map<string, Box>();
  mainNodes.forEach((node, index) => {
    positions.set(node.id, { x: mainX, y: top + index * row, w: mainW, h: nodeH, index });
  });

  const subPositions = new Map<string, Box>();
  subprocesses.forEach((node, index) => {
    subPositions.set(node.id, {
      x: subX,
      y: subTop + index * subRow,
      w: subW,
      h: subH,
      index,
    });
  });

  const count = (wanted: NodeStatus) => mainNodes.filter((node) => node.status === wanted).length;

  // Skipped stages bypass in a left lane; the final segment is vertical, so the arrow points down.
  const edgePath = (source: Box, target: Box): string => {
    const x1 = source.x + source.w / 2;
    const y1 = source.y + source.h;
    const x2 = target.x + target.w / 2;
    const y2 = target.y;
    if (target.index - source.index > 1) {
      const lane = Math.max(2, mainX - (compact ? 3 : 10));
      const slack = compact ? 3 : 5;
      return `M ${x1} ${y1} L ${lane} ${y1 + slack} L ${lane} ${y2 - slack} L ${x2} ${y2 - slack} L ${x2} ${y2}`;
    }
    return `M ${x1} ${y1} L ${x2} ${y2}`;
  };

  const rejectPath = (source: Box, target: Box): string => {
    const x1 = source.x;
    const y1 = source.y + source.h / 2;
    const x2 = target.x;
    const y2 = target.y + target.h / 2;
    const lane = Math.max(1, mainX - (compact ? 2 : 12));
    return `M ${x1} ${y1} C ${lane} ${y1}, ${lane} ${y2}, ${x2} ${y2}`;
  };

  const zoom = ZOOMS[zoomIndex] ?? 1;
  const zoomedW = viewW / zoom;
  const viewX = (viewW - zoomedW) / 2;
  const selectedNode = [...mainNodes, ...subprocesses].find((node) => node.id === selected) ?? null;
  const selectedDetail = selectedNode ? nodeDetail(selectedNode) : null;

  return (
    <section
      className="graph-view"
      data-compact={compact ? "true" : undefined}
      aria-labelledby={compact ? "graph-title-mini" : "graph-title"}
    >
      <header className="graph-head">
        <div className="graph-heading">
          <h2 className="graph-title" id={compact ? "graph-title-mini" : "graph-title"}>
            {compact ? "Ход выполнения" : "Граф выполнения"}
          </h2>
          <p className="graph-meta">
            {mainNodes.length} этапов
            {hasSubprocess
              ? ` · ${subprocesses.length} ${plural(subprocesses.length, "процесс", "процесса", "процессов")} Nextflow`
              : ""}
            {status ? ` · сессия: ${STATUS_LABEL[status]}` : ""}
          </p>
        </div>
        <div className="graph-actions">
          <button
            type="button"
            className="graph-action"
            aria-pressed={showReturns}
            onClick={() => setShowReturns((value) => !value)}
            title="Показать или скрыть пунктирные возвраты на предыдущий этап"
          >
            Возвраты
          </button>
          <div className="graph-zoom" role="group" aria-label="Масштаб графа">
            <button
              type="button"
              aria-label="Уменьшить граф"
              disabled={zoomIndex === 0}
              onClick={() => setZoomIndex((index) => Math.max(0, index - 1))}
            >
              −
            </button>
            <button
              type="button"
              aria-label="Сбросить масштаб"
              onClick={() => setZoomIndex(0)}
              title="Сбросить масштаб"
            >
              {ZOOMS[zoomIndex]}×
            </button>
            <button
              type="button"
              aria-label="Увеличить граф"
              disabled={zoomIndex === ZOOMS.length - 1}
              onClick={() => setZoomIndex((index) => Math.min(ZOOMS.length - 1, index + 1))}
            >
              +
            </button>
          </div>
        </div>
        <div className="graph-counts" aria-label="Сводка по статусам этапов">
          <span className="graph-count" data-status="done">
            готово <strong>{count("done")}</strong>
          </span>
          <span className="graph-count" data-status="running">
            в работе <strong>{count("running")}</strong>
          </span>
          <span className="graph-count" data-status="waiting_hitl">
            ожидает <strong>{count("waiting_hitl")}</strong>
          </span>
          <span className="graph-count" data-status="error">
            ошибки <strong>{count("error")}</strong>
          </span>
        </div>
      </header>

      <div className="graph-canvas">
        <svg
          className="graph-svg"
          viewBox={`${viewX} 0 ${zoomedW} ${viewH / zoom}`}
          preserveAspectRatio="xMidYMin meet"
          role="img"
          aria-labelledby="graph-svg-title graph-svg-desc"
        >
          <title id="graph-svg-title">Граф выполнения сессии</title>
          <desc id="graph-svg-desc">
            {`${mainNodes.length} этапов; готово ${count("done")}, в работе ${count("running")}, ожидает ${count(
              "waiting_hitl",
            )}, ошибок ${count("error")}.`}
          </desc>
          <defs>
            <marker
              id="graph-arrow"
              viewBox="0 0 8 8"
              refX={7}
              refY={4}
              markerWidth={8}
              markerHeight={8}
              markerUnits="userSpaceOnUse"
              orient="auto"
            >
              <path className="graph-arrow-head" d="M0 0 L8 4 L0 8 Z" />
            </marker>
            <marker
              id="graph-arrow-reject"
              viewBox="0 0 8 8"
              refX={7}
              refY={4}
              markerWidth={8}
              markerHeight={8}
              markerUnits="userSpaceOnUse"
              orient="auto"
            >
              <path className="graph-arrow-head graph-arrow-head-reject" d="M0 0 L8 4 L0 8 Z" />
            </marker>
          </defs>

          {fold.graph.edges.map((edge) => {
            const source = positions.get(edge.source);
            const target = positions.get(edge.target);
            if (source && target) {
              if (edge.kind === "reject" && !showReturns) return null;
              const isReject = edge.kind === "reject";
              return (
                <path
                  key={`${edge.source}-${edge.target}-${edge.kind}`}
                  className={`graph-edge${isReject ? " graph-edge-reject" : ""}`}
                  data-edge-kind={edge.kind}
                  d={isReject ? rejectPath(source, target) : edgePath(source, target)}
                  markerEnd={isReject ? "url(#graph-arrow-reject)" : "url(#graph-arrow)"}
                />
              );
            }

            const subTarget = subPositions.get(edge.target);
            if (edge.kind === "forward" && source && subTarget) {
              const x1 = source.x + source.w;
              const y1 = source.y + source.h / 2;
              const x2 = subTarget.x;
              const y2 = subTarget.y + subTarget.h / 2;
              const offset = compact ? 10 : 22;
              return (
                <path
                  key={`${edge.source}-${edge.target}-${edge.kind}`}
                  className="graph-edge graph-edge-sub"
                  data-edge-kind="forward"
                  data-sub="true"
                  d={`M ${x1} ${y1} C ${x1 + offset} ${y1}, ${x2 - offset} ${y2}, ${x2} ${y2}`}
                  markerEnd="url(#graph-arrow)"
                />
              );
            }
            return null;
          })}

          {mainNodes.map((node) => {
            const box = positions.get(node.id);
            if (!box) return null;
            return (
              <MainNode
                key={node.id}
                node={node}
                box={box}
                compact={compact}
                selected={selected === node.id}
                onSelect={() => setSelected((current) => (current === node.id ? null : node.id))}
              />
            );
          })}

          {subprocesses.map((node) => {
            const box = subPositions.get(node.id);
            if (!box) return null;
            return (
              <SubprocessNode
                key={node.id}
                node={node}
                box={box}
                compact={compact}
                selected={selected === node.id}
                onSelect={() => setSelected((current) => (current === node.id ? null : node.id))}
              />
            );
          })}
        </svg>
      </div>

      <ul className="graph-legend" aria-label="Легенда статусов">
        {STATUS_ORDER.map((statusKey) => (
          <li className="graph-legend-item" key={statusKey} data-status={statusKey}>
            <span className="graph-legend-dot" aria-hidden="true" />
            {NODE_STATUS_LABEL[statusKey]}
          </li>
        ))}
      </ul>
      {selectedNode ? (
        <div className="graph-detail" role="status">
          <div className="graph-detail-text">
            <strong>{selectedNode.label}</strong>
            <span>{NODE_STATUS_LABEL[selectedNode.status]}</span>
            {selectedDetail ? <code>тег {selectedDetail}</code> : null}
            <small>{selectedNode.kind === "gate" ? "точка утверждения" : "этап пайплайна"}</small>
          </div>
          <button
            type="button"
            className="graph-detail-close"
            aria-label="Закрыть описание этапа"
            onClick={() => setSelected(null)}
          >
            ×
          </button>
        </div>
      ) : null}
      <p className="graph-caption">
        {compact
          ? "Нажмите на этап, чтобы увидеть детали. Возвраты скрыты, пока не включены."
          : "Ромб обозначает точку утверждения, пунктир — возврат на предыдущий этап. Нажмите на вершину, чтобы увидеть детали. Статус продублирован подписью, цвет не является единственным носителем информации."}
      </p>
    </section>
  );
}

function MainNode({
  node,
  box,
  compact,
  selected,
  onSelect,
}: {
  node: GraphNode;
  box: Box;
  compact: boolean;
  selected: boolean;
  onSelect: () => void;
}) {
  const isGate = node.kind === "gate";
  const textX = isGate ? (compact ? 22 : 27) : compact ? 20 : 24;
  const labelY = compact ? 13 : 15;
  const statusY = compact ? 20 : 28;
  const status = NODE_STATUS_LABEL[node.status];
  return (
    <g
      className="graph-node"
      data-kind={node.kind}
      data-status={node.status}
      data-selected={selected ? "true" : undefined}
      transform={`translate(${box.x}, ${box.y})`}
      role="button"
      tabIndex={0}
      aria-label={`${node.label}: ${status}`}
      onClick={onSelect}
      onKeyDown={(event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          onSelect();
        }
      }}
    >
      <title>{`${node.label} — ${status}`}</title>
      <rect
        className="graph-node-bg"
        width={box.w}
        height={box.h}
        rx={isGate ? (compact ? 10.5 : 16) : compact ? 6 : 8}
      />
      {isGate ? (
        <path
          className="graph-gate-mark"
          d={compact ? "M12 8 L17 13 L12 18 L7 13 Z" : "M14 12 L20 18 L14 24 L8 18 Z"}
        />
      ) : (
        <circle
          className="graph-node-dot"
          cx={compact ? 11 : 13}
          cy={compact ? 10.5 : 16}
          r={compact ? 2.8 : 3.5}
        />
      )}
      <text className="graph-node-label" x={textX} y={labelY}>
        {node.label}
      </text>
      <text className="graph-node-status" x={textX} y={statusY}>
        {status}
      </text>
    </g>
  );
}

function SubprocessNode({
  node,
  box,
  compact,
  selected,
  onSelect,
}: {
  node: GraphNode;
  box: Box;
  compact: boolean;
  selected: boolean;
  onSelect: () => void;
}) {
  const detail = nodeDetail(node);
  const status = NODE_STATUS_LABEL[node.status];
  return (
    <g
      className="graph-sub"
      data-status={node.status}
      data-selected={selected ? "true" : undefined}
      transform={`translate(${box.x}, ${box.y})`}
      role="button"
      tabIndex={0}
      aria-label={`${node.label}: ${status}`}
      onClick={onSelect}
      onKeyDown={(event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          onSelect();
        }
      }}
    >
      <title>{`${node.label} — ${status}${detail ? `, тег ${detail}` : ""}`}</title>
      <rect className="graph-sub-bg" width={box.w} height={box.h} rx={6} />
      <text className="graph-sub-label" x={compact ? 8 : 11} y={compact ? 11 : 14}>
        {node.label}
      </text>
      <text className="graph-sub-status" x={compact ? 8 : 11} y={compact ? 19 : 25}>
        {status}
      </text>
      {!compact && detail ? (
        <text className="graph-sub-detail" x={11} y={35}>
          {`тег ${detail}`}
        </text>
      ) : null}
    </g>
  );
}
