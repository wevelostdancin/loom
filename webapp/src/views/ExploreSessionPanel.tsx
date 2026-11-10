/**
 * Explore session panel (spec §4.2) — the chat plus the research panes.
 *
 * The chat is the transcript the shell already renders; this component adds the
 * panes only an Explore session has: the corpus of its topic, its hypotheses,
 * the artifacts, the journal and the research report. Everything is read from
 * the API on demand — a pane is one request, not a page load.
 */

import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

import { ApiError, api } from "../api/client";
import type { CorpusEntity, PromotionView, TabKey } from "../api/types";
import { formatClock } from "../lib/format";
import { CORPUS_FILTERS, corpusSections, hypothesisStatus } from "../lib/corpus";
import type { AppState } from "../store/appStore";
import { ArtifactsPanel } from "./ArtifactsPanel";
import { Badge } from "../ui/Badge";
import { Button } from "../ui/Button";
import { EmptyState } from "../ui/EmptyState";

import "./ExploreSessionPanel.css";

/** Shown instead of an empty report: a report without a corpus has nothing to say. */
export const RESEARCH_REPORT_EMPTY =
  "Отчёт появится, когда в корпус темы попадут статьи, утверждения и алгоритмы.";

type PaneState = "loading" | "ready" | "error";

/** The research panes this component owns; any other tab is the chat. */
const PANES = new Set<TabKey>(["corpus", "hypotheses", "artifacts", "journal", "report"]);

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/** The topic a session writes its corpus into (`POST /sessions/{id}/topic`). */
function useSessionTopic(sessionId: string | null): { topicId: string | null; loading: boolean } {
  const [topicId, setTopicId] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (!sessionId) return;
    let cancelled = false;
    setLoading(true);
    void api
      .sessionFacts(sessionId)
      .then((response) => {
        if (cancelled) return;
        const value = response.facts?.topic_id;
        setTopicId(typeof value === "string" && value ? value : null);
      })
      .catch(() => {
        // A session without a topic is legal: the panes then say so.
        if (!cancelled) setTopicId(null);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId]);

  return { topicId, loading };
}

function CorpusPane({ entities, state }: { entities: CorpusEntity[]; state: PaneState }) {
  const sections = useMemo(() => corpusSections(entities), [entities]);
  if (state === "loading") return <p className="esp-note">Загружаю корпус…</p>;
  if (entities.length === 0)
    return (
      <EmptyState
        compact
        title="В корпусе пока пусто"
        description="Статьи, утверждения и алгоритмы появятся здесь, когда агент зафиксирует их в теме."
      />
    );
  return (
    <div className="esp-corpus">
      {sections.map((section) => (
        <section key={section.kind} className="esp-section" aria-label={section.label}>
          <h2 className="esp-section-title">{section.label}</h2>
          <ul className="esp-rows">
            {section.rows.map((row) => (
              <li key={row.id} className="esp-row">
                <span className="esp-row-title">{row.title}</span>
                {row.locator ? <span className="esp-row-locator mono">{row.locator}</span> : null}
                {row.note ? <span className="esp-row-note">{row.note}</span> : null}
              </li>
            ))}
          </ul>
        </section>
      ))}
    </div>
  );
}

function HypothesesPane({ entities, state }: { entities: CorpusEntity[]; state: PaneState }) {
  if (state === "loading") return <p className="esp-note">Загружаю гипотезы…</p>;
  if (entities.length === 0)
    return (
      <EmptyState
        compact
        title="Гипотез пока нет"
        description="Агент записывает сюда проверяемые утверждения и то, что о них говорят данные."
      />
    );
  return (
    <ul className="esp-rows">
      {entities.map((entity) => {
        const status = hypothesisStatus(entity.payload?.status);
        return (
          <li key={entity.id} className="esp-row">
            <span className="esp-row-title">
              {typeof entity.payload?.text === "string" ? entity.payload.text : entity.id}
            </span>
            <Badge tone={status.tone}>{status.label}</Badge>
          </li>
        );
      })}
    </ul>
  );
}

function JournalPane({ state }: { state: AppState }) {
  if (state.events.length === 0) return <p className="esp-note">Журнал пока пуст.</p>;
  return (
    <ol className="esp-journal">
      {state.events.map((event) => {
        const payload = event.payload ?? {};
        const detail =
          typeof payload.tool === "string"
            ? payload.tool
            : typeof payload.node === "string"
              ? payload.node
              : typeof payload.status === "string"
                ? payload.status
                : "";
        return (
          <li key={event.seq} className="esp-journal-row">
            <span className="esp-journal-seq mono">#{event.seq}</span>
            <span className="esp-journal-kind">{event.kind}</span>
            {detail ? <span className="esp-journal-detail mono">{detail}</span> : null}
            <span className="esp-journal-time">{formatClock(event.created_at)}</span>
          </li>
        );
      })}
    </ol>
  );
}

function ReportPane({ sessionId, tab }: { sessionId: string | null; tab: TabKey }) {
  const [report, setReport] = useState<string | null>(null);
  const [state, setState] = useState<PaneState>("loading");
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!sessionId || tab !== "report") return;
    let cancelled = false;
    setState("loading");
    setError(null);
    void api
      .researchReport(sessionId)
      .then((text) => {
        if (cancelled) return;
        setReport(text);
        setState("ready");
      })
      .catch((failure: unknown) => {
        if (cancelled) return;
        // 404 is "no corpus yet", not a failure of the screen.
        if (failure instanceof ApiError && failure.status === 404) {
          setReport(null);
          setState("ready");
          return;
        }
        setError(errorText(failure));
        setState("error");
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId, tab]);

  if (state === "loading") return <p className="esp-note">Собираю отчёт…</p>;
  if (state === "error")
    return <EmptyState compact tone="error" title="Отчёт не собрался" description={error} />;
  if (!report)
    return <EmptyState compact title="Отчёта пока нет" description={RESEARCH_REPORT_EMPTY} />;
  return (
    <article className="esp-report">
      <ReactMarkdown remarkPlugins={[remarkGfm]}>{report}</ReactMarkdown>
    </article>
  );
}

