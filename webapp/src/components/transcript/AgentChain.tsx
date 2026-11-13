import { memo, useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";

import { artifactPath } from "../../api/client";
import { truncate } from "../../lib/format";
import { stepsLabel, type AgentItem, type AgentStep } from "../../lib/transcript/group";
import { reasoningPreview } from "../../lib/transcript/reasoningPreview";
import { summarizeRun } from "../../lib/transcript/runSummary";
import { Icon, type IconName } from "../Icons";

/**
 * Three states of a chain step (UI brief §3):
 * - done: what the agent said, the call, and the outcome — the words stay,
 *   because a tool row without its reason is a log, not a transcript;
 * - now: the step the loop is on, with the one breathing "сейчас" dot;
 * - future: a muted line that says why the chain waits, never a blank row.
 */
export interface AgentChainProps {
  item: AgentItem;
  expanded: boolean;
  onToggle: (id: string) => void;
  /** The session whose artifact route serves the figures a step produced. */
  sessionId?: string | null;
  /** Why the live chain is waiting («ждёт прогон FASTQC»); falls back to the next step. */
  waiting?: string | null;
}

const THOUGHT_CLAMP = 420;

/** Each tool keeps its own face: a plan is not a shell, a file is not a query. */
const TOOL_ICON: Record<string, IconName> = {
  run_plan: "pipelines",
  read_run: "pipelines",
  bash: "terminal",
  run_python: "terminal",
  read_file: "report",
  write_file: "report",
  edit_file: "report",
  list_dir: "folder",
  glob: "search",
  grep: "search",
  ncbi: "search",
  papers: "search",
  biorxiv: "search",
  uniprot: "search",
  ensembl: "search",
  pdb: "search",
  kegg: "search",
  delegate: "subagent",
  skill: "list",
  memory_search: "archive",
  memory_add: "archive",
  todo_write: "list",
  ask_user: "clock",
  // The research and notebook tools (spec §4.2): a run of cells is not a shell.
  notebook_create: "report",
  notebook_edit: "report",
  notebook_run: "terminal",
  notebook_verify: "check",
  manage_goal: "list",
  corpus_add: "archive",
  corpus_update_hypothesis: "archive",
  data_sources: "search",
  enrichment: "pipelines",
};

/** The tools whose arguments are worth a code block, not a one-line summary. */
function ToolDetail({ step }: { step: AgentStep }) {
  const args = step.arguments ?? {};
  if (step.tool === "bash" && typeof args.command === "string") {
    return (
      <pre className="tx-tool-cmd" role="group" aria-label="Команда">
        <span className="tx-tool-prompt" aria-hidden="true">
          $
        </span>{" "}
        {args.command}
      </pre>
    );
  }
  if (step.tool === "run_python" && typeof args.code === "string") {
    const lines = args.code.split("\n");
    const shown = lines.slice(0, 12).join("\n");
    return (
      <pre className="tx-tool-code" role="group" aria-label="Код">
        {shown}
        {lines.length > 12 ? "\n…" : ""}
      </pre>
    );
  }
  // A notebook edit is a cell write: the source is the step, not a summary.
  if (step.tool === "notebook_edit" && typeof args.source === "string" && args.source.trim()) {
    const lines = args.source.split("\n");
    const shown = lines.slice(0, 12).join("\n");
    return (
      <pre className="tx-tool-code" role="group" aria-label="Код ячейки">
        {shown}
        {lines.length > 12 ? "\n…" : ""}
      </pre>
    );
  }
  return null;
}

/** Why a delegated child stopped, in the operator's words (never a bare enum). */
const STOP_LABEL: Record<string, string> = {
  budget: "бюджет исчерпан",
  loop: "повторы",
  no_progress: "нет прогресса",
  error: "ошибка",
  cancelled: "отменён",
  paused: "пауза",
};

/**
 * A delegated run is a card, not a slug row (R2-B2).
 *
 * The row used to read "delegate" with a tail-clipped argument dump: no mode, no
 * step count, no way to continue. The card names the envelope, shows the task
 * from its beginning, how many steps the child took, whether the answer is
 * partial, and the id a `continue_id` names. While the child still runs only
 * the call arguments are known; the event settles the rest.
 */
function DelegateCard({ step, state }: { step: AgentStep; state: "done" | "now" }) {
  const facts = step.delegate;
  const args = step.arguments ?? {};
  const mode = facts?.mode ?? (typeof args.mode === "string" ? args.mode : null);
  const task = typeof args.task === "string" ? args.task.trim() : "";
  const steps = facts?.steps ?? null;
  const stop = facts?.stop ? (STOP_LABEL[facts.stop] ?? facts.stop) : "";
  const partial = facts?.partial === true;
  // A recon run keeps no transcript and a lost save cannot be resumed: an id
  // the tool would refuse must not be offered as a continuation.
  const continuable = facts?.resumable !== false && mode !== "recon";
  const hint = continuable
    ? "продолжить: delegate(continue_id=…)"
    : mode === "recon"
      ? "recon-запуск не сохраняет транскрипт: продолжить нельзя"
      : "продолжение недоступно: транскрипт не сохранён";

  return (
    <div className="tx-delegate" data-tone={step.status}>
      <div className="tx-delegate-head">
        <span className="tx-delegate-icon" aria-hidden="true">
          <Icon name="subagent" size={12} />
        </span>
        <span className="tx-delegate-title">Подагент{mode ? ` · ${mode}` : ""}</span>
        <span className="tx-sr-only">{step.statusLabel}</span>
        {state === "now" ? (
          <span className="tx-agent-now">
            <span className="tx-agent-now-dot" aria-hidden="true" />
            сейчас
          </span>
        ) : null}
        {steps != null ? <span className="tx-delegate-steps">{stepsLabel(steps)}</span> : null}
        {partial ? (
          <span className="tx-delegate-chip" data-tone="warn">
            частично{stop ? ` · ${stop}` : ""}
          </span>
        ) : stop && facts?.stop !== "final" ? (
          <span className="tx-delegate-chip" data-tone={step.status === "error" ? "error" : "warn"}>
            {stop}
          </span>
        ) : null}
        {state === "done" && step.durationLabel ? (
          <span className="tx-agent-dur">{step.durationLabel}</span>
        ) : null}
        {step.clock ? (
          <span className="tx-agent-meta">
            <time dateTime={step.at ?? undefined}>{step.clock}</time>
          </span>
        ) : null}
      </div>
      {task ? (
        <p className="tx-delegate-task" title={task}>
          {truncate(task, 240)}
        </p>
      ) : null}
      {facts?.delegateId ? (
        <p className="tx-delegate-id" title={hint}>
          <span className="tx-delegate-id-label">
            {continuable ? "continue_id" : "id подагента"}
          </span>
          <code className="tx-delegate-id-code">{facts.delegateId}</code>
        </p>
      ) : null}
    </div>
  );
}

/** The figures a step produced, as a lightbox instead of a download. */
function FigureLightbox({ src, alt, onClose }: { src: string; alt: string; onClose: () => void }) {
  const closeRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    closeRef.current?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.stopPropagation();
        onClose();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      previous?.focus();
    };
  }, [onClose]);

  return (
    <div
      className="tx-figure-backdrop"
      role="presentation"
      // A pointer-only dismissal: the same pattern the command palette uses.
      // The dialog owns Escape and the focus trap, and a presentation element
      // must not be focusable.
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div className="tx-figure-dialog" role="dialog" aria-modal="true" aria-label="График шага">
        <img className="tx-figure-image" src={src} alt={alt} />
        <button
          ref={closeRef}
          type="button"
          className="icon-btn tx-figure-close"
          aria-label="Закрыть график"
          onClick={onClose}
        >
          <Icon name="close" size={14} />
        </button>
      </div>
    </div>
  );
}

