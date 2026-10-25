/**
 * Deterministic run-graph layout.
 *
 * The fold in `lib/events.ts` is presentation-agnostic: nodes carry a `layer`
 * and edges carry a direction, nothing else. This module turns that into
 * geometry the canvas can render without measuring anything in the DOM.
 *
 * Shape of the result:
 *
 *   - one centred column of stage / gate cards, top-down by `layer`;
 *   - Nextflow processes as small cards in one or more bands to the right of
 *     `run_pipeline` (bands of at most four, extra bands stacked below);
 *   - isolated nodes (no resolvable edge) appended after the flow;
 *   - every edge resolved to a stub + single cubic bezier path.
 *
 * Invariants relied on by the tests and by GraphCanvas:
 *
 *   - pure and deterministic: the same input always yields the same output;
 *   - no two node boxes overlap;
 *   - unknown endpoints, self-loops and duplicate edges are dropped;
 *   - return (reject) edges never move a node — cycles only change geometry.
 */

import type { GraphEdge, GraphNode } from "../events";

export type LaidEdgeKind = "forward" | "reject" | "shortcut";

export interface LaidNode {
  id: string;
  x: number;
  y: number;
  w: number;
  h: number;
  kind: GraphNode["kind"];
  layer: number;
}

export interface LaidEdge {
  id: string;
  source: string;
  target: string;
  kind: LaidEdgeKind;
  /** Anchor on the source node's border. */
  x1: number;
  y1: number;
  /** Anchor on the target node's border. */
  x2: number;
  y2: number;
  /** Ready-to-render path: 8px perpendicular stub, one bezier, one stub. */
  d: string;
}

export interface LayoutOptions {
  /** Outer margin around the whole graph. */
  padding?: number;
  /** Vertical gap between main-column cards. */
  gap?: number;
  mainWidth?: number;
  stageHeight?: number;
  gateHeight?: number;
  subWidth?: number;
  subHeight?: number;
  /** Gap between subprocess cards inside one band. */
  subGap?: number;
  /** Cards per subprocess band. */
  subBandSize?: number;
  /** Gap between stacked subprocess bands. */
  bandGap?: number;
  /** Horizontal distance from the main column to the subprocess band. */
  subOffset?: number;
  /** Derived bypass edges (see `shortcutEdges`) drawn dashed. */
  shortcuts?: readonly GraphEdge[];
}

export interface LaidGraph {
  nodes: LaidNode[];
  edges: LaidEdge[];
  width: number;
  height: number;
}

const DEFAULTS = {
  padding: 24,
  gap: 12,
  mainWidth: 200,
  stageHeight: 48,
  gateHeight: 44,
  subWidth: 168,
  subHeight: 40,
  subGap: 8,
  subBandSize: 4,
  bandGap: 16,
  subOffset: 40,
} as const;

/** Reserved room on the left of the main column for return-edge lanes. */
const MAIN_INSET = 14;
/** Length of the perpendicular stub at each end of an edge. */
const STUB = 8;

type Resolved = Required<Omit<LayoutOptions, "shortcuts">> & {
  shortcuts: readonly GraphEdge[];
};

function resolveOptions(options: LayoutOptions | undefined): Resolved {
  const merged = { ...DEFAULTS, shortcuts: [], ...options };
  // Guard against nonsense from callers without making the output unpredictable.
  const limit = (value: number, min: number) =>
    Number.isFinite(value) ? Math.max(min, value) : min;
  return {
    padding: limit(merged.padding, 0),
    gap: limit(merged.gap, 0),
    mainWidth: limit(merged.mainWidth, 40),
    stageHeight: limit(merged.stageHeight, 20),
    gateHeight: limit(merged.gateHeight, 20),
    subWidth: limit(merged.subWidth, 40),
    subHeight: limit(merged.subHeight, 20),
    subGap: limit(merged.subGap, 0),
    subBandSize: Math.max(1, Math.floor(limit(merged.subBandSize, 1))),
    bandGap: limit(merged.bandGap, 0),
    subOffset: limit(merged.subOffset, 16),
    shortcuts: merged.shortcuts ?? [],
  };
}

