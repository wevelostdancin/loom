import { memo, useMemo } from "react";

import type { SessionEvent } from "../../api/types";

import "./sessionTimeline.css";

/** Kinds that carry time in the overview; answer deltas are noise. */
const IGNORED = new Set(["answer_delta"]);

const TONE: Record<string, string> = {
  agent_step: "run",
  stage: "run",
  pipeline_progress: "run",
  hitl_pending: "wait",
  hitl_resolved: "ok",
  intervention: "warn",
  error: "err",
  done: "ok",
  profile_report: "info",
  answer: "info",
  assistant: "info",
  user_message: "info",
  tool_started: "run",
};

const LABEL: Record<string, string> = {
  agent_step: "шаг агента",
  stage: "этап",
  pipeline_progress: "процесс",
  hitl_pending: "ждёт человека",
  hitl_resolved: "решение принято",
  intervention: "вмешательство",
  error: "ошибка",
  done: "завершено",
  profile_report: "профиль данных",
  answer: "ответ",
  assistant: "ответ агента",
  user_message: "сообщение оператора",
  tool_started: "инструмент",
  // A legacy journal row of the removed Explore layer stays readable.
  corpus_summary: "итог сессии",
};

interface Point {
  time: number;
  kind: string;
}

interface Segment {
  key: string;
  tone: string;
  label: string;
  share: number;
  seconds: number;
}

/** One compact overview of where the session's wall clock went (DSH shape). */
export const SessionTimeline = memo(function SessionTimeline({
  events,
}: {
  events: readonly SessionEvent[];
}) {
  const segments = useMemo<Segment[]>(() => {
    const points: Point[] = [];
    for (const event of events) {
      if (IGNORED.has(event.kind) || !event.created_at) continue;
      const time = Date.parse(event.created_at);
      if (Number.isFinite(time)) points.push({ time, kind: event.kind });
    }
    const first = points[0];
    const last = points[points.length - 1];
    if (!first || !last || points.length < 2) return [];
    const span = Math.max(last.time - first.time, 1);
    const segments: Segment[] = [];
    points.slice(0, -1).forEach((point, index) => {
      const next = points[index + 1];
      if (!next) return;
      const seconds = Math.max(0, (next.time - point.time) / 1000);
      segments.push({
        key: `${index}-${point.time}`,
        tone: TONE[point.kind] ?? "info",
        label: LABEL[point.kind] ?? point.kind,
        share: seconds > 0 ? Math.max(seconds / (span / 1000), 0.004) : 0.004,
        seconds,
      });
    });
    return segments;
  }, [events]);

  if (segments.length === 0) return null;
  const total = segments.reduce((sum, segment) => sum + segment.seconds, 0);

  return (
    <div
      className="session-timeline"
      role="img"
      aria-label={`Хронология сессии: ${Math.round(total)} секунд, ${segments.length} интервалов`}
    >
      {segments.map((segment) => (
        <span
          key={segment.key}
          className="session-timeline-seg"
          data-tone={segment.tone}
          style={{ flexGrow: segment.share }}
          title={`${segment.label} · ${Math.round(segment.seconds)} с`}
        />
      ))}
    </div>
  );
});
