import type { CostSummary, SessionStatus } from "../api/types";
import { STATUS_LABEL, formatDuration, formatTokens } from "../lib/format";

/**
 * The footer states live run facts only. Theme, product name and event counters
 * used to live here; they were debug chrome on every screen, not status.
 */
export function StatusBar({
  status,
  connected,
  cost,
}: {
  status: SessionStatus | null;
  connected: boolean;
  cost: CostSummary | null;
}) {
  const tokens =
    cost?.by_provider.reduce((sum, item) => sum + item.input_tokens + item.output_tokens, 0) ?? 0;
  return (
    <footer className="statusbar" aria-label="Статус">
      <span className="conn">
        <span className="status-dot" data-tone={connected ? "run" : "idle"} />
        <span>{connected ? "поток подключён" : "поток отключён"}</span>
      </span>
      <span className="hide-sm">{status ? STATUS_LABEL[status] : "готово"}</span>
      <span className="grow" />
      {tokens > 0 ? <span className="hide-sm">{formatTokens(tokens)} токенов</span> : null}
      {cost && cost.total_compute_seconds > 0 ? (
        <span className="hide-sm">{formatDuration(cost.total_compute_seconds)}</span>
      ) : null}
    </footer>
  );
}