function heightOf(node: GraphNode, opts: Resolved): number {
  if (node.kind === "subprocess") return opts.subHeight;
  return node.kind === "gate" ? opts.gateHeight : opts.stageHeight;
}

function widthOf(node: GraphNode, opts: Resolved): number {
  return node.kind === "subprocess" ? opts.subWidth : opts.mainWidth;
}

/** Clamp a stub so two cards separated by the minimum gap still get a curve. */
function stubFor(distance: number): number {
  if (!Number.isFinite(distance)) return 2;
  return Math.max(2, Math.min(STUB, distance / 2));
}

function round(value: number): number {
  return Math.round(value * 100) / 100;
}

interface EdgeGeometry {
  x1: number;
  y1: number;
  x2: number;
  y2: number;
  d: string;
}

function verticalEdge(source: LaidNode, target: LaidNode): EdgeGeometry {
  const x1 = source.x + source.w / 2;
  const y1 = source.y + source.h;
  const x2 = target.x + target.w / 2;
  const y2 = target.y;
  const stub = stubFor(Math.max(1, y2 - y1));
  const ay = y1 + stub;
  const by = y2 - stub;
  return {
    x1,
    y1,
    x2,
    y2,
    d: `M ${round(x1)} ${round(y1)} L ${round(x1)} ${round(ay)} C ${round(x1)} ${round(
      ay,
    )}, ${round(x2)} ${round(by)}, ${round(x2)} ${round(by)} L ${round(x2)} ${round(y2)}`,
  };
}

/**
 * A forward edge that skips at least one layer would otherwise be drawn straight
 * through the skipped card. Route it through a side lane instead: right stub,
 * one bezier bulging outside the column, right stub into the target.
 */
function sideJumpEdge(
  source: LaidNode,
  target: LaidNode,
  lane: number,
  direction: 1 | -1,
): EdgeGeometry {
  const x1 = source.x + (direction > 0 ? source.w : 0);
  const y1 = source.y + source.h / 2;
  const x2 = target.x + (direction > 0 ? target.w : 0);
  const y2 = target.y + target.h / 2;
  const stub = 8 * direction;
  const ax = x1 + stub;
  const bx = x2 + stub;
  return {
    x1,
    y1,
    x2,
    y2,
    d: `M ${round(x1)} ${round(y1)} L ${round(ax)} ${round(y1)} C ${round(lane)} ${round(
      y1,
    )}, ${round(lane)} ${round(y2)}, ${round(bx)} ${round(y2)} L ${round(x2)} ${round(y2)}`,
  };
}

function horizontalEdge(source: LaidNode, target: LaidNode, direction: 1 | -1): EdgeGeometry {
  const y1 = source.y + source.h / 2;
  const y2 = target.y + target.h / 2;
  const x1 = direction > 0 ? source.x + source.w : source.x;
  const x2 = direction > 0 ? target.x : target.x + target.w;
  const span = Math.max(1, Math.abs(x2 - x1));
  const stub = stubFor(span);
  const ax = x1 + stub * direction;
  const bx = x2 - stub * direction;
  const dx = Math.max(4, Math.abs(bx - ax));
  const cp = dx * 0.45 * direction;
  return {
    x1,
    y1,
    x2,
    y2,
    d: `M ${round(x1)} ${round(y1)} L ${round(ax)} ${round(y1)} C ${round(ax + cp)} ${round(
      y1,
    )}, ${round(bx - cp)} ${round(y2)}, ${round(bx)} ${round(y2)} L ${round(x2)} ${round(y2)}`,
  };
}

