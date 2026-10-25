import { describe, expect, it } from "vitest";

import type { GraphEdge, GraphNode } from "../events";
import { layoutRunGraph, type LaidNode } from "./layout";

function node(
  id: string,
  layer: number,
  kind: GraphNode["kind"] = "stage",
  status: GraphNode["status"] = "idle",
): GraphNode {
  return { id, label: `Stage ${id}`, kind, status, layer };
}

function edge(source: string, target: string, kind: GraphEdge["kind"] = "forward"): GraphEdge {
  return { source, target, kind };
}

/** The twelve static stages + one gate + two Nextflow processes. */
function sample(): { nodes: GraphNode[]; edges: GraphEdge[] } {
  const nodes: GraphNode[] = [
    node("select_pipeline", 0, "stage", "done"),
    node("approve_pipeline_choice", 1, "gate", "done"),
    node("plan", 2, "stage", "running"),
    node("approve_plan", 3, "gate", "idle"),
    node("prepare_params", 4),
    node("approve_params", 5, "gate", "idle"),
    node("run_pipeline", 6, "stage", "running"),
    node("manual_review", 7, "gate", "idle"),
    node("generate", 8),
    node("execute", 9),
    node("interpret", 10),
    node("approve_conclusion", 11, "gate", "idle"),
    node("FASTQC", 6.5, "subprocess", "done"),
    node("STAR", 6.5, "subprocess", "error"),
  ];
  const edges: GraphEdge[] = [
    edge("select_pipeline", "approve_pipeline_choice"),
    edge("approve_pipeline_choice", "plan"),
    edge("approve_pipeline_choice", "select_pipeline", "reject"),
    edge("plan", "approve_plan"),
    edge("approve_plan", "prepare_params"),
    edge("approve_plan", "plan", "reject"),
    edge("prepare_params", "approve_params"),
    edge("approve_params", "run_pipeline"),
    edge("approve_params", "prepare_params", "reject"),
    edge("run_pipeline", "generate"),
    edge("run_pipeline", "manual_review"),
    edge("manual_review", "generate"),
    edge("generate", "execute"),
    edge("generate", "interpret"),
    edge("execute", "generate", "reject"),
    edge("interpret", "approve_conclusion"),
    edge("approve_conclusion", "interpret", "reject"),
    edge("run_pipeline", "FASTQC"),
    edge("run_pipeline", "STAR"),
  ];
  return { nodes, edges };
}

function overlaps(left: LaidNode, right: LaidNode): boolean {
  return (
    left.x < right.x + right.w &&
    right.x < left.x + left.w &&
    left.y < right.y + right.h &&
    right.y < left.y + left.h
  );
}

function expectNoOverlaps(nodes: LaidNode[]) {
  for (let i = 0; i < nodes.length; i += 1) {
    for (let j = i + 1; j < nodes.length; j += 1) {
      const left = nodes[i];
      const right = nodes[j];
      if (!left || !right) throw new Error("missing node");
      expect(
        overlaps(left, right),
        `${left.id} @ ${left.x},${left.y},${left.w}x${left.h} overlaps ${right.id}`,
      ).toBe(false);
    }
  }
}

function expectFiniteGraph(laid: ReturnType<typeof layoutRunGraph>) {
  expect(Number.isFinite(laid.width)).toBe(true);
  expect(Number.isFinite(laid.height)).toBe(true);
  for (const placed of laid.nodes) {
    for (const value of [placed.x, placed.y, placed.w, placed.h]) {
      expect(Number.isFinite(value)).toBe(true);
    }
  }
  for (const laidEdge of laid.edges) {
    expect(laidEdge.d).not.toContain("NaN");
    for (const value of [laidEdge.x1, laidEdge.y1, laidEdge.x2, laidEdge.y2]) {
      expect(Number.isFinite(value)).toBe(true);
    }
  }
}

