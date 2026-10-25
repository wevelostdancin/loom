/**
 * Graph tab.
 *
 * Keeps the shape App.tsx already mounts (`fold`, `status`, `compact`) and
 * adds the Graph 2.0 surface: deep-linkable selection (`nodeId`/`onNodeChange`
 * or `?node=` in `location.hash`), the canvas with its inspector, and a compact
 * progress list where the old mini-graph used to be.
 *
 * The hash is read/written with `history.replaceState` only — this view does
 * not own the router and never navigates. An unknown node id is ignored by the
 * canvas instead of throwing.
 */

import { useCallback, useEffect, useMemo, useState } from "react";

import type { SessionStatus } from "../api/types";
import { GraphCanvas } from "../components/graph/GraphCanvas";
import { ProgressList } from "../components/inspector/ProgressList";
import type { FoldResult, GraphNode } from "../lib/events";
import { STATUS_LABEL, plural } from "../lib/format";
import "./GraphView.css";

export interface GraphViewProps {
  fold: FoldResult | null;
  status: SessionStatus | null;
  /** Smaller rendering for the live side panel: now a ProgressList, no graph. */
  compact?: boolean;
  /** Controlled deep-link selection. Omit to use local state + `?node=`. */
  nodeId?: string | null;
  onNodeChange?: (id: string | null) => void;
  /** Namespace for the persisted viewport; falls back to the session in the hash. */
  sessionKey?: string | null;
  /** ProgressList "Открыть граф" — wired by App when it migrates. */
  onOpenGraph?: (nodeId: string) => void;
  /** NodeInspector "Найти в отчёте". */
  onFindInReport?: (nodeId: string) => void;
}

function readNodeFromHash(): string | null {
  if (typeof window === "undefined") return null;
  const hash = window.location.hash;
  const queryIndex = hash.indexOf("?");
  if (queryIndex < 0) return null;
  const params = new URLSearchParams(hash.slice(queryIndex + 1));
  const node = params.get("node");
  return node && node.length > 0 ? node : null;
}

function readSessionFromHash(): string | null {
  if (typeof window === "undefined") return null;
  const match = /^#\/s\/([^/?#]+)/.exec(window.location.hash);
  if (!match?.[1]) return null;
  try {
    return decodeURIComponent(match[1]);
  } catch {
    return match[1];
  }
}

function writeNodeToHash(nodeId: string | null): void {
  if (typeof window === "undefined") return;
  const { hash, pathname, search } = window.location;
  // Without a router hash there is nowhere to put the parameter; local state
  // still works, we just do not invent a route.
  if (!hash.startsWith("#/")) return;
  const queryIndex = hash.indexOf("?");
  const base = queryIndex >= 0 ? hash.slice(0, queryIndex) : hash;
  const params = new URLSearchParams(queryIndex >= 0 ? hash.slice(queryIndex + 1) : "");
  if (nodeId) params.set("node", nodeId);
  else params.delete("node");
  const query = params.toString();
  const nextHash = query ? `${base}?${query}` : base;
  if (nextHash === hash) return;
  window.history.replaceState(null, "", `${pathname}${search}${nextHash}`);
}

function stageSummary(nodes: readonly GraphNode[]): string {
  const stages = nodes.filter((node) => node.kind !== "subprocess").length;
  const processes = nodes.length - stages;
  const stageText = `${stages} ${plural(stages, "этап", "этапа", "этапов")}`;
  if (processes === 0) return stageText;
  return `${stageText} · ${processes} ${plural(processes, "процесс", "процесса", "процессов")} Nextflow`;
}

export function GraphView({
  fold,
  status,
  compact = false,
  nodeId,
  onNodeChange,
  sessionKey,
  onOpenGraph,
  onFindInReport,
}: GraphViewProps) {
  const [localNodeId, setLocalNodeId] = useState<string | null>(() => readNodeFromHash());
  // Read on every render: the store writes the hash with replaceState (no
  // hashchange event), so a captured value would go stale on session switch.
  const hashSession = readSessionFromHash();
  const controlled = nodeId !== undefined;
  const selectedId = controlled ? nodeId : localNodeId;

  const changeSelection = useCallback(
    (id: string | null) => {
      if (!controlled) {
        // Uncontrolled: the view owns the URL. Controlled: the parent owns it
        // (App persists through the store), so writing here would be a second
        // writer racing the router.
        setLocalNodeId(id);
        writeNodeToHash(id);
      }
      onNodeChange?.(id);
    },
    [controlled, onNodeChange],
  );

  useEffect(() => {
    if (!selectedId) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing || event.key !== "Escape") return;
      if (document.querySelector('[role="dialog"][aria-modal="true"], [role="alertdialog"]'))
        return;
      const target = event.target as HTMLElement | null;
      if (target?.closest("input, textarea, select, [contenteditable=true]")) return;
      event.preventDefault();
      changeSelection(null);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [changeSelection, selectedId]);

  const nodes = useMemo(() => fold?.graph.nodes ?? [], [fold]);
  const session = sessionKey ?? hashSession;
  const empty = !fold || nodes.length === 0;

  if (compact) {
    return <ProgressList fold={fold} onOpenGraph={onOpenGraph ?? (() => undefined)} />;
  }

  return (
    <section className="graph-view" aria-labelledby="graph-title">
      <header className="graph-head">
        <div className="graph-heading">
          <h2 className="graph-title" id="graph-title">
            Граф выполнения
          </h2>
          <p className="graph-meta">
            {empty ? "Граф появится, когда сессия начнёт выполняться" : stageSummary(nodes)}
            {status ? ` · ${STATUS_LABEL[status]}` : ""}
          </p>
        </div>
      </header>

      {empty || !fold ? (
        <p className="graph-empty">Этапы появятся после первого события сессии. Пока граф пуст.</p>
      ) : (
        <GraphCanvas
          graph={fold.graph}
          selectedId={selectedId}
          onSelect={changeSelection}
          sessionKey={session}
          onFindInReport={onFindInReport}
        />
      )}
    </section>
  );
}
