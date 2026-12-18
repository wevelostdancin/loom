import {
  memo,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type MutableRefObject,
} from "react";
import { useVirtualizer } from "@tanstack/react-virtual";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

import { exportPath } from "../api/client";
import { useDraft } from "../lib/draft";
import type { FoldResult } from "../lib/events";
import { formatVerdict, plural } from "../lib/format";
import {
  activeStage,
  buildTranscript,
  defaultExpanded,
  jumpTarget,
  sessionFinished,
  type AgentItem,
  type AssistantItem,
  type StageGroupItem,
  type TranscriptItem,
  type VerdictItem,
} from "../lib/transcript/group";
import type { AppState } from "../store/appStore";
import { HitlCard } from "./HitlCard";
import { Icon } from "./Icons";
import { AgentChain } from "./transcript/AgentChain";
import { CompletionCard, ProcessCard } from "./transcript/CompletionCard";
import { ProfileCard } from "./transcript/ProfileCard";
import { NewEventsPill } from "./transcript/NewEventsPill";
import { StepGroup } from "./transcript/StepGroup";
import { Speaking, Turn } from "./transcript/Turn";
import { findScroller, useStickToBottom } from "./transcript/useStickToBottom";

import "./transcript/transcript.css";

export interface TranscriptProps {
  state: AppState;
  fold: FoldResult;
  busy: boolean;
  onApprove: (choice?: string, content?: Record<string, unknown>) => void;
  onReject: (comment: string) => void;
  onRetry?: () => void;
  onOpenReport?: () => void;
  /** Lets the header status chip jump to the stage that is running right now. */
  jumpRef?: MutableRefObject<(() => void) | null>;
}

/** Above this many blocks the list is virtualised; below it a plain map wins. */
const VIRTUALIZE_ABOVE = 200;
const STAGE_HEADER = 32;
const STEP_ROW = 28;
const ROW_GAP = 20;

const AssistantMessage = memo(function AssistantMessage({ item }: { item: AssistantItem }) {
  return (
    <div className="tx-assistant">
      <div className="tx-assistant-body">
        <ReactMarkdown remarkPlugins={[remarkGfm]}>{item.text}</ReactMarkdown>
      </div>
      {item.clock ? <time className="tx-assistant-clock">{item.clock}</time> : null}
    </div>
  );
});

const VerdictRow = memo(function VerdictRow({ item }: { item: VerdictItem }) {
  return (
    <div className="tx-verdict-row">
      <span className="tx-verdict-icon" aria-hidden="true">
        <Icon name="check" size={14} />
      </span>
      <span className="tx-verdict-label">Вердикт</span>
      <span className="tx-verdict-value">{formatVerdict(item.verdict)}</span>
      {item.interventions != null ? (
        <span className="tx-verdict-meta">
          {item.interventions}{" "}
          {plural(item.interventions, "вмешательство", "вмешательства", "вмешательств")}
        </span>
      ) : null}
      {item.clock ? <time className="tx-verdict-meta">{item.clock}</time> : null}
    </div>
  );
});

function estimateItem(item: TranscriptItem, expanded: ReadonlySet<string>): number {
  switch (item.type) {
    case "stage":
      return STAGE_HEADER + (expanded.has(item.id) ? item.stepCount * STEP_ROW : 0) + ROW_GAP;
    case "agent":
      // A step carries a rationale line, an observation and meta; the exact
      // height is measured, this only keeps the scrollbar honest.
      return STAGE_HEADER + (expanded.has(item.id) ? item.stepCount * 96 : 0) + ROW_GAP;
    case "hitl":
      return 360 + ROW_GAP;
    case "processes":
      return 48 + Math.min(item.processes.length, 24) * 22 + ROW_GAP;
    case "completion":
      return 140 + ROW_GAP;
    case "verdict":
      return 32 + ROW_GAP;
    case "profile":
      return 160 + item.risks.length * 26 + ROW_GAP;
    case "user":
      return 104 + ROW_GAP;
    default:
      return 72;
  }
}

