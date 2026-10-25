/** HITL gate card: same anatomy as a stage, with the diamond mark instead of a dot. */

import { NODE_STATUS_LABEL } from "../../lib/events";
import { type NodeCardProps, isSettled, nodeMeta } from "./StageNode";

export function GateNode(props: NodeCardProps) {
  const { node, laid, selected, active, dimmed, level, setSize, posInSet } = props;
  return (
    <div
      ref={(element) => props.registerRef(node.id, element)}
      role="treeitem"
      aria-level={level}
      aria-setsize={setSize}
      aria-posinset={posInSet}
      aria-selected={selected}
      title={`${node.label} — ${NODE_STATUS_LABEL[node.status]}`}
      tabIndex={active ? 0 : -1}
      className="gnode gnode-gate"
      data-node-id={node.id}
      data-kind="gate"
      data-status={node.status}
      data-selected={selected ? "true" : undefined}
      data-dimmed={dimmed ? "true" : undefined}
      data-settled={isSettled(node) ? "true" : undefined}
      style={{ left: laid.x, top: laid.y, width: laid.w, height: laid.h }}
      onClick={() => props.onSelect(node.id)}
      onFocus={() => props.onFocus(node.id)}
    >
      <span className="gnode-diamond" aria-hidden="true" />
      <span className="gnode-title">{node.label}</span>
      <span className="gnode-meta">{nodeMeta(node)}</span>
      {node.status === "running" ? <span className="gnode-sweep" aria-hidden="true" /> : null}
    </div>
  );
}
