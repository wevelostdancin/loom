/**
 * Explore home (spec §4.1) — the start screen of the research ecosystem.
 *
 * A topic is the shell around a series of sessions; the corpus of the topic is
 * the union of its sessions' attachments. The home shows the topics with their
 * counters, the recent work, the accumulated corpus and the two ways to start
 * something new: a topic, or a session (with the data folder picker).
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { api } from "../api/client";
import type { TopicSummary } from "../api/types";
import { DataPicker } from "../components/DataPicker";
import { Icon } from "../components/Icons";
import { corpusLine, corpusTotals, topicLine } from "../lib/corpus";
import { formatRelative, taskTitle } from "../lib/format";
import { useAppState } from "../store/appStore";
import { Button } from "../ui/Button";
import { EmptyState } from "../ui/EmptyState";
import { PageHeader } from "../ui/PageHeader";

import "./ExploreHome.css";

/** What the quick start hands to the shell: an Explore session, maybe in a topic. */
export interface ExploreStart {
  taskText: string;
  dataDir?: string;
  topicId?: string;
  agentMode: "explore";
}

/** A session needs a request; the topic is optional (spec §4.1). */
export function quickStartInput(
  taskText: string,
  dataDir: string | null | undefined,
  topicId: string | null | undefined,
): ExploreStart | null {
  const text = taskText.trim();
  if (!text) return null;
  return {
    taskText: text,
    dataDir: dataDir ?? undefined,
    agentMode: "explore",
    topicId: topicId ?? undefined,
  };
}

/** A topic needs a title; the question is what makes it a research thread. */
export function validateTopicInput(title: string): string | null {
  const text = title.trim();
  if (!text) return "Название темы обязательно.";
  if (text.length > 200) return "Название темы — не длиннее 200 символов.";
  return null;
}

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/** The new-topic dialog: a title, the question, and one primary action. */
function TopicDialog({
  busy,
  error,
  onCreate,
  onClose,
}: {
  busy: boolean;
  error: string | null;
  onCreate: (title: string, question: string) => void;
  onClose: () => void;
}) {
  const [title, setTitle] = useState("");
  const [question, setQuestion] = useState("");
  const titleRef = useRef<HTMLInputElement | null>(null);
  const closeHandler = useRef(onClose);
  closeHandler.current = onClose;

  useEffect(() => {
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    titleRef.current?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing) return;
      if (event.key === "Escape") {
        event.stopPropagation();
        closeHandler.current();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      previous?.focus();
    };
  }, []);

  return (
    <div
      className="dialog-backdrop"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        className="dialog eh-topic-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="eh-topic-heading"
      >
        <div className="dialog-head">
          <span id="eh-topic-heading">Новая тема</span>
          <button type="button" className="icon-btn ml-auto" aria-label="Закрыть" onClick={onClose}>
            <Icon name="close" />
          </button>
        </div>
        <form
          className="dialog-body"
          onSubmit={(event) => {
            event.preventDefault();
            if (validateTopicInput(title) === null) onCreate(title.trim(), question.trim());
          }}
        >
          <div className="field">
            <label htmlFor="eh-topic-title">Название</label>
            <input
              ref={titleRef}
              id="eh-topic-title"
              value={title}
              autoComplete="off"
              placeholder="Соль и рис: устойчивость"
              onChange={(event) => setTitle(event.target.value)}
            />
          </div>
          <div className="field">
            <label htmlFor="eh-topic-question">Вопрос</label>
            <textarea
              id="eh-topic-question"
              className="eh-topic-question"
              rows={3}
              value={question}
              placeholder="Что именно выясняем и по каким данным?"
              onChange={(event) => setQuestion(event.target.value)}
            />
          </div>
          {error ? (
            <p className="form-error" role="alert">
              {error}
            </p>
          ) : null}
          <div className="dialog-actions">
            <Button onClick={onClose}>Отмена</Button>
            <Button type="submit" variant="primary" disabled={busy}>
              {busy ? "Создаю…" : "Создать тему"}
            </Button>
          </div>
        </form>
      </div>
    </div>
  );
}

