import { memo, useState } from "react";

import type { AgentItem, AgentStep } from "../../lib/transcript/group";
import { Icon } from "../Icons";

/** Long outputs start collapsed: the chain stays scannable, the evidence is one click away. */
const INLINE_OBSERVATION = 320;

function AgentStepRow({ step }: { step: AgentStep }) {
  const [open, setOpen] = useState(false);
  const long =
    step.observation.length > INLINE_OBSERVATION || step.observation.split("\n").length > 4;
  const meta = [step.clock, step.durationLabel].filter(Boolean).join(" · ");

  return (
    <li className="tx-agent-step" data-tone={step.status}>
      {step.thought ? <p className="tx-agent-thought">{step.thought}</p> : null}
      <div className="tx-agent-call">
        <span className="tx-agent-mark" aria-hidden="true" />
        <span className="tx-agent-tool">{step.label}</span>
        {step.args ? <span className="tx-agent-args">{step.args}</span> : null}
        <span className="tx-agent-status">{step.statusLabel}</span>
        {meta ? <span className="tx-agent-meta">{meta}</span> : null}
      </div>
      {step.observation ? (
        long ? (
          <>
            <button
              type="button"
              className="tx-agent-obs-toggle"
              aria-expanded={open}
              onClick={() => setOpen((value) => !value)}
            >
              {open ? "Свернуть результат" : "Показать результат"}
            </button>
            <pre className="tx-agent-obs" hidden={!open}>
              {step.observation}
            </pre>
          </>
        ) : (
          <pre className="tx-agent-obs">{step.observation}</pre>
        )
      ) : null}
    </li>
  );
}

export interface AgentChainProps {
  item: AgentItem;
  expanded: boolean;
  onToggle: (id: string) => void;
}

/**
 * The agent's live chain: every tool call with the reason it ran, its
 * arguments and what came back — the working transcript of the loop rather
 * than one line per stage.
 */
export const AgentChain = memo(function AgentChain({ item, expanded, onToggle }: AgentChainProps) {
  const listId = `agent-${item.id}`;
  const summary = [item.stepsLabel, item.durationLabel].filter(Boolean).join(" · ");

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
      <div id={listId} className="tx-agent-steps" role="list" hidden={!expanded}>
        {expanded ? item.steps.map((step) => <AgentStepRow key={step.id} step={step} />) : null}
        {expanded && item.active ? (
          <li className="tx-agent-thinking" role="status" aria-live="polite">
            <span className="tx-thinking-dots" aria-hidden="true">
              <i />
              <i />
              <i />
            </span>
            <span>Агент работает…</span>
          </li>
        ) : null}
      </div>
    </section>
  );
});
