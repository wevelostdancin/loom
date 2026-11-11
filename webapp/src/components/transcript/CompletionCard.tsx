import { memo } from "react";

import { formatSeconds, type CompletionItem, type ProcessesItem } from "../../lib/transcript/group";
import { formatTokens, formatVerdict, plural } from "../../lib/format";
import { Icon } from "../Icons";

export interface CompletionCardProps {
  item: CompletionItem;
  /** Total provider tokens from the cost tab, when it has been loaded. */
  tokens?: number | null;
  computeSeconds?: number | null;
  onOpenReport?: () => void;
  onRetry?: () => void;
  /** Zip with the report, artifacts, workspace and journal. */
  downloadHref?: string;
}

const TITLES: Record<CompletionItem["status"], string> = {
  done: "Анализ завершён",
  failed: "Анализ завершён с ошибкой",
  cancelled: "Анализ отменён",
  refused: "Запуск отклонён",
};

const STATUS_TEXT: Record<CompletionItem["status"], string> = {
  done: "Все этапы выполнены — итог опубликован в отчёте.",
  failed: "Сессия завершена со статусом «ошибка». Подробности — в журнале и отчёте.",
  cancelled: "Анализ отменён до завершения; промежуточные артефакты сохранены.",
  refused:
    "Данные или план вне допустимой области — тяжёлый анализ не запускался. Причина в отчёте.",
};

const TONE: Record<CompletionItem["status"], string> = {
  done: "ok",
  failed: "err",
  cancelled: "warn",
  refused: "warn",
};

/** End-of-session summary: verdict, duration, cost, next actions. */
export const CompletionCard = memo(function CompletionCard({
  item,
  tokens,
  computeSeconds,
  onOpenReport,
  onRetry,
  downloadHref,
}: CompletionCardProps) {
  const title = TITLES[item.status];
  const meta = [
    item.processCount > 0
      ? `${item.processCount} ${plural(item.processCount, "процесс", "процесса", "процессов")}`
      : null,
    item.durationLabel,
  ]
    .filter(Boolean)
    .join(" · ");
  const details = [
    tokens ? `${formatTokens(tokens)} ток.` : null,
    computeSeconds ? `${formatSeconds(computeSeconds)} CPU` : null,
  ]
    .filter(Boolean)
    .join(" · ");

  return (
    <section className="tx-done" data-tone={TONE[item.status]} aria-label={title}>
      <div className="tx-done-head">
        <span className="tx-done-icon" aria-hidden="true">
          <Icon
            name={item.status === "failed" ? "alert" : item.status === "refused" ? "stop" : "check"}
            size={16}
          />
        </span>
        <h3 className="tx-done-title">{title}</h3>
        {item.verdict ? (
          <span className="tx-verdict" data-tone={item.verdict === "supported" ? "ok" : "neutral"}>
            вердикт <span>{formatVerdict(item.verdict)}</span>
          </span>
        ) : null}
      </div>
      {meta ? <p className="tx-done-meta">{meta}</p> : null}
      <p className="tx-done-status">{STATUS_TEXT[item.status]}</p>
      {details ? (
        <details className="tx-done-details">
          <summary>Подробности</summary>
          <p className="tx-done-details-body">{details}</p>
        </details>
      ) : null}
      {item.error ? <p className="tx-done-error">{item.error}</p> : null}
      {onOpenReport || onRetry || downloadHref ? (
        <div className="tx-done-actions">
          {onOpenReport ? (
            <button type="button" className="tx-btn tx-btn-primary" onClick={onOpenReport}>
              Открыть отчёт
            </button>
          ) : null}
          {downloadHref ? (
            <a className="tx-btn" href={downloadHref} download>
              <Icon name="download" size={14} /> Скачать результаты
            </a>
          ) : null}
          {onRetry ? (
            <button type="button" className="tx-btn" onClick={onRetry}>
              Повторить
            </button>
          ) : null}
        </div>
      ) : null}
    </section>
  );
});

const PROCESS_TONE = (status: string): "ok" | "run" | "err" => {
  if (status === "failed" || status === "error") return "err";
  if (["running", "submitted"].includes(status)) return "run";
  return "ok";
};

const PROCESS_WORD = { ok: "готово", run: "выполняется", err: "ошибка" } as const;

/** Nextflow reports peak_rss in decimal MB: keep the unit it reports. */
function formatMem(mb: number): string {
  return mb >= 1000 ? `${(mb / 1000).toFixed(1)} GB` : `${Math.round(mb)} MB`;
}

/** nextflow process card — status is a dot plus a word, never colour alone. */
export const ProcessCard = memo(function ProcessCard({ item }: { item: ProcessesItem }) {
  const count = item.processes.length;
  const summary = [
    `${count} ${plural(count, "процесс", "процесса", "процессов")}`,
    item.running > 0 ? `${item.running} в работе` : null,
    item.failed > 0 ? `${item.failed} с ошибкой` : null,
  ]
    .filter(Boolean)
    .join(" · ");

  return (
    <section className="tx-proc" aria-label="Процессы nextflow">
      <div className="tx-proc-head">
        <Icon name="terminal" size={14} />
        <span className="tx-mono">nextflow</span>
        <span className="tx-proc-count">{summary}</span>
      </div>
      <ul className="tx-proc-list">
        {item.processes.slice(-24).map((process) => {
          const tone = PROCESS_TONE(process.status);
          return (
            <li key={process.process} className="tx-proc-row" data-tone={tone}>
              <span className="tx-status-dot" aria-hidden="true" />
              <span className="tx-proc-name">{process.process}</span>
              <span className="tx-proc-tag">{process.tag ?? ""}</span>
              <span className="tx-proc-status">{PROCESS_WORD[tone]}</span>
              <span className="tx-proc-cpu">
                {typeof process.cpu === "number" ? `${process.cpu.toFixed(0)}%` : ""}
              </span>
              {/* The two numbers that explain most Nextflow failures: peak
                  memory (an OOM shows up here before the log says so) and wall
                  time (a hung process stops moving). */}
              <span className="tx-proc-rss">
                {typeof process.rss === "number" ? formatMem(process.rss) : ""}
              </span>
              <span className="tx-proc-elapsed">{process.elapsed ?? ""}</span>
            </li>
          );
        })}
      </ul>
    </section>
  );
});
