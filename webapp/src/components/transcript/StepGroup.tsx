import { memo } from "react";

import type { StageGroupItem } from "../../lib/transcript/group";
import { Icon } from "../Icons";
import { ToolRow } from "./ToolRow";

export interface StepGroupProps {
  item: StageGroupItem;
  expanded: boolean;
  onToggle: (id: string) => void;
  onOpenGraph?: (nodeId: string | null) => void;
}

/** A stage header (32 px) that discloses its tool rows. */
export const StepGroup = memo(function StepGroup({
  item,
  expanded,
  onToggle,
  onOpenGraph,
}: StepGroupProps) {
  const listId = `steps-${item.id}`;
  const summary = [item.stepsLabel, item.durationLabel].filter(Boolean).join(" · ");

  return (
    <section
      className="tx-group"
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
            <Icon name="cpu" size={14} />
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
      <div
        id={listId}
        className="tx-steps"
        role="group"
        aria-label={`${item.label}: ${item.stepsLabel}`}
        hidden={!expanded}
      >
        {expanded
          ? item.steps.map((step) => (
              <ToolRow key={step.id} step={step} onOpenGraph={onOpenGraph} />
            ))
          : null}
      </div>
    </section>
  );
});
