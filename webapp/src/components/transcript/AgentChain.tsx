import { memo, useState } from "react";

import { truncate } from "../../lib/format";
import type { AgentItem, AgentStep } from "../../lib/transcript/group";
import { Icon } from "../Icons";

/**
 * Three states of a chain step (UI brief §3):
 * - done: one quiet line with the outcome under it; the full payload is one
 *   click away;
 * - now: the step the loop is on — rationale, args and the observation tail
 *   inline, with the one breathing "сейчас" dot on screen;
 * - future: a muted line that says why the chain waits, never a blank row.
 */
export interface AgentChainProps {
  item: AgentItem;
  expanded: boolean;
  onToggle: (id: string) => void;
  /** Why the live chain is waiting («ждёт прогон FASTQC»); falls back to the next step. */
  waiting?: string | null;
}

function AgentStepRow({ step, state }: { step: AgentStep; state: "done" | "now" }) {
  const [open, setOpen] = useState(false);
  const summary = step.observation ? truncate(step.observation, 120) : "";
  // The tail is what a running step is about; the head is the settled outcome.
  const tail = step.observation ? step.observation.split("\n").slice(-3).join("\n") : "";
  const expandable = Boolean(step.thought || step.args || step.observation);

  return (
    <li className="tx-agent-step" data-tone={step.status} data-state={state}>
      {state === "now" && step.thought ? <p className="tx-agent-thought">{step.thought}</p> : null}
      <div className="tx-agent-call">
        <span className="tx-agent-mark" aria-hidden="true" />
        <span className="tx-agent-tool">{step.label}</span>
        <span className="tx-sr-only">{step.statusLabel}</span>
        {state === "now" && step.args ? <span className="tx-agent-args">{step.args}</span> : null}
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
      {state === "done" && summary ? <p className="tx-agent-summary">{summary}</p> : null}
      {state === "now" && tail ? <pre className="tx-agent-obs">{tail}</pre> : null}
      {expandable ? (
        <button
          type="button"
          className="tx-agent-obs-toggle"
          aria-expanded={open}
          onClick={() => setOpen((value) => !value)}
        >
          {open ? "Свернуть" : state === "done" ? "Раскрыть шаг" : "Показать полностью"}
        </button>
      ) : null}
      {open ? (
        <div className="tx-agent-full">
          {step.thought ? <p className="tx-agent-thought">{step.thought}</p> : null}
          {step.args ? <div className="tx-agent-args-block">{step.args}</div> : null}
          {step.observation ? <pre className="tx-agent-obs">{step.observation}</pre> : null}
        </div>
      ) : null}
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
  waiting,
}: AgentChainProps) {
  const listId = `agent-${item.id}`;
  const summary = [item.stepsLabel, item.durationLabel].filter(Boolean).join(" · ");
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
