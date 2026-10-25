import type { ReactNode } from "react";

import "./ui.css";

/** Matches the `data-tone` vocabulary used by the status palette. */
export type BadgeTone = "neutral" | "idle" | "run" | "wait" | "ok" | "err";

export interface BadgeProps {
  children: ReactNode;
  tone?: BadgeTone;
  className?: string;
  title?: string;
}

export function Badge({ children, tone = "neutral", className, title }: BadgeProps) {
  return (
    <span
      className={["ui-badge", className].filter(Boolean).join(" ")}
      data-tone={tone === "neutral" ? undefined : tone}
      title={title}
    >
      {children}
    </span>
  );
}

const BADGE_TONES: readonly BadgeTone[] = ["idle", "run", "wait", "ok", "err"];

/** Narrows the status palette string from `lib/format` to a badge tone. */
export function badgeTone(tone: string): BadgeTone {
  return (BADGE_TONES as readonly string[]).includes(tone) ? (tone as BadgeTone) : "neutral";
}
