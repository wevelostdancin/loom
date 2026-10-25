/**
 * Stage card. HTML inside the transformed layer — text stays real text, which
 * keeps the 12px floor, one-line ellipsis and tabular numbers accessible.
 */

import { NODE_STATUS_LABEL, type GraphNode } from "../../lib/events";
import type { LaidNode } from "../../lib/graph/layout";

/** Props shared by the three card kinds (GateNode/SubprocessNode import the type). */
export interface NodeCardProps {
  node: GraphNode;
  laid: LaidNode;
  selected: boolean;
  active: boolean;
  dimmed: boolean;
  level: number;
  setSize: number;
  posInSet: number;
  registerRef: (id: string, element: HTMLDivElement | null) => void;
  onSelect: (id: string) => void;
  onFocus: (id: string) => void;
}

export function nodeMeta(node: GraphNode): string {
  const status = NODE_STATUS_LABEL[node.status];
  return node.detail ? `${status} · ${node.detail}` : status;
}

export function nodeAriaLabel(node: GraphNode): string {
  const kind =
    node.kind === "gate" ? "точка утверждения" : node.kind === "subprocess" ? "процесс" : "этап";
  return `${node.label}, ${kind}: ${NODE_STATUS_LABEL[node.status]}`;
}

export function isSettled(node: GraphNode): boolean {
  return node.status === "done" || node.status === "skipped";
}

export function StageNode(props: NodeCardProps) {
  const { node, laid, selected, active, dimmed, level, setSize, posInSet } = props;
  return (
    <div
      ref={(element) => props.registerRef(node.id, element)}
      role="treeitem"
      aria-level={level}
      aria-setsize={setSize}
      aria-posinset={posInSet}
      aria-selected={selected}
      title={nodeAriaLabel(node)}
      tabIndex={active ? 0 : -1}
      className="gnode"
      data-node-id={node.id}
      data-kind="stage"
      data-status={node.status}
      data-selected={selected ? "true" : undefined}
      data-dimmed={dimmed ? "true" : undefined}
      data-settled={isSettled(node) ? "true" : undefined}
      style={{ left: laid.x, top: laid.y, width: laid.w, height: laid.h }}
      onClick={() => props.onSelect(node.id)}
      onFocus={() => props.onFocus(node.id)}
    >
      <span className="gnode-dot" aria-hidden="true" />
      <span className="gnode-title">{node.label}</span>
      <span className="gnode-meta">{nodeMeta(node)}</span>
      {node.status === "running" ? <span className="gnode-sweep" aria-hidden="true" /> : null}
    </div>
  );
}
