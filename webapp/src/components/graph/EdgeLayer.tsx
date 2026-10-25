/**
 * SVG edge layer. The layout hands over complete paths (stub + one bezier +
 * stub); this component only picks the stroke style and arrowhead.
 *
 * Strokes use `vector-effect: non-scaling-stroke`, so a 1.5px edge stays 1.5
 * CSS px at every zoom level while the geometry still scales.
 */

import { useId } from "react";

import type { LaidEdge } from "../../lib/graph/layout";

export interface EdgeLayerProps {
  edges: readonly LaidEdge[];
  width: number;
  height: number;
  /** Return edges are hidden by default; the toolbar toggle reveals them. */
  showReturns: boolean;
}

export function EdgeLayer({ edges, width, height, showReturns }: EdgeLayerProps) {
  const rawId = useId();
  const prefix = `gedge-${rawId.replace(/[^a-zA-Z0-9_-]/g, "")}`;
  const visible = showReturns ? edges : edges.filter((edge) => edge.kind !== "reject");
  return (
    <svg
      className="graph-edges"
      viewBox={`0 0 ${Math.max(1, width)} ${Math.max(1, height)}`}
      preserveAspectRatio="xMinYMin meet"
      aria-hidden="true"
      focusable="false"
    >
      <defs>
        {(["forward", "reject", "shortcut"] as const).map((kind) => (
          <marker
            key={kind}
            id={`${prefix}-${kind}`}
            viewBox="0 0 8 8"
            refX={7}
            refY={4}
            markerWidth={7}
            markerHeight={7}
            markerUnits="userSpaceOnUse"
            orient="auto"
          >
            <path className={`graph-arrowhead graph-arrowhead-${kind}`} d="M0 0 L8 4 L0 8 Z" />
          </marker>
        ))}
      </defs>
      {visible.map((edge) => (
        <path
          key={edge.id}
          className={`graph-edge graph-edge-${edge.kind}`}
          data-edge-kind={edge.kind}
          data-edge-source={edge.source}
          data-edge-target={edge.target}
          d={edge.d}
          markerEnd={`url(#${prefix}-${edge.kind})`}
        />
      ))}
    </svg>
  );
}
