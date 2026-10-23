import type { CostSummary, SessionStatus } from "../api/types";
import { STATUS_LABEL, formatDuration, formatTokens } from "../lib/format";

export function StatusBar({
  status,
  connected,
  lastSeq,
  eventCount,
  cost,
  theme,
}: {
  status: SessionStatus | null;
  connected: boolean;
  lastSeq: number;
  eventCount: number;
  cost: CostSummary | null;
  theme: "dark" | "light";
}) {
  const tokens =
    cost?.by_provider.reduce((sum, item) => sum + item.input_tokens + item.output_tokens, 0) ?? 0;
  return (
    <footer className="statusbar" aria-label="Статус">
      <span className="conn">
        <span
          className="status-dot"
          data-tone={connected ? "run" : "idle"}
          style={{ marginTop: 0 }}
        />
        <span>{connected ? "поток подключён" : "поток отключён"}</span>
      </span>
      {status ? (
        <span className="hide-sm">{STATUS_LABEL[status]}</span>
      ) : (
        <span className="hide-sm">готов</span>
      )}
      {eventCount > 0 ? (
        <span className="mono hide-sm">
          seq {lastSeq}/{eventCount}
        </span>
      ) : null}
      <span className="grow" />
      {tokens > 0 ? <span className="hide-sm">{formatTokens(tokens)} токенов</span> : null}
      {cost && cost.total_compute_seconds > 0 ? (
        <span className="hide-sm">{formatDuration(cost.total_compute_seconds)}</span>
      ) : null}
      <span className="mono">{theme === "dark" ? "dark" : "light"}</span>
      <span className="mono">loom</span>
    </footer>
  );
}