export function ExploreHome({
  onStart,
  onOpenSession,
}: {
  /** Starts an Explore session; resolves to an inline error (or null). */
  onStart: (input: ExploreStart) => Promise<string | null>;
  onOpenSession: (sessionId: string) => void;
}) {
  const state = useAppState();
  const [topics, setTopics] = useState<TopicSummary[] | null>(null);
  const [topicsError, setTopicsError] = useState<string | null>(null);
  const [dialog, setDialog] = useState(false);
  const [creating, setCreating] = useState(false);
  const [dialogError, setDialogError] = useState<string | null>(null);

  // Quick start: the request, the data folder and the topic it belongs to.
  const [text, setText] = useState("");
  const [dataDir, setDataDir] = useState<string | null>(null);
  const [topicId, setTopicId] = useState("");
  const [picker, setPicker] = useState(false);
  const [busy, setBusy] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);

  const loadTopics = useCallback(async () => {
    try {
      const response = await api.topics();
      setTopics(response.topics ?? []);
      setTopicsError(null);
    } catch (error) {
      setTopics([]);
      setTopicsError(errorText(error));
    }
  }, []);

  useEffect(() => {
    void loadTopics();
  }, [loadTopics]);

  const totals = useMemo(() => corpusTotals(topics ?? []), [topics]);
  const recentSessions = state.sessions.slice(0, 5);
  const recentTopics = (topics ?? []).slice(0, 5);
  const start = quickStartInput(text, dataDir, topicId || null);

  const createTopic = async (title: string, question: string) => {
    setCreating(true);
    setDialogError(null);
    try {
      await api.createTopic({ title, question });
      setDialog(false);
      await loadTopics();
    } catch (error) {
      setDialogError(errorText(error));
    } finally {
      setCreating(false);
    }
  };

  const submitStart = async () => {
    if (!start) return;
    setBusy(true);
    setFormError(null);
    try {
      const failure = await onStart(start);
      if (failure) {
        setFormError(failure);
        return;
      }
      setText("");
      setDataDir(null);
      setTopicId("");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="content-wide eh">
      <PageHeader
        title="Loom Explore"
        description="Исследуйте, экспериментируйте, создавайте: темы, корпус, гипотезы и отчёт."
        actions={<Button onClick={() => setDialog(true)}>Новая тема</Button>}
      />

      <form
        className="eh-start"
        aria-label="Новая сессия"
        onSubmit={(event) => {
          event.preventDefault();
          void submitStart();
        }}
      >
        <h2 className="eh-panel-title">Новая сессия</h2>
        <div className="field">
          <label htmlFor="eh-start-text">Запрос</label>
          <textarea
            id="eh-start-text"
            className="eh-start-input"
            rows={2}
            value={text}
            placeholder="Что исследуем? Например: статьи о солевом стрессе риса и гипотезы по ним"
            onChange={(event) => setText(event.target.value)}
          />
        </div>
        {dataDir ? (
          <div className="eh-data">
            <Icon name="folder" size={14} />
            <span className="mono">{dataDir}</span>
            <button
              type="button"
              className="icon-btn"
              aria-label="Убрать выбранный каталог"
              onClick={() => setDataDir(null)}
            >
              <Icon name="close" size={12} />
            </button>
          </div>
        ) : null}
        <div className="eh-start-tools">
          <Button onClick={() => setPicker(true)} title="Выбрать смонтированный каталог с данными">
            <Icon name="folder" size={14} /> Данные
          </Button>
          <div className="field eh-topic-field">
            <label htmlFor="eh-start-topic">Тема</label>
            <select
              id="eh-start-topic"
              value={topicId}
              onChange={(event) => setTopicId(event.target.value)}
            >
              <option value="">Без темы</option>
              {(topics ?? []).map((topic) => (
                <option key={topic.id} value={topic.id}>
                  {topic.title}
                </option>
              ))}
            </select>
          </div>
          <Button type="submit" variant="primary" disabled={!start || busy}>
            {busy ? "Начинаю…" : "Начать сессию"}
          </Button>
        </div>
        {formError ? (
          <p className="form-error" role="alert">
            {formError}
          </p>
        ) : null}
      </form>

      <section className="eh-stats" aria-label="Накопленный корпус">
        {(
          [
            ["papers", "статьи"],
            ["claims", "утверждения"],
            ["algorithms", "алгоритмы"],
          ] as const
        ).map(([key, label]) => (
          <div key={key} className="eh-stat">
            <span className="eh-stat-value">{totals[key]}</span>
            <span className="eh-stat-label">{label}</span>
          </div>
        ))}
      </section>

      <div className="eh-grid">
        <section className="eh-panel" aria-label="Темы">
          <h2 className="eh-panel-title">Темы</h2>
          {topicsError ? (
            <EmptyState
              compact
              tone="error"
              title="Темы не загрузились"
              description={topicsError}
            />
          ) : topics === null ? (
            <p className="eh-note">Загружаю темы…</p>
          ) : topics.length === 0 ? (
            <EmptyState
              compact
              title="Тем пока нет"
              description="Тема — оболочка вокруг серии сессий: название, вопрос и накопленный корпус."
            />
          ) : (
            <ul className="eh-topics">
              {topics.map((topic) => (
                <li key={topic.id} className="eh-topic">
                  <span className="eh-topic-title">{topic.title}</span>
                  {topic.question ? (
                    <span className="eh-topic-question">{topic.question}</span>
                  ) : null}
                  <span className="eh-topic-counts">{topicLine(topic.counts)}</span>
                </li>
              ))}
            </ul>
          )}
        </section>

        <section className="eh-panel" aria-label="Недавние">
          <h2 className="eh-panel-title">Недавние</h2>
          <h3 className="eh-subtitle">Сессии</h3>
          {recentSessions.length === 0 ? (
            <p className="eh-note">Сессий пока нет.</p>
          ) : (
            <ul className="eh-recent">
              {recentSessions.map((session) => (
                <li key={session.session_id}>
                  <button
                    type="button"
                    className="eh-recent-item"
                    onClick={() => onOpenSession(session.session_id)}
                  >
                    <span className="eh-recent-title">
                      {taskTitle(session.task_text, session.session_id)}
                    </span>
                    <span className="eh-recent-meta">
                      {formatRelative(session.updated_at ?? session.created_at)}
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          )}
          <h3 className="eh-subtitle">Темы</h3>
          {recentTopics.length === 0 ? (
            <p className="eh-note">Тем пока нет.</p>
          ) : (
            <ul className="eh-recent">
              {recentTopics.map((topic) => (
                <li key={topic.id} className="eh-recent-row">
                  <span className="eh-recent-title">{topic.title}</span>
                  <span className="eh-recent-meta">{corpusLine(topic.counts)}</span>
                </li>
              ))}
            </ul>
          )}
        </section>
      </div>

      {picker ? <DataPicker onSelect={setDataDir} onClose={() => setPicker(false)} /> : null}
      {dialog ? (
        <TopicDialog
          busy={creating}
          error={dialogError}
          onCreate={(title, question) => void createTopic(title, question)}
          onClose={() => {
            setDialog(false);
            setDialogError(null);
          }}
        />
      ) : null}
    </div>
  );
}
