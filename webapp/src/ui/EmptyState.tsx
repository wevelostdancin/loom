import type { ReactNode } from "react";

import "./ui.css";

export type EmptyStateTone = "neutral" | "error" | "warning";

export interface EmptyStateProps {
  title: ReactNode;
  description?: ReactNode;
  /** Primary recovery action, e.g. "Сбросить фильтры" or "Повторить". */
  action?: ReactNode;
  icon?: ReactNode;
  tone?: EmptyStateTone;
  /** Inline variant for a panel body rather than a whole empty screen. */
  compact?: boolean;
  className?: string;
  /** Extra detail below the copy (error lists, hints). */
  children?: ReactNode;
}

export function EmptyState({
  title,
  description,
  action,
  icon,
  tone = "neutral",
  compact = false,
  className,
  children,
}: EmptyStateProps) {
  return (
    <div
      className={["ui-empty", compact ? "ui-empty-compact" : undefined, className]
        .filter(Boolean)
        .join(" ")}
      data-tone={tone === "neutral" ? undefined : tone}
    >
      {icon ? <div className="ui-empty-icon">{icon}</div> : null}
      <p className="ui-empty-title">{title}</p>
      {description ? <p className="ui-empty-text">{description}</p> : null}
      {children ? <div className="ui-empty-extra">{children}</div> : null}
      {action ? <div className="ui-empty-action">{action}</div> : null}
    </div>
  );
}
