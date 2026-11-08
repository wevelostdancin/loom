import {
  type KeyboardEvent as ReactKeyboardEvent,
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";

import type { Pending } from "../api/types";
import { INTERACTION_LABEL } from "../lib/format";
import { Icon } from "./Icons";
import { CopyButton, payloadText } from "./transcript/PayloadBlock";

const TITLES: Record<string, string> = {
  pipeline_choice: "Выберите пайплайн",
  plan: "Утвердить план анализа?",
  params: "Утвердить параметры запуска?",
  conclusion: "Утвердить вывод анализа?",
  manual_review: "Нужна ручная проверка",
  qc_gate: "QC не пройден: продолжить?",
  admission: "Проверьте данные перед запуском",
  profile_report: "Профиль данных готов: продолжать?",
  agent_step: "Агент ждёт продолжения",
  agent_question: "Агент задаёт вопрос",
  interrupted_run: "Прогон прерван",
  verified_without_exit_code: "Выход процесса неизвестен",
  effect_approval: "Подтвердить действие инструмента",
};

/** Actions a gate offers with its own wording (defaults: Утвердить / Отклонить). */
interface TypeActions {
  approve: string;
  reject: string;
}

/**
 * Gates whose decision is not a plain "approve the plan".
 *
 * - interrupted_run: the attempt process may still be alive, so cancelling is
 *   the safe route; continuing is offered only for a confirmed death.
 * - verified_without_exit_code: the outputs verified but the process exit is
 *   unknown, so accepting is an explicit, audited, never-successful decision.
 */
const TYPE_ACTIONS: Record<string, TypeActions> = {
  interrupted_run: { approve: "Продолжить", reject: "Отменить прогон" },
  verified_without_exit_code: { approve: "Принять без кода выхода", reject: "Отменить прогон" },
  effect_approval: { approve: "Разрешить", reject: "Запретить" },
  agent_question: { approve: "Ответить", reject: "Пропустить" },
};

const HINTS: Record<string, string> = {
  pipeline_choice:
    "Подтвердите пайплайн: selector не уверен или включён explore-режим — решение за вами.",
  plan: "Агент составил план; выполнение начнётся после подтверждения.",
  params: "Проверьте параметры и образцы перед запуском Nextflow.",
  conclusion: "Проверьте итоговый отчёт перед публикацией.",
  manual_review: "Пайплайн требует решения оператора.",
  qc_gate:
    "Данные не прошли pre-flight QC. Продолжить основной анализ можно, но риск потратить compute на плохие данные.",
  admission:
    "Данные требуют правки: исправьте папку и подтвердите — снапшот будет пересчитан. Отказ завершит сессию без запуска.",
  profile_report:
    "Платформа измерила данные до запуска: тип, качество, риски и варианты. Подтвердите, чтобы продолжить; отказ завершит сессию без compute.",
  agent_step:
    "Агент выполнил очередной шаг и остановился по настройке manual. Подтвердите, чтобы он пошёл дальше; отказ завершит сессию.",
  interrupted_run:
    "Процесс прогона мог пережить перезапуск сервера, поэтому отмена — безопасный путь: она останавливает прогон и закрывает сессию. Продолжить можно только когда процесс подтверждённо завершён (liveness = dead).",
  verified_without_exit_code:
    "Выходы прогона проверены, но код выхода процесса утерян. Принятие фиксируется с автором решения и предупреждением: это не проверенный успех. Отмена закрывает сессию без результата.",
  effect_approval:
    "Инструмент собирается выполнить действие с побочным эффектом. Проверьте инструмент, аргументы, риск и найденные причины: разрешение выполнит вызов один раз, запрет вернёт агенту отказ.",
  agent_question:
    "Агенту не хватает решения или факта. Ответьте на вопросы — он продолжит с вашим ответом; «Пропустить» заставит его действовать с явными допущениями.",
};

/** Keys with their own UI (radio cards) — never repeated in the value grid. */
const HIDDEN_KEYS = new Set([
  "candidates",
  "candidate_details",
  "outputs",
  "work_dir",
  // A machine directive for the API, not a fact to read back at the operator.
  "options",
  // GatePreview renders these with their own shape (command, path, risk, plan):
  // the key-value grid must not repeat the dump the preview replaced.
  "tool",
  "arguments",
  "risk",
  "findings",
  "provenance",
  "choices",
  "call_id",
  "plan",
  "summary",
]);

/** A gate's own preview: a shell command, a path, a plan — not a key-value dump. */
function GatePreview({ pending }: { pending: Pending }) {
  const content = pending.content;
  if (!content || typeof content !== "object" || Array.isArray(content)) return null;
  const data = content as Record<string, unknown>;
  if (pending.type === "effect_approval") {
    const tool = typeof data.tool === "string" ? data.tool : "";
    const rawArgs = data.arguments;
    const args =
      rawArgs && typeof rawArgs === "object" && !Array.isArray(rawArgs)
        ? (rawArgs as Record<string, unknown>)
        : {};
    const risk = typeof data.risk === "string" ? data.risk : "";
    const findings = Array.isArray(data.findings)
      ? data.findings.filter((item): item is string => typeof item === "string")
      : [];
    const command = typeof args.command === "string" ? args.command : null;
    const path = typeof args.path === "string" ? args.path : null;
    return (
      <div className="tx-gate-preview">
        <div className="tx-gate-preview-head">
          <span className="tx-gate-tool mono">{tool || "tool"}</span>
          {risk ? (
            <span className="tx-gate-risk" data-risk={risk}>
              {risk === "high"
                ? "высокий риск"
                : risk === "medium"
                  ? "средний риск"
                  : "низкий риск"}
            </span>
          ) : null}
        </div>
        {command ? (
          <pre className="tx-gate-cmd">
            <span className="tx-tool-prompt" aria-hidden="true">
              $
            </span>{" "}
            {command}
          </pre>
        ) : null}
        {!command && path ? <div className="tx-gate-path mono">{path}</div> : null}
        {findings.length > 0 ? (
          <ul className="tx-gate-findings">
            {findings.map((finding, index) => (
              <li key={`${index}-${finding}`}>{finding}</li>
            ))}
          </ul>
        ) : null}
      </div>
    );
  }
  if (pending.type === "plan") {
    const plan =
      typeof data.plan === "string"
        ? data.plan
        : typeof data.summary === "string"
          ? data.summary
          : null;
    if (!plan) return null;
    return <pre className="tx-gate-plan">{plan}</pre>;
  }
  return null;
}

export interface HitlCardProps {
  pending: Pending;
  busy: boolean;
  /** `content` is the extra approve body the gate needs (the accept route). */
  onApprove: (choice?: string, content?: Record<string, unknown>) => void;
  onReject: (comment: string) => void;
  /** Require a comment before rejecting (default: optional). */
  commentRequired?: boolean;
}

/**
 * Whether the gate offers its approve action at all.
 *
 * An interrupted run may only be continued once its process is confirmed
 * dead: approving a live or unattributable process is how a run gets
 * duplicated, so the card offers cancel only until then.
 */
function approveAvailable(pending: Pending): boolean {
  if (pending.type !== "interrupted_run") return true;
  const content = pending.content;
  if (!content || typeof content !== "object" || Array.isArray(content)) return false;
  // The durable launch record is the only proof that the process is gone.
  return (content as Record<string, unknown>).liveness === "dead";
}

/**
 * The explicit approve body a gate needs.
 *
 * Accepting a verified run without an exit code is terminal and audited, so
 * the API refuses an accept that does not say so; every other gate approves
 * with no extra content.
 */
export function approveContent(pending: Pending): Record<string, unknown> {
  return pending.type === "verified_without_exit_code" ? { accept_unverified_exit: true } : {};
}

interface Candidate {
  name: string;
  confidence: number | null;
  warnings: string[];
}

function str(value: unknown): string | null {
  return typeof value === "string" && value.length > 0 ? value : null;
}

function num(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function readWarnings(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.filter((item): item is string => typeof item === "string" && item.length > 0);
}

/** Candidates are either names, `{name|pipeline, confidence}` objects or a map. */
function readCandidates(content: unknown): Candidate[] {
  if (!content || typeof content !== "object" || Array.isArray(content)) return [];
  const top = num((content as Record<string, unknown>).confidence);
  const raw = (content as Record<string, unknown>).candidates;
  const details = new Map<string, string[]>();
  const detailRows = (content as Record<string, unknown>).candidate_details;
  if (Array.isArray(detailRows)) {
    for (const row of detailRows) {
      if (!row || typeof row !== "object") continue;
      const record = row as Record<string, unknown>;
      const name = str(record.name);
      if (name) details.set(name, readWarnings(record.warnings));
    }
  }
  if (Array.isArray(raw)) {
    const out: Candidate[] = [];
    for (const entry of raw) {
      if (typeof entry === "string" && entry.length > 0) {
        out.push({ name: entry, confidence: top, warnings: details.get(entry) ?? [] });
      } else if (entry && typeof entry === "object") {
        const record = entry as Record<string, unknown>;
        const name = str(record.name) ?? str(record.pipeline) ?? str(record.id);
        if (name) {
          out.push({
            name,
            confidence: num(record.confidence) ?? top,
            warnings: readWarnings(record.warnings).length
              ? readWarnings(record.warnings)
              : (details.get(name) ?? []),
          });
        }
      }
    }
    return out;
  }
  if (raw && typeof raw === "object") {
    return Object.entries(raw as Record<string, unknown>).flatMap(([name, value]) =>
      name ? [{ name, confidence: num(value), warnings: details.get(name) ?? [] }] : [],
    );
  }
  return [];
}

export interface QuestionSpec {
  question: string;
  options: string[];
  multi_select: boolean;
}

/** The questions of an agent_question gate, defensively read from the payload. */
export function readQuestions(content: unknown): QuestionSpec[] {
  if (!content || typeof content !== "object" || Array.isArray(content)) return [];
  const raw = (content as Record<string, unknown>).questions;
  if (!Array.isArray(raw)) return [];
  const out: QuestionSpec[] = [];
  for (const item of raw) {
    if (!item || typeof item !== "object") continue;
    const record = item as Record<string, unknown>;
    const question = str(record.question);
    if (!question) continue;
    const options = Array.isArray(record.options)
      ? record.options.filter(
          (value): value is string => typeof value === "string" && value.length > 0,
        )
      : [];
    out.push({
      question,
      options,
      multi_select: record.multi_select === true && options.length > 0,
    });
  }
  return out;
}

/** One draft answer: a selected option (or options) or the free-text value. */
export type QuestionDraft = string | string[];

/** A draft counts once it holds a non-blank value. */
export function answerGiven(value: QuestionDraft | undefined): boolean {
  return Array.isArray(value) ? value.length > 0 : Boolean(value?.trim());
}

/** Every question is answered or explicitly skipped; an empty set is not done. */
export function questionsDone(
  questions: readonly QuestionSpec[],
  answers: Record<string, QuestionDraft>,
  skipped: Record<string, true>,
): boolean {
  if (questions.length === 0) return false;
  return questions.every((_, index) => {
    const qid = `q${index}`;
    return answerGiven(answers[qid]) || skipped[qid] === true;
  });
}

/** The submit payload: answered drafts only, keyed by question id (`q0`…). */
export function questionAnswers(
  questions: readonly QuestionSpec[],
  answers: Record<string, QuestionDraft>,
): Record<string, QuestionDraft> {
  const payload: Record<string, QuestionDraft> = {};
  questions.forEach((_, index) => {
    const qid = `q${index}`;
    const value = answers[qid];
    if (answerGiven(value)) payload[qid] = value as QuestionDraft;
  });
  return payload;
}

function displayValue(value: unknown): string {
  if (value == null) return "—";
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  if (Array.isArray(value) && value.every((item) => item == null || typeof item !== "object")) {
    return value.map((item) => (item == null ? "—" : String(item))).join(", ");
  }
  try {
    return JSON.stringify(value, null, 2) ?? String(value);
  } catch {
    return String(value);
  }
}

interface KvEntry {
  key: string;
  value: string;
  long: boolean;
}

function readEntries(content: unknown): KvEntry[] {
  if (!content || typeof content !== "object" || Array.isArray(content)) return [];
  return Object.entries(content as Record<string, unknown>)
    .filter(([key]) => !HIDDEN_KEYS.has(key))
    .map(([key, value]) => {
      const text = displayValue(value);
      return { key, value: text, long: text.length > 160 || text.includes("\n") };
    });
}

const isTypingTarget = (target: EventTarget | null): boolean => {
  if (!(target instanceof HTMLElement)) return false;
  if (target.isContentEditable) return true;
  return /^(input|textarea|select)$/i.test(target.tagName);
};

/**
 * HITL v2: a gate that can be read, decided and dismissed from the keyboard.
 *
 * The card never owns the request lifecycle — `busy` comes from the caller and
 * errors are surfaced by it (toast). What the card does own is the double-click
 * guard: a decision is sent at most once until the gate changes.
 */
export function HitlCard({
  pending,
  busy,
  onApprove,
  onReject,
  commentRequired = false,
}: HitlCardProps) {
  const headingId = useId();
  const descriptionId = useId();
  const commentId = useId();
  const commentHintId = useId();
  const headingRef = useRef<HTMLHeadingElement>(null);
  const commentRef = useRef<HTMLTextAreaElement>(null);

  const options = useMemo(() => readCandidates(pending.content), [pending.content]);
  const entries = useMemo(() => readEntries(pending.content), [pending.content]);
  const raw = useMemo(() => payloadText(pending.content).trim(), [pending.content]);
  const questions = useMemo(
    () => (pending.type === "agent_question" ? readQuestions(pending.content) : []),
    [pending],
  );

  const [choice, setChoice] = useState(() => options[0]?.name ?? "");
  const [answers, setAnswers] = useState<Record<string, QuestionDraft>>({});
  const [skipped, setSkipped] = useState<Record<string, true>>({});
  const [questionIndex, setQuestionIndex] = useState(0);
  const questionsComplete = questionsDone(questions, answers, skipped);
  // The gate heading is focused for screen readers on mount; the ring it would
  // paint makes the title look like a text field, so suppress it until the
  // operator actually reaches for the keyboard.
  const [autoFocusRing, setAutoFocusRing] = useState(true);
  const [comment, setComment] = useState("");
  const [rejecting, setRejecting] = useState(false);
  const [locked, setLocked] = useState(false);
  const submittedRef = useRef(false);
  const timerRef = useRef<number | null>(null);

  const contentRecord =
    pending.content && typeof pending.content === "object" && !Array.isArray(pending.content)
      ? (pending.content as Record<string, unknown>)
      : null;
  const effectTool = pending.type === "effect_approval" ? str(contentRecord?.tool) : null;
  // The server lists what it will accept. A PTC gate offers only "once"/"deny",
  // and offering "session" anyway would promise a grant the server ignores.
  const choices = Array.isArray(contentRecord?.choices)
    ? (contentRecord.choices as unknown[]).map(String)
    : null;
  const canGrantSession = choices === null || choices.includes("session");
  const title =
    effectTool === "download" ? "Скачать данные из базы?" : (TITLES[pending.type] ?? pending.type);
  const hint =
    effectTool === "download"
      ? "Агент просит скачать запись в workspace. Проверьте источник, формат и путь: разрешение выполнит загрузку один раз, запрет вернёт агенту отказ."
      : (HINTS[pending.type] ?? "Требуется решение оператора.");
  // Older payloads predate the interaction kind; approval is the honest default.
  const interaction = pending.interaction_type ?? "approval";
  // A gate with its own decision wording (an open run, a lost exit code).
  const actions = TYPE_ACTIONS[pending.type];
  const approveLabel = actions?.approve ?? "Утвердить";
  const rejectLabel = actions?.reject ?? "Отклонить";
  const rejectSubmitLabel = actions?.reject ?? "Отправить отклонение";
  const canApprove = approveAvailable(pending);

  // A new gate is a new decision: drop the previous lock and comment.
  useEffect(() => {
    submittedRef.current = false;
    setLocked(false);
    setChoice(options[0]?.name ?? "");
    setAnswers({});
    setSkipped({});
    setQuestionIndex(0);
    setComment("");
    setRejecting(false);
    if (timerRef.current != null) window.clearTimeout(timerRef.current);
  }, [options, pending]);

  // Focus only when the user is not already busy elsewhere: a gate arriving
  // mid-typing must not yank the caret out of the search field.
  useEffect(() => {
    if (document.activeElement === document.body || document.activeElement === null) {
      headingRef.current?.focus({ preventScroll: true });
    }
  }, []);

  useEffect(() => {
    if (!autoFocusRing) return;
    const clear = () => setAutoFocusRing(false);
    window.addEventListener("keydown", clear, { capture: true, once: true });
    window.addEventListener("pointerdown", clear, { capture: true, once: true });
    return () => {
      window.removeEventListener("keydown", clear, true);
      window.removeEventListener("pointerdown", clear, true);
    };
  }, [autoFocusRing]);

  useEffect(
    () => () => {
      if (timerRef.current != null) window.clearTimeout(timerRef.current);
    },
    [],
  );

  useEffect(() => {
    if (rejecting) commentRef.current?.focus({ preventScroll: true });
  }, [rejecting]);

  const guard = useCallback((): boolean => {
    if (submittedRef.current) return false;
    submittedRef.current = true;
    setLocked(true);
    timerRef.current = window.setTimeout(() => {
      submittedRef.current = false;
      setLocked(false);
    }, 5000);
    return true;
  }, []);

  const disabled = busy || locked;

  const approve = useCallback(() => {
    if (disabled || !canApprove) return;
    if (pending.type === "agent_question") {
      if (!questionsComplete) return;
      if (!guard()) return;
      onApprove(undefined, { answers: questionAnswers(questions, answers) });
      return;
    }
    if (options.length > 0 && !choice) return;
    if (!guard()) return;
    onApprove(options.length > 0 ? choice : undefined, approveContent(pending));
  }, [
    answers,
    canApprove,
    choice,
    disabled,
    guard,
    onApprove,
    options.length,
    pending,
    questions,
    questionsComplete,
  ]);

  const reject = useCallback(() => {
    if (disabled) return;
    const trimmed = comment.trim();
    if (commentRequired && !trimmed) return;
    if (!guard()) return;
    onReject(trimmed);
  }, [comment, commentRequired, disabled, guard, onReject]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (
        event.isComposing ||
        event.defaultPrevented ||
        event.metaKey ||
        event.ctrlKey ||
        event.altKey
      )
        return;
      if (document.querySelector('[role="dialog"][aria-modal="true"], [role="alertdialog"]'))
        return;
      if (isTypingTarget(event.target)) return;
      const key = event.key.toLowerCase();
      if (key === "y" || key === "н") {
        event.preventDefault();
        approve();
      } else if (key === "n" || key === "т") {
        event.preventDefault();
        if (rejecting) reject();
        else if (!disabled) setRejecting(true);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [approve, disabled, reject, rejecting]);

  // The wizard shows one question at a time; every draft stays in `answers`,
  // so moving back and forth never loses what was typed or selected.
  const activeIndex = Math.min(questionIndex, Math.max(questions.length - 1, 0));
  const activeQuestion = questions[activeIndex];
  const activeQid = `q${activeIndex}`;
  const activeValue = answers[activeQid];
  const activeSelected = Array.isArray(activeValue) ? activeValue : [];
  const lastQuestion = activeIndex >= questions.length - 1;

  const goToQuestion = (next: number) => {
    setQuestionIndex(Math.min(Math.max(next, 0), questions.length - 1));
  };

  const draftAnswer = (qid: string, value: QuestionDraft) => {
    setAnswers((previous) => ({ ...previous, [qid]: value }));
    // Answering a question retracts its explicit skip.
    setSkipped((previous) => {
      if (previous[qid] === undefined) return previous;
      const next = { ...previous };
      delete next[qid];
      return next;
    });
  };

  const skipQuestion = () => {
    if (questions.length === 0) return;
    setSkipped((previous) => ({ ...previous, [activeQid]: true }));
    setAnswers((previous) => {
      const next = { ...previous };
      delete next[activeQid];
      return next;
    });
    if (!lastQuestion) setQuestionIndex(activeIndex + 1);
  };

  const advanceOrSubmit = () => {
    if (questions.length === 0) return;
    if (!lastQuestion) {
      setQuestionIndex(activeIndex + 1);
      return;
    }
    approve();
  };

  // Enter in the option list moves on (or submits on the last question); the
  // free-text answer does the same, Shift+Enter breaks a line, IME is guarded.
  const onOptionEnter = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (event.key !== "Enter" || event.nativeEvent.isComposing) return;
    event.preventDefault();
    advanceOrSubmit();
  };

  const onFreeTextKeyDown = (event: ReactKeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing) return;
    event.preventDefault();
    advanceOrSubmit();
  };

  return (
    <section
      className="tx-hitl"
      data-wizard={pending.type === "agent_question" ? "true" : undefined}
      aria-labelledby={headingId}
      aria-describedby={descriptionId}
      aria-busy={disabled}
    >
      <div className="tx-hitl-head" role="alert">
        <span className="tx-hitl-badge" data-interaction={interaction}>
          HITL · {INTERACTION_LABEL[interaction]}
        </span>
        <h2
          id={headingId}
          ref={headingRef}
          tabIndex={-1}
          className="tx-hitl-title"
          data-autofocus={autoFocusRing ? "true" : undefined}
        >
          {title}
        </h2>
        <span className="tx-hitl-state" data-tone="wait">
          {disabled ? "отправка…" : "ожидает"}
        </span>
      </div>

      <p id={descriptionId} className="tx-hitl-desc">
        {hint}
      </p>

      {pending.type === "agent_question" ? (
        <>
          <div className="tx-hitl-body">
            {questions.length === 0 ? (
              <p className="tx-hitl-hint">Вопрос не передан: ответьте комментарием.</p>
            ) : null}
            {activeQuestion ? (
              <fieldset className="tx-question">
                <legend className="tx-question-text">{activeQuestion.question}</legend>
                {activeQuestion.options.length > 0 ? (
                  <div className="tx-question-options" onKeyDown={onOptionEnter}>
                    {activeQuestion.options.map((option) => (
                      <label
                        className="tx-question-option"
                        key={option}
                        data-selected={
                          activeQuestion.multi_select
                            ? activeSelected.includes(option)
                              ? "true"
                              : undefined
                            : activeValue === option
                              ? "true"
                              : undefined
                        }
                      >
                        <input
                          type={activeQuestion.multi_select ? "checkbox" : "radio"}
                          name={`question-${activeIndex}`}
                          checked={
                            activeQuestion.multi_select
                              ? activeSelected.includes(option)
                              : activeValue === option
                          }
                          onChange={() => {
                            if (activeQuestion.multi_select) {
                              const next = activeSelected.includes(option)
                                ? activeSelected.filter((item) => item !== option)
                                : [...activeSelected, option];
                              draftAnswer(activeQid, next);
                            } else {
                              draftAnswer(activeQid, option);
                            }
                          }}
                        />
                        <span>{option}</span>
                      </label>
                    ))}
                  </div>
                ) : null}
                <label className="tx-question-free">
                  <span>{activeQuestion.options.length > 0 ? "Свой ответ" : "Ответ"}</span>
                  <textarea
                    value={typeof activeValue === "string" ? activeValue : ""}
                    rows={2}
                    onChange={(event) => draftAnswer(activeQid, event.target.value)}
                    onKeyDown={onFreeTextKeyDown}
                  />
                </label>
              </fieldset>
            ) : null}
          </div>
          {questions.length > 0 ? (
            <div className="tx-wizard-foot">
              <div className="tx-wizard-pager">
                <button
                  type="button"
                  className="tx-wizard-nav"
                  data-dir="prev"
                  aria-label="Предыдущий вопрос"
                  disabled={disabled || activeIndex === 0}
                  onClick={() => goToQuestion(activeIndex - 1)}
                >
                  <span className="tx-chevron" aria-hidden="true">
                    <Icon name="chevron" size={14} />
                  </span>
                </button>
                <span className="tx-wizard-progress" aria-live="polite">
                  {activeIndex + 1} / {questions.length}
                </span>
                <button
                  type="button"
                  className="tx-wizard-nav"
                  data-dir="next"
                  aria-label="Следующий вопрос"
                  disabled={disabled || lastQuestion}
                  onClick={() => goToQuestion(activeIndex + 1)}
                >
                  <span className="tx-chevron" aria-hidden="true">
                    <Icon name="chevron" size={14} />
                  </span>
                </button>
              </div>
              <button
                type="button"
                className="tx-btn tx-wizard-skip"
                disabled={disabled}
                onClick={skipQuestion}
              >
                Пропустить вопрос
              </button>
            </div>
          ) : null}
        </>
      ) : (
        <>
          {options.length > 0 ? (
            <div className="tx-hitl-cands" role="radiogroup" aria-label="Кандидаты">
              {options.map((option) => (
                <label
                  key={option.name}
                  className="tx-hitl-cand"
                  data-selected={choice === option.name ? "true" : undefined}
                >
                  <input
                    type="radio"
                    name={`hitl-${pending.type}`}
                    value={option.name}
                    checked={choice === option.name}
                    onChange={() => setChoice(option.name)}
                  />
                  <span className="tx-mono tx-hitl-cand-name">{option.name}</span>
                  {option.confidence != null ? (
                    <span className="tx-hitl-cand-conf">{option.confidence.toFixed(2)}</span>
                  ) : null}
                  {option.warnings.length > 0 ? (
                    <span className="tx-hitl-cand-warnings">
                      {option.warnings.map((warning) => (
                        <span className="tx-hitl-cand-warning" key={warning}>
                          {warning}
                        </span>
                      ))}
                    </span>
                  ) : null}
                </label>
              ))}
            </div>
          ) : null}

          <GatePreview pending={pending} />

          {entries.length > 0 ? (
            <dl className="tx-hitl-kv">
              {entries.map((entry) => (
                <div className="tx-hitl-kv-row" key={entry.key}>
                  <dt className="tx-hitl-kv-key">{entry.key}</dt>
                  <dd className="tx-hitl-kv-value" data-long={entry.long ? "true" : undefined}>
                    {entry.value}
                  </dd>
                </div>
              ))}
            </dl>
          ) : raw && options.length === 0 ? (
            <div className="tx-hitl-raw">
              <div className="tx-hitl-raw-head">
                <span className="tx-hitl-raw-label">payload</span>
                <CopyButton text={raw} label="Скопировать payload" />
              </div>
              <pre className="tx-hitl-pre">{raw}</pre>
            </div>
          ) : null}
        </>
      )}

      {rejecting ? (
        <div className="tx-hitl-reject">
          <label className="tx-hitl-label" htmlFor={commentId}>
            Комментарий к отклонению
          </label>
          <textarea
            id={commentId}
            ref={commentRef}
            className="tx-hitl-comment"
            value={comment}
            aria-describedby={commentHintId}
            onChange={(event) => setComment(event.target.value)}
          />
          <p id={commentHintId} className="tx-hitl-hint">
            {commentRequired
              ? "Обязателен: агент получит его как замечание."
              : "Необязателен — по умолчанию агент получит «Отклонено оператором»."}
          </p>
        </div>
      ) : null}

      <div className="tx-hitl-actions">
        {rejecting ? (
          <>
            <button
              type="button"
              className="tx-btn tx-btn-danger"
              disabled={disabled || (commentRequired && !comment.trim())}
              onClick={reject}
              aria-keyshortcuts="N"
            >
              {rejectSubmitLabel}
            </button>
            <button type="button" className="tx-btn" onClick={() => setRejecting(false)}>
              Назад
            </button>
          </>
        ) : (
          <>
            {canApprove ? (
              <button
                type="button"
                className="tx-btn tx-btn-primary"
                disabled={
                  disabled ||
                  (pending.type === "agent_question"
                    ? !questionsComplete
                    : options.length > 0 && !choice)
                }
                onClick={approve}
                aria-keyshortcuts="Y"
              >
                <Icon name="check" size={14} /> {approveLabel}
              </button>
            ) : null}
            {pending.type === "effect_approval" && canGrantSession ? (
              <button
                type="button"
                className="tx-btn"
                disabled={disabled}
                onClick={() => {
                  if (!guard()) return;
                  onApprove(undefined, {
                    ...(approveContent(pending) ?? {}),
                    grant: "session",
                  });
                }}
                title="Разрешить этот же вызов до конца сессии"
              >
                На сессию
              </button>
            ) : null}
            <button
              type="button"
              className="tx-btn tx-btn-danger-ghost"
              disabled={disabled}
              onClick={() => setRejecting(true)}
              aria-keyshortcuts="N"
            >
              {rejectLabel}…
            </button>
            <span className="tx-hitl-keys">
              {canApprove ? `Y — ${approveLabel.toLowerCase()} · ` : ""}
              {`N — ${rejectLabel.toLowerCase()}`}
            </span>
          </>
        )}
      </div>
    </section>
  );
}