describe("layoutRunGraph", () => {
  it("handles an empty graph", () => {
    const laid = layoutRunGraph([], []);
    expect(laid).toEqual({ nodes: [], edges: [], width: 0, height: 0 });
  });

  it("handles a single node", () => {
    const laid = layoutRunGraph([node("only", 0)], []);
    expect(laid.nodes).toHaveLength(1);
    expect(laid.nodes[0]).toMatchObject({ id: "only", w: 200, h: 48, x: 38, y: 24 });
    expect(laid.edges).toEqual([]);
    expect(laid.width).toBe(262);
    expect(laid.height).toBe(96);
    expectFiniteGraph(laid);
  });

  it("uses gate height and subprocess size", () => {
    const laid = layoutRunGraph(
      [node("gate", 0, "gate"), node("run_pipeline", 1), node("FASTQC", 1.5, "subprocess")],
      [edge("run_pipeline", "FASTQC")],
    );
    const gate = laid.nodes.find((entry) => entry.id === "gate");
    const sub = laid.nodes.find((entry) => entry.id === "FASTQC");
    expect(gate?.h).toBe(44);
    expect(sub).toMatchObject({ w: 168, h: 40 });
    expect(sub ? sub.x : 0).toBeGreaterThan(
      (laid.nodes.find((n) => n.id === "run_pipeline")?.x ?? 0) + 200,
    );
  });

  it("lays out the sample graph without overlaps", () => {
    const { nodes, edges } = sample();
    const laid = layoutRunGraph(nodes, edges);
    expect(laid.nodes).toHaveLength(14);
    expectNoOverlaps(laid.nodes);
    expectFiniteGraph(laid);
    // Main column keeps declaration order.
    const order = laid.nodes
      .filter((entry) => entry.kind !== "subprocess")
      .map((entry) => entry.id);
    expect(order).toEqual([
      "select_pipeline",
      "approve_pipeline_choice",
      "plan",
      "approve_plan",
      "prepare_params",
      "approve_params",
      "run_pipeline",
      "manual_review",
      "generate",
      "execute",
      "interpret",
      "approve_conclusion",
    ]);
  });

  it("is deterministic", () => {
    const { nodes, edges } = sample();
    const first = layoutRunGraph(nodes, edges);
    const second = layoutRunGraph(nodes, edges);
    expect(second).toEqual(first);
    expect(
      first.nodes.map((entry) => [entry.id, entry.x, entry.y, entry.w, entry.h]),
    ).toMatchInlineSnapshot(`
        [
          [
            "select_pipeline",
            38,
            24,
            200,
            48,
          ],
          [
            "approve_pipeline_choice",
            38,
            84,
            200,
            44,
          ],
          [
            "plan",
            38,
            140,
            200,
            48,
          ],
          [
            "approve_plan",
            38,
            200,
            200,
            44,
          ],
          [
            "prepare_params",
            38,
            256,
            200,
            48,
          ],
          [
            "approve_params",
            38,
            316,
            200,
            44,
          ],
          [
            "run_pipeline",
            38,
            372,
            200,
            48,
          ],
          [
            "manual_review",
            38,
            432,
            200,
            44,
          ],
          [
            "generate",
            38,
            488,
            200,
            48,
          ],
          [
            "execute",
            38,
            548,
            200,
            48,
          ],
          [
            "interpret",
            38,
            608,
            200,
            48,
          ],
          [
            "approve_conclusion",
            38,
            668,
            200,
            44,
          ],
          [
            "FASTQC",
            278,
            372,
            168,
            40,
          ],
          [
            "STAR",
            278,
            420,
            168,
            40,
          ],
        ]
      `);
  });

  it("routes a forward jump around the card column", () => {
    const laid = layoutRunGraph(
      [node("a", 0), node("b", 1), node("c", 2)],
      [edge("a", "b"), edge("b", "c"), edge("a", "c")],
    );
    const jump = laid.edges.find((entry) => entry.source === "a" && entry.target === "c");
    const middle = laid.nodes.find((entry) => entry.id === "b");
    expect(jump).toBeTruthy();
    expect(middle).toBeTruthy();
    // Starts on the right edge, not the bottom centre: the straight path would
    // cross the skipped card.
    expect(jump?.x1).toBe((middle?.x ?? 0) + (middle?.w ?? 0));
    expect(jump?.d).toContain("C 262");
    expect(laid.width).toBeGreaterThan((middle?.x ?? 0) + (middle?.w ?? 0));
  });

  it("survives a cycle without moving nodes", () => {
    const nodes = [node("a", 0), node("b", 1), node("c", 2)];
    const edges = [
      edge("a", "b"),
      edge("b", "c"),
      edge("c", "a", "reject"),
      edge("c", "b", "reject"),
    ];
    const laid = layoutRunGraph(nodes, edges);
    const withoutReturns = layoutRunGraph(
      nodes,
      edges.filter((entry) => entry.kind === "forward"),
    );
    expect(laid.nodes).toEqual(withoutReturns.nodes);
    expect(laid.edges.map((entry) => entry.kind).sort()).toEqual([
      "forward",
      "forward",
      "reject",
      "reject",
    ]);
    expectFiniteGraph(laid);
  });

  it("de-duplicates edges", () => {
    const nodes = [node("a", 0), node("b", 1)];
    const edges = [
      edge("a", "b"),
      edge("a", "b"),
      edge("a", "b"),
      edge("b", "a", "reject"),
      edge("b", "a", "reject"),
    ];
    const laid = layoutRunGraph(nodes, edges);
    expect(laid.edges).toHaveLength(2);
    expect(new Set(laid.edges.map((entry) => entry.id)).size).toBe(2);
  });

  it("drops unknown endpoints and self-loops", () => {
    const laid = layoutRunGraph(
      [node("a", 0), node("b", 1)],
      [edge("a", "b"), edge("a", "ghost"), edge("ghost", "b"), edge("a", "a")],
    );
    expect(laid.edges).toHaveLength(1);
    expect(laid.nodes).toHaveLength(2);
  });

  it("places isolated nodes after the connected flow", () => {
    const laid = layoutRunGraph(
      [node("solo", 0), node("a", 1), node("b", 2), node("later", 3)],
      [edge("a", "b")],
    );
    const solo = laid.nodes.find((entry) => entry.id === "solo");
    const b = laid.nodes.find((entry) => entry.id === "b");
    expect(solo && b ? solo.y > b.y : false).toBe(true);
    expect(laid.nodes.map((entry) => entry.id)).toEqual(["a", "b", "solo", "later"]);
  });

  it("stacks subprocess bands of four", () => {
    const subs = Array.from({ length: 9 }, (_, index) => node(`p${index}`, 6.5, "subprocess"));
    const laid = layoutRunGraph([node("run_pipeline", 0), ...subs], []);
    const placed = laid.nodes.filter((entry) => entry.kind === "subprocess");
    expect(placed).toHaveLength(9);
    expect(new Set(placed.map((entry) => entry.y)).size).toBe(9);
    expectNoOverlaps(laid.nodes);
    expectFiniteGraph(laid);
    // Three bands, each 4/4/1 chips high.
    const ys = [...new Set(placed.map((entry) => entry.y))].sort((left, right) => left - right);
    const firstBand = ys.slice(0, 4);
    const secondBand = ys.slice(4, 8);
    expect(firstBand).toHaveLength(4);
    expect(secondBand[0] && firstBand[3] ? secondBand[0] - firstBand[3] : 0).toBeGreaterThan(16);
  });

  it("lays out 100 nodes quickly and without overlaps", () => {
    const nodes = Array.from({ length: 100 }, (_, index) => node(`n${index}`, index));
    const edges = nodes.slice(1).map((entry, index) => edge(`n${index}`, entry.id));
    const started = performance.now();
    const laid = layoutRunGraph(nodes, edges);
    const elapsed = performance.now() - started;
    expect(laid.nodes).toHaveLength(100);
    expect(laid.edges).toHaveLength(99);
    expectNoOverlaps(laid.nodes);
    expectFiniteGraph(laid);
    expect(elapsed).toBeLessThan(100);
  });
});