/** Promotions waiting for a human: the one mandatory decision of the loop. */
function PromotionsSection({ sessionId }: { sessionId: string }) {
  const [items, setItems] = useState<PromotionView[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    void api
      .promotions(sessionId)
      .then((response) => setItems(response.items ?? []))
      .catch(() => setItems([]));
  }, [sessionId]);

  useEffect(load, [load]);

  const approve = async (proposalId: string) => {
    setBusy(proposalId);
    setError(null);
    try {
      await api.approvePromotion(proposalId);
      load();
    } catch (failure: unknown) {
      setError(errorText(failure));
    } finally {
      setBusy(null);
    }
  };

  if (items.length === 0) return null;

  return (
    <section className="esp-promotions" aria-label="Ожидают одобрения">
      <h2 className="esp-section-title">Ожидают одобрения</h2>
      <ul className="esp-rows">
        {items.map((item) => (
          <li key={item.proposal_id} className="esp-row">
            <span className="esp-row-title">{item.name}</span>
            <Badge tone="wait">{item.target}</Badge>
            <span className="esp-row-note mono">{item.target_path}</span>
            <Button
              size="sm"
              variant="primary"
              disabled={busy === item.proposal_id}
              onClick={() => void approve(item.proposal_id)}
            >
              Одобрить и добавить
            </Button>
          </li>
        ))}
      </ul>
      {error ? <p className="esp-note esp-error">{error}</p> : null}
    </section>
  );
}

export function ExploreSessionPanel({
  state,
  tab,
  chat,
}: {
  state: AppState;
  tab: TabKey;
  /** The transcript pane, rendered by the shell with its own handlers. */
  chat: ReactNode;
}) {
  const sessionId = state.current?.session.session_id ?? null;
  const { topicId, loading: topicLoading } = useSessionTopic(sessionId);
  const [kind, setKind] = useState<(typeof CORPUS_FILTERS)[number]["kind"]>("all");
  const [entities, setEntities] = useState<CorpusEntity[]>([]);
  const [paneState, setPaneState] = useState<PaneState>("loading");
  const [paneError, setPaneError] = useState<string | null>(null);

  const wantedKind = tab === "hypotheses" ? "hypothesis" : kind === "all" ? undefined : kind;
  const readsCorpus = tab === "corpus" || tab === "hypotheses";

  useEffect(() => {
    if (!sessionId || !topicId || !readsCorpus) return;
    let cancelled = false;
    setPaneState("loading");
    setPaneError(null);
    void api
      .topicEntities(topicId, wantedKind)
      .then((response) => {
        if (cancelled) return;
        setEntities(response.entities ?? []);
        setPaneState("ready");
      })
      .catch((failure: unknown) => {
        if (cancelled) return;
        setPaneError(errorText(failure));
        setPaneState("error");
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId, topicId, readsCorpus, wantedKind]);

  // A tab this panel does not own (the cost view carried over from an Auto
  // analysis, a stale deep link) still has to render something: the chat.
  if (!PANES.has(tab)) return <>{chat}</>;

  const needsTopic = readsCorpus && !topicLoading && !topicId;

  return (
    // The pane owns its scroll: a long research report must not turn the
    // shell's content column into an unfocusable scroll region (axe
    // "scrollable-region-focusable"), and the report itself is long by nature.
    <div className="content-wide esp" tabIndex={0} aria-label="Панель исследования">
      {needsTopic ? (
        <EmptyState
          title="Сессия не привязана к теме"
          description="Корпус и гипотезы живут в теме. Начните сессию из темы на Loom Explore — и она будет пополнять её корпус."
        />
      ) : null}
      {sessionId && (tab === "corpus" || tab === "hypotheses") ? (
        <PromotionsSection sessionId={sessionId} />
      ) : null}
      {readsCorpus && topicId ? (
        paneError ? (
          <EmptyState compact tone="error" title="Корпус не загрузился" description={paneError} />
        ) : (
          <>
            {tab === "corpus" ? (
              <div className="esp-filters" role="group" aria-label="Что показать из корпуса">
                {CORPUS_FILTERS.map((item) => (
                  <button
                    key={item.kind}
                    type="button"
                    className="filter-chip"
                    data-active={kind === item.kind}
                    aria-pressed={kind === item.kind}
                    onClick={() => setKind(item.kind)}
                  >
                    {item.label}
                  </button>
                ))}
              </div>
            ) : null}
            {tab === "corpus" ? (
              <CorpusPane entities={entities} state={paneState} />
            ) : (
              <HypothesesPane entities={entities} state={paneState} />
            )}
          </>
        )
      ) : null}
      {tab === "artifacts" && sessionId ? (
        <ArtifactsPanel sessionId={sessionId} artifacts={state.artifacts} />
      ) : null}
      {tab === "journal" ? <JournalPane state={state} /> : null}
      {tab === "report" ? <ReportPane sessionId={sessionId} tab={tab} /> : null}
    </div>
  );
}
