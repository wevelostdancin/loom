import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
} from "react";

import { api } from "../api/client";
import type { AgentMode, HitlProfile, SkillItem, TopicSummary } from "../api/types";
import { AGENT_MODES, HITL_HINT, HITL_LABEL, HITL_PROFILES } from "../lib/mode";
import { actions, useAppState } from "../store/appStore";
import { DataPicker } from "./DataPicker";
import { Icon } from "./Icons";
import { SessionCards } from "./SessionCards";
import { UploadZone } from "./UploadZone";

export interface ComposerSuggestion {
  kind: "path" | "skill";
  start: number;
  query: string;
}

/** The `@path` or `/skill` token the caret is inside, if any. */
export function detectSuggestion(text: string, caret: number): ComposerSuggestion | null {
  const before = text.slice(0, Math.max(0, Math.min(caret, text.length)));
  const match = /(^|\s)([@/])([^\s@/]*)$/.exec(before);
  if (!match) return null;
  const prefix = match[2] ?? "";
  const query = (match[3] ?? "").toLowerCase();
  return {
    kind: prefix === "@" ? "path" : "skill",
    start: before.length - query.length - 1,
    query,
  };
}

export interface ComposerInput {
  taskText?: string;
  dataDir?: string;
  /** How often the agent stops for a human; the session keeps it as a fact. */
  hitlProfile?: HitlProfile;
  /** Mode of a session that does not exist yet (spec §3.1): Auto or Explore. */
  agentMode?: AgentMode;
  /** Research topic of a new Explore session (spec §4.1); optional. */
  topicId?: string;
}

/** The mode segment reads as the product words, not the wire values. */
const AGENT_MODE_LABEL: Record<AgentMode, string> = { auto: "Auto", explore: "Explore" };

