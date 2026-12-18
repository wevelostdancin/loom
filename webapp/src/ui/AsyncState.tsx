import type { ReactNode } from "react";

import { Button } from "./Button";
import { EmptyState } from "./EmptyState";
import "./AsyncState.css";

/**
 * One recipe for "loading / error / empty / partial / ready" (#plan-10).
 *
 * The point is honesty: a failed request renders an error with a retry, never
 * the copy of a successfully loaded empty collection. `ready` and `partial`
 * render the caller's content; `partial` adds a quiet staleness note.
 */
export type AsyncPhase = "loading" | "error" | "empty" | "partial" | "ready";

export interface AsyncStateProps {
  phase: AsyncPhase;
  /** Human title of the error/empty state. */
  title?: ReactNode;
  description?: ReactNode;
  onRetry?: () => void;
  retryLabel?: string;
  loadingLabel?: string;
  /** A second action next to retry, e.g. "Назад" on a failed session open. */
  extraAction?: ReactNode;
  /** Content of the `ready` (and `partial`) phase. */
  children?: ReactNode;
  compact?: boolean;
  className?: string;
}

export function AsyncState({
  phase,
  title,
  description,
  onRetry,
  retryLabel = "Повторить",
  loadingLabel = "Загружаю…",
  extraAction,
  children,
  compact = false,
  className,
}: AsyncStateProps) {
  const classes = ["ui-async", className].filter(Boolean).join(" ");

  if (phase === "ready") return <>{children}</>;
  if (phase === "loading") {
    return (
      <div className={`${classes} ui-async-loading`} role="status">
        <span className="ui-async-spinner" aria-hidden="true" />
        <span>{loadingLabel}</span>
      </div>
    );
  }
  if (phase === "partial") {
    return (
      <div className={`${classes} ui-async-partial`}>
        {children}
        <p className="ui-async-note">Часть данных не обновилась — попробуйте обновить экран.</p>
      </div>
    );
  }

  const action =
    onRetry || extraAction ? (
      <div className="ui-async-actions">
        {onRetry ? (
          <Button size="sm" onClick={onRetry}>
            {retryLabel}
          </Button>
        ) : null}
        {extraAction}
      </div>
    ) : undefined;

  return (
    <EmptyState
      className={classes}
      compact={compact}
      tone={phase === "error" ? "error" : "neutral"}
      title={title ?? (phase === "error" ? "Не удалось загрузить" : "Нет данных")}
      description={description}
      action={action}
    />
  );
}
