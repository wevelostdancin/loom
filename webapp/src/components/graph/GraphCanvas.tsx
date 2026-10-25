/**
 * Graph 2.0 canvas.
 *
 * HTML cards live in one transformed layer; SVG only draws edges. Ownership:
 * this component lays the graph out, owns the viewport, the keyboard tree, the
 * legend filter and the follow cursor. Selection is controlled from above
 * (`selectedId` / `onSelect`) so GraphView can back it with local state or a
 * deep link.
 *
 * Accessibility model: the stage is a single `role="tree"` with roving
 * tabindex — exactly one tab stop; cards are `treeitem`s with level/setsize/
 * posinset. Enter/Space selects, Esc clears, arrows/Home/End move, +/−/0/F
 * drive the viewport.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type {
  KeyboardEvent as ReactKeyboardEvent,
  MouseEvent as ReactMouseEvent,
  PointerEvent as ReactPointerEvent,
} from "react";

import {
  NODE_STATUS_LABEL,
  shortcutEdges,
  type GraphEdge,
  type GraphModel,
  type NodeStatus,
} from "../../lib/events";
import { layoutRunGraph, type LaidGraph } from "../../lib/graph/layout";
import {
  centerOnPoint,
  keyboardViewport,
  MAX_SCALE,
  MIN_SCALE,
  useGraphViewport,
  ZOOM_STEP,
} from "../../lib/graph/viewport";
import { EdgeLayer } from "./EdgeLayer";
import { GateNode } from "./GateNode";
import { GraphControls } from "./GraphControls";
import { NodeInspector } from "./NodeInspector";
import { StageNode, type NodeCardProps } from "./StageNode";
import { SubprocessNode } from "./SubprocessNode";
import "./GraphCanvas.css";

/** Legend order matches the plan (idle → skipped). */
export const STATUS_ORDER: readonly NodeStatus[] = [
  "idle",
  "running",
  "done",
  "waiting_hitl",
  "error",
  "skipped",
];

const ANNOUNCE_INTERVAL_MS = 5000;
const FOLLOW_GLIDE_MS = 220;

export interface GraphCanvasProps {
  graph: GraphModel;
  /** Controlled selection. Unknown ids simply render no selection. */
  selectedId?: string | null;
  onSelect?: (id: string | null) => void;
  /** Namespaces the persisted viewport; usually the session id. */
  sessionKey?: string | null;
  /** Derived bypass edges; defaults to `shortcutEdges(graph)`. */
  shortcuts?: readonly GraphEdge[];
  onFindInReport?: (nodeId: string) => void;
}

/** Max one live-region message per five seconds; the newest one wins. */
function useThrottledAnnouncement() {
  const [message, setMessage] = useState("");
  const lastAt = useRef(0);
  const pending = useRef("");
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const flush = useCallback(() => {
    setMessage(pending.current);
    lastAt.current = Date.now();
    timer.current = null;
  }, []);

  const announce = useCallback(
    (text: string) => {
      pending.current = text;
      const elapsed = Date.now() - lastAt.current;
      if (elapsed >= ANNOUNCE_INTERVAL_MS) {
        flush();
        return;
      }
      if (timer.current === null) {
        timer.current = setTimeout(flush, ANNOUNCE_INTERVAL_MS - elapsed);
      }
    },
    [flush],
  );

  useEffect(
    () => () => {
      if (timer.current !== null) clearTimeout(timer.current);
    },
    [],
  );

  return { message, announce };
}

function isTypingTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  return Boolean(target.closest("input, textarea, select, [contenteditable='true']"));
}