/**
 * Provider reasoning as its own disclosure row (the DSH shape).
 *
 * Collapsed it is one fixed 24px line — a dot plus the first line of the last
 * completed paragraph — so a streaming preview cannot jitter the thread. Open,
 * the full text scrolls under a header that stays reachable. The row survives
 * the run: a settled step keeps the first line of its reasoning on screen.
 */
function ReasoningRow({ text, live }: { text: string; live: boolean }) {
  const [open, setOpen] = useState(false);
  const bodyId = useId();
  const preview = reasoningPreview(text, live);

  return (
    <div className="tx-reasoning" data-expanded={open || undefined} data-live={live || undefined}>
      <button
        type="button"
        className="tx-reasoning-head"
        data-disclosure-header
        aria-expanded={open}
        aria-controls={bodyId}
        onClick={() => setOpen((value) => !value)}
      >
        <span className="tx-reasoning-label">Размышления</span>
        {live ? <span className="tx-sr-only">идёт</span> : null}
        {preview ? (
          <>
            <span className="tx-reasoning-dot" aria-hidden="true" />
            <span className="tx-reasoning-preview">
              <span className="tx-reasoning-preview-text">{preview}</span>
            </span>
          </>
        ) : null}
        <span className="tx-chevron" aria-hidden="true">
          <Icon name="chevron" size={12} />
        </span>
      </button>
      {open ? (
        <div className="tx-reasoning-body" id={bodyId}>
          <pre className="tx-reasoning-text">{text}</pre>
        </div>
      ) : null}
    </div>
  );
}