function returnEdge(source: LaidNode, target: LaidNode, leftLane: number): EdgeGeometry {
  const x1 = source.x;
  const y1 = source.y + source.h / 2;
  const x2 = target.x;
  const y2 = target.y + target.h / 2;
  const stub = stubFor(Math.max(1, Math.abs(y2 - y1)));
  const ay = y1;
  const by = y2;
  const ax = x1 - stub;
  const bx = x2 - stub;
  return {
    x1,
    y1,
    x2,
    y2,
    d: `M ${round(x1)} ${round(y1)} L ${round(ax)} ${round(ay)} C ${round(leftLane)} ${round(
      ay,
    )}, ${round(leftLane)} ${round(by)}, ${round(bx)} ${round(by)} L ${round(x2)} ${round(y2)}`,
  };
}

/**
 * Lay out a run graph.
 *
 * @param nodes Fold graph nodes (`lib/events.ts`).
 * @param edges Declared edges. Direction `reject` is drawn as a return lane.
 * @param opts Geometry overrides + derived `shortcuts` edges.
 */
export function layoutRunGraph(
  nodes: readonly GraphNode[],
  edges: readonly GraphEdge[],
  opts?: LayoutOptions,
): LaidGraph {
  const options = resolveOptions(opts);
  const { padding } = options;

  // ---- resolve nodes: first occurrence of an id wins ----------------------
  const byId = new Map<string, GraphNode>();
  for (const node of nodes) {
    if (!node || typeof node.id !== "string" || node.id.length === 0) continue;
    if (!byId.has(node.id)) byId.set(node.id, node);
  }
  const unique: GraphNode[] = [...byId.values()];

  const main = unique
    .filter((node) => node.kind !== "subprocess")
    .map((node, index) => ({ node, index }))
    .sort((left, right) => {
      const layerDelta = layerValue(left.node) - layerValue(right.node);
      return layerDelta !== 0 ? layerDelta : left.index - right.index;
    })
    .map((entry) => entry.node);
  const subprocesses = unique.filter((node) => node.kind === "subprocess");

  // ---- edges: drop duplicates, unknowns and self-loops -------------------
  const allEdges: { edge: GraphEdge; kind: LaidEdgeKind }[] = [
    ...edges.map((edge) => ({ edge, kind: edge.kind })),
    ...options.shortcuts.map((edge) => ({ edge, kind: "shortcut" as const })),
  ];
  const seen = new Set<string>();
  const usable: { source: GraphNode; target: GraphNode; kind: LaidEdgeKind }[] = [];
  for (const { edge, kind } of allEdges) {
    if (!edge || edge.source === edge.target) continue;
    const source = byId.get(edge.source);
    const target = byId.get(edge.target);
    if (!source || !target) continue;
    const key = `${edge.source}\u0000${edge.target}\u0000${kind}`;
    if (seen.has(key)) continue;
    seen.add(key);
    usable.push({ source, target, kind });
  }

  const connectedIds = new Set<string>();
  for (const { source, target } of usable) {
    connectedIds.add(source.id);
    connectedIds.add(target.id);
  }
  const isolated = main.filter((node) => !connectedIds.has(node.id));
  const flow = main.filter((node) => connectedIds.has(node.id));

  const mainX = padding + MAIN_INSET;
  const laidMain: LaidNode[] = [];
  let cursorY = padding;
  const placeMain = (node: GraphNode) => {
    const height = heightOf(node, options);
    laidMain.push({
      id: node.id,
      x: mainX,
      y: cursorY,
      w: widthOf(node, options),
      h: height,
      kind: node.kind,
      layer: layerValue(node),
    });
    cursorY += height + options.gap;
  };
  for (const node of flow) placeMain(node);
  for (const node of isolated) placeMain(node);
  const mainBottom = laidMain.length > 0 ? cursorY - options.gap : padding;

  // ---- subprocess bands, anchored to `run_pipeline` ----------------------
  const anchor =
    laidMain.find((node) => node.id === "run_pipeline") ??
    laidMain.find((node) => node.kind !== "gate");
  const bandStartY = anchor ? anchor.y : padding;
  const bandHeight =
    Math.min(options.subBandSize, Math.max(subprocesses.length, 1)) *
      (options.subHeight + options.subGap) -
    options.subGap;
  const subX = mainX + options.mainWidth + options.subOffset;
  const laidSubs: LaidNode[] = subprocesses.map((node, index) => {
    const band = Math.floor(index / options.subBandSize);
    const row = index % options.subBandSize;
    return {
      id: node.id,
      x: subX,
      y:
        bandStartY +
        band * (bandHeight + options.bandGap) +
        row * (options.subHeight + options.subGap),
      w: options.subWidth,
      h: options.subHeight,
      kind: node.kind,
      layer: layerValue(node),
    };
  });

  const laidNodes = [...laidMain, ...laidSubs];
  const laidById = new Map(laidNodes.map((node) => [node.id, node]));

  const order = new Map(laidNodes.map((node, index) => [node.id, index]));
  usable.sort((left, right) => {
    const bySource = (order.get(left.source.id) ?? 0) - (order.get(right.source.id) ?? 0);
    if (bySource !== 0) return bySource;
    const byTarget = (order.get(left.target.id) ?? 0) - (order.get(right.target.id) ?? 0);
    if (byTarget !== 0) return byTarget;
    return edgeRank(left.kind) - edgeRank(right.kind);
  });

  // Long forward jumps bow through this lane, clear of the 200px card column
  // and of the subprocess band (which starts at +40).
  const rightLane = mainX + options.mainWidth + 24;
  const leftLane = Math.max(4, mainX - 20);
  let laneUsed = false;
  const laidEdges: LaidEdge[] = [];
  for (const { source, target, kind } of usable) {
    const from = laidById.get(source.id);
    const to = laidById.get(target.id);
    if (!from || !to) continue;
    let geometry: EdgeGeometry;
    if (from.kind === "subprocess") {
      geometry = horizontalEdge(from, to, -1);
    } else if (to.kind === "subprocess") {
      geometry = horizontalEdge(from, to, 1);
    } else if (kind === "reject" || to.y <= from.y) {
      geometry = returnEdge(from, to, leftLane);
    } else if (to.y - (from.y + from.h) > from.h + 4) {
      laneUsed = true;
      geometry = sideJumpEdge(from, to, rightLane, 1);
    } else {
      geometry = verticalEdge(from, to);
    }
    laidEdges.push({
      id: `${kind}:${source.id}->${target.id}`,
      source: source.id,
      target: target.id,
      kind,
      ...geometry,
    });
  }

  // ---- bounds ------------------------------------------------------------
  let maxX = 0;
  let maxY = 0;
  for (const node of laidNodes) {
    maxX = Math.max(maxX, node.x + node.w);
    maxY = Math.max(maxY, node.y + node.h);
  }
  for (const edge of laidEdges) {
    maxX = Math.max(maxX, edge.x1, edge.x2);
    maxY = Math.max(maxY, edge.y1, edge.y2);
  }
  if (laneUsed) maxX = Math.max(maxX, rightLane);
  if (laidNodes.length === 0) {
    return { nodes: [], edges: [], width: 0, height: 0 };
  }

  return {
    nodes: laidNodes,
    edges: laidEdges,
    width: round(maxX + padding),
    height: round(Math.max(maxY + padding, mainBottom + padding)),
  };
}

/** `layer` may be fractional (subprocess rows use 6.5) or missing at runtime. */
function layerValue(node: GraphNode): number {
  return typeof node.layer === "number" && Number.isFinite(node.layer) ? node.layer : 0;
}

function edgeRank(kind: LaidEdgeKind): number {
  return kind === "forward" ? 0 : kind === "reject" ? 1 : 2;
}

/** Bounding box helper shared by the tests and `fitTo` callers. */
export function laidBounds(laid: LaidGraph): {
  x: number;
  y: number;
  width: number;
  height: number;
} {
  return { x: 0, y: 0, width: laid.width, height: laid.height };
}