export function Composer({
  onSend,
  busy,
  disabled,
  initialValue = "",
  autoFocus = false,
  hitlProfile = "smart",
  onHitl,
  agentMode = "auto",
  onAgentMode,
  topics = [],
  topicId = null,
  onTopicId,
}: {
  /** Sends the input; resolves to an inline error message (or null on success). */
  onSend: (input: ComposerInput) => Promise<string | null>;
  busy: boolean;
  disabled?: boolean;
  initialValue?: string;
  autoFocus?: boolean;
  /** null hides the toggle: an Explore session runs its own `free` profile. */
  hitlProfile?: HitlProfile | null;
  onHitl?: (profile: HitlProfile) => void;
  /** Present for a not-yet-created session: the mode is chosen in the bar. */
  agentMode?: AgentMode;
  onAgentMode?: (mode: AgentMode) => void;
  /** Topics a new Explore session may join; the select says "Без темы" too. */
  topics?: TopicSummary[];
  topicId?: string | null;
  onTopicId?: (topicId: string | null) => void;
}) {
  const [value, setValue] = useState(initialValue);
  const [dataDir, setDataDir] = useState<string | null>(null);
  const [picker, setPicker] = useState(false);
  // The send failure is shown here, at the point of action (ui-brief §5:
  // inline states, never a toast).
  const [error, setError] = useState<string | null>(null);
  // Rewind asks once, inline: the second click is the confirmation (no dialog).
  const [confirmRewind, setConfirmRewind] = useState(false);
  const confirmTimer = useRef<number | null>(null);
  const ref = useRef<HTMLTextAreaElement | null>(null);
  // Context-first composer: `@` lists mounted data roots, `/` lists skills.
  const [suggestion, setSuggestion] = useState<ComposerSuggestion | null>(null);
  const [active, setActive] = useState(0);
  const [skills, setSkills] = useState<SkillItem[]>([]);
  // One catalog request per mount, even when the catalog is empty: the old
  // effect depended on the suggestion object and refired on every keystroke.
  const skillsRequested = useRef(false);
  const app = useAppState();

  // The flow controls exist only while a drive is going (the DSH pattern):
  // pause/resume/steer/rewind have nothing to act on otherwise.
  const status = app.current?.session.status;
  const driveActive = app.currentId != null && (status === "running" || status === "paused");

  useEffect(() => {
    const textarea = ref.current;
    if (!textarea) return;
    textarea.style.height = "auto";
    textarea.style.height = `${Math.min(textarea.scrollHeight, 220)}px`;
  }, [value]);

  useEffect(() => {
    if (!autoFocus) return;
    const timer = window.setTimeout(() => ref.current?.focus(), 0);
    return () => window.clearTimeout(timer);
  }, [autoFocus]);

  useEffect(
    () => () => {
      if (confirmTimer.current !== null) window.clearTimeout(confirmTimer.current);
    },
    [],
  );

  useEffect(() => {
    if (suggestion?.kind !== "skill" || skillsRequested.current) return;
    skillsRequested.current = true;
    let cancelled = false;
    void api
      .skills()
      .then((response) => {
        if (!cancelled) setSkills(response.skills.filter((skill) => skill.enabled));
      })
      .catch(() => {
        // A failed catalog load may be retried on the next suggestion.
        skillsRequested.current = false;
      });
    return () => {
      cancelled = true;
    };
  }, [suggestion?.kind]);

  const options = useMemo(() => {
    if (!suggestion) return [];
    if (suggestion.kind === "path") {
      return (app.pilot?.data_roots ?? [])
        .filter(
          (root) =>
            root.exists &&
            (root.label.toLowerCase().includes(suggestion.query) ||
              root.path.toLowerCase().includes(suggestion.query)),
        )
        .map((root) => ({ value: root.path, label: root.label, hint: root.path }));
    }
    return skills
      .filter(
        (skill) =>
          skill.name.toLowerCase().includes(suggestion.query) ||
          skill.description.toLowerCase().includes(suggestion.query),
      )
      .map((skill) => ({ value: skill.name, label: skill.name, hint: skill.description }));
  }, [suggestion, app.pilot, skills]);

  const applySuggestion = (option: { value: string }) => {
    if (!suggestion) return;
    const caret = ref.current?.selectionStart ?? value.length;
    const before = value.slice(0, suggestion.start);
    const after = value.slice(caret);
    const insert = suggestion.kind === "path" ? option.value : "/" + option.value;
    setValue(before + insert + " " + after);
    setSuggestion(null);
    setActive(0);
    window.requestAnimationFrame(() => {
      const element = ref.current;
      if (!element) return;
      element.focus();
      const position = before.length + insert.length + 1;
      element.setSelectionRange(position, position);
    });
  };

  const onKeyDown = (event: ReactKeyboardEvent<HTMLTextAreaElement>) => {
    if (suggestion && options.length > 0) {
      if (event.key === "ArrowDown") {
        event.preventDefault();
        setActive((index) => (index + 1) % options.length);
        return;
      }
      if (event.key === "ArrowUp") {
        event.preventDefault();
        setActive((index) => (index - 1 + options.length) % options.length);
        return;
      }
      if (event.key === "Escape") {
        event.preventDefault();
        setSuggestion(null);
        return;
      }
      if (
        event.key === "Tab" ||
        (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing)
      ) {
        event.preventDefault();
        const option = options[Math.min(active, options.length - 1)];
        if (option) applySuggestion(option);
        return;
      }
    }
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      submit();
    }
  };

  const canSubmit = value.trim().length > 0 && !busy && !disabled;

  const submit = async () => {
    const text = value.trim();
    if (!text || !canSubmit) return;
    // While the drive runs the composer is the steer channel: the message is
    // queued and becomes a user turn at the next step boundary.
    if (driveActive) {
      if (await actions.steerSession(text)) {
        setError(null);
        setValue("");
      }
      return;
    }
    const failure = await onSend({
      dataDir: dataDir ?? undefined,
      taskText: text,
      hitlProfile: hitlProfile ?? undefined,
      ...(onAgentMode ? { agentMode } : {}),
      ...(agentMode === "explore" && topicId ? { topicId } : {}),
    });
    setError(failure);
    // Keep the draft on failure: an expired session must not destroy it.
    if (!failure) setValue("");
  };

  const toggleRewind = () => {
    if (confirmRewind) {
      setConfirmRewind(false);
      void actions.rewindSession();
      return;
    }
    setConfirmRewind(true);
    if (confirmTimer.current !== null) window.clearTimeout(confirmTimer.current);
    confirmTimer.current = window.setTimeout(() => setConfirmRewind(false), 4000);
  };

  return (
    <div className="composer-wrap">
      {/* The card stack above the composer (jobs / checklist / goal bar). */}
      <SessionCards />
      {suggestion && options.length > 0 ? (
        <div
          className="composer-suggest"
          role="listbox"
          id="composer-suggest"
          aria-label={suggestion.kind === "path" ? "Каталоги данных" : "Скиллы"}
        >
          {options.slice(0, 8).map((option, index) => (
            <button
              type="button"
              role="option"
              id={`composer-option-${index}`}
              tabIndex={-1}
              aria-selected={index === active}
              key={option.value}
              className="composer-suggest-item"
              onMouseDown={(event) => {
                event.preventDefault();
                applySuggestion(option);
              }}
            >
              <span className="composer-suggest-label">{option.label}</span>
              <span className="composer-suggest-hint mono">{option.hint}</span>
            </button>
          ))}
        </div>
      ) : null}
      <form
        className="composer"
        onSubmit={(event) => {
          event.preventDefault();
          void submit();
        }}
      >
        <textarea
          ref={ref}
          value={value}
          rows={1}
          disabled={disabled}
          placeholder={
            driveActive
              ? "Уточнение для агента — приму на следующем шаге…"
              : "Опишите задачу или укажите папку с данными…"
          }
          aria-label={driveActive ? "Сообщение агенту" : "Текст задачи"}
          aria-describedby="composer-hint"
          aria-autocomplete="list"
          aria-controls={suggestion !== null && options.length > 0 ? "composer-suggest" : undefined}
          aria-activedescendant={
            suggestion !== null && options.length > 0
              ? `composer-option-${Math.min(active, options.length - 1)}`
              : undefined
          }
          onChange={(event) => {
            const text = event.target.value;
            setValue(text);
            setSuggestion(detectSuggestion(text, event.target.selectionStart ?? text.length));
            setActive(0);
          }}
          onKeyDown={onKeyDown}
        />
        {dataDir && !driveActive ? (
          <div className="composer-data">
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
        <div className="composer-tools">
          <div className="composer-tools-left">
            {/* The mode of a session that does not exist yet: the choice lives
                in the composer bar, so typing needs no extra click (spec §3.1). */}
            {onAgentMode ? (
              <div className="segmented composer-mode" role="group" aria-label="Режим запуска">
                {AGENT_MODES.map((mode) => (
                  <button
                    key={mode}
                    type="button"
                    data-active={agentMode === mode}
                    aria-pressed={agentMode === mode}
                    onClick={() => onAgentMode(mode)}
                  >
                    {AGENT_MODE_LABEL[mode]}
                  </button>
                ))}
              </div>
            ) : null}
            {/* Explore writes its corpus into a topic; "Без темы" is a legal
                session that keeps its own corpus (spec §4.2). With no topics
                the select would offer only that one meaningless option. */}
            {agentMode === "explore" && onTopicId && topics.length > 0 ? (
              <div className="composer-topic">
                <select
                  aria-label="Тема исследования"
                  title="Тема объединяет сессии в общий корпус; «Без темы» — сессия со своим корпусом"
                  value={topicId ?? ""}
                  onChange={(event) => onTopicId(event.target.value || null)}
                >
                  <option value="">Без темы</option>
                  {topics.map((topic) => (
                    <option key={topic.id} value={topic.id}>
                      {topic.title}
                    </option>
                  ))}
                </select>
              </div>
            ) : null}
            {/* The HITL toggle stays reachable mid-session: the switch is a
                session fact and applies from the next step (spec §3.2). */}
            {hitlProfile && onHitl && agentMode !== "explore" ? (
              <div className="segmented hitl-toggle" role="group" aria-label="Подтверждение шагов">
                {HITL_PROFILES.map((profile) => (
                  <button
                    key={profile}
                    type="button"
                    data-active={hitlProfile === profile}
                    aria-pressed={hitlProfile === profile}
                    title={HITL_HINT[profile]}
                    onClick={() => onHitl(profile)}
                  >
                    {HITL_LABEL[profile]}
                  </button>
                ))}
              </div>
            ) : null}
            {driveActive ? (
              <>
                {status === "running" ? (
                  <button
                    type="button"
                    className="btn btn-ghost btn-sm"
                    onClick={() => void actions.pauseSession()}
                  >
                    Пауза
                  </button>
                ) : (
                  <button
                    type="button"
                    className="btn btn-ghost btn-sm"
                    onClick={() => void actions.resumeSession()}
                  >
                    Продолжить
                  </button>
                )}
                <button
                  type="button"
                  className="btn btn-ghost btn-sm"
                  aria-pressed={confirmRewind}
                  onClick={toggleRewind}
                >
                  <Icon name="retry" size={14} />
                  {confirmRewind ? "Подтвердите возврат" : "Вернуться к сообщению"}
                </button>
                {app.steerQueued > 0 ? (
                  <span className="composer-hint">{app.steerQueued} в очереди</span>
                ) : null}
              </>
            ) : (
              <>
                <button
                  type="button"
                  className="btn btn-ghost btn-sm"
                  onClick={() => setPicker(true)}
                  title="Выбрать смонтированный каталог с данными"
                >
                  <Icon name="folder" size={14} /> Данные
                </button>
              </>
            )}
            {/* Uploads belong to a session: without one the zone says why it is
                disabled instead of hiding. */}
            <UploadZone sessionId={app.currentId} />
          </div>
          <span className="composer-hint" id="composer-hint">
            {driveActive ? "приму на следующем шаге · ↵ отправить" : "↵ отправить · ⇧↵ строка"}
          </span>
          <button
            type="submit"
            className="btn btn-primary btn-sm composer-send"
            disabled={!canSubmit}
            aria-label={driveActive ? "Отправить в очередь" : "Запустить"}
          >
            <Icon name="send" size={14} />
            <span className="btn-label">
              {driveActive ? "В очередь" : busy ? "Запускаю…" : "Запустить"}
            </span>
          </button>
        </div>
        {error ? (
          <p className="form-error composer-error" role="alert">
            {error}
          </p>
        ) : null}
      </form>
      {picker ? <DataPicker onSelect={setDataDir} onClose={() => setPicker(false)} /> : null}
    </div>
  );
}
