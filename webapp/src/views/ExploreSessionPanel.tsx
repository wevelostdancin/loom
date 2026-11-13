/**
 * Explore session panes (spec §4.2) — the research views next to the chat.
 *
 * The chat is the shell's left column; this component owns the right column:
 * the corpus of the session's topic (or of the session itself when it has no
 * topic), its hypotheses, the artifacts, the journal and the research report.
 * Everything is read from the API on demand — a pane is one request.
 */

import { useCallback, useEffect, useMemo, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

import { ApiError, api } from "../api/client";
import type { CorpusEntity, PromotionView, TabKey } from "../api/types";
import { formatClock } from "../lib/format";
import { CORPUS_FILTERS, corpusSections, hypothesisDetails, hypothesisStatus } from "../lib/corpus";
import { stepLabel } from "../lib/transcript/group";
import type { AppState } from "../store/appStore";
import { ArtifactsPanel } from "./ArtifactsPanel";
import { Badge } from "../ui/Badge";
import { Button } from "../ui/Button";
import { EmptyState } from "../ui/EmptyState";

import "./ExploreSessionPanel.css";

/** Shown instead of an empty report: a report without a corpus has nothing to say. */
export const RESEARCH_REPORT_EMPTY =
  "Отчёт появится, когда в корпус темы попадут статьи, утверждения и алгоритмы.";

/** A session without a topic is legal: its own corpus is what the panes show. */
export const SESSION_CORPUS_NOTE = "Сессия без темы · показан корпус текущей сессии";

type PaneState = "loading" | "ready" | "error";

/** The research panes this component owns. */
const PANES = new Set<TabKey>(["corpus", "hypotheses", "artifacts", "journal", "report"]);

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/**
 * The session facts the panes need: the topic it writes its corpus into
 * (`POST /sessions/{id}/topic`) and whether the critic reviewed the work.
 */
function useSessionFacts(sessionId: string | null): {
  /** The session these facts belong to; a mismatch means "not loaded yet". */
  forSession: string | null;
  topicId: string | null;
  criticReviewed: boolean;
  loading: boolean;
} {
  const [forSession, setForSession] = useState<string | null>(null);
  const [topicId, setTopicId] = useState<string | null>(null);
  const [criticReviewed, setCriticReviewed] = useState(false);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (!sessionId) return;
    let cancelled = false;
    // The previous session's facts must not leak into the new one while the
    // request is in flight (the corpus would be the old topic's).
    setForSession(sessionId);
    setTopicId(null);
    setCriticReviewed(false);
    setLoading(true);
    void api
      .sessionFacts(sessionId)
      .then((response) => {
        if (cancelled) return;
        const value = response.facts?.topic_id;
        setTopicId(typeof value === "string" && value ? value : null);
        const critic = response.facts?.critic_review;
        setCriticReviewed(
          Boolean(
            critic &&
              typeof critic === "object" &&
              (critic as Record<string, unknown>).reviewed === true,
          ),
        );
      })
      .catch(() => {
        // A session without a topic is legal: the panes then say so.
        if (!cancelled) {
          setTopicId(null);
          setCriticReviewed(false);
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId]);

  return { forSession, topicId, criticReviewed, loading };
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

/**
 * One hypothesis as the evidence card it should be: the status, the numbers
 * that decided it, the confounders that were checked, the negative control,
 * the note and the corpus rows it rests on (spec §8.2).
 */
export function HypothesisCard({
  entity,
  criticReviewed,
}: {
  entity: CorpusEntity;
  criticReviewed: boolean;
}) {
  const payload = entity.payload ?? {};
  const status = hypothesisStatus(payload.status);
  const details = hypothesisDetails(payload);
  const text = typeof payload.text === "string" && payload.text ? payload.text : entity.id;
  return (
    <li className="esp-row esp-hypothesis">
      <div className="esp-hypothesis-head">
        <span className="esp-row-title">{text}</span>
        <Badge tone={status.tone}>{status.label}</Badge>
        {criticReviewed ? (
          <Badge tone="ok" title="Работу проверил критик сессии">
            проверено критиком
          </Badge>
        ) : null}
      </div>
      {details.blockedReason ? (
        <p className="esp-hypothesis-meta">Заблокирована: {details.blockedReason}</p>
      ) : null}
      {details.statistics ? (
        <p className="esp-hypothesis-stats mono">{details.statistics}</p>
      ) : null}
      {details.confounders ? (
        <p className="esp-hypothesis-meta">Конфаундеры: {details.confounders}</p>
      ) : null}
      {details.negativeControl ? (
        <p className="esp-hypothesis-meta">Негативный контроль: {details.negativeControl}</p>
      ) : null}
      {details.note ? <p className="esp-row-note">{details.note}</p> : null}
      {details.evidence.length > 0 ? (
        <ul className="esp-evidence" aria-label="Доказательства гипотезы">
          {details.evidence.map((id) => (
            <li key={id}>
              <span className="esp-evidence-chip mono">{id}</span>
            </li>
          ))}
        </ul>
      ) : null}
    </li>
  );
}

export function HypothesesPane({
  entities,
  state,
  criticReviewed = false,
}: {
  entities: CorpusEntity[];
  state: PaneState;
  criticReviewed?: boolean;
}) {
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
      {entities.map((entity) => (
        <HypothesisCard key={entity.id} entity={entity} criticReviewed={criticReviewed} />
      ))}
    </ul>
  );
}

/** The journal in operator language: a label and a clock, never a raw SSE kind. */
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
            <span className="esp-journal-kind">{stepLabel(event) ?? "Событие"}</span>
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

export function ExploreSessionPanel({ state, tab }: { state: AppState; tab: TabKey }) {
  const sessionId = state.current?.session.session_id ?? null;
  const {
    forSession: factsSession,
    topicId,
    criticReviewed,
    loading: factsLoading,
  } = useSessionFacts(sessionId);
  // Facts of another session (or none yet) are not facts about this one.
  const factsReady = !factsLoading && factsSession === sessionId;
  const [kind, setKind] = useState<(typeof CORPUS_FILTERS)[number]["kind"]>("all");
  const [entities, setEntities] = useState<CorpusEntity[]>([]);
  const [paneState, setPaneState] = useState<PaneState>("loading");
  const [paneError, setPaneError] = useState<string | null>(null);

  const wantedKind = tab === "hypotheses" ? "hypothesis" : kind === "all" ? undefined : kind;
  const readsCorpus = tab === "corpus" || tab === "hypotheses";

  // A session without a topic still has a corpus: its own. The topic is the
  // union of its sessions, so the panes fall back to the session view instead
  // of blocking on "not linked to a topic" (spec §4.2).
  useEffect(() => {
    if (!sessionId || !readsCorpus || !factsReady) return;
    let cancelled = false;
    setPaneState("loading");
    setPaneError(null);
    const request = topicId
      ? api.topicEntities(topicId, wantedKind)
      : api.sessionEntities(sessionId, wantedKind);
    void request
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
  }, [sessionId, topicId, readsCorpus, wantedKind, factsReady]);

  // The shell mounts this panel only for a research pane; a stale tab (the
  // cost view carried over from an Auto analysis) has no pane to render.
  if (!PANES.has(tab)) return null;

  return (
    // The pane owns its scroll: a long research report must not turn the
    // shell's content column into an unfocusable scroll region (axe
    // "scrollable-region-focusable"), and the report itself is long by nature.
    // biome-ignore lint/a11y/noNoninteractiveTabindex: the scrollable panel is focusable on purpose, so the keyboard can scroll it.
    <aside className="esp" tabIndex={0} aria-label="Панель исследования">
      {readsCorpus && factsReady && !topicId ? (
        <p className="esp-note">{SESSION_CORPUS_NOTE}</p>
      ) : null}
      {sessionId && readsCorpus ? <PromotionsSection sessionId={sessionId} /> : null}
      {readsCorpus ? (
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
              <HypothesesPane
                entities={entities}
                state={paneState}
                criticReviewed={criticReviewed}
              />
            )}
          </>
        )
      ) : null}
      {tab === "artifacts" && sessionId ? (
        <ArtifactsPanel sessionId={sessionId} artifacts={state.artifacts} />
      ) : null}
      {tab === "journal" ? <JournalPane state={state} /> : null}
      {tab === "report" ? <ReportPane sessionId={sessionId} tab={tab} /> : null}
    </aside>
  );
}