function AgentStepRow({
  step,
  state,
  sessionId,
}: {
  step: AgentStep;
  state: "done" | "now";
  sessionId?: string | null;
}) {
  const [open, setOpen] = useState(false);
  const [thoughtOpen, setThoughtOpen] = useState(false);
  const [lightbox, setLightbox] = useState<string | null>(null);
  const figures = sessionId
    ? step.artifacts.filter((key) => key.toLowerCase().endsWith(".png"))
    : [];
  const summary = step.observation ? truncate(step.observation, 160) : "";
  // The tail is what a running step is about; the head is the settled outcome.
  const tail = step.observation ? step.observation.split("\n").slice(-4).join("\n") : "";
  const expandable = Boolean(step.args || step.observation);
  const longThought = step.thought.length > THOUGHT_CLAMP;

  return (
    <li className="tx-agent-step" data-tone={step.status} data-state={state}>
      {/* The agent's own words before the call. They used to show only while
          the step was live, so scrolling back left bare tool rows. */}
      {step.thought ? (
        <div className="tx-agent-said">
          <p className="tx-agent-said-text" data-clamped={longThought && !thoughtOpen}>
            {step.thought}
          </p>
          {longThought ? (
            <button
              type="button"
              className="tx-agent-more"
              aria-expanded={thoughtOpen}
              onClick={() => setThoughtOpen((value) => !value)}
            >
              {thoughtOpen ? "Свернуть" : "Показать полностью"}
            </button>
          ) : null}
        </div>
      ) : null}
      {step.tool === "delegate" ? (
        // A delegation is a subagent card, not a slug row with a clipped task.
        <DelegateCard step={step} state={state} />
      ) : (
        <div className="tx-agent-call">
          <span className="tx-agent-mark" aria-hidden="true" />
          <span className="tx-agent-icon" aria-hidden="true">
            <Icon name={TOOL_ICON[step.tool] ?? "terminal"} size={12} />
          </span>
          <span className="tx-agent-tool">{step.label}</span>
          <span className="tx-sr-only">{step.statusLabel}</span>
          {step.args ? <span className="tx-agent-args">{step.args}</span> : null}
          {state === "done" && step.durationLabel ? (
            <span className="tx-agent-dur">{step.durationLabel}</span>
          ) : null}
          {state === "now" ? (
            <span className="tx-agent-now">
              <span className="tx-agent-now-dot" aria-hidden="true" />
              сейчас
            </span>
          ) : null}
          {step.clock ? (
            <span className="tx-agent-meta">
              <time dateTime={step.at ?? undefined}>{step.clock}</time>
            </span>
          ) : null}
        </div>
      )}
      <ToolDetail step={step} />
      {/* A plot is the observation of a plotting call: show it inline, with a
          click for the full size instead of a trip to the artifacts list. */}
      {figures.length > 0 && sessionId ? (
        <ul className="tx-agent-figures" aria-label="Графики шага">
          {figures.map((key) => {
            const src = artifactPath(sessionId, key);
            return (
              <li key={key}>
                <button
                  type="button"
                  className="tx-agent-figure"
                  title={`Открыть график ${key}`}
                  onClick={() => setLightbox(src)}
                >
                  <img src={src} alt={`График шага: ${step.label}`} loading="lazy" />
                </button>
              </li>
            );
          })}
        </ul>
      ) : null}
      {state === "done" && summary ? <p className="tx-agent-summary">{summary}</p> : null}
      {state === "now" && tail ? <pre className="tx-agent-obs">{tail}</pre> : null}
      {/* Provider-side reasoning: its own disclosure row, one click away. */}
      {step.thinking ? <ReasoningRow text={step.thinking} live={state === "now"} /> : null}
      {expandable ? (
        <button
          type="button"
          className="tx-agent-obs-toggle"
          aria-expanded={open}
          onClick={() => setOpen((value) => !value)}
        >
          {open ? "Свернуть" : state === "done" ? "Подробности" : "Показать полностью"}
        </button>
      ) : null}
      {open ? (
        <div className="tx-agent-full">
          {step.args ? <div className="tx-agent-args-block">{step.args}</div> : null}
          {step.observation ? <pre className="tx-agent-obs">{step.observation}</pre> : null}
        </div>
      ) : null}
      {lightbox
        ? createPortal(
            <FigureLightbox
              src={lightbox}
              alt={`График шага: ${step.label}`}
              onClose={() => setLightbox(null)}
            />,
            document.body,
          )
        : null}
    </li>
  );
}

