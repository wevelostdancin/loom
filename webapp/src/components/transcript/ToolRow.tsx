import { memo, useState } from "react";

import type { ToolStep } from "../../lib/transcript/group";
import { Icon, type IconName } from "../Icons";
import { CopyButton, PayloadBlock, payloadText } from "./PayloadBlock";

const KIND_ICON: Record<string, IconName> = {
  stage: "cpu",
  agent_step: "graph",
  intervention: "alert",
  hitl_pending: "clock",
  error: "alert",
};

export interface ToolRowProps {
  step: ToolStep;
  onOpenGraph?: (nodeId: string | null) => void;
}

/** One journal row inside a stage group: 28 px, mono meta, hover actions. */
export const ToolRow = memo(function ToolRow({ step, onOpenGraph }: ToolRowProps) {
  const [payloadOpen, setPayloadOpen] = useState(false);
  const panelId = `payload-${step.id}`;
  const hasPayload = step.payload !== null;

  return (
    <div className="tx-tool" data-tone={step.status}>
      <span className="tx-tool-icon" aria-hidden="true">
        <Icon name={KIND_ICON[step.kind] ?? "terminal"} size={12} />
      </span>
      <span className="tx-tool-label">{step.label}</span>
      <span className="tx-sr-only">{step.statusLabel}</span>
      <span className="tx-tool-meta">
        {step.clock ? (
          <time className="tx-tool-time" dateTime={step.at ?? undefined}>
            {step.clock}
          </time>
        ) : null}
        {step.durationLabel ? <span className="tx-tool-dur">{step.durationLabel}</span> : null}
      </span>
      <span className="tx-tool-actions">
        <CopyButton
          text={step.payload ? payloadText(step.payload) : step.label}
          label="Скопировать строку"
        />
        {step.node && onOpenGraph ? (
          <button
            type="button"
            className="tx-icon-btn"
            aria-label="Открыть в графе"
            title="Открыть в графе"
            onClick={() => onOpenGraph(step.node)}
          >
            <Icon name="graph" size={14} />
          </button>
        ) : null}
        {hasPayload ? (
          <button
            type="button"
            className="tx-payload-toggle"
            aria-expanded={payloadOpen}
            aria-controls={panelId}
            onClick={() => setPayloadOpen((open) => !open)}
          >
            payload
          </button>
        ) : null}
      </span>
      {hasPayload ? (
        <div id={panelId} className="tx-payload-slot" hidden={!payloadOpen}>
          {payloadOpen ? <PayloadBlock value={step.payload} /> : null}
        </div>
      ) : null}
    </div>
  );
});