export function GraphCanvas({
  graph,
  selectedId = null,
  onSelect,
  sessionKey = null,
  shortcuts,
  onFindInReport,
}: GraphCanvasProps) {
  const laid: LaidGraph = useMemo(
    () =>
      layoutRunGraph(graph.nodes, graph.edges, { shortcuts: shortcuts ?? shortcutEdges(graph) }),
    [graph, shortcuts],
  );
  const selectedNode = useMemo(
    () => graph.nodes.find((node) => node.id === selectedId) ?? null,
    [graph.nodes, selectedId],
  );
  const selected = selectedNode?.id ?? null;

  const byId = useMemo(() => new Map(graph.nodes.map((node) => [node.id, node])), [graph.nodes]);
  const nodeIds = useMemo(() => laid.nodes.map((node) => node.id), [laid]);

  const stageRef = useRef<HTMLDivElement | null>(null);
  const itemRefs = useRef(new Map<string, HTMLDivElement>());
  const [area, setArea] = useState({ width: 0, height: 0 });

  // ---- viewport ---------------------------------------------------------
  const viewport = useGraphViewport({
    content: { width: laid.width, height: laid.height },
    area,
    sessionKey,
  });
  const viewportRef = useRef(viewport);
  viewportRef.current = viewport;

  // ---- follow -----------------------------------------------------------
  const [follow, setFollow] = useState(true);
  const [followSuspended, setFollowSuspended] = useState(false);
  const [showReturnsValue, setShowReturnsToggle] = useState(false);
  const followRef = useRef(follow);
  followRef.current = follow;

  const suspendFollow = useCallback(() => {
    if (!followRef.current) return;
    followRef.current = false;
    setFollow(false);
    setFollowSuspended(true);
  }, []);

  const toggleFollow = useCallback(() => {
    const next = !followRef.current;
    followRef.current = next;
    setFollow(next);
    if (next) {
      // An explicit follow takes the viewport over from auto-fit, otherwise the
      // fit effect would keep re-centring the whole graph.
      viewportRef.current.gesture();
      setFollowSuspended(false);
    }
  }, []);

  // ---- filter -----------------------------------------------------------
  const [hiddenStatuses, setHiddenStatuses] = useState<readonly NodeStatus[]>([]);
  const hiddenSet = useMemo(() => new Set(hiddenStatuses), [hiddenStatuses]);
  const toggleStatus = useCallback((status: NodeStatus) => {
    setHiddenStatuses((previous) =>
      previous.includes(status)
        ? previous.filter((entry) => entry !== status)
        : [...previous, status],
    );
  }, []);

  const counts = useMemo(() => {
    const map = new Map<NodeStatus, number>();
    for (const node of graph.nodes) {
      map.set(node.status, (map.get(node.status) ?? 0) + 1);
    }
    return map;
  }, [graph.nodes]);

  // ---- live announcements ----------------------------------------------
  const { message: announcement, announce } = useThrottledAnnouncement();
  const previousStatuses = useRef<Map<string, NodeStatus> | null>(null);
  useEffect(() => {
    const previous = previousStatuses.current;
    const next = new Map(graph.nodes.map((node) => [node.id, node.status]));
    if (previous) {
      const changed = graph.nodes.find((node) => {
        const before = previous.get(node.id);
        return (
          before !== undefined &&
          before !== node.status &&
          (node.status === "done" || node.status === "error" || node.status === "waiting_hitl")
        );
      });
      if (changed) announce(`Этап «${changed.label}»: ${NODE_STATUS_LABEL[changed.status]}`);
    }
    previousStatuses.current = next;
  }, [graph.nodes, announce]);

  // ---- roving tabindex --------------------------------------------------
  const [activeId, setActiveId] = useState<string | null>(null);
  const currentActive =
    activeId && nodeIds.includes(activeId) ? activeId : (selected ?? nodeIds[0] ?? null);
  const activeRef = useRef(currentActive);
  activeRef.current = currentActive;

  const registerRef = useCallback((id: string, element: HTMLDivElement | null) => {
    if (element) itemRefs.current.set(id, element);
    else itemRefs.current.delete(id);
  }, []);

  const focusNode = useCallback((id: string) => {
    setActiveId(id);
    itemRefs.current.get(id)?.focus();
  }, []);

  const clearSelection = useCallback(() => {
    onSelect?.(null);
    const target = activeRef.current;
    if (target) requestAnimationFrame(() => itemRefs.current.get(target)?.focus());
  }, [onSelect]);

  const handleSelect = useCallback(
    (id: string) => {
      setActiveId(id);
      onSelect?.(selected === id ? null : id);
    },
    [onSelect, selected],
  );

  // ---- measurement ------------------------------------------------------
  useEffect(() => {
    const element = stageRef.current;
    if (!element) return;
    const measure = () => {
      const width = element.clientWidth;
      const height = element.clientHeight;
      setArea((previous) =>
        previous.width === width && previous.height === height ? previous : { width, height },
      );
    };
    measure();
    if (typeof ResizeObserver === "undefined") {
      window.addEventListener("resize", measure);
      return () => window.removeEventListener("resize", measure);
    }
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  // ---- wheel zoom (native listener: React's wheel is passive) -----------
  useEffect(() => {
    const element = stageRef.current;
    if (!element) return;
    const onWheel = (event: WheelEvent) => {
      // Ctrl/Cmd + wheel is the browser's own page zoom — never steal it.
      if (event.ctrlKey || event.metaKey) return;
      event.preventDefault();
      const rect = element.getBoundingClientRect();
      const factor = Math.exp(-event.deltaY * 0.0016);
      viewportRef.current.zoomAt(
        { x: event.clientX - rect.left, y: event.clientY - rect.top },
        factor,
      );
      suspendFollow();
    };
    element.addEventListener("wheel", onWheel, { passive: false });
    return () => element.removeEventListener("wheel", onWheel);
  }, [suspendFollow]);

  // ---- drag pan ---------------------------------------------------------
  const panRef = useRef<{ pointerId: number; x: number; y: number; moved: boolean } | null>(null);
  const suppressClickRef = useRef(false);

  const handlePointerDown = useCallback((event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return;
    const target = event.target as HTMLElement;
    if (target.closest("[data-node-id], button, a, input, select, textarea")) return;
    panRef.current = {
      pointerId: event.pointerId,
      x: event.clientX,
      y: event.clientY,
      moved: false,
    };
    event.currentTarget.setPointerCapture(event.pointerId);
  }, []);

  const handlePointerMove = useCallback(
    (event: ReactPointerEvent<HTMLDivElement>) => {
      const pan = panRef.current;
      if (!pan || pan.pointerId !== event.pointerId) return;
      const dx = event.clientX - pan.x;
      const dy = event.clientY - pan.y;
      if (!pan.moved && Math.abs(dx) + Math.abs(dy) < 2) return;
      pan.moved = true;
      suppressClickRef.current = true;
      pan.x = event.clientX;
      pan.y = event.clientY;
      viewportRef.current.panBy(dx, dy);
      suspendFollow();
    },
    [suspendFollow],
  );

  const endPan = useCallback((event: ReactPointerEvent<HTMLDivElement>) => {
    if (panRef.current && event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
    panRef.current = null;
  }, []);

  // ---- follow current node ---------------------------------------------
  const followSignature = useMemo(
    () => graph.nodes.map((node) => `${node.id}:${node.status}`).join("|"),
    [graph.nodes],
  );
  useEffect(() => {
    if (!follow || viewport.autoFitActive) return;
    if (area.width === 0 || area.height === 0) return;
    const target =
      graph.nodes.find((node) => node.status === "running") ??
      graph.nodes.find((node) => node.status === "waiting_hitl") ??
      [...graph.nodes].reverse().find((node) => node.status !== "idle");
    if (!target) return;
    const placed = laid.nodes.find((node) => node.id === target.id);
    if (!placed) return;
    viewportRef.current.animateTo(
      centerOnPoint(
        { x: placed.x + placed.w / 2, y: placed.y + placed.h / 2 },
        area,
        viewportRef.current.scale,
      ),
      FOLLOW_GLIDE_MS,
    );
    // Only status changes (or a new node) trigger a glide; re-folding a log-only
    // event must not yank the viewport around.
  }, [follow, followSignature, viewport.autoFitActive, area.width, area.height]);

  // ---- reveal a selection that arrives from outside the canvas ----------
  // Deep links and the ProgressList "Открыть граф" button select a node that may
  // be off-screen. Clicking inside the canvas is already visible, so the guard
  // keeps that interaction still.
  const centeredSelection = useRef<string | null>(null);
  useEffect(() => {
    if (!selectedNode) {
      centeredSelection.current = null;
      return;
    }
    if (centeredSelection.current === selectedNode.id) return;
    const placed = laid.nodes.find((node) => node.id === selectedNode.id);
    if (!placed || area.width === 0 || area.height === 0) return;
    centeredSelection.current = selectedNode.id;
    const view = viewportRef.current.state;
    const left = placed.x * view.scale + view.tx;
    const top = placed.y * view.scale + view.ty;
    const right = left + placed.w * view.scale;
    const bottom = top + placed.h * view.scale;
    const fullyVisible = left >= 0 && top >= 0 && right <= area.width && bottom <= area.height;
    if (fullyVisible) return;
    viewportRef.current.animateTo(
      centerOnPoint({ x: placed.x + placed.w / 2, y: placed.y + placed.h / 2 }, area, view.scale),
      FOLLOW_GLIDE_MS,
    );
  }, [selectedNode, laid, area]);

  // ---- keyboard ---------------------------------------------------------
  const layerOf = useCallback(
    (id: string | null | undefined) => (id ? (byId.get(id)?.layer ?? 0) : 0),
    [byId],
  );

  const handleTreeKeyDown = useCallback(
    (event: ReactKeyboardEvent<HTMLDivElement>) => {
      if (event.defaultPrevented) return;
      const target = event.target as HTMLElement;
      const fromId =
        target.closest<HTMLElement>("[data-node-id]")?.dataset.nodeId ?? activeRef.current;
      if (!fromId) return;
      const index = nodeIds.indexOf(fromId);
      const forwardId = nodeIds.find((id) => layerOf(id) > layerOf(fromId)) ?? null;
      const backwardId = [...nodeIds].reverse().find((id) => layerOf(id) < layerOf(fromId)) ?? null;
      let nextId: string | null = null;
      switch (event.key) {
        case "ArrowDown":
          nextId = nodeIds[Math.min(index + 1, nodeIds.length - 1)] ?? null;
          break;
        case "ArrowUp":
          nextId = nodeIds[Math.max(index - 1, 0)] ?? null;
          break;
        case "ArrowRight":
          nextId = forwardId;
          break;
        case "ArrowLeft":
          nextId = backwardId;
          break;
        case "Home":
          nextId = nodeIds[0] ?? null;
          break;
        case "End":
          nextId = nodeIds[nodeIds.length - 1] ?? null;
          break;
        case "Enter":
        case " ":
          event.preventDefault();
          handleSelect(fromId);
          return;
        default:
          return;
      }
      if (nextId && nextId !== fromId) {
        event.preventDefault();
        focusNode(nextId);
      }
    },
    [focusNode, handleSelect, layerOf, nodeIds],
  );

  const handleStageClick = useCallback(
    (event: ReactMouseEvent<HTMLDivElement>) => {
      const target = event.target as HTMLElement;
      if (target.closest("[data-node-id], button, a, input, select, textarea")) return;
      if (suppressClickRef.current) {
        suppressClickRef.current = false;
        return;
      }
      if (selected) onSelect?.(null);
    },
    [onSelect, selected],
  );

  const handleRootKeyDown = useCallback(
    (event: ReactKeyboardEvent<HTMLDivElement>) => {
      if (event.defaultPrevented) return;
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      if (event.key === "Escape") {
        if (!selected) return;
        event.preventDefault();
        event.stopPropagation();
        clearSelection();
        return;
      }
      if (isTypingTarget(event.target)) return;
      const next = keyboardViewport(viewportRef.current.state, event.key, {
        area,
        bounds: { x: 0, y: 0, width: laid.width, height: laid.height },
      });
      if (!next) return;
      event.preventDefault();
      viewportRef.current.setState(next);
      viewportRef.current.gesture();
      suspendFollow();
    },
    [area, clearSelection, laid.height, laid.width, selected, suspendFollow],
  );

  // ---- a11y positions ---------------------------------------------------
  const positions = useMemo(() => {
    const levels: number[] = [];
    const byLayer = new Map<number, string[]>();
    const subIds: string[] = [];
    for (const node of laid.nodes) {
      if (node.kind === "subprocess") {
        subIds.push(node.id);
        continue;
      }
      if (!levels.includes(node.layer)) levels.push(node.layer);
      const list = byLayer.get(node.layer) ?? [];
      list.push(node.id);
      byLayer.set(node.layer, list);
    }
    levels.sort((left, right) => left - right);
    const map = new Map<string, { level: number; setSize: number; posInSet: number }>();
    for (const node of laid.nodes) {
      if (node.kind === "subprocess") {
        map.set(node.id, {
          level: levels.length + 1,
          setSize: subIds.length,
          posInSet: subIds.indexOf(node.id) + 1,
        });
        continue;
      }
      const list = byLayer.get(node.layer) ?? [];
      map.set(node.id, {
        level: levels.indexOf(node.layer) + 1,
        setSize: list.length,
        posInSet: list.indexOf(node.id) + 1,
      });
    }
    return map;
  }, [laid]);

  const hasNodes = laid.nodes.length > 0;
  const compactScale = viewport.scale < 0.85;

  return (
    <div
      className="graph-canvas"
      data-inspector={selectedNode ? "true" : undefined}
      onKeyDown={handleRootKeyDown}
    >
      <div className="graph-toolbar-row">
        <GraphControls
          scale={viewport.scale}
          canZoomIn={viewport.scale < MAX_SCALE - 0.001}
          canZoomOut={viewport.scale > MIN_SCALE + 0.001}
          follow={follow}
          returns={showReturnsValue}
          onZoomIn={() => {
            viewport.zoomBy(ZOOM_STEP);
            suspendFollow();
          }}
          onZoomOut={() => {
            viewport.zoomBy(1 / ZOOM_STEP);
            suspendFollow();
          }}
          onZoomReset={() => {
            viewport.reset();
            suspendFollow();
          }}
          onFit={() => {
            viewport.fit();
            suspendFollow();
          }}
          onToggleFollow={toggleFollow}
          onToggleReturns={() => setShowReturnsToggle((value) => !value)}
        />
        <div className="graph-legend" role="group" aria-label="Фильтр по статусам">
          {STATUS_ORDER.map((status) => {
            const count = counts.get(status) ?? 0;
            const filtered = hiddenSet.has(status);
            return (
              <button
                key={status}
                type="button"
                className="graph-legend-item"
                aria-pressed={filtered}
                title={filtered ? "Показать статус" : "Приглушить статус"}
                onClick={() => toggleStatus(status)}
              >
                <span className="graph-dot" data-status={status} aria-hidden="true" />
                <span className="graph-legend-label">{NODE_STATUS_LABEL[status]}</span>
                <span className="graph-legend-count">{count}</span>
              </button>
            );
          })}
        </div>
      </div>

      <div className="graph-stage-wrap">
        <div
          ref={stageRef}
          className="graph-stage"
          role="tree"
          aria-label="Граф выполнения"
          tabIndex={-1}
          onKeyDown={handleTreeKeyDown}
          onPointerDown={handlePointerDown}
          onPointerMove={handlePointerMove}
          onPointerUp={endPan}
          onPointerCancel={endPan}
          onClick={handleStageClick}
        >
          {hasNodes ? (
            <div
              className="graph-layer"
              role="none"
              data-compact-scale={compactScale ? "true" : undefined}
              style={{
                width: laid.width,
                height: laid.height,
                transform: viewport.transform,
              }}
            >
              <EdgeLayer
                edges={laid.edges}
                width={laid.width}
                height={laid.height}
                showReturns={showReturnsValue}
              />
              {laid.nodes.map((entry) => {
                const node = byId.get(entry.id);
                if (!node) return null;
                const position = positions.get(entry.id);
                const cardProps: NodeCardProps = {
                  node,
                  laid: entry,
                  selected: selected === entry.id,
                  active: currentActive === entry.id,
                  dimmed: hiddenSet.has(node.status),
                  level: position?.level ?? 1,
                  setSize: position?.setSize ?? 1,
                  posInSet: position?.posInSet ?? 1,
                  registerRef,
                  onSelect: handleSelect,
                  onFocus: setActiveId,
                };
                if (node.kind === "gate") return <GateNode key={entry.id} {...cardProps} />;
                if (node.kind === "subprocess")
                  return <SubprocessNode key={entry.id} {...cardProps} />;
                return <StageNode key={entry.id} {...cardProps} />;
              })}
            </div>
          ) : (
            <p className="graph-canvas-empty">В этой сессии пока нет этапов.</p>
          )}
        </div>

        {followSuspended && !follow ? (
          <button
            type="button"
            className="graph-follow-pill"
            onClick={() => {
              followRef.current = true;
              setFollow(true);
              viewportRef.current.gesture();
              setFollowSuspended(false);
            }}
          >
            Следовать
          </button>
        ) : null}

        {selectedNode ? (
          <NodeInspector
            node={selectedNode}
            onClose={clearSelection}
            onFindInReport={onFindInReport}
          />
        ) : null}
      </div>

      <p className="graph-live sr-only" role="status" aria-live="polite" aria-atomic="true">
        {announcement}
      </p>
    </div>
  );
}