/**
 * The agent's live chain: every tool call with the reason it ran, its
 * arguments and what came back — the working transcript of the loop rather
 * than one line per stage.
 */
export const AgentChain = memo(function AgentChain({
  item,
  expanded,
  onToggle,
  sessionId,
  waiting,
}: AgentChainProps) {
  const listId = `agent-${item.id}`;
  // "прочитал 3 файла, выполнил 2 команды" beats "5 шагов": the header says
  // what the run did, and the phrase is stable for the same run.
  const summary = [summarizeRun(item.steps) || item.stepsLabel, item.durationLabel]
    .filter(Boolean)
    .join(" · ");
  const lastIndex = item.steps.length - 1;

  return (
    <section
      className="tx-group tx-agent"
      data-status={item.status}
      data-tone={item.status}
      data-active={item.active ? "true" : undefined}
      aria-label={`${item.label}: ${item.statusLabel}`}
    >
      <div className="tx-group-head">
        <button
          type="button"
          className="tx-group-toggle"
          aria-expanded={expanded}
          aria-controls={listId}
          onClick={() => onToggle(item.id)}
        >
          <span className="tx-group-icon" aria-hidden="true">
            <Icon name="terminal" size={14} />
          </span>
          <span className="tx-group-label">{item.label}</span>
          <span className="tx-group-status" data-tone={item.status}>
            <span className="tx-status-dot" aria-hidden="true" />
            {item.statusLabel}
          </span>
          <span className="tx-group-meta">{summary}</span>
          <span className="tx-chevron" aria-hidden="true">
            <Icon name="chevron" size={14} />
          </span>
        </button>
      </div>
      <ul id={listId} className="tx-agent-steps" hidden={!expanded}>
        {expanded
          ? item.steps.map((step, index) => (
              <AgentStepRow
                key={step.id}
                step={step}
                sessionId={sessionId}
                state={item.active && index === lastIndex ? "now" : "done"}
              />
            ))
          : null}
        {expanded && item.active ? (
          <li className="tx-agent-wait" role="status" aria-live="polite">
            <span className="tx-agent-wait-mark" aria-hidden="true" />
            {waiting ?? "ждёт следующего шага"}
          </li>
        ) : null}
      </ul>
    </section>
  );
});
