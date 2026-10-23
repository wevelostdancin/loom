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

const ROW = 46;
const NODE_H = 38;
const TOP = 24;
const SUB_ROW = 60;
const SUB_H = 52;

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
}: {
  fold: FoldResult | null;
  status: SessionStatus | null;
}) {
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
  const mainX = hasSubprocess ? 28 : 44;
  const mainW = hasSubprocess ? 240 : 280;
  const viewW = hasSubprocess ? 560 : 364;
  const runIndex = mainNodes.findIndex((node) => node.id === "run_pipeline");
  const mainBottom = TOP + Math.max(0, mainNodes.length - 1) * ROW + NODE_H;
  const subTop = TOP + Math.max(0, runIndex) * ROW;
  const subBottom = subTop + Math.max(0, subprocesses.length - 1) * SUB_ROW + SUB_H;
  const viewH = Math.max(mainBottom + 24, hasSubprocess ? subBottom + 18 : 0, 320);

  const positions = new Map<string, Box>();
  mainNodes.forEach((node, index) => {
    positions.set(node.id, { x: mainX, y: TOP + index * ROW, w: mainW, h: NODE_H, index });
  });

  const subPositions = new Map<string, Box>();
  subprocesses.forEach((node, index) => {
    subPositions.set(node.id, {
      x: 328,
      y: subTop + index * SUB_ROW,
      w: 206,
      h: SUB_H,
      index,
    });
  });

  const count = (wanted: NodeStatus) => mainNodes.filter((node) => node.status === wanted).length;

  const edgePath = (source: Box, target: Box): string => {
    const x1 = source.x + source.w / 2;
    const y1 = source.y + source.h;
    const x2 = target.x + target.w / 2;
    const y2 = target.y;
    if (target.index - source.index > 1) {
      const bend = Math.min(64, 24 + (target.index - source.index) * 7);
      return `M ${x1} ${y1} C ${x1 + bend} ${y1 + 14}, ${x2 + bend} ${y2 - 14}, ${x2} ${y2}`;
    }
    return `M ${x1} ${y1} L ${x2} ${y2}`;
  };

  const rejectPath = (source: Box, target: Box): string => {
    const x1 = source.x;
    const y1 = source.y + source.h / 2;
    const x2 = target.x;
    const y2 = target.y + target.h / 2;
    const bend = Math.max(6, mainX - 34);
    return `M ${x1} ${y1} C ${bend} ${y1}, ${bend} ${y2}, ${x2} ${y2}`;
  };

  return (
    <section className="graph-view" aria-labelledby="graph-title">
      <header className="graph-head">
        <div className="graph-heading">
          <h2 className="graph-title" id="graph-title">
            Граф выполнения
          </h2>
          <p className="graph-meta">
            {mainNodes.length} этапов
            {hasSubprocess
              ? ` · ${subprocesses.length} ${plural(subprocesses.length, "процесс", "процесса", "процессов")} Nextflow`
              : ""}
            {status ? ` · сессия: ${STATUS_LABEL[status]}` : ""}
          </p>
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
          viewBox={`0 0 ${viewW} ${viewH}`}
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
              markerWidth={6}
              markerHeight={6}
              orient="auto-start-reverse"
            >
              <path className="graph-arrow-head" d="M0 0 L8 4 L0 8 Z" />
            </marker>
            <marker
              id="graph-arrow-reject"
              viewBox="0 0 8 8"
              refX={7}
              refY={4}
              markerWidth={6}
              markerHeight={6}
              orient="auto-start-reverse"
            >
              <path className="graph-arrow-head graph-arrow-head-reject" d="M0 0 L8 4 L0 8 Z" />
            </marker>
          </defs>

          {fold.graph.edges.map((edge) => {
            const source = positions.get(edge.source);
            const target = positions.get(edge.target);
            if (source && target) {
              return edge.kind === "reject" ? (
                <path
                  key={`${edge.source}-${edge.target}-${edge.kind}`}
                  className="graph-edge graph-edge-reject"
                  d={rejectPath(source, target)}
                  markerEnd="url(#graph-arrow-reject)"
                />
              ) : (
                <path
                  key={`${edge.source}-${edge.target}-${edge.kind}`}
                  className="graph-edge"
                  d={edgePath(source, target)}
                  markerEnd="url(#graph-arrow)"
                />
              );
            }

            const subTarget = subPositions.get(edge.target);
            if (edge.kind === "forward" && source && subTarget) {
              const x1 = source.x + source.w;
              const y1 = source.y + source.h / 2;
              const x2 = subTarget.x;
              const y2 = subTarget.y + subTarget.h / 2;
              return (
                <path
                  key={`${edge.source}-${edge.target}-${edge.kind}`}
                  className="graph-edge graph-edge-sub"
                  d={`M ${x1} ${y1} C ${x1 + 22} ${y1}, ${x2 - 22} ${y2}, ${x2} ${y2}`}
                  markerEnd="url(#graph-arrow)"
                />
              );
            }
            return null;
          })}

          {mainNodes.map((node) => {
            const box = positions.get(node.id);
            if (!box) return null;
            return <MainNode key={node.id} node={node} box={box} />;
          })}

          {subprocesses.map((node) => {
            const box = subPositions.get(node.id);
            if (!box) return null;
            return <SubprocessNode key={node.id} node={node} box={box} />;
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
      <p className="graph-caption">
        Ромб обозначает точку утверждения, пунктир — возврат на предыдущий этап. Статус каждой
        вершины продублирован подписью, цвет не является единственным носителем информации.
      </p>
    </section>
  );
}

function MainNode({ node, box }: { node: GraphNode; box: Box }) {
  const isGate = node.kind === "gate";
  const textX = isGate ? 27 : 24;
  return (
    <g
      className="graph-node"
      data-kind={node.kind}
      data-status={node.status}
      transform={`translate(${box.x}, ${box.y})`}
    >
      <rect className="graph-node-bg" width={box.w} height={box.h} rx={isGate ? 19 : 8} />
      {isGate ? (
        <path className="graph-gate-mark" d="M14 13 L20 19 L14 25 L8 19 Z" />
      ) : (
        <circle className="graph-node-dot" cx={13} cy={19} r={3.5} />
      )}
      <text className="graph-node-label" x={textX} y={16}>
        {node.label}
      </text>
      <text className="graph-node-status" x={textX} y={29}>
        {NODE_STATUS_LABEL[node.status]}
      </text>
    </g>
  );
}

function SubprocessNode({ node, box }: { node: GraphNode; box: Box }) {
  const detail = nodeDetail(node);
  return (
    <g className="graph-sub" data-status={node.status} transform={`translate(${box.x}, ${box.y})`}>
      <rect className="graph-sub-bg" width={box.w} height={box.h} rx={8} />
      <text className="graph-sub-label" x={11} y={16}>
        {node.label}
      </text>
      <text className="graph-sub-status" x={11} y={30}>
        {NODE_STATUS_LABEL[node.status]}
      </text>
      {detail ? (
        <text className="graph-sub-detail" x={11} y={43}>
          {`тег ${detail}`}
        </text>
      ) : null}
    </g>
  );
}