export function Transcript({
  state,
  fold,
  busy,
  onApprove,
  onReject,
  onRetry,
  onOpenReport,
  jumpRef,
}: TranscriptProps) {
  const session = state.current?.session ?? null;
  const finished = sessionFinished(session);
  const items = useMemo(
    () => buildTranscript(state.events, fold, session),
    [state.events, fold, session],
  );
  // The answer being streamed: its own store, so a token re-renders this one
  // block instead of the whole transcript.
  const draft = useDraft();

  const [overrides, setOverrides] = useState<ReadonlyMap<string, boolean>>(() => new Map());
  const toggle = useCallback((id: string) => {
    setOverrides((previous) => {
      const next = new Map(previous);
      next.set(id, !next.get(id));
      return next;
    });
  }, []);

  // The newest chain (a stage ledger or the agent's tool chain) opens by
  // default: it is where the run is right now.
  const lastStageId = useMemo(() => {
    for (let index = items.length - 1; index >= 0; index -= 1) {
      const item = items[index];
      if (item?.type === "stage" || item?.type === "agent") return item.id;
    }
    return null;
  }, [items]);

  const isExpanded = useCallback(
    (item: StageGroupItem | AgentItem): boolean =>
      overrides.get(item.id) ?? defaultExpanded(item, lastStageId, finished),
    [finished, lastStageId, overrides],
  );

  const expandedIds = useMemo(() => {
    const set = new Set<string>();
    for (const item of items) {
      if ((item.type === "stage" || item.type === "agent") && isExpanded(item)) set.add(item.id);
    }
    return set;
  }, [items, isExpanded]);

  const rootRef = useRef<HTMLDivElement>(null);
  const { newCount, scrollTo, scrollToBottom } = useStickToBottom(rootRef, items.length);

  // Session data can land after the first paint (and StrictMode remounts the
  // scroller), which resets scrollTop to 0. While the reader is pinned, keep
  // landing on the end until layout settles.
  useEffect(() => {
    if (items.length === 0 || newCount > 0) return;
    const pin = () => {
      const el = findScroller(rootRef.current);
      if (el) el.scrollTop = el.scrollHeight;
    };
    const timers = [0, 120, 400].map((delay) => window.setTimeout(pin, delay));
    return () => {
      for (const timer of timers) window.clearTimeout(timer);
    };
  }, [items.length, newCount]);
  const activeGroup = useMemo(() => activeStage(items), [items]);
  // Where the header chip goes: the live stage, or the live agent chain when
  // the session has no stage ledger at all (a conversation).
  const jump = useMemo(() => jumpTarget(items), [items]);

  // Why the live chain waits (UI brief §3): a gate, a running process, or
  // simply the next step — a reason, never a blank row.
  const waiting = useMemo(() => {
    if (fold.pending) return "ждёт вашего решения";
    const running = fold.processes.find(
      (item) => item.status === "running" || item.status === "submitted",
    );
    return running ? `ждёт прогон ${running.process}` : null;
  }, [fold]);

  // Stage changes go through one throttled polite region: the log itself is
  // aria-live="off" so a burst of SSE events cannot flood the screen reader.
  const [announcement, setAnnouncement] = useState("");
  const announcedRef = useRef({ text: "", at: 0 });
  useEffect(() => {
    if (!activeGroup) return;
    const text = `Этап: ${activeGroup.label} · ${activeGroup.statusLabel}`;
    if (text === announcedRef.current.text) return;
    const wait = Math.max(0, 5000 - (Date.now() - announcedRef.current.at));
    const timer = window.setTimeout(() => {
      announcedRef.current = { text, at: Date.now() };
      setAnnouncement(text);
    }, wait);
    return () => window.clearTimeout(timer);
  }, [activeGroup]);

  // Virtualisation needs the element that actually scrolls; resolving it after
  // mount keeps the log portable between shells (own scroller or `.main-body`).
  const listRef = useRef<HTMLDivElement>(null);
  const [scroller, setScroller] = useState<HTMLElement | null>(null);
  const [scrollMargin, setScrollMargin] = useState(0);
  useEffect(() => {
    setScroller(findScroller(rootRef.current));
  }, []);
  const virtualize = items.length > VIRTUALIZE_ABOVE && scroller !== null;

  useEffect(() => {
    if (!virtualize || !scroller || !listRef.current) return;
    const offset =
      listRef.current.getBoundingClientRect().top -
      scroller.getBoundingClientRect().top +
      scroller.scrollTop;
    setScrollMargin(Math.max(0, offset));
  }, [virtualize, scroller, items.length]);

  const virtualizer = useVirtualizer({
    count: virtualize ? items.length : 0,
    getScrollElement: () => scroller,
    estimateSize: (index) => {
      const item = items[index];
      return item ? estimateItem(item, expandedIds) : 72;
    },
    getItemKey: (index) => items[index]?.id ?? index,
    overscan: 6,
    scrollMargin,
  });

  const onJumpClick = useCallback(() => {
    if (!jump) return;
    const target = rootRef.current?.querySelector<HTMLElement>(`[data-tx-id="${jump.id}"]`);
    if (target) {
      scrollTo(target);
      return;
    }
    // Virtualisation can drop the row from the DOM; ask the virtualiser for
    // its index instead of silently doing nothing.
    const index = items.findIndex((item) => item.id === jump.id);
    if (index >= 0 && virtualize) virtualizer.scrollToIndex(index, { align: "start" });
  }, [jump, items, scrollTo, virtualize, virtualizer]);

  // The jump affordance lives in the header chrome, not as a pill floating over
  // the log: an overlay covered the first block and duplicated the header state.
  useEffect(() => {
    if (!jumpRef) return;
    jumpRef.current = onJumpClick;
    return () => {
      jumpRef.current = null;
    };
  }, [jumpRef, onJumpClick]);

  const tokens = useMemo(
    () =>
      state.cost
        ? state.cost.by_provider.reduce(
            (sum, provider) => sum + provider.input_tokens + provider.output_tokens,
            0,
          )
        : null,
    [state.cost],
  );
  const computeSeconds = state.cost?.total_compute_seconds ?? null;

  const renderItem = useCallback(
    (item: TranscriptItem) => {
      switch (item.type) {
        case "user":
          return <Turn item={item} />;
        case "assistant":
          return <AssistantMessage item={item} />;
        case "stage":
          return <StepGroup item={item} expanded={isExpanded(item)} onToggle={toggle} />;
        case "agent":
          return (
            <AgentChain
              item={item}
              expanded={isExpanded(item)}
              onToggle={toggle}
              sessionId={state.currentId}
              waiting={waiting}
            />
          );
        case "hitl":
          return (
            <HitlCard
              pending={item.pending}
              busy={busy}
              onApprove={onApprove}
              onReject={onReject}
            />
          );
        case "verdict":
          return <VerdictRow item={item} />;
        case "profile":
          return <ProfileCard item={item} />;
        case "processes":
          return <ProcessCard item={item} />;
        case "completion":
          return (
            <CompletionCard
              item={item}
              tokens={tokens}
              computeSeconds={computeSeconds}
              onOpenReport={onOpenReport}
              onRetry={onRetry}
              downloadHref={state.currentId ? exportPath(state.currentId) : undefined}
            />
          );
        default:
          return null;
      }
    },
    [
      busy,
      computeSeconds,
      isExpanded,
      onApprove,
      onOpenReport,
      onReject,
      onRetry,
      state.currentId,
      tokens,
      toggle,
      waiting,
    ],
  );

  const virtualItems = virtualize ? virtualizer.getVirtualItems() : [];
  const waitingForFirstEvent =
    (session?.status === "running" || session?.status === "pending") && items.length === 0;

  return (
    <div className="tx" ref={rootRef} role="log" aria-label="Ход анализа" aria-live="off">
      {items.length === 0 ? (
        waitingForFirstEvent ? (
          <div className="tx-thinking" role="status" aria-live="polite">
            <span className="tx-thinking-dots" aria-hidden="true">
              <i />
              <i />
              <i />
            </span>
            <div>
              <p className="tx-thinking-title">Агент думает</p>
              <p className="tx-thinking-hint">Профилирую данные и собираю план…</p>
            </div>
          </div>
        ) : (
          <div className="tx-empty" aria-busy={state.loadingSession}>
            {state.loadingSession
              ? "Загружаем журнал…"
              : "Пока нет событий — анализ ещё не начался."}
          </div>
        )
      ) : null}

      {virtualize ? (
        <div ref={listRef} className="tx-list tx-list-virtual">
          <div
            className="tx-virtual"
            style={{ height: Math.max(0, virtualizer.getTotalSize() - scrollMargin) }}
          >
            {virtualItems.map((row) => {
              const item = items[row.index];
              if (!item) return null;
              return (
                <div
                  key={row.key}
                  data-index={row.index}
                  data-tx-id={item.id}
                  ref={virtualizer.measureElement}
                  className="tx-row"
                  style={{
                    position: "absolute",
                    top: 0,
                    left: 0,
                    width: "100%",
                    transform: `translateY(${row.start - scrollMargin}px)`,
                  }}
                >
                  {renderItem(item)}
                </div>
              );
            })}
          </div>
        </div>
      ) : (
        <div ref={listRef} className="tx-list">
          {items.map((item) => (
            <div
              key={item.id}
              data-tx-id={item.id}
              className={item.type === "hitl" ? "tx-row tx-row-hitl" : "tx-row"}
            >
              {renderItem(item)}
            </div>
          ))}
        </div>
      )}

      {/* The answer being said right now: ephemeral, the settled message
          replaces it (UI brief §5). Outside the virtual list — one block. */}
      {draft ? <Speaking text={draft} /> : null}

      <div className="tx-pill-wrap">
        <NewEventsPill count={newCount} onClick={scrollToBottom} />
      </div>

      <span className="tx-sr-only" role="status" aria-live="polite">
        {announcement}
      </span>
    </div>
  );
}
